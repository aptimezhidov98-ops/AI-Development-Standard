"""Tests for atomic schema-v8 recovery workspace restore/publication."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from scripts import (
    ext4_workspace_helper as helper,
    recovery_freeze_snapshot,
    recovery_restore_publish as actor,
    systemd_lease,
    workspace_snapshot,
)


class FakeSession:
    def __init__(self, journal, events):
        self.journal = journal
        self.events = events

    def read(self):
        return json.loads(json.dumps(self.journal))

    def transition(self, expected, new, identity_updates=None):
        if self.journal["state"] != expected:
            raise ValueError("unexpected test journal state")
        self.events.append(("transition", expected, new))
        self.journal["state"] = new
        self.journal["revision"] += 1
        if identity_updates:
            self.journal["identity"].update(identity_updates)
        return self.read()


class RecoveryRestorePublishTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(mode=0o700)
        self.image = self.root / "workspace.img"
        self.image.write_bytes(b"backing-image-must-remain")
        self.source = self.root / "source-tree"
        self.source.mkdir()
        (self.source / "answer.txt").write_text("recovered-data", encoding="utf-8")
        (self.source / "nested").mkdir()
        (self.source / "nested" / "value.txt").write_text("42", encoding="utf-8")
        self.run_id = "recovery-publish-run"
        self.token = "f" * 64
        self.snapshot_path = recovery_freeze_snapshot._snapshot_path(
            str(self.workspace), self.run_id
        )
        self.manifest = workspace_snapshot.inventory_tree(self.source)
        workspace_snapshot.create_verified_snapshot(self.source, self.snapshot_path)
        state_fd = os.open(self.state_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            recovery_freeze_snapshot._publish_manifest(
                state_fd,
                recovery_freeze_snapshot._manifest_name(self.run_id),
                self.run_id,
                self.token,
                self.snapshot_path,
                self.manifest,
            )
        finally:
            os.close(state_fd)
        parent = self.root.stat()
        workspace_target = self.workspace.stat()
        image = self.image.stat()
        snapshot = self.snapshot_path.stat()
        self.loop = {
            "path": "/dev/loop19", "major": 7, "minor": 19,
            "backing_device": image.st_dev, "backing_inode": image.st_ino,
            "offset": 0, "size_limit": image.st_size,
        }
        self.lease = systemd_lease.systemd_lease_identity(self.run_id, self.token)
        self.journal = {
            "schema_version": 8, "run_id": self.run_id, "run_token": self.token,
            "state": "loop_detached", "revision": 50,
            "identity": {
                "workspace": {
                    "path": str(self.workspace), "parent_device": parent.st_dev,
                    "parent_inode": parent.st_ino,
                    "target_device": workspace_target.st_dev,
                    "target_inode": workspace_target.st_ino,
                },
                "image": {
                    "path": str(self.image), "parent_device": parent.st_dev,
                    "parent_inode": parent.st_ino, "device": image.st_dev,
                    "inode": image.st_ino, "size": image.st_size,
                },
                "loop": self.loop, "mount_history": [{
                    "generation": 1, "mount_id": "222",
                    "mount_namespace_device": 10, "mount_namespace_inode": 20,
                    "observed_revision": 30, "target": str(self.workspace),
                    "filesystem": "ext4", "source": self.loop["path"],
                    "major": 7, "minor": 19,
                }],
                "current_mount": None, "lease": self.lease,
                "snapshot": {
                    "path": str(self.snapshot_path), "device": snapshot.st_dev,
                    "inode": snapshot.st_ino,
                },
                "displaced": None, "candidate": None,
            },
        }
        self.events = []
        self.session = FakeSession(self.journal, self.events)

    def tearDown(self):
        self.temp.cleanup()

    def dependencies(self, **overrides):
        @contextmanager
        def ownership_lock(path):
            self.events.append("ownership-enter")
            fd = os.open(self.state_dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                yield fd
            finally:
                os.close(fd)
                self.events.append("ownership-exit")

        @contextmanager
        def lifecycle_session(path, run_id):
            self.events.append("lifecycle-enter")
            try:
                yield self.session
            finally:
                self.events.append("lifecycle-exit")

        values = {
            "image_verifier": lambda *args: self.events.append("image-verified"),
            "detached_verifier": lambda loop: {
                "path": loop["path"], "major": loop["major"],
                "minor": loop["minor"], "detached": True,
            },
            "mount_absence_verifier": lambda *args: self.events.append("mount-absent"),
            "lease_verifier": lambda *args, **kwargs: {
                "stopped": True, "pending_jobs": [],
            },
            "candidate_inspector": mock.Mock(),
            "snapshot_verifier": workspace_snapshot.verify_snapshot,
        }
        values.update(overrides)
        patchers = (
            mock.patch.object(helper, "workspace_ownership_lock", ownership_lock),
            mock.patch.object(helper, "lifecycle_session", lifecycle_session),
            mock.patch.object(helper, "assert_workspace_unowned"),
        )
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        return values

    def run_actor(self, **overrides):
        return actor.restore_and_publish_recovery_workspace(
            self.state_dir, self.run_id, **self.dependencies(**overrides)
        )

    def displace_original_for_retry(self):
        displaced = actor._displaced_path(str(self.workspace), self.run_id)
        os.rename(self.workspace, displaced)
        info = displaced.stat()
        self.journal["identity"]["displaced"] = {
            "path": str(displaced), "device": info.st_dev, "inode": info.st_ino,
        }
        return displaced

    def test_atomic_displacement_and_publication_preserves_image(self):
        result = self.run_actor()
        self.assertEqual(result["state"], "workspace_restored")
        self.assertEqual((self.workspace / "answer.txt").read_text(encoding="utf-8"), "recovered-data")
        self.assertEqual((self.workspace / "nested" / "value.txt").read_text(encoding="utf-8"), "42")
        displaced = actor._displaced_path(str(self.workspace), self.run_id)
        self.assertTrue(displaced.is_dir())
        self.assertEqual(list(displaced.iterdir()), [])
        self.assertFalse(self.snapshot_path.exists())
        self.assertTrue(self.image.exists())
        self.assertEqual(self.session.journal["state"], "workspace_restored")
        self.assertEqual(
            [event for event in self.events if isinstance(event, tuple)],
            [
                ("transition", "loop_detached", "restore_displace_intent"),
                ("transition", "restore_displace_intent", "workspace_displaced"),
                ("transition", "workspace_displaced", "restore_publish_intent"),
                ("transition", "restore_publish_intent", "workspace_restored"),
            ],
        )
        self.assertLess(self.events.index("ownership-enter"), self.events.index("lifecycle-enter"))

    def test_retry_reconciles_displacement_completed_before_journal_confirmation(self):
        displaced = actor._displaced_path(str(self.workspace), self.run_id)
        original = self.workspace.stat()
        self.journal["state"] = "restore_displace_intent"
        self.journal["identity"]["displaced"] = {
            "path": str(displaced), "device": original.st_dev, "inode": original.st_ino,
        }
        os.rename(self.workspace, displaced)
        result = self.run_actor()
        self.assertEqual(result["state"], "workspace_restored")
        self.assertTrue((self.workspace / "answer.txt").exists())
        self.assertEqual(self.session.journal["state"], "workspace_restored")

    def test_retry_reconciles_publication_completed_before_journal_confirmation(self):
        displaced = self.displace_original_for_retry()
        self.journal["state"] = "restore_publish_intent"
        os.rename(self.snapshot_path, self.workspace)
        result = self.run_actor()
        self.assertEqual(result["state"], "workspace_restored")
        self.assertTrue((self.workspace / "answer.txt").exists())
        self.assertTrue(displaced.is_dir())

    def test_displacement_fsync_failure_leaves_intent_and_retry_completes(self):
        calls = 0

        def fail_first_fsync(fd):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError("parent fsync interrupted")
            return os.fsync(fd)

        with self.assertRaisesRegex(OSError, "parent fsync interrupted"):
            self.run_actor(fsync_fn=fail_first_fsync)
        self.assertEqual(self.session.journal["state"], "restore_displace_intent")
        displaced = actor._displaced_path(str(self.workspace), self.run_id)
        self.assertTrue(displaced.is_dir())
        self.assertFalse(self.workspace.exists())

        result = self.run_actor()
        self.assertEqual(result["state"], "workspace_restored")

    def test_publication_fsync_failure_leaves_intent_and_retry_completes(self):
        calls = 0

        def fail_second_fsync(fd):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("publish parent fsync interrupted")
            return os.fsync(fd)

        with self.assertRaisesRegex(OSError, "publish parent fsync interrupted"):
            self.run_actor(fsync_fn=fail_second_fsync)
        self.assertEqual(self.session.journal["state"], "restore_publish_intent")
        self.assertTrue(self.workspace.is_dir())
        self.assertFalse(self.snapshot_path.exists())

        result = self.run_actor()
        self.assertEqual(result["state"], "workspace_restored")

    def test_displaced_path_without_durable_intent_is_not_adopted(self):
        displaced = actor._displaced_path(str(self.workspace), self.run_id)
        os.rename(self.workspace, displaced)
        with self.assertRaisesRegex(ValueError, "ambiguous path arrangement"):
            self.run_actor()
        self.assertTrue(displaced.is_dir())
        self.assertEqual(self.session.journal["state"], "loop_detached")

    def test_mount_presence_blocks_before_any_rename(self):
        with self.assertRaisesRegex(ValueError, "mount still present"):
            self.run_actor(
                mount_absence_verifier=mock.Mock(
                    side_effect=ValueError("mount still present")
                )
            )
        self.assertTrue(self.workspace.is_dir())
        self.assertTrue(self.snapshot_path.is_dir())
        self.assertEqual(self.session.journal["state"], "loop_detached")

    def test_existing_displaced_path_blocks_without_overwrite(self):
        displaced = actor._displaced_path(str(self.workspace), self.run_id)
        displaced.mkdir()
        (displaced / "foreign.txt").write_text("do not overwrite", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "ambiguous path arrangement"):
            self.run_actor()
        self.assertTrue((displaced / "foreign.txt").exists())
        self.assertTrue(self.workspace.is_dir())
        self.assertEqual(self.session.journal["state"], "loop_detached")

    def test_nonempty_original_mountpoint_blocks_displacement(self):
        (self.workspace / "unexpected.txt").write_text("foreign", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "not empty"):
            self.run_actor()
        self.assertTrue((self.workspace / "unexpected.txt").exists())
        self.assertEqual(self.session.journal["state"], "loop_detached")

    def test_snapshot_identity_mismatch_blocks_before_any_rename(self):
        self.journal["identity"]["snapshot"]["inode"] += 1
        with self.assertRaisesRegex(ValueError, "identity changed"):
            self.run_actor()
        self.assertTrue(self.workspace.is_dir())
        self.assertTrue(self.snapshot_path.is_dir())
        self.assertEqual(self.session.journal["state"], "loop_detached")

    def test_active_watchdog_blocks_before_any_rename(self):
        with self.assertRaisesRegex(ValueError, "watchdog lease is not proven quiescent"):
            self.run_actor(lease_verifier=lambda *args, **kwargs: {
                "stopped": False, "pending_jobs": [],
            })
        self.assertTrue(self.workspace.is_dir())
        self.assertEqual(self.session.journal["state"], "loop_detached")

    def test_populated_candidate_scope_blocks_before_any_rename(self):
        self.journal["identity"]["candidate"] = {"unit": "run-bound-candidate.scope"}
        with self.assertRaisesRegex(ValueError, "candidate process scope is not proven quiescent"):
            self.run_actor(candidate_inspector=lambda *args, **kwargs: {
                "active_state": "active", "sub_state": "running", "populated": True,
            })
        self.assertTrue(self.workspace.is_dir())
        self.assertEqual(self.session.journal["state"], "loop_detached")

    def test_workspace_restored_retry_is_read_only_and_idempotent(self):
        self.run_actor()
        before = self.session.journal["revision"]
        result = self.run_actor()
        self.assertTrue(result["reconciled"])
        self.assertEqual(result["state"], "workspace_restored")
        self.assertEqual(self.session.journal["revision"], before)
        self.assertTrue(self.image.exists())


if __name__ == "__main__":
    unittest.main()
