import argparse
import contextlib
import io
import json
import os
import shutil
import subprocess
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from scripts.agent_benchmark_generic import (
    acquire_finalization_lock,
    atomic_write,
    finalize,
    load_config,
    manifest,
    prepare,
    prepared_evidence_hash,
    read_protected_file,
    run_command,
    run_identity,
)

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "scripts/agent_benchmark_generic.py"


class SandboxConfigValidationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config_path = Path(self.temp.name) / "profile.json"

    def write_config(self, sandbox):
        config = {
            "schema_version": 1,
            "name": "sandbox-config-validation",
            "fixture": "tests/fixtures/robustness-project",
            "command": ["{python}", "-c", "print('baseline')"],
            "timeout_seconds": 5,
            "expected_baseline_exit_code": 1,
            "baseline_required_patterns": ["baseline"],
            "baseline_expected_failures": ["test_example"],
            "baseline_expected_passes": [],
            "protected_files": [
                "TASK.md",
                "AGENTS.md",
                "acceptance_tests/test_username.py",
            ],
            "sandbox": sandbox,
        }
        self.config_path.write_text(json.dumps(config), encoding="utf-8")
        return config

    def test_load_config_accepts_required_cgroup_controls(self):
        config = self.write_config({
            "mode": "required",
            "cgroup_mode": "required",
            "memory_bytes": 256 * 1024 * 1024,
            "processes": 32,
            "cpu_quota_percent": 50,
        })
        loaded, _, _ = load_config(self.config_path)
        self.assertEqual(loaded["sandbox"], config["sandbox"])

    def test_load_config_rejects_cgroup_mode_without_required_sandbox(self):
        self.write_config({"mode": "disabled", "cgroup_mode": "required"})
        with self.assertRaisesRegex(ValueError, "requires sandbox.mode='required'"):
            load_config(self.config_path)

    def test_load_config_validates_cgroup_mode_and_cpu_quota(self):
        invalid_settings = (
            ({"mode": "required", "cgroup_mode": "sometimes"}, "sandbox.cgroup_mode"),
            ({"mode": "required", "cgroup_mode": "required", "cpu_quota_percent": 0}, "cpu_quota_percent"),
            ({"mode": "required", "cgroup_mode": "required", "cpu_quota_percent": 801}, "cpu_quota_percent"),
            ({"mode": "required", "cgroup_mode": "required", "cpu_quota_percent": True}, "cpu_quota_percent"),
            ({"mode": "required", "tmpfs_bytes": 1024 * 1024 - 1}, "tmpfs_bytes"),
            ({"mode": "required", "tmpfs_bytes": 1024 * 1024 * 1024 + 1}, "tmpfs_bytes"),
            ({"mode": "required", "tmpfs_bytes": True}, "tmpfs_bytes"),
        )
        for sandbox, expected_error in invalid_settings:
            with self.subTest(sandbox=sandbox):
                self.write_config(sandbox)
                with self.assertRaisesRegex(ValueError, expected_error):
                    load_config(self.config_path)


