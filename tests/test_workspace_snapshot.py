"""Tests for safe, durable workspace snapshot primitives."""

import os
import stat
import tempfile
import unittest
from unittest import mock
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

    def test_private_normal_snapshot_tracks_uid_gid_and_stays_sealed(self):
        api = self.api()
        user = self.source.stat().st_uid
        if not user:
            self.skipTest("requires non-root launcher")
        self.source.chmod(0o755)
        private = self.source / "private"
        private.mkdir(mode=0o700)
        marker = private / "data"
        marker.write_bytes(b"secret")
        marker.chmod(0o600)
        target = self.root / "snapshot"
        entries = api.inventory_tree(self.source, ownership=True)
        result = api.create_verified_snapshot(self.source, target, mounted_owner_uid=user)
        self.assertEqual(entries, result["entries"])
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((target / "private/data").stat().st_mode), 0o600)
        self.assertEqual(entries[1]["uid"], user)
        self.assertEqual(entries[1]["gid"], marker.stat().st_gid)
        api.verify_snapshot(entries, target)
        entries[1]["uid"] += 1
        with self.assertRaisesRegex(ValueError, "snapshot verification"):
            api.verify_snapshot(entries, target)

    def test_copy_binds_only_verified_owner_and_never_promotes_setid(self):
        api = self.api()
        source = mock.Mock(st_uid=999, st_gid=985, st_mode=stat.S_IFREG | 0o600)
        with mock.patch.object(os, "fchown") as assign, mock.patch.object(os, "fchmod") as mode:
            api._apply_entry_mode(42, source, (999, 985))
            assign.assert_called_once_with(42, 999, 985)
            mode.assert_called_once_with(42, 0o600)
            for uid, gid, bits in ((998, 985, 0o600), (999, 1, 0o600),
                                   (999, 985, 0o4755), (0, 0, 0o2755)):
                source.st_uid, source.st_gid, source.st_mode = uid, gid, bits
                with self.assertRaises(ValueError):
                    api._apply_entry_mode(42, source, (999, 985))
            assign.assert_called_once()
            mode.assert_called_once()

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


    def test_destination_created_after_absence_check_is_never_overwritten(self):
        (self.source / "result.txt").write_text("candidate", encoding="utf-8")
        destination = self.root / "snapshot"
        api = self.api()
        original_mkdir = workspace_snapshot.os.mkdir
        injected = False

        def create_racing_destination(path, mode=0o777, *, dir_fd=None):
            nonlocal injected
            if path == "snapshot" and dir_fd is not None and not injected:
                injected = True
                original_mkdir(path, mode, dir_fd=dir_fd)
                child_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY, dir_fd=dir_fd)
                try:
                    sentinel_fd = os.open(
                        "keep.txt", os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                        0o600, dir_fd=child_fd,
                    )
                    try:
                        os.write(sentinel_fd, b"unrelated")
                    finally:
                        os.close(sentinel_fd)
                finally:
                    os.close(child_fd)
            return original_mkdir(path, mode, dir_fd=dir_fd)

        with mock.patch.object(workspace_snapshot.os, "mkdir", side_effect=create_racing_destination):
            with self.assertRaises(FileExistsError):
                api.create_verified_snapshot(self.source, destination)

        self.assertEqual((destination / "keep.txt").read_text(encoding="utf-8"), "unrelated")

    def test_open_directory_rejects_ancestor_replaced_with_symlink_after_validation(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "sentinel.txt").write_text("outside", encoding="utf-8")
        original_root = self.root
        moved_root = self.root.with_name(self.root.name + "-moved")
        original_open = os.open
        swapped = False

        def replace_ancestor_then_open(path, flags, *args, **kwargs):
            nonlocal swapped
            if path == "/" and not swapped:
                root_fd = original_open(path, flags, *args, **kwargs)
                os.rename(original_root, moved_root)
                os.symlink(outside, original_root)
                swapped = True
                return root_fd
            return original_open(path, flags, *args, **kwargs)

        try:
            with mock.patch.object(workspace_snapshot.os, "open", side_effect=replace_ancestor_then_open):
                with self.assertRaisesRegex(ValueError, "real directory"):
                    workspace_snapshot.inventory_tree(original_root / "workspace")
        finally:
            if original_root.is_symlink():
                original_root.unlink()
            if moved_root.exists():
                os.rename(moved_root, original_root)


if __name__ == "__main__":
    unittest.main()
