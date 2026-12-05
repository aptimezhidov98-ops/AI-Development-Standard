"""Tests for safe, durable workspace snapshot primitives."""

import os
import stat
import tempfile
import unittest
from pathlib import Path

try:
    from scripts import workspace_snapshot
except ImportError:
    workspace_snapshot = None


class WorkspaceSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "workspace"
        self.source.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def api(self):
        self.assertIsNotNone(
            workspace_snapshot,
            "scripts.workspace_snapshot must implement the verified snapshot API",
        )
        return workspace_snapshot

    def test_snapshot_preserves_nested_files_modes_timestamps_and_empty_directories(self):
        nested = self.source / "nested" / "empty"
        nested.mkdir(parents=True)
        executable = self.source / "nested" / "run.sh"
        executable.write_text("#!/bin/sh\necho safe\n", encoding="utf-8")
        executable.chmod(0o750)
        os.utime(executable, ns=(1_700_000_000_123_456_789,) * 2)
        (self.source / "plain.txt").write_text("candidate result\n", encoding="utf-8")
        destination = self.root / "workspace.snapshot"

        api = self.api()
        result = api.create_verified_snapshot(self.source, destination)

        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(result["entries"], api.inventory_tree(self.source))
        self.assertEqual((destination / "nested/empty").is_dir(), True)
        copied = destination / "nested/run.sh"
        self.assertEqual(copied.read_text(encoding="utf-8"), "#!/bin/sh\necho safe\n")
        self.assertEqual(stat.S_IMODE(copied.stat().st_mode), 0o750)
        self.assertEqual(copied.stat().st_mtime_ns, executable.stat().st_mtime_ns)
        api.verify_snapshot(result["entries"], destination)

    def test_snapshot_preserves_absolute_relative_dangling_and_external_symlinks_without_following(self):
        outside = self.root / "outside-secret.txt"
        outside.write_text("must not be copied", encoding="utf-8")
        (self.source / "absolute-link").symlink_to(outside)
        (self.source / "relative-link").symlink_to("../outside-secret.txt")
        (self.source / "dangling-link").symlink_to("missing-target")
        destination = self.root / "workspace.snapshot"

        api = self.api()
        result = api.create_verified_snapshot(self.source, destination)

        for name in ("absolute-link", "relative-link", "dangling-link"):
            with self.subTest(name=name):
                self.assertTrue((destination / name).is_symlink())
                self.assertEqual(os.readlink(destination / name), os.readlink(self.source / name))
        self.assertFalse((destination / "outside-secret.txt").exists())
        api.verify_snapshot(result["entries"], destination)

    def test_inventory_and_snapshot_reject_hard_linked_files(self):
        first = self.source / "first.txt"
        first.write_text("shared inode", encoding="utf-8")
        os.link(first, self.source / "second.txt")

        with self.assertRaisesRegex(ValueError, "hard link"):
            self.api().inventory_tree(self.source)

        with self.assertRaisesRegex(ValueError, "hard link"):
            self.api().create_verified_snapshot(self.source, self.root / "snapshot")

    def test_inventory_and_snapshot_reject_special_files(self):
        fifo = self.source / "pipe"
        os.mkfifo(fifo)

        with self.assertRaisesRegex(ValueError, "unsupported filesystem object"):
            self.api().inventory_tree(self.source)

        with self.assertRaisesRegex(ValueError, "unsupported filesystem object"):
            self.api().create_verified_snapshot(self.source, self.root / "snapshot")

    def test_verification_rejects_modified_snapshot_content(self):
        (self.source / "result.txt").write_text("original", encoding="utf-8")
        destination = self.root / "snapshot"
        api = self.api()
        result = api.create_verified_snapshot(self.source, destination)
        (destination / "result.txt").write_text("tampered", encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "snapshot verification failed"):
            api.verify_snapshot(result["entries"], destination)

    def test_snapshot_refuses_existing_destination_without_modifying_it(self):
        (self.source / "result.txt").write_text("candidate", encoding="utf-8")
        destination = self.root / "snapshot"
        destination.mkdir()
        sentinel = destination / "keep.txt"
        sentinel.write_text("unrelated", encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "destination must not exist"):
            self.api().create_verified_snapshot(self.source, destination)

        self.assertEqual(sentinel.read_text(encoding="utf-8"), "unrelated")

    def test_snapshot_refuses_symlinked_source_and_destination_parent(self):
        real_source = self.source
        source_link = self.root / "source-link"
        source_link.symlink_to(real_source, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "real directory"):
            self.api().inventory_tree(source_link)

        real_parent = self.root / "real-parent"
        real_parent.mkdir()
        parent_link = self.root / "parent-link"
        parent_link.symlink_to(real_parent, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "real directory"):
            self.api().create_verified_snapshot(real_source, parent_link / "snapshot")


if __name__ == "__main__":
    unittest.main()
