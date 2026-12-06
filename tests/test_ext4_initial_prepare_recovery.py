"""Safe retry boundaries for interrupted initial ext4 image creation."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from scripts import ext4_workspace_helper as helper


class InitialPrepareRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state_dir = self.root / "state"
        self.workspace_parent = self.root / "workspaces"
        self.image_parent = self.root / "images"
        for path in (self.state_dir, self.workspace_parent, self.image_parent):
            path.mkdir(mode=0o700)
        self.run_id = "initial-recovery-1"
        self.workspace = self.workspace_parent / self.run_id
        self.workspace.mkdir(mode=0o700)
        self.image = self.image_parent / f"{self.run_id}.img"
        self.journal = helper.create_initial_workspace_journal(
            self.state_dir, self.run_id, self.workspace, self.image,
            16 * 1024 * 1024, 128, run_token="e" * 64,
        )

    def tearDown(self):
        self.temp.cleanup()

    def resume(self):
        with mock.patch.object(helper, "_require_root"):
            return helper.resume_initial_image_creation(
                self.state_dir, self.run_id, self.workspace, self.image,
                16 * 1024 * 1024, 128,
            )

    def test_absent_image_is_created_and_identity_is_durably_recorded(self):
        result = self.resume()
        self.assertEqual(result["state"], "image_created")
        self.assertEqual(result["revision"], 1)
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id), result)
        self.assertEqual(
            helper.image_identity(self.image),
            {
                "device": result["identity"]["image"]["device"],
                "inode": result["identity"]["image"]["inode"],
                "size": 16 * 1024 * 1024,
            },
        )

    def test_existing_unjournaled_image_is_never_adopted_or_deleted(self):
        payload = b"ambiguous pre-existing image"
        self.image.write_bytes(payload)
        self.image.chmod(0o600)
        before = self.image.stat()
        journal_before = helper.read_journal(self.state_dir, self.run_id)

        with self.assertRaisesRegex(ValueError, "preserving ambiguous artifact"):
            self.resume()

        after = self.image.stat()
        self.assertEqual((after.st_dev, after.st_ino), (before.st_dev, before.st_ino))
        self.assertEqual(self.image.read_bytes(), payload)
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id), journal_before)
        self.assertEqual(journal_before["state"], "image_create_intent")
        self.assertIsNone(journal_before["identity"]["image"]["inode"])

    def test_changed_image_parent_identity_blocks_without_touching_image(self):
        moved = self.root / "images-original"
        self.image_parent.rename(moved)
        self.image_parent.mkdir(mode=0o700)
        self.image.write_bytes(b"foreign")
        before = self.image.stat()

        with self.assertRaisesRegex(ValueError, "parent directory identity changed"):
            self.resume()

        after = self.image.stat()
        self.assertEqual((after.st_dev, after.st_ino), (before.st_dev, before.st_ino))
        self.assertEqual(self.image.read_bytes(), b"foreign")
        self.assertEqual(
            helper.read_journal(self.state_dir, self.run_id)["state"],
            "image_create_intent",
        )


@unittest.skipUnless(
    os.name == "posix" and hasattr(os, "fork"),
    "requires POSIX fork semantics to simulate abrupt process death",
)
class InitialPrepareRecoveryProcessCrashTests(InitialPrepareRecoveryTests):
    def test_process_exit_before_image_allocation_can_resume(self):
        pid = os.fork()
        if pid == 0:
            try:
                with mock.patch.object(
                    helper, "create_sparse_image",
                    side_effect=lambda *args, **kwargs: os._exit(81),
                ):
                    self.resume()
            except BaseException:
                os._exit(99)
            os._exit(0)
        _, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFEXITED(status))
        self.assertEqual(os.WEXITSTATUS(status), 81)
        self.assertFalse(self.image.exists())
        self.assertEqual(
            helper.read_journal(self.state_dir, self.run_id)["state"],
            "image_create_intent",
        )

        result = self.resume()
        self.assertEqual(result["state"], "image_created")
        self.assertTrue(self.image.is_file())

    def test_process_exit_after_image_creation_before_identity_journal_fails_closed(self):
        pid = os.fork()
        if pid == 0:
            try:
                original = helper.LifecycleSession.transition

                def crash_before_journal(session, expected, new, identity_updates=None):
                    if expected == "image_create_intent" and new == "image_created":
                        os._exit(82)
                    return original(session, expected, new, identity_updates)

                with mock.patch.object(
                    helper.LifecycleSession, "transition",
                    autospec=True, side_effect=crash_before_journal,
                ):
                    self.resume()
            except BaseException:
                os._exit(99)
            os._exit(0)
        _, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFEXITED(status))
        self.assertEqual(os.WEXITSTATUS(status), 82)
        self.assertTrue(self.image.is_file())
        before = self.image.stat()
        journal_before = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal_before["state"], "image_create_intent")
        self.assertIsNone(journal_before["identity"]["image"]["inode"])

        with self.assertRaisesRegex(ValueError, "preserving ambiguous artifact"):
            self.resume()

        after = self.image.stat()
        self.assertEqual((after.st_dev, after.st_ino), (before.st_dev, before.st_ino))
        self.assertEqual(
            helper.read_journal(self.state_dir, self.run_id), journal_before
        )


if __name__ == "__main__":
    unittest.main()
