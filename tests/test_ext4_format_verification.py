"""Tests for pinned ext4 filesystem metadata verification."""

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from scripts import ext4_workspace_helper as helper


class Ext4FilesystemVerificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.image = self.root / "workspace.img"
        with self.image.open("wb") as stream:
            stream.truncate(64 * 1024 * 1024)
        self.identity = helper.image_identity(self.image)

    def tearDown(self):
        self.temp.cleanup()

    def runner_for(self, filesystem="ext4", inode_count=4096, reserved_blocks=0):
        details = (
            "Block count: 65536\n"
            "Block size: 1024\n"
            f"Inode count: {inode_count}\n"
            f"Reserved block count: {reserved_blocks}\n"
        )
        calls = []

        def runner(command, check, text, capture_output, pass_fds):
            calls.append((command, pass_fds))
            self.assertTrue(command[-1].startswith("/proc/self/fd/"))
            self.assertEqual(len(pass_fds), 1)
            os.fstat(pass_fds[0])
            output = filesystem + "\n" if command[0].endswith("blkid") else details
            return SimpleNamespace(stdout=output)

        return runner, calls

    def test_verifies_ext4_inode_ceiling_and_zero_reserved_blocks_on_pinned_fd(self):
        runner, calls = self.runner_for()
        with mock.patch.object(helper, "_require_root"):
            result = helper.verify_formatted_image(
                self.image, self.identity, 4096, runner=runner
            )

        self.assertEqual(result["filesystem"], "ext4")
        self.assertEqual(result["image_bytes"], 64 * 1024 * 1024)
        self.assertEqual(result["filesystem_bytes"], 65536 * 1024)
        self.assertEqual(result["inode_count"], 4096)
        self.assertEqual(result["reserved_blocks"], 0)
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0][0][0].endswith("blkid"))
        self.assertTrue(calls[1][0][0].endswith("tune2fs"))

    def test_rejects_non_ext4_image_before_reading_tune2fs_metadata(self):
        runner, calls = self.runner_for(filesystem="ext3")
        with mock.patch.object(helper, "_require_root"):
            with self.assertRaisesRegex(ValueError, "does not contain an ext4"):
                helper.verify_formatted_image(
                    self.image, self.identity, 4096, runner=runner
                )
        self.assertEqual(len(calls), 1)

    def test_rejects_wrong_inode_count_and_reserved_blocks(self):
        for inode_count, reserved in ((2048, 0), (4096, 1)):
            with self.subTest(inode_count=inode_count, reserved=reserved):
                runner, _ = self.runner_for(
                    inode_count=inode_count, reserved_blocks=reserved
                )
                with mock.patch.object(helper, "_require_root"):
                    with self.assertRaises(ValueError):
                        helper.verify_formatted_image(
                            self.image, self.identity, 4096, runner=runner
                        )

    def test_rejects_malformed_or_oversized_ext4_metadata(self):
        for details in (
            "Block count: 65536\nBlock size: 1024\nInode count: 4096\n",
            "Block count: 999999999\nBlock size: 4096\nInode count: 4096\nReserved block count: 0\n",
        ):
            def runner(command, check, text, capture_output, pass_fds):
                output = "ext4\n" if command[0].endswith("blkid") else details
                return SimpleNamespace(stdout=output)
            with self.subTest(details=details), mock.patch.object(helper, "_require_root"):
                with self.assertRaises(ValueError):
                    helper.verify_formatted_image(
                        self.image, self.identity, 4096, runner=runner
                    )

    def test_rejects_image_identity_mismatch_before_running_inspection_tools(self):
        runner, calls = self.runner_for()
        wrong_identity = {**self.identity, "inode": self.identity["inode"] + 1}
        with mock.patch.object(helper, "_require_root"):
            with self.assertRaisesRegex(ValueError, "identity changed"):
                helper.verify_formatted_image(
                    self.image, wrong_identity, 4096, runner=runner
                )
        self.assertEqual(calls, [])

    def test_rejects_invalid_inode_limits_before_opening_image(self):
        for invalid in (True, 0, 127, 1_000_001, "4096"):
            with self.subTest(invalid=invalid), mock.patch.object(helper, "_require_root"):
                with self.assertRaisesRegex(ValueError, "inode limit"):
                    helper.verify_formatted_image(
                        self.image, self.identity, invalid, runner=self.runner_for()[0]
                    )


if __name__ == "__main__":
    unittest.main()
