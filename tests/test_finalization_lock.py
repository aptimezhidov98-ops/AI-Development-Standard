"""Cross-platform regression tests for finalization locking."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class FinalizationLockTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.artifacts = self.root / "artifacts"
        self.artifacts.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def acquire(self):
        from scripts.agent_benchmark_generic import acquire_finalization_lock
        return acquire_finalization_lock(self.artifacts)

    @unittest.skipUnless(os.name == "posix", "requires safe POSIX directory-descriptor locking")
    def test_second_process_is_rejected_and_lock_releases_after_close(self):
        lock_fd = self.acquire()
        contender_code = (
            "import sys\n"
            "from pathlib import Path\n"
            "from scripts.agent_benchmark_generic import acquire_finalization_lock\n"
            "try:\n"
            "    acquire_finalization_lock(Path(sys.argv[1]))\n"
            "except RuntimeError as error:\n"
            "    print(error)\n"
            "    raise SystemExit(0)\n"
            "raise SystemExit(3)\n"
        )
        contender = subprocess.run(
            [sys.executable, "-c", contender_code, str(self.artifacts)],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
            timeout=10,
        )
        self.assertEqual(contender.returncode, 0, contender.stdout + contender.stderr)
        self.assertIn("another finalization is already active", contender.stdout)
        from scripts.agent_benchmark_generic import release_finalization_lock
        release_finalization_lock(lock_fd)

        released_fd = self.acquire()
        release_finalization_lock(released_fd)

    @unittest.skipUnless(os.name == "posix", "requires safe POSIX directory-descriptor locking")
    def test_lock_releases_when_owner_process_is_killed(self):
        child_code = (
            "import sys, time\n"
            "from pathlib import Path\n"
            "from scripts.agent_benchmark_generic import acquire_finalization_lock\n"
            "fd = acquire_finalization_lock(Path(sys.argv[1]))\n"
            "print('LOCK_ACQUIRED', flush=True)\n"
            "time.sleep(60)\n"
        )
        child = subprocess.Popen(
            [sys.executable, "-c", child_code, str(self.artifacts)],
            cwd=ROOT,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            self.assertEqual(child.stdout.readline().strip(), "LOCK_ACQUIRED")
            child.kill()
            child.wait(timeout=10)
            from scripts.agent_benchmark_generic import release_finalization_lock
            released_fd = self.acquire()
            release_finalization_lock(released_fd)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
            if child.stdout:
                child.stdout.close()
            if child.stderr:
                child.stderr.close()


    @unittest.skipUnless(os.name == "nt", "Windows fail-closed behavior")
    def test_windows_finalization_lock_fails_closed(self):
        from scripts.agent_benchmark_generic import acquire_finalization_lock

        with self.assertRaisesRegex(RuntimeError, "descriptor-relative finalization is unavailable"):
            acquire_finalization_lock(self.artifacts)

    @unittest.skipUnless(os.name == "posix", "requires POSIX no-follow directory opens")
    def test_symlinked_artifacts_directory_is_rejected(self):
        from scripts.agent_benchmark_generic import acquire_finalization_lock

        alias = self.root / "artifacts-alias"
        try:
            alias.symlink_to(self.artifacts, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("directory symlinks are unavailable on this runner")

        with self.assertRaisesRegex(ValueError, "real directory"):
            acquire_finalization_lock(alias)


    def test_symlinked_lock_file_is_rejected(self):
        from scripts.agent_benchmark_generic import acquire_finalization_lock, fcntl
        if fcntl is not None or os.name == "nt":
            self.skipTest("this platform does not use a sibling lock file")

        lock_path = self.artifacts.parent / (".artifacts.finalize.lock")
        target = self.root / "external-lock-target"
        target.write_bytes(b"")
        try:
            lock_path.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("file symlinks are unavailable on this runner")

        with self.assertRaisesRegex(ValueError, "must not be a symbolic link"):
            acquire_finalization_lock(self.artifacts)


if __name__ == "__main__":
    unittest.main()
