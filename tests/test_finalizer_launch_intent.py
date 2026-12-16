"""Tests for protected, token-bound finalizer launch intent records."""

import os
from pathlib import Path
import tempfile
import unittest

from scripts import finalizer_launch_intent as intent
from scripts import ext4_workspace_helper as helper
from scripts import finalizer_process_scope, recovery_freeze_snapshot as snapshot


class FinalizerLaunchIntentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        os.chmod(self.state, 0o700)
        self.proc = self.root / "proc"
        self.proc.mkdir()
        self.pid = 4242
        self.uid = os.geteuid()
        if self.uid == 0:
            self.skipTest("launcher identity tests require an unprivileged test process")
        self._write_process(self.pid, 12345, self.uid)

    def _write_process(self, pid, start_time, uid):
        process = self.proc / str(pid)
        process.mkdir(exist_ok=True)
        fields = ["S"] + ["0"] * 18 + [str(start_time)]
        (process / "stat").write_text(
            f"{pid} (finalizer test process) " + " ".join(fields),
            encoding="ascii",
        )
        (process / "status").write_text(
            f"Name:\ttest\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n",
            encoding="ascii",
        )

    def _create(self):
        return intent.create_finalizer_launch_intent(
            self.state, "run-1", "a" * 64, self.pid, self.uid,
            owner_uid=self.uid, proc_root=self.proc,
        )

    def test_create_and_read_exact_root_owned_intent_without_secret(self):
        created = self._create()
        read = intent.read_finalizer_launch_intent(
            self.state, "run-1", "a" * 64, owner_uid=self.uid,
        )
        self.assertEqual(read, created)
        self.assertEqual(read["state"], "launch_intent")
        self.assertEqual(read["scope_unit"], finalizer_process_scope.finalizer_scope_unit("run-1", "a" * 64))
        self.assertNotIn("a" * 64, (self.state / "finalizer-run-1.intent").read_text())
        self.assertEqual((self.state / "finalizer-run-1.intent").stat().st_mode & 0o777, 0o600)

    def test_intent_is_one_way_and_existing_record_survives_duplicate_create(self):
        self._create()
        path = self.state / "finalizer-run-1.intent"
        original = path.read_bytes()
        with self.assertRaises(FileExistsError):
            self._create()
        self.assertTrue(path.is_file())
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(
            intent.read_finalizer_launch_intent(
                self.state, "run-1", "a" * 64, owner_uid=self.uid,
            )["launcher"]["start_time_ticks"],
            12345,
        )

    def test_real_intent_does_not_enter_either_journal_inventory(self):
        self._create()
        with helper.workspace_ownership_lock(self.state) as directory:
            helper.assert_workspace_unowned(directory, "run-1", "/work/run-1", "/images/run-1")
            snapshot._assert_snapshot_unreserved(directory, "run-1", self.root / "snapshot")

    def test_legacy_record_stays_readable_but_prevents_duplicate_launch(self):
        created = self._create()
        current = self.state / "finalizer-run-1.intent"
        legacy = self.state / "finalizer-run-1.json"
        current.rename(legacy)
        original = legacy.read_bytes()
        with self.assertRaises(FileExistsError):
            self._create()
        self.assertFalse(current.exists())
        self.assertEqual(legacy.read_bytes(), original)
        self.assertEqual(intent.read_finalizer_launch_intent(
            self.state, "run-1", "a" * 64, owner_uid=self.uid,
        ), created)
        with self.assertRaisesRegex(ValueError, "does not match"):
            intent.read_finalizer_launch_intent(
                self.state, "run-1", "b" * 64, owner_uid=self.uid,
            )

    def test_coexisting_names_are_ambiguous_even_with_identical_bytes(self):
        self._create()
        current = self.state / "finalizer-run-1.intent"
        legacy = self.state / "finalizer-run-1.json"
        legacy.write_bytes(current.read_bytes())
        legacy.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            intent.read_finalizer_launch_intent(
                self.state, "run-1", "a" * 64, owner_uid=self.uid,
            )
        with self.assertRaises(FileExistsError):
            self._create()

    def test_dangling_legacy_symlink_cannot_look_like_missing_intent(self):
        legacy = self.state / "finalizer-run-1.json"
        legacy.symlink_to(self.root / "absent")
        with self.assertRaises(FileExistsError):
            self._create()
        with self.assertRaises(ValueError):
            intent.read_finalizer_launch_intent(
                self.state, "run-1", "a" * 64, owner_uid=self.uid,
            )

    def test_read_rejects_wrong_run_token(self):
        self._create()
        with self.assertRaisesRegex(ValueError, "does not match"):
            intent.read_finalizer_launch_intent(
                self.state, "run-1", "b" * 64, owner_uid=self.uid,
            )

    def test_launcher_identity_detects_pid_reuse(self):
        created = self._create()
        self.assertTrue(intent.launcher_identity_alive(created["launcher"], self.proc))
        self._write_process(self.pid, 54321, self.uid)
        self.assertFalse(intent.launcher_identity_alive(created["launcher"], self.proc))

    def test_launcher_identity_rejects_different_uid(self):
        with self.assertRaisesRegex(ValueError, "invoking user"):
            intent.capture_launcher_identity(self.pid, self.uid + 1, self.proc)

    def test_state_directory_symlink_is_rejected(self):
        self._create()
        link = self.root / "state-link"
        link.symlink_to(self.state, target_is_directory=True)
        with self.assertRaises((OSError, ValueError)):
            intent.read_finalizer_launch_intent(
                link, "run-1", "a" * 64, owner_uid=self.uid,
            )


if __name__ == "__main__":
    unittest.main()
