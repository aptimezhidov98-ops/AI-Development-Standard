"""Read-only operator evidence for an unjournaled initial ext4 image."""

import os
from pathlib import Path
import tempfile
import unittest

from scripts import ext4_workspace_helper as helper
from scripts.initial_image_orphan_inspection import inspect_unrecorded_initial_image


class InitialImageOrphanInspectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state = self.root / "state"
        self.workspaces = self.root / "workspaces"
        self.images = self.root / "images"
        for directory in (self.state, self.workspaces, self.images):
            directory.mkdir(mode=0o700)
        self.run_id = "orphan-inspect-1"
        self.workspace = self.workspaces / self.run_id
        self.workspace.mkdir(mode=0o700)
        self.image = self.images / (self.run_id + ".img")
        self.byte_limit = 16 * 1024 * 1024
        self.inode_limit = 128
        self.journal = helper.create_initial_workspace_journal(
            self.state, self.run_id, self.workspace, self.image,
            self.byte_limit, self.inode_limit, run_token="f" * 64,
        )

    def tearDown(self):
        self.temp.cleanup()

    def inspect(self):
        return inspect_unrecorded_initial_image(
            self.state, self.run_id, self.workspace, self.image,
            self.byte_limit, self.inode_limit,
        )

    def test_absent_image_is_reported_as_retryable_without_mutation(self):
        before = helper.read_journal(self.state, self.run_id)
        result = self.inspect()
        self.assertEqual(result["status"], "image_absent_retryable")
        self.assertTrue(result["safe_to_retry_creation"])
        self.assertIsNone(result["artifact"])
        self.assertFalse(result["mutated"])
        self.assertFalse(self.image.exists())
        self.assertEqual(helper.read_journal(self.state, self.run_id), before)

    def test_regular_unrecorded_image_reports_stable_identity_without_adoption(self):
        payload = b"operator evidence only"
        self.image.write_bytes(payload)
        self.image.chmod(0o600)
        before = self.image.stat()
        journal_before = helper.read_journal(self.state, self.run_id)

        result = self.inspect()

        after = self.image.stat()
        self.assertEqual(result["status"], "unrecorded_artifact_requires_operator_review")
        self.assertFalse(result["safe_to_retry_creation"])
        self.assertFalse(result["mutated"])
        self.assertEqual(result["artifact"]["kind"], "regular_file")
        self.assertEqual(
            (result["artifact"]["device"], result["artifact"]["inode"]),
            (before.st_dev, before.st_ino),
        )
        self.assertEqual((after.st_dev, after.st_ino), (before.st_dev, before.st_ino))
        self.assertEqual(self.image.read_bytes(), payload)
        self.assertEqual(helper.read_journal(self.state, self.run_id), journal_before)
        self.assertIsNone(journal_before["identity"]["image"]["inode"])

    def test_symlink_is_reported_without_following_target(self):
        target = self.root / "valuable"
        target.write_bytes(b"do not touch")
        self.image.symlink_to(target)
        target_before = target.stat()

        result = self.inspect()

        self.assertEqual(result["artifact"]["kind"], "symlink")
        self.assertEqual(result["status"], "unrecorded_artifact_requires_operator_review")
        self.assertEqual(target.read_bytes(), b"do not touch")
        target_after = target.stat()
        self.assertEqual((target_before.st_dev, target_before.st_ino),
                         (target_after.st_dev, target_after.st_ino))

    def test_non_regular_directory_is_reported_without_traversal(self):
        self.image.mkdir(mode=0o700)
        child = self.image / "keep"
        child.write_text("untouched")

        result = self.inspect()

        self.assertEqual(result["artifact"]["kind"], "directory")
        self.assertTrue(child.exists())
        self.assertEqual(child.read_text(), "untouched")

    def test_replaced_image_parent_fails_closed(self):
        moved = self.root / "images-original"
        self.images.rename(moved)
        self.images.mkdir(mode=0o700)
        self.image.write_bytes(b"foreign")

        with self.assertRaisesRegex(ValueError, "parent directory identity changed"):
            self.inspect()

        self.assertEqual(self.image.read_bytes(), b"foreign")

    def test_request_must_match_journaled_paths_and_limits(self):
        with self.assertRaisesRegex(ValueError, "differs from the durable"):
            inspect_unrecorded_initial_image(
                self.state, self.run_id, self.workspace,
                self.images / "different.img", self.byte_limit, self.inode_limit,
            )
        with self.assertRaisesRegex(ValueError, "invalid initial image inspection bounds"):
            inspect_unrecorded_initial_image(
                self.state, self.run_id, self.workspace, self.image,
                self.byte_limit, 1,
            )


if __name__ == "__main__":
    unittest.main()
