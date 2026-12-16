"""Tests for serialized cross-run workspace and image ownership."""

import json
import os
import tempfile
import unittest
from pathlib import Path

from scripts import ext4_workspace_helper as helper


class WorkspaceOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)

    def tearDown(self):
        self.temp.cleanup()

    def journal(self, run_id, workspace=None, image=None):
        workspace = Path(workspace or self.root / f"{run_id}-workspace")
        image = Path(image or self.root / f"{run_id}.img")
        workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
        image_parent = image.parent.stat()
        workspace_parent = workspace.parent.stat()
        workspace_stat = workspace.stat()
        return {
            "schema_version": 8,
            "run_id": run_id,
            "run_token": "a" * 64,
            "created_at": "2026-12-06T00:00:00+00:00",
            "state": "image_create_intent",
            "revision": 0,
            "identity": {
                "workspace": {
                    "path": str(workspace),
                    "parent_device": workspace_parent.st_dev,
                    "parent_inode": workspace_parent.st_ino,
                    "target_device": workspace_stat.st_dev,
                    "target_inode": workspace_stat.st_ino,
                },
                "image": {
                    "path": str(image),
                    "parent_device": image_parent.st_dev,
                    "parent_inode": image_parent.st_ino,
                    "device": None,
                    "inode": None,
                    "size": None,
                    "byte_limit": 64 * 1024 * 1024,
                    "inode_limit": 1024,
                },
                "loop": None,
                "mount_history": [],
                "current_mount": None,
                "lease": None,
                "snapshot": None,
                "displaced": None,
                "candidate": None,
            },
        }

    def test_finalizer_prefix_does_not_hide_another_runs_journal(self):
        other = self.journal("finalizer-run-1")
        helper.write_journal(self.state_dir, "finalizer-run-1", other)
        with helper.workspace_ownership_lock(self.state_dir) as directory:
            with self.assertRaisesRegex(ValueError, "already reserved"):
                helper.assert_workspace_unowned(
                    directory, "run-1", other["identity"]["workspace"]["path"], "/other.img"
                )

    def test_initial_journal_reserves_workspace_and_backing_image_paths(self):
        first = self.journal("owner-one")
        helper.write_journal(self.state_dir, "owner-one", first)

        same_workspace = self.journal(
            "owner-two", workspace=first["identity"]["workspace"]["path"]
        )
        with self.assertRaisesRegex(ValueError, "already reserved"):
            helper.write_journal(self.state_dir, "owner-two", same_workspace)

        same_image = self.journal(
            "owner-three", image=first["identity"]["image"]["path"]
        )
        with self.assertRaisesRegex(ValueError, "already reserved"):
            helper.write_journal(self.state_dir, "owner-three", same_image)

    def test_backing_image_hardlink_alias_is_rejected_by_inode_identity(self):
        first = self.journal("owner-one")
        helper.write_journal(self.state_dir, "owner-one", first)
        image_path = Path(first["identity"]["image"]["path"])
        with image_path.open("wb") as stream:
            stream.truncate(64 * 1024 * 1024)
        image_stat = image_path.stat()
        helper.transition_journal(
            self.state_dir,
            "owner-one",
            "image_create_intent",
            "image_created",
            {
                "image": {
                    "device": image_stat.st_dev,
                    "inode": image_stat.st_ino,
                    "size": image_stat.st_size,
                }
            },
        )

        alias = self.root / "different-name.img"
        os.link(image_path, alias)
        second = self.journal("owner-two")
        alias_identity = {
            "path": str(alias),
            "parent_device": alias.parent.stat().st_dev,
            "parent_inode": alias.parent.stat().st_ino,
            "device": image_stat.st_dev,
            "inode": image_stat.st_ino,
            "size": image_stat.st_size,
            "byte_limit": 64 * 1024 * 1024,
            "inode_limit": 1024,
        }
        with helper.workspace_ownership_lock(self.state_dir) as dir_fd:
            with self.assertRaisesRegex(ValueError, "identity is already reserved"):
                helper.assert_workspace_unowned(
                    dir_fd,
                    "owner-two",
                    second["identity"]["workspace"]["path"],
                    str(alias),
                    second["identity"]["workspace"],
                    alias_identity,
                )

    def test_ownership_lock_is_exclusive_and_nonblocking_by_default(self):
        with helper.workspace_ownership_lock(self.state_dir):
            with self.assertRaises(BlockingIOError):
                with helper.workspace_ownership_lock(self.state_dir):
                    self.fail("second ownership lock unexpectedly acquired")

    def test_corrupt_journal_makes_ownership_inventory_fail_closed(self):
        first = self.journal("owner-one")
        helper.write_journal(self.state_dir, "owner-one", first)
        (self.state_dir / "corrupt.json").write_text("{", encoding="utf-8")

        with helper.workspace_ownership_lock(self.state_dir) as dir_fd:
            with self.assertRaises((ValueError, json.JSONDecodeError)):
                helper.workspace_owners_at(dir_fd)

    def test_recovery_snapshot_manifest_is_not_treated_as_a_journal(self):
        first = self.journal("owner-one")
        helper.write_journal(self.state_dir, "owner-one", first)
        manifest = self.state_dir / "owner-one.recovery-snapshot-manifest.json"
        manifest.write_text("protected snapshot manifest", encoding="utf-8")

        with helper.workspace_ownership_lock(self.state_dir) as dir_fd:
            owners = helper.workspace_owners_at(dir_fd)

        self.assertEqual(len(owners), 1)
        self.assertEqual(owners[0]["run_id"], "owner-one")

    def test_active_journal_owner_inventory_is_bound_to_validated_paths(self):
        first = self.journal("owner-one")
        helper.write_journal(self.state_dir, "owner-one", first)

        with helper.workspace_ownership_lock(self.state_dir) as dir_fd:
            owners = helper.workspace_owners_at(dir_fd)
            self.assertEqual(len(owners), 1)
            self.assertEqual(owners[0]["run_id"], "owner-one")
            self.assertEqual(owners[0]["workspace"], first["identity"]["workspace"]["path"])
            self.assertEqual(owners[0]["image"], first["identity"]["image"]["path"])


if __name__ == "__main__":
    unittest.main()