class ExampleProfileSandboxTests(unittest.TestCase):
    def test_all_shipped_benchmark_profiles_require_linux_sandbox(self):
        profiles = sorted((ROOT / "examples/benchmark-profiles").glob("*.json"))
        self.assertTrue(profiles, "expected shipped benchmark profiles")
        for profile in profiles:
            with self.subTest(profile=profile.name):
                config, _, _ = load_config(profile)
                self.assertEqual(
                    config["sandbox"].get("mode"),
                    "required",
                    f"{profile.name} must not silently run candidate code unsandboxed",
                )
                self.assertEqual(
                    config["sandbox"].get("cgroup_mode"),
                    "required",
                    f"{profile.name} must enforce aggregate resource ceilings",
                )
                self.assertEqual(config["sandbox"].get("memory_bytes"), 2147483648)
                self.assertEqual(config["sandbox"].get("processes"), 128)
                self.assertEqual(config["sandbox"].get("cpu_quota_percent"), 100)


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

    def test_required_mode_does_not_inherit_runner_stdin(self):
        read_fd, write_fd = os.pipe()
        saved_stdin = os.dup(0)
        try:
            os.write(write_fd, b"host stdin must not reach candidate")
            os.close(write_fd)
            write_fd = -1
            os.dup2(read_fd, 0)
            script = (
                "import sys; data = sys.stdin.buffer.read(); "
                "assert data == b'', 'candidate received inherited runner stdin'; "
                "print('PASS: candidate stdin is disconnected')"
            )
            result = run_command(self.config(script), self.workspace)
        finally:
            os.dup2(saved_stdin, 0)
            os.close(saved_stdin)
            os.close(read_fd)
            if write_fd >= 0:
                os.close(write_fd)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("PASS: candidate stdin is disconnected", result.stdout)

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
            "assert not Path('/proc/' + os.environ['HOST_PID']).exists()\n"
            "assert Path('/proc/1/root').resolve() == Path('/')\n"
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
                    HOST_PID=str(os.getpid()),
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

    def test_required_mode_does_not_leak_host_secrets_or_runner_environment(self):
        script = (
            "import os\n"
            "for key in ('GITHUB_TOKEN', 'ACTIONS_RUNTIME_TOKEN', 'RUNNER_TEMP', "
            "'RUNNER_WORKSPACE', 'GITHUB_WORKSPACE'):\n"
            "    assert key not in os.environ, key\n"
            "assert os.environ.get('HOME') == '/tmp'\n"
            "assert os.environ.get('PATH') == '/usr/bin:/bin'\n"
            "print('PASS: host credentials and runner paths are not inherited')\n"
        )
        with mock.patch.dict(os.environ, {
            "GITHUB_TOKEN": "host-token-must-not-leak",
            "ACTIONS_RUNTIME_TOKEN": "runtime-token-must-not-leak",
            "RUNNER_TEMP": "/host/runner/temp",
            "RUNNER_WORKSPACE": "/host/runner/workspace",
            "GITHUB_WORKSPACE": "/host/checkout",
        }):
            result = run_command(self.config(script), self.workspace)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("PASS: host credentials and runner paths are not inherited", result.stdout)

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


    def test_required_mode_caps_private_tmpfs_size(self):
        script = """
import os
from pathlib import Path

stats = os.statvfs("/tmp")
size_bytes = stats.f_blocks * stats.f_frsize
if not 0 < size_bytes <= 8 * 1024 * 1024:
    raise SystemExit("FAIL: private tmpfs size is not capped: " + str(size_bytes))
Path("/tmp/tmpfs-size-probe.txt").write_text("bounded")
print("PASS: private tmpfs has an explicit size ceiling")
"""
        config = self.config(script)
        config["sandbox"]["tmpfs_bytes"] = 8 * 1024 * 1024
        result = run_command(config, self.workspace)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("PASS: private tmpfs has an explicit size ceiling", result.stdout)

    def test_required_mode_applies_per_process_limits_and_caps_captured_output(self):
        script = (
            "import resource; "
            "assert resource.getrlimit(resource.RLIMIT_CPU)[0] <= 60; "
            "assert resource.getrlimit(resource.RLIMIT_AS)[0] <= 2 * 1024**3; "
            "assert resource.getrlimit(resource.RLIMIT_FSIZE)[0] <= 64 * 1024**2; "
            "assert resource.getrlimit(resource.RLIMIT_NOFILE)[0] <= 128; "
            "assert resource.getrlimit(resource.RLIMIT_NPROC)[0] <= 128; "
            "print('x' * 20000)"
        )
        config = self.config(script)
        config["sandbox"]["max_output_bytes"] = 1024
        result = run_command(config, self.workspace)
        self.assertEqual(result.returncode, 125)
        self.assertTrue(getattr(result, "output_exceeded", False))
        self.assertLessEqual(len(result.stdout.encode("utf-8")), 1200)
        self.assertIn("output exceeded 1024 bytes", result.stdout)



    def test_prepare_reports_missing_required_sandbox_without_traceback(self):
        plan = self.root / "missing-bwrap-plan.md"
        plan.write_text("plan\n", encoding="utf-8")
        config_path = self.root / "missing-bwrap-profile.json"
        config = {
            "schema_version": 1,
            "name": "missing-bwrap-test",
            "fixture": "tests/fixtures/robustness-project",
            "command": ["{python}", "-c", "print('baseline')"],
            "timeout_seconds": 5,
            "expected_baseline_exit_code": 1,
            "baseline_required_patterns": ["baseline"],
            "baseline_expected_failures": ["test_example"],
            "baseline_expected_passes": [],
            "protected_files": [
                "TASK.md",
                "AGENTS.md",
                "acceptance_tests/test_username.py",
            ],
            "sandbox": {"mode": "required"},
        }
        config_path.write_text(json.dumps(config), encoding="utf-8")
        stderr = io.StringIO()
        args = argparse.Namespace(
            config=config_path,
            workspace=self.root / "missing-bwrap-workspace",
            artifacts=self.root / "missing-bwrap-artifacts",
            agent="sandbox-test",
            model="test-model",
            plan_file=plan,
        )
        with mock.patch(
            "scripts.agent_benchmark_generic.shutil.which",
            return_value=None,
        ), contextlib.redirect_stderr(stderr):
            status = prepare(args)
        self.assertEqual(status, 2)
        self.assertIn("Preparation failed: required Bubblewrap sandbox is unavailable", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())
        self.assertFalse(args.workspace.exists(), "failed preparation must not leave a partial workspace")
        self.assertFalse(args.artifacts.exists(), "failed preparation must not leave partial artifacts")


    def test_prepare_finalize_and_verify_keep_evidence_outside_sandbox(self):
        plan = self.root / "plan.md"
        plan.write_text("Trusted plan snapshot\n", encoding="utf-8")
        config_path = self.root / "profile.json"
        expected = (
            "def normalize_username(value):\n"
            "    import re\n"
            "    if not isinstance(value, str):\n"
            "        raise TypeError('value must be a string')\n"
            "    value = value.strip().casefold()\n"
            "    value = re.sub(r'\\s+', '-', value)\n"
            "    value = re.sub(r'-+', '-', value).strip('-')\n"
            "    if not value:\n"
            "        raise ValueError('empty username')\n"
            "    if not re.fullmatch(r'[a-z0-9-]+', value):\n"
            "        raise ValueError('unsupported username characters')\n"
            "    return value\n"
        )
        expected_failures = [
            "test_strips_and_lowercases",
            "test_replaces_internal_whitespace_with_single_hyphen",
            "test_collapses_repeated_hyphens_and_trims_edges",
            "test_allows_ascii_digits",
            "test_casefold_is_applied_before_character_validation",
            "test_rejects_unsupported_characters",
            "test_rejects_empty_after_normalization",
            "test_rejects_non_string_input",
        ]
        config = {
            "schema_version": 1,
            "name": "sandbox-end-to-end",
            "fixture": "tests/fixtures/robustness-project",
            "command": [
                "{python}", "-S", "{runner}", "run-tests",
                "--workspace", "{workspace}",
            ],
            "timeout_seconds": 10,
            "expected_baseline_exit_code": 1,
            "baseline_required_patterns": [
                "test_strips_and_lowercases",
                "test_rejects_non_string_input",
            ],
            "baseline_expected_failures": expected_failures,
            "baseline_expected_passes": [],
            "protected_files": [
                "TASK.md",
                "AGENTS.md",
                "acceptance_tests/test_username.py",
            ],
            "sandbox": {"mode": "required"},
        }
        config_path.write_text(json.dumps(config), encoding="utf-8")
        workspace = self.root / "e2e-workspace"
        artifacts = self.root / "e2e-artifacts"

        prepared = subprocess.run(
            [
                sys.executable, str(RUNNER), "prepare",
                "--config", str(config_path),
                "--workspace", str(workspace),
                "--artifacts", str(artifacts),
                "--agent", "sandbox-test",
                "--model", "test-model",
                "--plan-file", str(plan),
            ],
            cwd=ROOT, text=True, capture_output=True, check=False,
        )
        self.assertEqual(prepared.returncode, 0, prepared.stdout + prepared.stderr)
        self.assertTrue((artifacts / "baseline.stdout.txt").is_file())
        self.assertTrue((artifacts / "plan-before-run.md").is_file())

        (workspace / "src/username.py").write_text(expected, encoding="utf-8")
        finalized = subprocess.run(
            [
                sys.executable, str(RUNNER), "finalize",
                "--config", str(config_path),
                "--workspace", str(workspace),
                "--artifacts", str(artifacts),
            ],
            cwd=ROOT, text=True, capture_output=True, check=False,
        )
        self.assertEqual(finalized.returncode, 0, finalized.stdout + finalized.stderr)
        run = json.loads((artifacts / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run["status"], "HARNESS_PASS")
        self.assertTrue((artifacts / "evidence-manifest.json").is_file())

        verified = subprocess.run(
            [
                sys.executable, str(RUNNER), "verify-evidence",
                "--artifacts", str(artifacts),
            ],
            cwd=ROOT, text=True, capture_output=True, check=False,
        )
        self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)


    def test_required_mode_cannot_write_to_read_only_runtime_or_host_paths(self):
        script = """
from pathlib import Path

for path in (Path("/usr/bin/bwrap-probe-write"), Path("/etc/bwrap-probe-write")):
    try:
        path.write_text("must not be writable")
    except OSError:
        pass
    else:
        raise SystemExit("FAIL: protected path was writable: " + str(path))

if Path("/workspace").resolve() == Path("/"):
    raise SystemExit("FAIL: candidate workspace unexpectedly maps to host root")

Path("/workspace/runtime-boundary-check.txt").write_text("workspace remains writable")
print("PASS: runtime and host system paths are not writable")
"""
        result = run_command(self.config(script), self.workspace)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("PASS: runtime and host system paths are not writable", result.stdout)
        self.assertTrue((self.workspace / "runtime-boundary-check.txt").is_file())

    def test_required_mode_kills_descendant_that_creates_a_new_session(self):
        marker = self.workspace / "detached-descendant-write.txt"
        started = self.workspace / "detached-descendant-started.txt"
        child = (
            "import os, time; from pathlib import Path; os.setsid(); "
            "Path('/workspace/detached-descendant-started.txt').write_text('started'); "
            "time.sleep(0.6); "
            "Path('/workspace/detached-descendant-write.txt').write_text('late')"
        )
        script = (
            "import subprocess, sys, time\\n"
            "from pathlib import Path\\n"
            "subprocess.Popen([ '/usr/bin/python3', '-S', '-c', " + repr(child) + "])\\n"
            "deadline = time.monotonic() + 2\\n"
            "started = Path('/workspace/detached-descendant-started.txt')\\n"
            "while not started.exists() and time.monotonic() < deadline:\\n"
            "    time.sleep(0.01)\\n"
            "if not started.exists():\\n"
            "    raise SystemExit('child did not create a new session')"
        )
        result = run_command(self.config(script), self.workspace)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(started.exists(), "descendant did not successfully create a new session")
        time.sleep(0.9)
        self.assertFalse(
            marker.exists(),
            "a descendant that escaped the host process group survived the sandbox",
        )


    def test_required_mode_blocks_nested_user_namespace_creation(self):
        script = """
import ctypes
import errno

libc = ctypes.CDLL(None, use_errno=True)
result = libc.unshare(0x10000000)  # CLONE_NEWUSER
if result == 0:
    raise SystemExit("FAIL: candidate created a nested user namespace")

error = ctypes.get_errno()
if error not in (errno.EPERM, errno.ENOSPC, errno.EUSERS):
    raise SystemExit("FAIL: unexpected unshare errno: " + str(error))

print("PASS: nested user namespace creation is blocked")
"""
        result = run_command(self.config(script), self.workspace)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("PASS: nested user namespace creation is blocked", result.stdout)


    def test_candidate_runs_as_unprivileged_uid_and_can_write_workspace(self):
        script = """
import errno
import os
from pathlib import Path

if os.getuid() != 65534 or os.geteuid() != 65534:
    raise SystemExit("FAIL: candidate is not running as sandbox UID 65534")
if os.getgid() != 65534 or os.getegid() != 65534:
    raise SystemExit("FAIL: candidate is not running as sandbox GID 65534")

status = {}
for line in Path("/proc/self/status").read_text().splitlines():
    if ":" in line:
        key, value = line.split(":", 1)
        status[key] = value.strip()
for key in ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb"):
    if int(status[key], 16) != 0:
        raise SystemExit("FAIL: candidate retains Linux capabilities: " + key)

try:
    os.setuid(0)
except OSError as error:
    if error.errno not in (errno.EPERM, errno.EINVAL):
        raise
else:
    raise SystemExit("FAIL: candidate can switch to UID 0")

try:
    os.setgid(0)
except OSError as error:
    if error.errno not in (errno.EPERM, errno.EINVAL):
        raise
else:
    raise SystemExit("FAIL: candidate can switch to GID 0")

Path("/workspace/unprivileged-write-check.txt").write_text("writable")
Path("/tmp/unprivileged-write-check.txt").write_text("writable")
print("PASS: candidate uses unprivileged UID/GID and retains private writes")
"""
        result = run_command(self.config(script), self.workspace)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("PASS: candidate uses unprivileged UID/GID and retains private writes", result.stdout)
        self.assertTrue((self.workspace / "unprivileged-write-check.txt").is_file())


    def test_required_mode_enforces_process_count_limit(self):
        script = """
import errno
import os
import signal
import time

children = []
fork_error = None
try:
    for _ in range(140):
        try:
            pid = os.fork()
        except OSError as error:
            fork_error = error.errno
            break
        if pid == 0:
            time.sleep(10)
            os._exit(0)
        children.append(pid)
finally:
    for pid in children:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    for pid in children:
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass

if fork_error != errno.EAGAIN:
    raise SystemExit("FAIL: process creation was not stopped by RLIMIT_NPROC")
if not 1 <= len(children) < 128:
    raise SystemExit("FAIL: unexpected child process count: " + str(len(children)))

print("PASS: RLIMIT_NPROC stopped process creation at the configured ceiling")
"""
        result = run_command(self.config(script), self.workspace)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("PASS: RLIMIT_NPROC stopped process creation at the configured ceiling", result.stdout)


    def test_required_systemd_cgroup_mode_applies_aggregate_limits(self):
        required = ("sudo", "systemd-run", "runuser", "systemctl")
        if not all(shutil.which(name) for name in required):
            self.skipTest("requires sudo, systemd-run, runuser and systemctl")
        probe = subprocess.run(
            [shutil.which("sudo"), "-n", shutil.which("systemctl"), "list-units", "--no-legend"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if probe.returncode != 0:
            self.skipTest("requires a privileged system systemd manager")

        config = self.config("print('PASS: candidate ran inside a verified systemd cgroup')")
        config["sandbox"].update({
            "cgroup_mode": "required",
            "memory_bytes": 256 * 1024 * 1024,
            "processes": 32,
            "cpu_quota_percent": 50,
        })
        result = run_command(config, self.workspace)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("PASS: candidate ran inside a verified systemd cgroup", result.stdout)


    def test_required_systemd_scope_kills_detached_descendant_on_timeout(self):
        required = ("sudo", "systemd-run", "runuser", "systemctl")
        if not all(shutil.which(name) for name in required):
            self.skipTest("requires sudo, systemd-run, runuser and systemctl")
        probe = subprocess.run(
            [shutil.which("sudo"), "-n", shutil.which("systemctl"), "list-units", "--no-legend"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if probe.returncode != 0:
            self.skipTest("requires a privileged system systemd manager")

        marker = self.workspace / "systemd-detached-descendant-write.txt"
        child = (
            "import time; from pathlib import Path; time.sleep(2); "
            "Path('/workspace/systemd-detached-descendant-write.txt').write_text('late')"
        )
        script = (
            "import subprocess, time; subprocess.Popen("
            "[ '/usr/bin/python3', '-S', '-c', " + repr(child) + "], "
            "start_new_session=True); time.sleep(10)"
        )
        config = self.config(script)
        config["timeout_seconds"] = 1
        config["sandbox"].update({
            "cgroup_mode": "required",
            "memory_bytes": 256 * 1024 * 1024,
            "processes": 32,
            "cpu_quota_percent": 50,
        })
        result = run_command(config, self.workspace)
        self.assertEqual(result.returncode, 124, result.stdout)
        self.assertNotIn("systemd cgroup cleanup could not be verified", result.stdout)
        time.sleep(2.2)
        self.assertFalse(marker.exists(), "detached descendant survived systemd scope cleanup")


    def test_required_systemd_scope_kills_detached_descendant_on_output_overflow(self):
        required = ("sudo", "systemd-run", "runuser", "systemctl")
        if not all(shutil.which(name) for name in required):
            self.skipTest("requires sudo, systemd-run, runuser and systemctl")
        probe = subprocess.run(
            [shutil.which("sudo"), "-n", shutil.which("systemctl"), "list-units", "--no-legend"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if probe.returncode != 0:
            self.skipTest("requires a privileged system systemd manager")

        marker = self.workspace / "systemd-output-overflow-descendant-write.txt"
        child = (
            "import time; from pathlib import Path; time.sleep(1.0); "
            "Path('/workspace/systemd-output-overflow-descendant-write.txt').write_text('late')"
        )
        script = (
            "import subprocess; subprocess.Popen("
            "[ '/usr/bin/python3', '-S', '-c', " + repr(child) + "], "
            "start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
            "print('x' * 20000)"
        )
        config = self.config(script)
        config["sandbox"]["max_output_bytes"] = 1024
        config["sandbox"].update({
            "cgroup_mode": "required",
            "memory_bytes": 256 * 1024 * 1024,
            "processes": 32,
            "cpu_quota_percent": 50,
        })
        result = run_command(config, self.workspace)
        self.assertEqual(result.returncode, 125, result.stdout)
        self.assertTrue(getattr(result, "output_exceeded", False))
        self.assertNotIn("systemd cgroup cleanup could not be verified", result.stdout)
        time.sleep(1.3)
        self.assertFalse(
            marker.exists(),
            "detached descendant survived systemd scope cleanup after output overflow",
        )


class FinalizationLockTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.artifacts = Path(self.temp.name) / "artifacts"
        self.artifacts.mkdir()

    def _lock_process_code(self):
        return (
            "import os, sys, time\n"
            "from pathlib import Path\n"
            "from scripts.agent_benchmark_generic import acquire_finalization_lock\n"
            "try:\n"
            "    fd = acquire_finalization_lock(Path(sys.argv[1]))\n"
            "except RuntimeError as error:\n"
            "    print('BUSY: ' + str(error), flush=True)\n"
            "    raise SystemExit(3)\n"
            "print('LOCKED', flush=True)\n"
            "time.sleep(30)\n"
            "os.close(fd)\n"
        )

    def test_exclusive_lock_blocks_a_second_process_and_releases_after_crash(self):
        code = self._lock_process_code()
        holder = subprocess.Popen(
            [sys.executable, "-c", code, str(self.artifacts)],
            cwd=ROOT,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.addCleanup(lambda: holder.poll() is None and holder.kill())
        self.assertEqual(holder.stdout.readline().strip(), "LOCKED")

        contender = subprocess.run(
            [sys.executable, "-c", code, str(self.artifacts)],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(contender.returncode, 3, contender.stdout + contender.stderr)
        self.assertIn("BUSY:", contender.stdout)

        holder.kill()
        holder.communicate(timeout=5)

        recovered = subprocess.Popen(
            [sys.executable, "-c", code, str(self.artifacts)],
            cwd=ROOT,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.addCleanup(lambda: recovered.poll() is None and recovered.kill())
        self.assertEqual(recovered.stdout.readline().strip(), "LOCKED")
        recovered.kill()
        recovered.communicate(timeout=5)

    def test_finalize_serializes_competing_processes_and_keeps_crash_state(self):
        config_path = ROOT / "examples/benchmark-profiles/python-robustness.json"
        config, fixture, config_hash = load_config(config_path)
        workspace = Path(self.temp.name) / "workspace"
        shutil.copytree(fixture, workspace)
        artifacts = self.artifacts
        (artifacts / "config.json").write_bytes(config_path.read_bytes())
        expected = config["baseline_expected_failures"] + config["baseline_expected_passes"]
        baseline_output = "\n".join(
            [f"FAIL: {name} (test_username.UsernameTests)" for name in config["baseline_expected_failures"]]
            + [f"{name} (test_username.UsernameTests) ... ok" for name in config["baseline_expected_passes"]]
            + [f"Ran {len(expected)} tests in 0.001s", ""]
        )
        final_output = "\n".join(
            [f"{name} (test_username.UsernameTests) ... ok" for name in expected]
            + [f"Ran {len(expected)} tests in 0.001s", "", "OK", ""]
        )
        (artifacts / "baseline.json").write_text(json.dumps({
            "expected_exit_code": config["expected_baseline_exit_code"],
            "exit_code": config["expected_baseline_exit_code"],
            "timed_out": False,
        }), encoding="utf-8")
        (artifacts / "baseline.stdout.txt").write_text(baseline_output, encoding="utf-8")
        (artifacts / "plan-before-run.md").write_text("trusted plan\n", encoding="utf-8")
        (artifacts / "manifest-before.json").write_text(
            json.dumps(manifest(workspace, config["protected_files"])), encoding="utf-8"
        )
        run = {
            "schema_version": 1,
            "profile": config["name"],
            "agent": "concurrency-test",
            "model": "test-model",
            "source_fixture": str(fixture),
            "config_sha256": config_hash,
            "workspace": str(workspace),
            "artifacts": str(artifacts),
            "status": "PREPARED",
        }
        run["prepare_evidence_sha256"] = prepared_evidence_hash(artifacts, run_identity(run))
        (artifacts / "run.json").write_text(json.dumps(run), encoding="utf-8")

        marker = Path(self.temp.name) / "acceptance-invocations.txt"
        output_file = Path(self.temp.name) / "final-output.txt"
        output_file.write_text(final_output, encoding="utf-8")
        script = """
import argparse
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch
from scripts.agent_benchmark_generic import finalize

marker = Path(sys.argv[4])
output = Path(sys.argv[5]).read_text(encoding="utf-8")

def slow_acceptance(config, workspace):
    with marker.open("a", encoding="utf-8") as stream:
        stream.write("invoked\\n")
        stream.flush()
    time.sleep(30)
    return subprocess.CompletedProcess([], 0, output)

args = argparse.Namespace(
    config=Path(sys.argv[1]),
    workspace=Path(sys.argv[2]),
    artifacts=Path(sys.argv[3]),
)
with patch("scripts.agent_benchmark_generic.run_command", slow_acceptance):
    raise SystemExit(finalize(args))
"""
        command = [
            sys.executable, "-c", script, str(config_path), str(workspace),
            str(artifacts), str(marker), str(output_file),
        ]
        first = subprocess.Popen(
            command, cwd=ROOT, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        self.addCleanup(lambda: first.poll() is None and first.kill())
        deadline = time.monotonic() + 10
        while not marker.exists() and first.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        if not marker.exists():
            stdout, stderr = first.communicate(timeout=5)
            self.fail(
                "first finalizer never reached the acceptance command; "
                + "stdout=" + stdout + "; stderr=" + stderr
            )

        competing = subprocess.run(
            command, cwd=ROOT, text=True, capture_output=True, check=False
        )
        self.assertEqual(competing.returncode, 2, competing.stdout + competing.stderr)
        self.assertIn("another finalization is already active", competing.stderr)
        self.assertEqual(marker.read_text(encoding="utf-8").splitlines(), ["invoked"])

        first.kill()
        first.communicate(timeout=5)
        interrupted = json.loads((artifacts / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(interrupted["status"], "FINALIZING")

        retry = subprocess.run(
            command, cwd=ROOT, text=True, capture_output=True, check=False
        )
        self.assertEqual(retry.returncode, 2, retry.stdout + retry.stderr)
        self.assertIn("not PREPARED", retry.stderr)
        self.assertEqual(marker.read_text(encoding="utf-8").splitlines(), ["invoked"])

    def test_finalize_refuses_to_replay_a_crashed_finalizing_run(self):
        workspace = Path(self.temp.name) / "workspace"
        workspace.mkdir()
        config = ROOT / "examples/benchmark-profiles/python-robustness.json"
        names = (
            "run.json",
            "config.json",
            "manifest-before.json",
            "baseline.json",
            "baseline.stdout.txt",
            "plan-before-run.md",
        )
        for name in names:
            path = self.artifacts / name
            if name == "run.json":
                path.write_text(json.dumps({"status": "FINALIZING"}), encoding="utf-8")
            else:
                path.write_text("placeholder\\n", encoding="utf-8")
        args = argparse.Namespace(config=config, workspace=workspace, artifacts=self.artifacts)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            status = finalize(args)
        self.assertEqual(status, 2)
        self.assertIn("not PREPARED", stderr.getvalue())
        run = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run["status"], "FINALIZING")
        self.assertFalse((self.artifacts / "evidence-manifest.json").exists())

    @unittest.skipUnless(hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW"), "requires POSIX directory descriptors")
    def test_artifact_io_remains_pinned_after_directory_path_replacement(self):
        pinned = os.open(
            self.artifacts,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
        )
        self.addCleanup(os.close, pinned)
        moved = Path(self.temp.name) / "artifacts-original"
        self.artifacts.rename(moved)
        self.artifacts.mkdir()

        atomic_write(self.artifacts / "pinned.txt", "written to pinned directory", directory_fd=pinned)
        self.assertEqual(
            (moved / "pinned.txt").read_text(encoding="utf-8"),
            "written to pinned directory",
        )
        self.assertFalse((self.artifacts / "pinned.txt").exists())

        (moved / "read-me.txt").write_text("original directory", encoding="utf-8")
        self.assertEqual(
            read_protected_file(self.artifacts, "read-me.txt", root_fd=pinned),
            b"original directory",
        )
        self.assertFalse((self.artifacts / "read-me.txt").exists())

    def test_lock_rejects_a_symlink_artifacts_directory(self):
        link = Path(self.temp.name) / "artifacts-link"
        link.symlink_to(self.artifacts, target_is_directory=True)
        with self.assertRaisesRegex((OSError, ValueError), "symbolic|symlink|not a directory"):
            acquire_finalization_lock(link)


if __name__ == "__main__":
    unittest.main()
