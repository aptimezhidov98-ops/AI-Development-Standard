"""Exercise the actual directory pin with a simulated prepared mount owner."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from scripts import ext4_workspace_helper as helper


class MountedWorkspaceOwnerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.target = Path(temp.name).resolve() / "workspace"
        self.target.mkdir()
        self.target.chmod(0o755)
        parent = self.target.parent.stat()
        self.identity = dict(path=str(self.target), parent_device=parent.st_dev,
                             parent_inode=parent.st_ino)

    def pin(self, owner, **options):
        original = os.fstat
        inode = self.target.stat().st_ino

        def mounted_info(fd):
            info = original(fd)
            if info.st_ino == inode:
                return mock.Mock(st_mode=info.st_mode, st_dev=info.st_dev,
                                 st_ino=inode, st_uid=owner)
            return info

        def parent(path):
            return os.open(path, os.O_RDONLY | os.O_DIRECTORY)

        with mock.patch.object(os, "geteuid", return_value=0), \
                mock.patch.object(helper, "_open_directory_path", side_effect=parent), \
                mock.patch.object(os, "fstat", side_effect=mounted_info):
            pfd, tfd, identity = helper._open_workspace_target(
                self.target, self.identity, **options
            )
            os.close(tfd)
            os.close(pfd)
            self.assertEqual(identity[1], inode)

    def test_prepared_mount_requires_exact_launcher_and_mode(self):
        options = dict(verify_target_identity=False, mounted_owner_uid=1001)
        self.pin(1001, **options)
        for owner in (0, 1002):
            with self.assertRaises(ValueError):
                self.pin(owner, **options)
        for mode in (0o777, 0o775, 0o4755, 0o700):
            self.target.chmod(mode)
            with self.assertRaises(ValueError):
                self.pin(1001, **options)

    def test_default_and_underlying_mountpoint_still_require_root(self):
        self.pin(0)
        with self.assertRaises(ValueError):
            self.pin(1001)
        with self.assertRaises(ValueError):
            self.pin(1001, verify_target_identity=False)
        with self.assertRaises(ValueError):
            self.pin(1001, mounted_owner_uid=1001)
        for uid in (0, -1, True, "1001"):
            with self.assertRaises(ValueError):
                self.pin(1001, verify_target_identity=False, mounted_owner_uid=uid)
