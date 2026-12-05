"""Tests for safe, durable workspace snapshot primitives."""

import os
import stat
import tempfile
import unittest
from pathlib import Path

from scripts.workspace_snapshot import (
    create_verified_snapshot,
    inventory_tree,
    verify_snapshot,
)


class WorkspaceSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "workspace"
        self.source.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def test_snapshot_preserves_nested_files_modes_timestamps_and_empty_directories(self):
        nested = self.source / "nested" / "empty"
        nested.mkdir(parents=True)
        executable = self.source / "nested" / "run.sh"
        executable.write_text("#!/bin/sh\necho safe\n", encoding="utf-8")
        executable.chmod(0o750)
        os.utime(executable, ns=(1_700_000_000_123_456_789,) * 2)
        (self.source / "plain.txt").write_text("candidate result\n", encoding="utf-8")
        destination = self.root / "workspace.snapshot"

        result = create_verified_snapshot(self.source, destination)

        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(result["entries"], inventory_tree(self.source))
        self.assertEqual((destination / "nested/empty").is_dir(), True)
        copied = destination / "nested/run.sh"
        self.assertEqual(copied.read_text(encoding="utf-8"), "#!/bin/sh\necho safe\n")
        self.assertEqual(stat.S_IMODE(copied.stat().st_mode), 0o750)
        self.assertEqual(copied.stat().st_mtime_ns, executable.stat().st_mtime_ns)
        verify_snapshot(result["entries"], destination)

    def test_snapshot_preserves_absolute_relative_dangling_and_external_symlinks_without_following(self):
        outside = self.root / "outside-secret.txt"
        outside.write_text("must not be copied", encoding="utf-8")
        (self.source / "absolute-link").symlink_to(outside)
        (self.source / "relative-link").symlink_to("../outside-secret.txt")
        (self.source / "dangling-link").symlink_to("missing-target")
        destination = self.root / "workspace.snapshot"

        result = create_verified_snapshot(self.source, destination)

        for name in ("absolute-link", "relative-link", "dangling-link"):
            with self.subTest(name=name):
                self.assertTrue((destination / name).is_symlink())
                self.assertEqual(os.readlink(destination / name), os.readlink(self.source / name))
        self.assertFalse((destination / "outside-secret.txt").exists())
        self.assertNotEqual(
            (destination / "absolute-link").readlink(),
            outside,
            "snapshot must preserve link text, not copy or follow its target",
        )
        verify_snapshot(result["entries"], destination)

    def test_inventory_and_snapshot_reject_hard_linked_files(self):
        first = self.source / "first.txt"
        first.write_text("shared inode", encoding="utf-8")
        os.link(first, self.source / "second.txt")

        with self.assertRaisesRegex(ValueError, "hard link"):
            inventory_tree(self.source)

        with self.assertRaisesRegex(ValueError, "hard link"):
            create_verified_snapshot(self.source, self.root / "snapshot")

    def test_inventory_and_snapshot_reject_special_files(self):
        fifo = self.source / "pipe"
        os.mkfifo(fifo)

        with self.assertRaisesRegex(ValueError, "unsupported filesystem object"):
            inventory_tree(self.source)

        with self.assertRaisesRegex(ValueError, "unsupported filesystem object"):
            create_verified_snapshot(self.source, self.root / "snapshot")

    def test_verification_rejects_modified_snapshot_content(self):
        (self.source / "result.txt").write_text("original", encoding="utf-8")
        destination = self.root / "snapshot"
        result = create_verified_snapshot(self.source, destination)
        (destination / "result.txt").write_text("tampered", encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "snapshot verification failed"):
            verify_snapshot(result["entries"], destination)

    def test_snapshot_refuses_existing_destination_without_modifying_it(self):
        (self.source / "result.txt").write_text("candidate", encoding="utf-8")
        destination = self.root / "snapshot"
        destination.mkdir()
        sentinel = destination / "keep.txt"
        sentinel.write_text("unrelated", encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "destination must not exist"):
            create_verified_snapshot(self.source, destination)

        self.assertEqual(sentinel.read_text(encoding="utf-8"), "unrelated")

    def test_snapshot_refuses_symlinked_source_and_destination_parent(self):
        real_source = self.source
        source_link = self.root / "source-link"
        source_link.symlink_to(real_source, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "real directory"):
            inventory_tree(source_link)

        real_parent = self.root / "real-parent"
        real_parent.mkdir()
        parent_link = self.root / "parent-link"
        parent_link.symlink_to(real_parent, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "real directory"):
            create_verified_snapshot(real_source, parent_link / "snapshot")


if __name__ == "__main__":
    unittest.main()
