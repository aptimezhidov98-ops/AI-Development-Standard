"""Adversarial tests for fail-closed recovery of interrupted loop attachment."""

import errno
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

from scripts import ext4_workspace_helper as helper
from scripts import loop_attachment_recovery as recovery


class LoopAttachmentDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.sysfs = self.root / "sys"
        self.dev = self.root / "dev"
        self.block = self.sysfs / "block"
        self.block.mkdir(parents=True)
        self.dev.mkdir()
        self.image = self.root / "image.ext4"
        self.image.write_bytes(b"x" * 4096)
        info = self.image.stat()
        self.identity = {"device": info.st_dev, "inode": info.st_ino, "size": info.st_size}
        self._add_loop("loop7", 7, 7, self.image, 0, info.st_size)
        self._fd_to_status = {}
        self._next_fd = 100

    def tearDown(self):
        self.temp.cleanup()

    def _add_loop(self, name, major, minor, backing, offset, size_limit):
        loop = self.block / name / "loop"
        loop.mkdir(parents=True)
        (loop.parent / "dev").write_text(f"{major}:{minor}")
        (loop / "backing_file").write_text(str(backing) if backing else "")
        (loop / "offset").write_text(str(offset))
        (loop / "sizelimit").write_text(str(size_limit))

    def _open(self, path, flags):
        name = Path(path).name
        if name == "loop-control":
            raise AssertionError("recovery must never allocate a loop device")
        fd = os.open(os.devnull, os.O_RDONLY)
        self._fd_to_status[fd] = name
        return fd

    def _fstat(self, fd):
        name = self._fd_to_status[fd]
        number = int(name[4:])
        return mock.Mock(st_mode=stat.S_IFBLK | 0o600, st_rdev=os.makedev(7, number))

    def _ioctl(self, fd, request, payload, mutate=True):
        self.assertEqual(request, helper._LOOP_GET_STATUS64)
        name = self._fd_to_status[fd]
        number = int(name[4:])
        loop = self.block / name / "loop"
        backing_path = loop / "backing_file"
        if not backing_path.exists():
            raise OSError(errno.ENXIO, "not attached")
        backing = backing_path.read_text()
        if not backing:
            raise OSError(errno.ENXIO, "not attached")
        st = self.image.stat() if backing == str(self.image) else Path(backing).stat()
        offset = int((loop / "offset").read_text())
        size_limit = int((loop / "sizelimit").read_text())
        encoded = helper._LOOP_INFO64.pack(
            st.st_dev, st.st_ino, 0, offset, size_limit, number, 0, 0, 0,
            b"", b"", b"", 0, 0,
        )
        payload[:] = encoded
        return 0

    def _discover(self):
        return recovery.discover_unique_loop_attachment(
            self.image, self.identity, self.dev, self.sysfs,
            self._open, self._fstat, self._ioctl,
        )

    def test_discovers_exactly_one_existing_attachment_without_allocating(self):
        attachment = self._discover()
        try:
            self.assertEqual(attachment.path, "/dev/loop7")
            self.assertEqual(attachment.journal_identity()["backing_inode"], self.identity["inode"])
        finally:
            attachment.close()

    def test_zero_matches_fails_closed_without_allocating(self):
        (self.block / "loop7" / "loop" / "backing_file").write_text("")
        with self.assertRaisesRegex(RuntimeError, "exactly one"):
            self._discover()

    def test_unattached_loop_without_optional_sysfs_attributes_is_ignored(self):
        loop = self.block / "loop8" / "loop"
        loop.mkdir(parents=True)
        (loop.parent / "dev").write_text("7:8")

        attachment = self._discover()
        try:
            self.assertEqual(attachment.path, "/dev/loop7")
        finally:
            attachment.close()

    def test_multiple_matches_fail_closed_and_close_all_descriptors(self):
        self._add_loop("loop8", 7, 8, self.image, 0, self.identity["size"])
        with self.assertRaisesRegex(RuntimeError, "exactly one"):
            self._discover()

    def test_same_image_inode_with_wrong_offset_fails_closed(self):
        (self.block / "loop7" / "loop" / "offset").write_text("4096")
        with self.assertRaisesRegex(RuntimeError, "conflicting loop parameters"):
            self._discover()

    def test_same_image_inode_with_wrong_size_limit_fails_closed(self):
        (self.block / "loop7" / "loop" / "sizelimit").write_text("2048")
        with self.assertRaisesRegex(RuntimeError, "conflicting loop parameters"):
            self._discover()

    def test_sysfs_and_device_major_minor_disagreement_fails_closed(self):
        (self.block / "loop7" / "dev").write_text("7:99")
        with self.assertRaisesRegex(RuntimeError, "disagree"):
            self._discover()

    def test_unavailable_inventory_fails_closed(self):
        with mock.patch.object(recovery.Path, "iterdir", side_effect=PermissionError):
            with self.assertRaisesRegex(RuntimeError, "inventory is unavailable"):
                self._discover()

    def test_image_inode_replacement_fails_before_scanning(self):
        replacement = self.root / "replacement"
        replacement.write_bytes(b"other")
        self.image.unlink()
        replacement.rename(self.image)
        with self.assertRaisesRegex(ValueError, "identity"):
            self._discover()

    def test_inventory_change_between_scans_fails_closed(self):
        original = recovery._device_names
        calls = 0

        def changing(root):
            nonlocal calls
            calls += 1
            result = original(root)
            if calls == 2:
                self._add_loop("loop8", 7, 8, None, 0, 0)
            return result

        with mock.patch.object(recovery, "_device_names", side_effect=changing):
            with self.assertRaisesRegex(RuntimeError, "uniquely stable"):
                self._discover()

    def test_new_matching_attachment_between_full_scans_fails_closed(self):
        self._add_loop("loop8", 7, 8, None, 0, 0)
        original = recovery._device_names
        calls = 0

        def attach_between_scans(root):
            nonlocal calls
            calls += 1
            names = original(root)
            if calls == 3:
                loop = self.block / "loop8" / "loop"
                (loop / "backing_file").write_text(str(self.image))
                (loop / "offset").write_text("0")
                (loop / "sizelimit").write_text(str(self.identity["size"]))
            return names

        with mock.patch.object(recovery, "_device_names", side_effect=attach_between_scans):
            with self.assertRaisesRegex(RuntimeError, "uniquely stable"):
                self._discover()


if __name__ == "__main__":
    unittest.main()
