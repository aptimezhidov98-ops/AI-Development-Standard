import os
import shutil
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from scripts.agent_benchmark_generic import run_command


LINUX_BWRAP_AVAILABLE = sys.platform.startswith("linux") and shutil.which("bwrap") is not None


@unittest.skipUnless(LINUX_BWRAP_AVAILABLE, "requires Linux and Bubblewrap")
class BubblewrapRunnerIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.artifacts = self.root / "artifacts"
        self.artifacts.mkdir()
        self.secret = self.root / "host-secret.txt"
        self.secret.write_text("must remain outside sandbox", encoding="utf-8")
        self.evidence = self.artifacts / "evidence-secret.txt"
        self.evidence.write_text("must remain outside sandbox", encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def config(self, script, **environment):
        return {
            "command": ["{python}", "-c", script],
            "timeout_seconds": 5,
            "environment": environment,
            "sandbox": {"mode": "required"},
        }

    def test_required_mode_hides_host_paths_blocks_network_and_keeps_workspace_writable(self):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        script = (
            "import os, socket\n"
            "from pathlib import Path\n"
            "assert not Path(os.environ['HOST_SECRET_PATH']).exists()\n"
            "assert not Path(os.environ['HOST_EVIDENCE_PATH']).exists()\n"
            "Path('/workspace/candidate-output.txt').write_text('inside workspace')\n"
            "s = socket.socket(); s.settimeout(0.3)\n"
            "try:\n"
            "    s.connect(('127.0.0.1', " + str(port) + "))\n"
            "except OSError:\n"
            "    pass\n"
            "else:\n"
            "    raise SystemExit('sandbox reached host loopback')\n"
            "print('PASS: host paths hidden; network isolated; workspace writable')\n"
        )
        try:
            result = run_command(
                self.config(
                    script,
                    HOST_SECRET_PATH=str(self.secret),
                    HOST_EVIDENCE_PATH=str(self.evidence),
                ),
                self.workspace,
            )
        finally:
            listener.close()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("PASS:", result.stdout)
        self.assertEqual(
            (self.workspace / "candidate-output.txt").read_text(encoding="utf-8"),
            "inside workspace",
        )

    def test_required_mode_does_not_leave_detached_descendant_running(self):
        marker = self.workspace / "late-descendant-write.txt"
        child = (
            "import time; from pathlib import Path; time.sleep(0.6); "
            "Path('/workspace/late-descendant-write.txt').write_text('late')"
        )
        script = (
            "import subprocess; subprocess.Popen("
            "[ '/usr/bin/python3', '-S', '-c', " + repr(child) + "], "
            "start_new_session=True)"
        )
        result = run_command(self.config(script), self.workspace)
        self.assertEqual(result.returncode, 0, result.stdout)
        time.sleep(0.8)
        self.assertFalse(marker.exists(), "sandbox descendant survived and wrote into workspace")

    def test_required_mode_fails_closed_when_bubblewrap_is_missing(self):
        with mock.patch(
            "scripts.agent_benchmark_generic.shutil.which",
            side_effect=lambda name: None if name == "bwrap" else "/usr/bin/python3",
        ):
            with self.assertRaisesRegex(RuntimeError, "refusing unsandboxed execution"):
                run_command(self.config("print('must not run')"), self.workspace)


if __name__ == "__main__":
    unittest.main()
