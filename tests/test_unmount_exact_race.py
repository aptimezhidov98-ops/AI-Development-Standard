"""Regression tests for exact-generation unmount race boundaries."""

from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from scripts import ext4_workspace_helper as helper


class ExactGenerationUnmountRaceTests(unittest.TestCase):
    def test_mount_replacement_after_root_fd_close_is_not_unmounted(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = root / "workspace"
            target.mkdir()
            mountinfo = root / "mountinfo"

            def record(mount_id):
                return (
                    f"{mount_id} 25 7:17 / {target} rw,relatime "
                    f"- ext4 /dev/loop17 rw\\n"
                )

            mountinfo.write_text(record("101"), encoding="utf-8")
            expected = {
                "mount_id": "101",
                "target": str(target),
                "filesystem": "ext4",
                "source": "/dev/loop17",
                "major": 7,
                "minor": 17,
            }
            journal_record = {
                "mount": expected,
                "workspace": {"path": str(target)},
            }
            unmount = mock.Mock(return_value=0)

            def close_descriptor(fd):
                if fd == 102:
                    # Simulate another privileged actor replacing the mount
                    # after the mounted-root fd is released but before umount2.
                    mountinfo.write_text(record("202"), encoding="utf-8")

            with (
                mock.patch.object(helper, "_require_root"),
                mock.patch.object(
                    helper, "_open_workspace_target",
                    return_value=(100, 102, (8, 9)),
                ),
                mock.patch.object(
                    helper.os, "stat",
                    return_value=SimpleNamespace(st_dev=8, st_ino=9),
                ),
                mock.patch.object(helper.os, "close", side_effect=close_descriptor),
            ):
                with self.assertRaisesRegex(
                    ValueError, "mount identity is missing, ambiguous, or changed"
                ):
                    helper.unmount_exact(
                        target, journal_record, mountinfo_path=mountinfo,
                        umount_fn=unmount,
                    )

            unmount.assert_not_called()
            self.assertIn("202 ", mountinfo.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
