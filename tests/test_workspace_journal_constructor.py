"""Tests for schema-v8 initial workspace journal construction."""

import tempfile
import unittest
from pathlib import Path

from scripts import ext4_workspace_helper as helper


class InitialWorkspaceJournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.workspace_parent = self.root / "workspaces"
        self.workspace_parent.mkdir(mode=0o700)
        self.workspace = self.workspace_parent / "run-one"
        self.workspace.mkdir(mode=0o700)
        self.image_parent = self.root / "images"
        self.image_parent.mkdir(mode=0o700)
        self.image = self.image_parent / "run-one.img"

    def tearDown(self):
        self.temp.cleanup()

    def create(self, **overrides):
        values = {
            "state_dir": self.state_dir,
            "run_id": "run-one",
            "workspace": self.workspace,
            "image": self.image,
            "byte_limit": 64 * 1024 * 1024,
            "inode_limit": 1024,
            "run_token": "d" * 64,
            "created_at": "2026-12-06T00:00:00+00:00",
        }
        values.update(overrides)
        return helper.create_initial_workspace_journal(**values)

    def test_persists_exact_workspace_target_identity_before_image_or_mount(self):
        journal = self.create()
        target = self.workspace.stat()
        parent = self.workspace_parent.stat()
        image_parent = self.image_parent.stat()

        self.assertEqual(journal["schema_version"], 8)
        self.assertEqual(journal["state"], "image_create_intent")
        self.assertEqual(journal["revision"], 0)
        self.assertEqual(journal["run_token"], "d" * 64)
        self.assertEqual(
            journal["identity"]["workspace"],
            {
                "path": str(self.workspace),
                "parent_device": parent.st_dev,
                "parent_inode": parent.st_ino,
                "target_device": target.st_dev,
                "target_inode": target.st_ino,
            },
        )
        self.assertEqual(
            journal["identity"]["image"]["parent_device"], image_parent.st_dev
        )
        self.assertEqual(
            journal["identity"]["image"]["parent_inode"], image_parent.st_ino
        )
        self.assertIsNone(journal["identity"]["image"]["device"])
        self.assertIsNone(journal["identity"]["loop"])
        self.assertFalse(self.image.exists())
        self.assertEqual(helper.read_journal(self.state_dir, "run-one"), journal)

    def test_rejects_existing_image_destination_before_journal_creation(self):
        self.image.write_bytes(b"already exists")
        with self.assertRaisesRegex(ValueError, "destination must be absent"):
            self.create()
        self.assertFalse((self.state_dir / "run-one.json").exists())

    def test_rejects_failed_workspace_capture_without_creating_journal(self):
        def fail_capture(path):
            raise ValueError("workspace is mounted")

        with self.assertRaisesRegex(ValueError, "workspace is mounted"):
            self.create(workspace_identity_capturer=fail_capture)
        self.assertFalse((self.state_dir / "run-one.json").exists())

    def test_rejects_image_nested_inside_workspace(self):
        nested_image = self.workspace / "run.img"
        with self.assertRaisesRegex(ValueError, "must not be nested"):
            self.create(image=nested_image)
        self.assertFalse((self.state_dir / "run-one.json").exists())

    def test_rejects_invalid_image_bounds_and_run_token(self):
        for kwargs, message in (
            ({"byte_limit": True}, "byte limit"),
            ({"inode_limit": 0}, "inode limit"),
            ({"run_token": "not-a-token"}, "run token"),
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesRegex(ValueError, message):
                    self.create(**kwargs)
                self.assertFalse((self.state_dir / "run-one.json").exists())


if __name__ == "__main__":
    unittest.main()
