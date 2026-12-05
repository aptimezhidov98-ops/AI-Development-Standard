"""Unit tests for the privileged ext4 workspace lifecycle helper."""

import os
import tempfile
import unittest
from pathlib import Path

try:
    from scripts import ext4_workspace_helper
except ImportError:
    ext4_workspace_helper = None


class Ext4WorkspaceHelperTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.image = self.root / "workspace.img"
        self.image.write_bytes(b"ext4-image-placeholder")
        self.image_stat = self.image.stat()
        self.token = "a" * 32

    def tearDown(self):
        self.temp.cleanup()

    def api(self):
        self.assertIsNotNone(
            ext4_workspace_helper,
            "scripts.ext4_workspace_helper must implement the ext4 lifecycle API",
        )
        return ext4_workspace_helper

    def state(self):
        return {
            "schema_version": 1,
            "run_token": self.token,
            "status": "LEASE_ARMED",
            "workspace": "/run/agent-benchmark/workspace-a",
            "workspace_parent_device": 10,
            "workspace_parent_inode": 20,
            "mountpoint_device": 30,
            "mountpoint_inode": 40,
            "image_path": str(self.image),
            "image_device": self.image_stat.st_dev,
            "image_inode": self.image_stat.st_ino,
            "image_bytes": 64 * 1024 * 1024,
            "inode_limit": 1024,
            "loop_device": "/dev/loop7",
            "mount_id": 42,
            "filesystem_type": "ext4",
            "filesystem_source": "/dev/loop7",
            "timer_unit": "agent-benchmark-ext4-" + self.token,
        }

    def test_mountinfo_parser_decodes_escaped_mountpoint_and_source(self):
        text = (
            "42 1 7:7 / /run/work\\040space rw,nosuid,nodev shared:1 "
            "- ext4 /dev/loop\\040device rw\n"
        )

        records = self.api().parse_mountinfo(text)

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["mount_id"], 42)
        self.assertEqual(records[0]["mountpoint"], "/run/work space")
        self.assertEqual(records[0]["filesystem_type"], "ext4")
        self.assertEqual(records[0]["source"], "/dev/loop device")

    def test_mountinfo_parser_rejects_malformed_records(self):
        with self.assertRaisesRegex(ValueError, "invalid mountinfo"):
            self.api().parse_mountinfo("not a mountinfo record\n")

    def test_state_validator_rejects_invalid_token_and_missing_mount_identity(self):
        api = self.api()
        state = self.state()
        api.validate_state(state)

        invalid_token = dict(state, run_token="../unsafe")
        with self.assertRaisesRegex(ValueError, "run token"):
            api.validate_state(invalid_token)

        missing_mount = dict(state)
        del missing_mount["mount_id"]
        with self.assertRaisesRegex(ValueError, "mount_id"):
            api.validate_state(missing_mount)

    def test_state_round_trip_is_atomic_and_uses_restrictive_permissions(self):
        api = self.api()
        state = self.state()

        api.write_state(self.state_dir, state, owner_uid=os.getuid())
        loaded = api.read_state(self.state_dir, owner_uid=os.getuid())

        self.assertEqual(loaded, state)
        self.assertEqual((self.state_dir / "state.json").stat().st_mode & 0o777, 0o600)
        self.assertFalse(any(path.name.endswith(".tmp") for path in self.state_dir.iterdir()))

    def test_state_reader_rejects_symlinked_journal(self):
        outside = self.root / "outside.json"
        outside.write_text("{}", encoding="utf-8")
        (self.state_dir / "state.json").symlink_to(outside)

        with self.assertRaisesRegex(ValueError, "unsafe state file"):
            self.api().read_state(self.state_dir, owner_uid=os.getuid())

    def test_run_lock_serializes_watchdog_and_finalizer(self):
        api = self.api()

        with api.run_lock(self.state_dir, owner_uid=os.getuid()):
            with self.assertRaisesRegex(RuntimeError, "already locked"):
                with api.run_lock(self.state_dir, owner_uid=os.getuid()):
                    self.fail("second lifecycle operation entered the shared lock")

    def test_mount_verification_binds_mount_id_source_type_and_backing_image(self):
        api = self.api()
        state = self.state()
        sys_root = self.root / "sys"
        backing = sys_root / "class/block/loop7/loop"
        backing.mkdir(parents=True)
        (backing / "backing_file").write_text(str(self.image), encoding="utf-8")
        mountinfo = (
            "42 1 7:7 / " + state["workspace"]
            + " rw,nosuid,nodev - ext4 /dev/loop7 rw\n"
        )

        record = api.verify_mount_identity(state, mountinfo, sys_root=sys_root)

        self.assertEqual(record["mount_id"], 42)
        self.assertEqual(record["source"], "/dev/loop7")

    def test_mount_verification_rejects_stale_mount_id(self):
        api = self.api()
        state = self.state()
        sys_root = self.root / "sys"
        backing = sys_root / "class/block/loop7/loop"
        backing.mkdir(parents=True)
        (backing / "backing_file").write_text(str(self.image), encoding="utf-8")
        mountinfo = (
            "99 1 7:7 / " + state["workspace"]
            + " rw,nosuid,nodev - ext4 /dev/loop7 rw\n"
        )

        with self.assertRaisesRegex(ValueError, "mount identity"):
            api.verify_mount_identity(state, mountinfo, sys_root=sys_root)

    def test_mount_verification_rejects_wrong_filesystem_or_duplicate_target(self):
        api = self.api()
        state = self.state()
        sys_root = self.root / "sys"
        backing = sys_root / "class/block/loop7/loop"
        backing.mkdir(parents=True)
        (backing / "backing_file").write_text(str(self.image), encoding="utf-8")
        wrong_type = (
            "42 1 7:7 / " + state["workspace"]
            + " rw - tmpfs tmpfs rw\n"
        )
        duplicate = (
            "42 1 7:7 / " + state["workspace"]
            + " rw - ext4 /dev/loop7 rw\n"
            + "43 1 7:7 / " + state["workspace"]
            + " rw - ext4 /dev/loop7 rw\n"
        )

        with self.assertRaisesRegex(ValueError, "mount identity"):
            api.verify_mount_identity(state, wrong_type, sys_root=sys_root)
        with self.assertRaisesRegex(ValueError, "ambiguous mount"):
            api.verify_mount_identity(state, duplicate, sys_root=sys_root)

    def test_mount_verification_rejects_replaced_backing_image_inode(self):
        api = self.api()
        state = self.state()
        replacement = self.root / "replacement.img"
        replacement.write_bytes(b"different image")
        sys_root = self.root / "sys"
        backing = sys_root / "class/block/loop7/loop"
        backing.mkdir(parents=True)
        (backing / "backing_file").write_text(str(replacement), encoding="utf-8")
        mountinfo = (
            "42 1 7:7 / " + state["workspace"]
            + " rw - ext4 /dev/loop7 rw\n"
        )

        with self.assertRaisesRegex(ValueError, "backing image"):
            api.verify_mount_identity(state, mountinfo, sys_root=sys_root)


if __name__ == "__main__":
    unittest.main()
