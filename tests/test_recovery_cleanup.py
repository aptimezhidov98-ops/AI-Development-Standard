"""Tests for fail-closed recovery artifact cleanup."""

from contextlib import contextmanager
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from scripts import (
    ext4_workspace_helper as helper,
    recovery_cleanup as actor,
    recovery_freeze_snapshot,
    recovery_restore_publish,
    mount_namespace_witness,
    systemd_lease,
    workspace_snapshot,
)


class FakeSession:
    def __init__(self, journal):
        self.journal = journal

    def read(self):
        import json
        return json.loads(json.dumps(self.journal))

    def transition(self, expected, new, identity_updates=None):
        if self.journal["state"] != expected:
            raise ValueError("unexpected cleanup journal state")
        self.journal["state"] = new
        self.journal["revision"] += 1
        if identity_updates:
            self.journal["identity"].update(identity_updates)
        return self.read()


class RecoveryCleanupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state_dir = self.root / "state"
        self.workspace_parent = self.root / "workspaces"
        self.image_parent = self.root / "images"
        for path in (self.state_dir, self.workspace_parent, self.image_parent):
            path.mkdir(mode=0o700)

        self.run_id = "cleanup-run-1"
        self.token = "a" * 64
        self.workspace = self.workspace_parent / self.run_id
        self.workspace.mkdir(mode=0o700)
        (self.workspace / "restored.txt").write_text(
            "verified recovered payload", encoding="utf-8"
        )
        self.displaced = recovery_restore_publish._displaced_path(
            str(self.workspace), self.run_id
        )
        self.displaced.mkdir(mode=0o700)
        self.image = self.image_parent / f"{self.run_id}.img"
        self.image.write_bytes(b"backing-image-to-remove")
        self.image.chmod(0o600)
        self.snapshot_path = recovery_freeze_snapshot._snapshot_path(
            str(self.workspace), self.run_id
        )
        self.manifest = workspace_snapshot.inventory_tree(self.workspace)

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

        workspace_parent = self.workspace_parent.stat()
        image_parent = self.image_parent.stat()
        workspace_info = self.workspace.stat()
        displaced_info = self.displaced.stat()
        image_info = self.image.stat()
        self.loop = {
            "path": "/dev/loop19", "major": 7, "minor": 19,
            "backing_device": image_info.st_dev,
            "backing_inode": image_info.st_ino,
            "offset": 0, "size_limit": image_info.st_size,
        }
        self.lease = systemd_lease.systemd_lease_identity(
            self.run_id, self.token
        )
        self.journal = {
            "schema_version": 8, "run_id": self.run_id,
            "run_token": self.token, "created_at": "2026-12-07T00:00:00+00:00",
            "state": "workspace_restored",
            "revision": 80,
            "identity": {
                "workspace": {
                    "path": str(self.workspace),
                    "parent_device": workspace_parent.st_dev,
                    "parent_inode": workspace_parent.st_ino,
                    "target_device": displaced_info.st_dev,
                    "target_inode": displaced_info.st_ino,
                },
                "image": {
                    "path": str(self.image),
                    "parent_device": image_parent.st_dev,
                    "parent_inode": image_parent.st_ino,
                    "device": image_info.st_dev, "inode": image_info.st_ino,
                    "size": image_info.st_size,
                    "byte_limit": image_info.st_size, "inode_limit": 1024,
                },
                "loop": self.loop,
                "mount_history": [{
                    "generation": 1, "mount_id": "222",
                    "mount_namespace_device": 10, "mount_namespace_inode": 20,
                    "observed_revision": 30, "target": str(self.workspace),
                    "filesystem": "ext4", "source": self.loop["path"],
                    "major": 7, "minor": 19,
                }],
                "current_mount": None, "lease": self.lease,
                "snapshot": {
                    "path": str(self.snapshot_path),
                    "device": workspace_info.st_dev, "inode": workspace_info.st_ino,
                },
                "displaced": {
                    "path": str(self.displaced),
                    "device": displaced_info.st_dev, "inode": displaced_info.st_ino,
                },
                "candidate": None,
            },
        }
        # Publish the original pre-mount witness for generation one. Its
        # journal boundary is revision 29; generation one is observed at 30.
        pre_mount = dict(self.journal)
        pre_mount["state"] = "loop_attached"
        pre_mount["revision"] = 28
        pre_identity = dict(self.journal["identity"])
        pre_identity.update({
            "mount_history": [], "current_mount": None, "lease": None,
            "snapshot": None, "displaced": None,
        })
        pre_mount["identity"] = pre_identity
        state_fd = os.open(self.state_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            mount_namespace_witness.publish_witness_at(
                state_fd, pre_mount, {"device": 10, "inode": 20}
            )
        finally:
            os.close(state_fd)
        self.witness_path = self.state_dir / mount_namespace_witness.witness_name(self.run_id)
        self.session = FakeSession(self.journal)

    def tearDown(self):
        self.temp.cleanup()

    def dependencies(self, **overrides):
        @contextmanager
        def ownership_lock(path):
            fd = os.open(self.state_dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                yield fd
            finally:
                os.close(fd)

        @contextmanager
        def lifecycle_session(path, run_id):
            yield self.session

        values = {
            "detached_verifier": lambda loop: {"detached": True},
            "mount_absence_verifier": lambda *args: {},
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
        return actor.cleanup_recovery_artifacts(
            self.state_dir, self.run_id, **self.dependencies(**overrides)
        )

    def test_cleanup_removes_only_run_bound_artifacts_and_preserves_workspace(self):
        result = self.run_actor()
        self.assertEqual(result["state"], "complete")
        self.assertEqual(self.session.journal["state"], "complete")
        self.assertTrue((self.workspace / "restored.txt").is_file())
        self.assertFalse(self.displaced.exists())
        self.assertFalse(self.image.exists())
        self.assertFalse(
            (self.state_dir / recovery_freeze_snapshot._manifest_name(self.run_id)).exists()
        )
        self.assertFalse(self.witness_path.exists())

    def test_generation_one_witness_is_validated_and_removed_after_manifest(self):
        history = self.session.journal["identity"]["mount_history"]
        history.append({
            **history[0],
            "generation": 2,
            "mount_id": "223",
            "mount_namespace_device": 11,
            "mount_namespace_inode": 21,
            "observed_revision": 40,
        })
        absence = mock.Mock(return_value={})
        unlink_order = []
        manifest_name = recovery_freeze_snapshot._manifest_name(self.run_id)
        witness_name = mount_namespace_witness.witness_name(self.run_id)

        def unlink(name, *, dir_fd):
            if name == witness_name:
                self.assertFalse((self.state_dir / manifest_name).exists())
            unlink_order.append(name)
            os.unlink(name, dir_fd=dir_fd)

        result = self.run_actor(
            mount_absence_verifier=absence,
            unlink_fn=unlink,
        )

        self.assertEqual(result["state"], "complete")
        absence.assert_called_once_with(self.workspace, 11, 21)
        self.assertEqual(unlink_order[-1], witness_name)
        self.assertFalse(self.witness_path.exists())

    def test_generation_one_witness_mismatch_blocks_cleanup_before_intent(self):
        self.session.journal["identity"]["mount_history"][0]["mount_namespace_inode"] = 99
        with self.assertRaisesRegex(ValueError, "witness|namespace"):
            self.run_actor()
        self.assertEqual(self.session.journal["state"], "workspace_restored")
        self.assertTrue(self.displaced.is_dir())
        self.assertTrue(self.image.is_file())
        self.assertTrue(self.witness_path.is_file())

    def test_missing_witness_blocks_cleanup_before_intent(self):
        self.witness_path.unlink()
        with self.assertRaisesRegex(ValueError, "witness"):
            self.run_actor()
        self.assertEqual(self.session.journal["state"], "workspace_restored")
        self.assertTrue(self.displaced.is_dir())
        self.assertTrue(self.image.is_file())

    def test_missing_witness_with_remaining_cleanup_artifacts_fails_closed(self):
        self.session.journal["state"] = "cleanup_intent"
        self.witness_path.unlink()
        with self.assertRaisesRegex(ValueError, "witness"):
            self.run_actor()
        self.assertEqual(self.session.journal["state"], "cleanup_intent")
        self.assertTrue(self.displaced.is_dir())
        self.assertTrue(self.image.is_file())

    def test_cleanup_intent_is_durable_before_first_removal(self):
        def stop_before_rmdir(name, *, dir_fd):
            self.assertEqual(self.session.journal["state"], "cleanup_intent")
            raise RuntimeError("injected stop before first destructive operation")

        with self.assertRaisesRegex(RuntimeError, "injected stop"):
            self.run_actor(rmdir_fn=stop_before_rmdir)
        self.assertEqual(self.session.journal["state"], "cleanup_intent")
        self.assertTrue(self.displaced.is_dir())
        self.assertTrue(self.image.is_file())

    def test_retry_after_displaced_directory_removal(self):
        def remove_then_stop(name, *, dir_fd):
            os.rmdir(name, dir_fd=dir_fd)
            raise RuntimeError("crash after displaced removal")

        with self.assertRaisesRegex(RuntimeError, "crash after"):
            self.run_actor(rmdir_fn=remove_then_stop)
        self.assertEqual(self.session.journal["state"], "cleanup_intent")
        self.assertFalse(self.displaced.exists())
        self.assertTrue(self.image.exists())
        self.assertEqual(self.run_actor()["state"], "complete")

    def test_retry_after_image_unlink_keeps_manifest_for_workspace_verification(self):
        def unlink_image_then_stop(name, *, dir_fd):
            os.unlink(name, dir_fd=dir_fd)
            if name == self.image.name:
                raise RuntimeError("crash after image unlink")

        with self.assertRaisesRegex(RuntimeError, "crash after"):
            self.run_actor(unlink_fn=unlink_image_then_stop)
        self.assertEqual(self.session.journal["state"], "cleanup_intent")
        self.assertFalse(self.displaced.exists())
        self.assertFalse(self.image.exists())
        self.assertTrue(
            (self.state_dir / recovery_freeze_snapshot._manifest_name(self.run_id)).exists()
        )
        self.assertEqual(self.run_actor()["state"], "complete")

    def test_retry_after_manifest_unlink_reconciles_terminal_state(self):
        manifest_name = recovery_freeze_snapshot._manifest_name(self.run_id)

        def unlink_manifest_then_stop(name, *, dir_fd):
            os.unlink(name, dir_fd=dir_fd)
            if name == manifest_name:
                raise RuntimeError("crash after manifest unlink")

        with self.assertRaisesRegex(RuntimeError, "crash after"):
            self.run_actor(unlink_fn=unlink_manifest_then_stop)
        self.assertEqual(self.session.journal["state"], "cleanup_intent")
        self.assertFalse(self.displaced.exists())
        self.assertFalse(self.image.exists())
        self.assertFalse((self.state_dir / manifest_name).exists())
        self.assertEqual(self.run_actor()["state"], "complete")

    def test_foreign_displaced_directory_is_never_removed(self):
        self.displaced.rename(self.displaced.with_name(self.displaced.name + ".saved"))
        self.displaced.mkdir()
        (self.displaced / "foreign.txt").write_text("keep", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.run_actor()
        self.assertEqual(self.session.journal["state"], "workspace_restored")
        self.assertEqual((self.displaced / "foreign.txt").read_text(), "keep")
        self.assertTrue(self.image.exists())

    def test_changed_backing_image_is_never_unlinked(self):
        self.image.unlink()
        self.image.write_bytes(b"foreign replacement")
        self.image.chmod(0o600)
        with self.assertRaises(ValueError):
            self.run_actor()
        self.assertEqual(self.session.journal["state"], "workspace_restored")
        self.assertTrue(self.image.exists())
        self.assertTrue(self.displaced.exists())

    def test_active_watchdog_blocks_before_cleanup_intent(self):
        with self.assertRaises(ValueError):
            self.run_actor(lease_verifier=lambda *args, **kwargs: {
                "stopped": False, "pending_jobs": [],
            })
        self.assertEqual(self.session.journal["state"], "workspace_restored")
        self.assertTrue(self.displaced.exists())
        self.assertTrue(self.image.exists())

    def test_populated_candidate_scope_blocks_before_cleanup_intent(self):
        self.session.journal["identity"]["candidate"] = {
            "unit": "run-bound-candidate.scope",
        }
        with self.assertRaises(ValueError):
            self.run_actor(candidate_inspector=lambda *args, **kwargs: {
                "active_state": "active", "sub_state": "running",
                "populated": True,
            })
        self.assertEqual(self.session.journal["state"], "workspace_restored")
        self.assertTrue(self.displaced.exists())
        self.assertTrue(self.image.exists())


if __name__ == "__main__":
    unittest.main()
