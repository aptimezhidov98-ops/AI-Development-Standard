"""Real process-death tests for schema-v8 recovery cleanup."""

import os
from pathlib import Path
import tempfile
import unittest

from scripts import (
    ext4_workspace_helper as helper,
    recovery_cleanup as actor,
    recovery_freeze_snapshot,
    recovery_restore_publish,
    mount_namespace_witness,
    systemd_lease,
    workspace_snapshot,
)


@unittest.skipUnless(hasattr(os, "fork"), "requires POSIX process semantics")
class RecoveryCleanupProcessCrashTests(unittest.TestCase):
    normal_finalization = False

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state_dir = self.root / "state"
        self.workspace_parent = self.root / "workspaces"
        self.image_parent = self.root / "images"
        for path in (self.state_dir, self.workspace_parent, self.image_parent):
            path.mkdir(mode=0o700)

        self.run_id = f"cleanup-crash-{os.getpid()}"
        self.token = "b" * 64
        self.workspace = self.workspace_parent / self.run_id
        self.workspace.mkdir(mode=0o700)
        initial = helper.create_initial_workspace_journal(
            self.state_dir, self.run_id, self.workspace,
            self.image_parent / f"{self.run_id}.img",
            16 * 1024 * 1024, 128, run_token=self.token,
        )
        self.displaced = recovery_restore_publish._displaced_path(
            str(self.workspace), self.run_id
        )
        self.workspace.rename(self.displaced)
        self.workspace.mkdir(mode=0o700)
        (self.workspace / "restored.txt").write_text(
            "process-crash durable payload", encoding="utf-8"
        )
        self.image = self.image_parent / f"{self.run_id}.img"
        with self.image.open("wb") as stream:
            stream.truncate(16 * 1024 * 1024)
        self.image.chmod(0o600)

        image_parent = self.image_parent.stat()
        image_info = self.image.stat()
        workspace_info = self.workspace.stat()
        displaced_info = self.displaced.stat()
        snapshot_path = recovery_freeze_snapshot._snapshot_path(
            str(self.workspace), self.run_id
        )
        entries = workspace_snapshot.inventory_tree(self.workspace)
        state_fd = os.open(self.state_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            recovery_freeze_snapshot._publish_manifest(
                state_fd,
                recovery_freeze_snapshot._manifest_name(self.run_id),
                self.run_id, self.token, snapshot_path, entries,
            )
        finally:
            os.close(state_fd)

        identity = initial["identity"]
        identity["image"].update({
            "device": image_info.st_dev, "inode": image_info.st_ino,
            "size": image_info.st_size,
        })
        identity["loop"] = {
            "path": "/dev/loop19", "major": 7, "minor": 19,
            "backing_device": image_info.st_dev,
            "backing_inode": image_info.st_ino,
            "offset": 0, "size_limit": image_info.st_size,
        }
        identity["mount_history"] = [{
            "generation": 1, "mount_id": "222",
            "mount_namespace_device": 10, "mount_namespace_inode": 20,
            "observed_revision": 30, "target": str(self.workspace),
            "filesystem": "ext4", "source": "/dev/loop19",
            "major": 7, "minor": 19,
        }]
        if not self.normal_finalization:
            identity["mount_history"].append({
                "generation": 2, "mount_id": "223",
                "mount_namespace_device": 11, "mount_namespace_inode": 21,
                "observed_revision": 40, "target": str(self.workspace),
                "filesystem": "ext4", "source": "/dev/loop19",
                "major": 7, "minor": 19,
            })
        identity["current_mount"] = None
        identity["lease"] = systemd_lease.systemd_lease_identity(
            self.run_id, self.token
        )
        identity["snapshot"] = {
            "path": str(snapshot_path),
            "device": workspace_info.st_dev, "inode": workspace_info.st_ino,
        }
        identity["displaced"] = {
            "path": str(self.displaced),
            "device": displaced_info.st_dev, "inode": displaced_info.st_ino,
        }
        journal = dict(initial)
        journal["state"] = "workspace_restored"
        journal["revision"] = 80
        journal["identity"] = identity

        pre_mount = dict(journal)
        pre_mount["state"] = "loop_attached"
        pre_mount["revision"] = 28
        pre_identity = dict(identity)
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

        with helper._locked_state_dir(self.state_dir, self.run_id) as (dir_fd, _):
            helper._write_journal_locked(dir_fd, self.run_id, journal)

    def tearDown(self):
        self.temp.cleanup()

    def _dependencies(self):
        return {
            "detached_verifier": lambda loop: {"detached": True},
            "mount_absence_verifier": lambda *args: {},
            "lease_verifier": lambda *args, **kwargs: {
                "stopped": True, "pending_jobs": [],
            },
        }

    def _crash_at(self, point):
        pid = os.fork()
        if pid == 0:
            try:
                kwargs = self._dependencies()
                if point == "before_displaced_rmdir":
                    def rmdir_fn(name, *, dir_fd):
                        os._exit(91)
                    kwargs["rmdir_fn"] = rmdir_fn
                elif point == "after_displaced_rmdir":
                    def rmdir_fn(name, *, dir_fd):
                        os.rmdir(name, dir_fd=dir_fd)
                        os._exit(92)
                    kwargs["rmdir_fn"] = rmdir_fn
                elif point == "after_image_unlink":
                    def unlink_fn(name, *, dir_fd):
                        os.unlink(name, dir_fd=dir_fd)
                        if name == self.image.name:
                            os._exit(93)
                    kwargs["unlink_fn"] = unlink_fn
                elif point == "after_manifest_unlink":
                    manifest_name = recovery_freeze_snapshot._manifest_name(self.run_id)
                    def unlink_fn(name, *, dir_fd):
                        os.unlink(name, dir_fd=dir_fd)
                        if name == manifest_name:
                            os._exit(94)
                    kwargs["unlink_fn"] = unlink_fn
                elif point == "after_witness_unlink":
                    witness_name = mount_namespace_witness.witness_name(self.run_id)
                    def unlink_fn(name, *, dir_fd):
                        os.unlink(name, dir_fd=dir_fd)
                        if name == witness_name:
                            os._exit(95)
                    kwargs["unlink_fn"] = unlink_fn
                elif point == "after_witness_fsync":
                    def fsync_fn(dir_fd):
                        os.fsync(dir_fd)
                        if (
                            not self.witness_path.exists()
                            and not self.displaced.exists()
                            and not self.image.exists()
                            and not (self.state_dir / recovery_freeze_snapshot._manifest_name(self.run_id)).exists()
                        ):
                            os._exit(96)
                    kwargs["fsync_fn"] = fsync_fn
                actor.cleanup_recovery_artifacts(
                    self.state_dir, self.run_id, **kwargs
                )
            except BaseException:
                os._exit(99)
            os._exit(0)
        _, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFEXITED(status))
        return os.WEXITSTATUS(status)

    def _retry_and_verify(self):
        journal = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal["state"], "cleanup_intent")
        result = actor.cleanup_recovery_artifacts(
            self.state_dir, self.run_id, **self._dependencies()
        )
        self.assertEqual(result["state"], "complete")
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "complete")
        self.assertFalse(self.displaced.exists())
        self.assertFalse(self.image.exists())
        self.assertFalse(
            (self.state_dir / recovery_freeze_snapshot._manifest_name(self.run_id)).exists()
        )
        self.assertFalse(self.witness_path.exists())
        self.assertEqual(
            (self.workspace / "restored.txt").read_text(encoding="utf-8"),
            "process-crash durable payload",
        )

    def test_process_exit_after_cleanup_intent_before_first_removal_retries(self):
        self.assertEqual(self._crash_at("before_displaced_rmdir"), 91)
        self._retry_and_verify()

    def test_process_exit_after_displaced_rmdir_before_parent_fsync_retries(self):
        self.assertEqual(self._crash_at("after_displaced_rmdir"), 92)
        self._retry_and_verify()

    def test_process_exit_after_image_unlink_before_parent_fsync_retries(self):
        self.assertEqual(self._crash_at("after_image_unlink"), 93)
        self._retry_and_verify()

    def test_process_exit_after_manifest_unlink_before_witness_removal_retries(self):
        self.assertEqual(self._crash_at("after_manifest_unlink"), 94)
        self._retry_and_verify()

    def test_process_exit_after_witness_unlink_before_directory_fsync_retries(self):
        self.assertEqual(self._crash_at("after_witness_unlink"), 95)
        self._retry_and_verify()

    def test_process_exit_after_witness_fsync_before_terminal_transition_retries(self):
        self.assertEqual(self._crash_at("after_witness_fsync"), 96)
        self._retry_and_verify()


class NormalFinalizationCleanupProcessCrashTests(RecoveryCleanupProcessCrashTests):
    """Run the same real process-death matrix on immutable mount generation one."""

    normal_finalization = True


if __name__ == "__main__":
    unittest.main()
