"""Process-death recovery tests for schema-v8 atomic workspace publication."""
import os
from pathlib import Path
import tempfile
import unittest

from scripts import (
    ext4_workspace_helper as helper,
    recovery_freeze_snapshot,
    recovery_restore_publish as actor,
    systemd_lease,
    workspace_snapshot,
)


@unittest.skipUnless(
    os.name == "posix" and hasattr(os, "fork"),
    "requires POSIX fork semantics to simulate abrupt process death",
)
class RecoveryRestorePublishProcessCrashTests(unittest.TestCase):
    normal_finalization = False

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(mode=0o700)
        self.marker_text = "persisted across abrupt controller death"
        (self.workspace / "marker.txt").write_text(self.marker_text, encoding="utf-8")
        self.image = self.root / "workspace.img"
        self.run_id = "restore-process-crash"
        self.token = "9" * 64
        self.byte_limit = 64 * 1024 * 1024
        self.journal = helper.create_initial_workspace_journal(
            self.state_dir,
            self.run_id,
            self.workspace,
            self.image,
            self.byte_limit,
            1024,
            run_token=self.token,
        )
        with self.image.open("wb") as stream:
            stream.truncate(self.byte_limit)
        image = helper.image_identity(self.image)
        loop = {
            "path": "/dev/loop29", "major": 7, "minor": 29,
            "backing_device": image["device"], "backing_inode": image["inode"],
            "offset": 0, "size_limit": self.byte_limit,
        }
        lease = systemd_lease.systemd_lease_identity(self.run_id, self.token)
        initial_mount = {
            "mount_id": "291", "target": str(self.workspace),
            "filesystem": "ext4", "source": loop["path"],
            "major": loop["major"], "minor": loop["minor"],
            "mount_namespace_device": 12, "mount_namespace_inode": 29,
        }
        recovery_mount = {
            "mount_id": "292", "target": str(self.workspace),
            "filesystem": "ext4", "source": loop["path"],
            "major": loop["major"], "minor": loop["minor"],
            "mount_namespace_device": 12, "mount_namespace_inode": 29,
        }
        with helper.lifecycle_session(self.state_dir, self.run_id) as session:
            session.transition(
                "image_create_intent", "image_created",
                {"image": {
                    "device": image["device"], "inode": image["inode"],
                    "size": image["size"],
                }},
            )
            session.transition("image_created", "filesystem_format_intent")
            session.transition("filesystem_format_intent", "filesystem_formatted")
            session.transition("filesystem_formatted", "loop_attach_intent")
            session.transition("loop_attach_intent", "loop_attached", {"loop": loop})
            session.transition("loop_attached", "mount_intent")
            session.record_initial_mount(initial_mount)
            session.transition("mounted", "lease_arm_intent", {"lease": lease})
            session.transition("lease_arm_intent", "lease_armed")
            if self.normal_finalization:
                session.transition("lease_armed", "lease_stop_intent")
                session.transition("lease_stop_intent", "lease_stopped")
                session.transition("lease_stopped", "freeze_intent")
                session.transition("freeze_intent", "frozen")
                session.transition("frozen", "snapshot_copying")
            else:
                session.transition("lease_armed", "watchdog_expiry_intent")
                session.transition("watchdog_expiry_intent", "watchdog_unmount_intent")
                session.record_verified_unmount(
                    "watchdog_unmount_intent", "watchdog_unmounted"
                )
                session.transition("watchdog_unmounted", "watchdog_lease_stop_intent")
                session.transition("watchdog_lease_stop_intent", "watchdog_lease_stopped")
                session.transition("watchdog_lease_stopped", "recovery_required")
                session.transition("recovery_required", "recovery_inspection_intent")
                session.transition("recovery_inspection_intent", "recovery_inspected")
                session.transition("recovery_inspected", "recovery_mount_intent")
                session.record_recovery_mount(recovery_mount)
                session.transition("recovery_mounted", "recovery_freeze_intent")
                session.transition("recovery_freeze_intent", "recovery_frozen")
                session.transition("recovery_frozen", "recovery_snapshot_copying")

        entries = workspace_snapshot.inventory_tree(self.workspace)
        self.snapshot_path = recovery_freeze_snapshot._snapshot_path(
            str(self.workspace), self.run_id
        )
        workspace_snapshot.create_verified_snapshot(self.workspace, self.snapshot_path)
        snapshot_info = self.snapshot_path.stat()
        state_fd = os.open(self.state_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            recovery_freeze_snapshot._publish_manifest(
                state_fd,
                recovery_freeze_snapshot._manifest_name(self.run_id),
                self.run_id,
                self.token,
                self.snapshot_path,
                entries,
            )
        finally:
            os.close(state_fd)
        # Once the ext4 mount is unmounted, the underlying mountpoint is empty.
        (self.workspace / "marker.txt").unlink()
        with helper.lifecycle_session(self.state_dir, self.run_id) as session:
            copying_state = "snapshot_copying" if self.normal_finalization else "recovery_snapshot_copying"
            verified_state = "snapshot_verified" if self.normal_finalization else "recovery_snapshot_verified"
            session.transition(
                copying_state,
                verified_state,
                {"snapshot": {
                    "path": str(self.snapshot_path),
                    "device": snapshot_info.st_dev,
                    "inode": snapshot_info.st_ino,
                }},
            )
            session.transition(verified_state, "unmount_intent")
            session.record_verified_unmount("unmount_intent", "unmounted")
            session.transition("unmounted", "loop_detach_intent")
            session.transition("loop_detach_intent", "loop_detached")

    def tearDown(self):
        self.temp.cleanup()

    def dependencies(self, rename_noreplace=actor._rename_noreplace):
        return {
            "image_verifier": helper.verify_image_identity,
            "detached_verifier": lambda loop: {
                "path": loop["path"], "major": loop["major"],
                "minor": loop["minor"], "detached": True,
            },
            "mount_absence_verifier": lambda *args: {"absent": True},
            "lease_verifier": lambda *args, **kwargs: {
                "stopped": True, "pending_jobs": [],
            },
            "rename_noreplace": rename_noreplace,
        }

    def _crash_child_after_rename(self, crash_on_rename):
        pid = os.fork()
        if pid == 0:
            rename_count = 0

            def rename_then_crash(source, destination, parent_fd):
                nonlocal rename_count
                rename_count += 1
                actor._rename_noreplace(source, destination, parent_fd)
                if rename_count == crash_on_rename:
                    os._exit(80 + crash_on_rename)

            try:
                actor.restore_and_publish_recovery_workspace(
                    self.state_dir,
                    self.run_id,
                    **self.dependencies(rename_noreplace=rename_then_crash),
                )
            except BaseException:
                os._exit(99)
            os._exit(0)
        _, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFEXITED(status))
        self.assertEqual(os.WEXITSTATUS(status), 80 + crash_on_rename)

    def _retry_and_verify(self):
        result = actor.restore_and_publish_recovery_workspace(
            self.state_dir, self.run_id, **self.dependencies()
        )
        self.assertEqual(result["state"], "workspace_restored")
        self.assertEqual(
            (self.workspace / "marker.txt").read_text(encoding="utf-8"),
            self.marker_text,
        )
        self.assertFalse(self.snapshot_path.exists())
        self.assertTrue(self.image.is_file())
        journal = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal["state"], "workspace_restored")
        self.assertEqual(
            journal["identity"]["displaced"]["device"],
            journal["identity"]["workspace"]["target_device"],
        )
        self.assertEqual(
            journal["identity"]["displaced"]["inode"],
            journal["identity"]["workspace"]["target_inode"],
        )

    def _crash_child_before_rename(self, crash_on_rename):
        pid = os.fork()
        if pid == 0:
            rename_count = 0

            def die_before_rename(source, destination, parent_fd):
                nonlocal rename_count
                rename_count += 1
                if rename_count == crash_on_rename:
                    os._exit(90 + crash_on_rename)
                actor._rename_noreplace(source, destination, parent_fd)

            try:
                actor.restore_and_publish_recovery_workspace(
                    self.state_dir,
                    self.run_id,
                    **self.dependencies(rename_noreplace=die_before_rename),
                )
            except BaseException:
                os._exit(99)
            os._exit(0)
        _, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFEXITED(status))
        self.assertEqual(os.WEXITSTATUS(status), 90 + crash_on_rename)

    def test_process_exit_after_displace_intent_before_first_rename_retries(self):
        self._crash_child_before_rename(1)
        journal = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal["state"], "restore_displace_intent")
        self.assertTrue(self.workspace.is_dir())
        self.assertFalse(actor._displaced_path(str(self.workspace), self.run_id).exists())
        self.assertTrue(self.snapshot_path.is_dir())
        self._retry_and_verify()

    def test_process_exit_after_publish_intent_before_second_rename_retries(self):
        self._crash_child_before_rename(2)
        journal = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal["state"], "restore_publish_intent")
        self.assertFalse(self.workspace.exists())
        self.assertTrue(actor._displaced_path(str(self.workspace), self.run_id).is_dir())
        self.assertTrue(self.snapshot_path.is_dir())
        self._retry_and_verify()

    def test_real_process_exit_after_first_rename_is_reconciled(self):
        self._crash_child_after_rename(1)
        journal = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal["state"], "restore_displace_intent")
        displaced = actor._displaced_path(str(self.workspace), self.run_id)
        self.assertTrue(displaced.is_dir())
        self.assertFalse(self.workspace.exists())
        self.assertTrue(self.snapshot_path.is_dir())
        self._retry_and_verify()

    def test_real_process_exit_after_second_rename_is_reconciled(self):
        self._crash_child_after_rename(2)
        journal = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal["state"], "restore_publish_intent")
        displaced = actor._displaced_path(str(self.workspace), self.run_id)
        self.assertTrue(displaced.is_dir())
        self.assertTrue(self.workspace.is_dir())
        self.assertFalse(self.snapshot_path.exists())
        self._retry_and_verify()


class NormalRestorePublishProcessCrashTests(RecoveryRestorePublishProcessCrashTests):
    """Run the same real death/re-entry matrix from normal generation 1."""

    normal_finalization = True


if __name__ == "__main__":
    unittest.main()
