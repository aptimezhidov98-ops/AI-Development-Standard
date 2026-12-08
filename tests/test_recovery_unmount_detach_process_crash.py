"""Real process-death tests for recovery unmount and loop-detach journal boundaries."""
import os
from pathlib import Path
import tempfile
import unittest

from scripts import (
    ext4_workspace_helper as helper,
    recovery_freeze_snapshot,
    recovery_unmount_detach as actor,
    systemd_lease,
    workspace_snapshot,
)


@unittest.skipUnless(
    os.name == "posix" and hasattr(os, "fork"),
    "requires POSIX fork semantics to simulate abrupt process death",
)
class RecoveryUnmountDetachProcessCrashTests(unittest.TestCase):
    normal_finalization = False

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(mode=0o700)
        (self.workspace / "marker.txt").write_text("durable recovery payload", encoding="utf-8")
        self.image = self.root / "workspace.img"
        self.run_id = "unmount-crash-run"
        self.token = "7" * 64
        self.byte_limit = 64 * 1024 * 1024
        helper.create_initial_workspace_journal(
            self.state_dir, self.run_id, self.workspace, self.image,
            self.byte_limit, 1024, run_token=self.token,
        )
        with self.image.open("wb") as stream:
            stream.truncate(self.byte_limit)
        image = helper.image_identity(self.image)
        self.loop = {
            "path": "/dev/loop31", "major": 7, "minor": 31,
            "backing_device": image["device"], "backing_inode": image["inode"],
            "offset": 0, "size_limit": self.byte_limit,
        }
        lease = systemd_lease.systemd_lease_identity(self.run_id, self.token)
        initial_mount = {
            "mount_id": "311", "target": str(self.workspace),
            "filesystem": "ext4", "source": self.loop["path"],
            "major": 7, "minor": 31,
            "mount_namespace_device": 13, "mount_namespace_inode": 31,
        }
        recovery_mount = dict(initial_mount, mount_id="312")
        with helper.lifecycle_session(self.state_dir, self.run_id) as session:
            session.transition(
                "image_create_intent", "image_created",
                {"image": {"device": image["device"], "inode": image["inode"], "size": image["size"]}},
            )
            session.transition("image_created", "filesystem_format_intent")
            session.transition("filesystem_format_intent", "filesystem_formatted")
            session.transition("filesystem_formatted", "loop_attach_intent")
            session.transition("loop_attach_intent", "loop_attached", {"loop": self.loop})
            session.transition("loop_attached", "mount_intent")
            session.record_initial_mount(initial_mount)
            if self.normal_finalization:
                session.transition("mounted", "lease_arm_intent", {"lease": lease})
                session.transition("lease_arm_intent", "lease_armed")
                session.transition("lease_armed", "lease_stop_intent")
                session.transition("lease_stop_intent", "lease_stopped")
                session.transition("lease_stopped", "freeze_intent")
                session.transition("freeze_intent", "frozen")
                session.transition("frozen", "snapshot_copying")
            else:
                session.transition("mounted", "lease_arm_intent", {"lease": lease})
                session.transition("lease_arm_intent", "lease_armed")
                session.transition("lease_armed", "watchdog_expiry_intent")
                session.transition("watchdog_expiry_intent", "watchdog_unmount_intent")
                session.record_verified_unmount("watchdog_unmount_intent", "watchdog_unmounted")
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
        self.snapshot_path = recovery_freeze_snapshot._snapshot_path(str(self.workspace), self.run_id)
        workspace_snapshot.create_verified_snapshot(self.workspace, self.snapshot_path)
        snapshot_info = self.snapshot_path.stat()
        state_fd = os.open(self.state_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            recovery_freeze_snapshot._publish_manifest(
                state_fd, recovery_freeze_snapshot._manifest_name(self.run_id),
                self.run_id, self.token, self.snapshot_path, entries,
            )
        finally:
            os.close(state_fd)
        # Model the empty mountpoint left after the ext4 workspace is unmounted.
        (self.workspace / "marker.txt").unlink()
        with helper.lifecycle_session(self.state_dir, self.run_id) as session:
            source_state = "snapshot_copying" if self.normal_finalization else "recovery_snapshot_copying"
            verified_state = "snapshot_verified" if self.normal_finalization else "recovery_snapshot_verified"
            session.transition(
                source_state, verified_state,
                {"snapshot": {
                    "path": str(self.snapshot_path),
                    "device": snapshot_info.st_dev,
                    "inode": snapshot_info.st_ino,
                }},
            )
        self.unmounted_marker = self.root / "kernel-unmounted"
        self.detached_marker = self.root / "loop-detached"

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def _durable_marker(path):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)

    def dependencies(self, *, unmount_operation=None, loop_detacher=None,
                     detached_verifier=None, loop_opener=None):
        class Attachment:
            def close(self):
                pass

        def record_unmount(session, target):
            if not self.unmounted_marker.exists():
                self._durable_marker(self.unmounted_marker)
            session.record_verified_unmount("unmount_intent", "unmounted")

        def detach(attachment, expected):
            self._durable_marker(self.detached_marker)
            attachment.close()

        values = {
            "image_verifier": helper.verify_image_identity,
            "loop_opener": loop_opener or (lambda journal: Attachment()),
            "loop_verifier": lambda attachment, expected: self.loop,
            "loop_detacher": loop_detacher or detach,
            "detached_verifier": detached_verifier or (
                lambda loop: {
                    "path": loop["path"], "major": loop["major"],
                    "minor": loop["minor"], "detached": self.detached_marker.exists(),
                } if self.detached_marker.exists() else (_ for _ in ()).throw(
                    ValueError("recorded loop device remains attached")
                )
            ),
            "mount_absence_verifier": lambda *args: {"absent": True},
            "lease_verifier": lambda *args, **kwargs: {
                "stopped": True, "pending_jobs": [],
            },
            "unmount_operation": unmount_operation or record_unmount,
            "snapshot_verifier": workspace_snapshot.verify_snapshot,
        }
        return values

    def _crash_child(self, dependencies, exit_code):
        pid = os.fork()
        if pid == 0:
            try:
                actor.unmount_and_detach_recovery_workspace(
                    self.state_dir, self.run_id, **dependencies
                )
            except BaseException:
                os._exit(99)
            os._exit(0)
        _, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFEXITED(status))
        self.assertEqual(os.WEXITSTATUS(status), exit_code)

    def test_process_exit_after_unmount_intent_before_side_effect_retries(self):
        def intent_then_die(session, target):
            self.assertEqual(
                helper.read_journal(self.state_dir, self.run_id)["state"],
                "unmount_intent",
            )
            os._exit(70)

        self._crash_child(self.dependencies(unmount_operation=intent_then_die), 70)
        journal = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal["state"], "unmount_intent")
        self.assertFalse(self.unmounted_marker.exists())

        result = actor.unmount_and_detach_recovery_workspace(
            self.state_dir, self.run_id, **self.dependencies()
        )
        self.assertEqual(result["state"], "loop_detached")
        self.assertTrue(self.unmounted_marker.exists())
        self.assertTrue(self.detached_marker.exists())

    def test_process_exit_after_loop_detach_intent_before_side_effect_fails_closed(self):
        def intent_then_die(attachment, expected):
            self.assertEqual(
                helper.read_journal(self.state_dir, self.run_id)["state"],
                "loop_detach_intent",
            )
            os._exit(73)

        self._crash_child(self.dependencies(loop_detacher=intent_then_die), 73)
        journal = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal["state"], "loop_detach_intent")
        self.assertFalse(self.detached_marker.exists())

        with self.assertRaisesRegex(ValueError, "remains attached"):
            actor.unmount_and_detach_recovery_workspace(
                self.state_dir, self.run_id, **self.dependencies()
            )
        self.assertEqual(
            helper.read_journal(self.state_dir, self.run_id)["state"],
            "loop_detach_intent",
        )
        self.assertFalse(self.detached_marker.exists())

    def test_process_exit_after_unmount_side_effect_retries_from_durable_intent(self):
        def unmount_then_die(session, target):
            self._durable_marker(self.unmounted_marker)
            os._exit(71)

        self._crash_child(self.dependencies(unmount_operation=unmount_then_die), 71)
        journal = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal["state"], "unmount_intent")
        self.assertTrue(self.unmounted_marker.exists())

        result = actor.unmount_and_detach_recovery_workspace(
            self.state_dir, self.run_id, **self.dependencies()
        )
        self.assertEqual(result["state"], "loop_detached")
        self.assertTrue(self.detached_marker.exists())
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "loop_detached")

    def test_process_exit_after_loop_detach_reconciles_without_repeating_detach(self):
        def detach_then_die(attachment, expected):
            self._durable_marker(self.detached_marker)
            os._exit(72)

        self._crash_child(self.dependencies(loop_detacher=detach_then_die), 72)
        journal = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal["state"], "loop_detach_intent")
        self.assertTrue(self.detached_marker.exists())

        forbidden = lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("an already-detached loop must not be detached again")
        )
        result = actor.unmount_and_detach_recovery_workspace(
            self.state_dir,
            self.run_id,
            **self.dependencies(
                loop_opener=forbidden,
                loop_detacher=forbidden,
                detached_verifier=lambda loop: {
                    "path": loop["path"], "major": loop["major"],
                    "minor": loop["minor"], "detached": self.detached_marker.exists(),
                },
            ),
        )
        self.assertTrue(result["reconciled"])
        self.assertEqual(result["state"], "loop_detached")
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "loop_detached")


class NormalFinalizationUnmountDetachProcessCrashTests(
    RecoveryUnmountDetachProcessCrashTests
):
    """Repeat the real process-death matrix from normal generation-1 finalization."""

    normal_finalization = True


if __name__ == "__main__":
    unittest.main()
