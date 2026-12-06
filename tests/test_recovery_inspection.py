"""Tests for the read-only schema-v8 recovery inspection actor."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import ext4_workspace_helper as helper
from scripts import recovery_inspection
from scripts import systemd_lease
from scripts.candidate_scope import candidate_scope_unit


class RecoveryInspectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(mode=0o700)
        self.image = self.root / "run.img"
        self.image.write_bytes(b"fixture")
        self.run_id = "recovery-run"
        self.token = "b" * 64
        workspace_stat = self.workspace.stat()
        image_parent_stat = self.root.stat()
        image_stat = self.image.stat()
        self.workspace_identity = {
            "path": str(self.workspace),
            "parent_device": image_parent_stat.st_dev,
            "parent_inode": image_parent_stat.st_ino,
            "target_device": workspace_stat.st_dev,
            "target_inode": workspace_stat.st_ino,
        }
        self.image_identity = {
            "path": str(self.image),
            "parent_device": image_parent_stat.st_dev,
            "parent_inode": image_parent_stat.st_ino,
            "device": image_stat.st_dev,
            "inode": image_stat.st_ino,
            "size": 64 * 1024 * 1024,
            "byte_limit": 64 * 1024 * 1024,
            "inode_limit": 1024,
        }
        self.loop_identity = {
            "path": "/dev/loop7",
            "major": 7,
            "minor": 7,
            "backing_device": image_stat.st_dev,
            "backing_inode": image_stat.st_ino,
            "offset": 0,
            "size_limit": 64 * 1024 * 1024,
        }
        self.lease = systemd_lease.systemd_lease_identity(self.run_id, self.token)
        self._create_recovery_journal()

    def tearDown(self):
        self.temp.cleanup()

    def _create_recovery_journal(self):
        record = {
            "schema_version": 8,
            "run_id": self.run_id,
            "run_token": self.token,
            "created_at": "2026-12-06T00:00:00+00:00",
            "state": "image_create_intent",
            "revision": 0,
            "identity": {
                "workspace": self.workspace_identity,
                "image": {
                    **self.image_identity,
                    "device": None,
                    "inode": None,
                    "size": None,
                },
                "loop": None,
                "mount_history": [],
                "current_mount": None,
                "lease": None,
                "snapshot": None,
                "displaced": None,
                "candidate": None,
            },
        }
        helper.write_journal(self.state_dir, self.run_id, record)
        helper.transition_journal(
            self.state_dir, self.run_id, "image_create_intent", "image_created",
            {"image": {
                "device": self.image_identity["device"],
                "inode": self.image_identity["inode"],
                "size": self.image_identity["size"],
            }},
        )
        helper.transition_journal(
            self.state_dir, self.run_id, "image_created", "filesystem_format_intent"
        )
        helper.transition_journal(
            self.state_dir, self.run_id, "filesystem_format_intent", "filesystem_formatted"
        )
        helper.transition_journal(
            self.state_dir, self.run_id, "filesystem_formatted", "loop_attach_intent"
        )
        helper.transition_journal(
            self.state_dir, self.run_id, "loop_attach_intent", "loop_attached",
            {"loop": self.loop_identity},
        )
        helper.transition_journal(
            self.state_dir, self.run_id, "loop_attached", "mount_intent"
        )
        mount = {
            "mount_id": "44",
            "target": str(self.workspace),
            "filesystem": "ext4",
            "source": self.loop_identity["path"],
            "major": self.loop_identity["major"],
            "minor": self.loop_identity["minor"],
            "mount_namespace_device": 1,
            "mount_namespace_inode": 2,
        }
        helper.record_initial_mount(self.state_dir, self.run_id, mount)
        helper.transition_journal(
            self.state_dir, self.run_id, "mounted", "lease_arm_intent",
            {"lease": self.lease},
        )
        helper.transition_journal(
            self.state_dir, self.run_id, "lease_arm_intent", "lease_armed"
        )
        helper.transition_journal(
            self.state_dir, self.run_id, "lease_armed", "watchdog_expiry_intent"
        )
        helper.transition_journal(
            self.state_dir, self.run_id, "watchdog_expiry_intent", "watchdog_unmount_intent"
        )
        with helper.lifecycle_session(self.state_dir, self.run_id) as session:
            session.record_verified_unmount(
                "watchdog_unmount_intent", "watchdog_unmounted"
            )
            session.transition("watchdog_unmounted", "watchdog_lease_stop_intent")
            session.transition("watchdog_lease_stop_intent", "watchdog_lease_stopped")
            session.transition("watchdog_lease_stopped", "recovery_required")

    def dependencies(self, **overrides):
        class FakeLoop:
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

        loop = FakeLoop()
        values = {
            "workspace_verifier": lambda path, expected: expected,
            "image_verifier": lambda path, expected: None,
            "loop_opener": lambda journal: loop,
            "loop_verifier": lambda attachment, expected: self.loop_identity,
            "mount_absence_verifier": lambda path, device, inode: {
                "mount_namespace_device": device,
                "mount_namespace_inode": inode,
            },
            "lease_verifier": lambda lease, run_id, token, runner: {
                "stopped": True,
                "pending_jobs": [],
            },
            "candidate_inspector": mock.Mock(),
        }
        values.update(overrides)
        return values, loop

    def test_inspection_requires_all_observations_and_advances_only_journal(self):
        dependencies, loop = self.dependencies()
        result = recovery_inspection.inspect_recovery_workspace(
            self.state_dir, self.run_id, **dependencies
        )
        self.assertEqual(result["state"], "recovery_inspected")
        self.assertFalse(result["remount_authorized"])
        self.assertTrue(loop.closed)
        journal = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal["state"], "recovery_inspected")
        self.assertIsNone(journal["identity"]["current_mount"])
        self.assertEqual(len(journal["identity"]["mount_history"]), 1)

    def test_failed_mount_absence_keeps_non_success_inspection_intent(self):
        dependencies, loop = self.dependencies(
            mount_absence_verifier=mock.Mock(
                side_effect=ValueError("unexpected mount at workspace target")
            )
        )
        with self.assertRaisesRegex(ValueError, "unexpected mount"):
            recovery_inspection.inspect_recovery_workspace(
                self.state_dir, self.run_id, **dependencies
            )
        self.assertTrue(loop.closed)
        self.assertEqual(
            helper.read_journal(self.state_dir, self.run_id)["state"],
            "recovery_inspection_intent",
        )

    def test_active_candidate_scope_is_rejected(self):
        candidate = {
            "scope_unit": candidate_scope_unit(self.run_id, self.token),
            "argv_sha256": "a" * 64,
            "adapter_id": "test-adapter",
            "launch_intent_revision": 1,
        }
        journal = helper.read_journal(self.state_dir, self.run_id)
        journal["identity"]["candidate"] = candidate
        # The candidate identity is normally persisted during the candidate
        # lifecycle. Replace the validated journal atomically for this fixture.
        with helper.lifecycle_session(self.state_dir, self.run_id) as session:
            current = session.read()
            current["identity"]["candidate"] = candidate
            helper._validate_journal(current)
            helper._write_journal_locked(session._dir_fd, self.run_id, current)
        dependencies, _ = self.dependencies(
            candidate_inspector=lambda *args, **kwargs: {
                "active_state": "active",
                "sub_state": "running",
                "populated": True,
            }
        )
        with self.assertRaisesRegex(ValueError, "not proven quiescent"):
            recovery_inspection.inspect_recovery_workspace(
                self.state_dir, self.run_id, **dependencies
            )
        self.assertEqual(
            helper.read_journal(self.state_dir, self.run_id)["state"],
            "recovery_inspection_intent",
        )


if __name__ == "__main__":
    unittest.main()
