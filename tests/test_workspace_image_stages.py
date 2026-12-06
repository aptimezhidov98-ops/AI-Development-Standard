"""Tests for intent-first sparse-image allocation and ext4 formatting primitives."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import ext4_workspace_helper as helper


class WorkspaceImageStageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.image = self.root / "workspace.img"
        self.byte_limit = 64 * 1024 * 1024
        self.inode_limit = 1024

    def tearDown(self):
        self.temp.cleanup()

    def test_sparse_image_allocation_publishes_exact_size_without_formatting(self):
        with mock.patch.object(helper, "_require_root"):
            identity = helper.create_sparse_image(self.image, self.byte_limit)

        info = self.image.stat()
        self.assertEqual(identity, {
            "device": info.st_dev,
            "inode": info.st_ino,
            "size": self.byte_limit,
        })
        self.assertEqual(info.st_size, self.byte_limit)
        self.assertTrue(self.image.is_file())

    def test_format_uses_only_the_pinned_image_inode_and_configured_inode_limit(self):
        with mock.patch.object(helper, "_require_root"):
            identity = helper.create_sparse_image(self.image, self.byte_limit)
        parent = self.image.parent.stat()
        expected = {
            **identity,
            "parent_device": parent.st_dev,
            "parent_inode": parent.st_ino,
        }
        observed = {}

        def fake_mkfs(command, check, text, capture_output, pass_fds):
            observed["command"] = command
            observed["pass_fds"] = pass_fds
            self.assertTrue(command[-1].startswith("/proc/self/fd/"))
            self.assertIn(int(command[-1].rsplit("/", 1)[1]), pass_fds)

        with mock.patch.object(helper, "_require_root"):
            formatted = helper.format_image(
                self.image, expected, self.inode_limit, runner=fake_mkfs
            )

        self.assertEqual(formatted, identity)
        self.assertEqual(observed["command"][observed["command"].index("-N") + 1], "1024")
        self.assertEqual(observed["command"][observed["command"].index("-m") + 1], "0")

    def test_format_failure_preserves_exact_image_for_intent_reconciliation(self):
        with mock.patch.object(helper, "_require_root"):
            identity = helper.create_sparse_image(self.image, self.byte_limit)
        parent = self.image.parent.stat()
        expected = {
            **identity,
            "parent_device": parent.st_dev,
            "parent_inode": parent.st_ino,
        }

        def fail_mkfs(*args, **kwargs):
            raise RuntimeError("mkfs interrupted")

        with mock.patch.object(helper, "_require_root"):
            with self.assertRaisesRegex(RuntimeError, "mkfs interrupted"):
                helper.format_image(
                    self.image, expected, self.inode_limit, runner=fail_mkfs
                )

        after = self.image.stat()
        self.assertEqual((after.st_dev, after.st_ino), (identity["device"], identity["inode"]))
        self.assertEqual(after.st_size, self.byte_limit)

    def test_format_rejects_replaced_parent_identity_before_invoking_mkfs(self):
        with mock.patch.object(helper, "_require_root"):
            identity = helper.create_sparse_image(self.image, self.byte_limit)
        expected = {
            **identity,
            "parent_device": self.image.parent.stat().st_dev,
            "parent_inode": self.image.parent.stat().st_ino + 1,
        }
        runner = mock.Mock()
        with mock.patch.object(helper, "_require_root"):
            with self.assertRaisesRegex(ValueError, "parent directory identity changed"):
                helper.format_image(self.image, expected, self.inode_limit, runner=runner)
        runner.assert_not_called()

    def test_sparse_image_refuses_existing_destination_without_replacing_it(self):
        self.image.write_bytes(b"preserve")
        before = self.image.read_bytes()
        with mock.patch.object(helper, "_require_root"):
            with self.assertRaisesRegex(ValueError, "destination must be absent"):
                helper.create_sparse_image(self.image, self.byte_limit)
        self.assertEqual(self.image.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
