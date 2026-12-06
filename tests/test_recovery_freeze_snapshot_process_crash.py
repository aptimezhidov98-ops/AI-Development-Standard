"""POSIX process-death tests for durable freeze/snapshot recovery boundaries."""
import errno
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from scripts import (
    ext4_workspace_helper as helper,
    recovery_freeze_snapshot as actor,
    systemd_lease,
    workspace_snapshot,
)


@unittest.skipUnless(os.name == "posix" and hasattr(os, "fork"), "requires POSIX fork")
class RecoveryFreezeSnapshotProcessCrashTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(mode=0o700)
        (self.workspace / "marker.txt").write_text("durable recovery payload", encoding="utf-8")
        self.image = self.root / "workspace.img"
        self.run_id = "freeze-crash-run"
        self.token = "8" * 64
        self.byte_limit = 64 * 1024 * 1024
        helper.create_initial_workspace_journal(
            self.state_dir, self.run_id, self.workspace, self.image,
            self.byte_limit, 1024, run_token=self.token,
        )
        with self.image.open("wb") as stream:
            stream.truncate(self.byte_limit)
        image = helper.image_identity(self.image)
        self.loop = {
            "path": "/dev/loop32", "major": 7, "minor": 32,
            "backing_device": image["device"], "backing_inode": image["inode"],
            "offset": 0, "size_limit": self.byte_limit,
        }
        lease = systemd_lease.systemd_lease_identity(self.run_id, self.token)
        initial_mount = {
            "mount_id": "321", "target": str(self.workspace),
            "filesystem": "ext4", "source": self.loop["path"],
            "major": 7, "minor": 32,
            "mount_namespace_device": 13, "mount_namespace_inode": 32,
        }
        recovery_mount = dict(initial_mount, mount_id="322")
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
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "recovery_mounted")

    @staticmethod
    def _no_op_ioctl(fd, request):
        if request == actor._FITHAW:
            raise OSError(errno.EINVAL, "filesystem is already thawed")

    def dependencies(self, **overrides):
        class Attachment:
            def close(self):
                pass

        values = {
            "image_verifier": helper.verify_image_identity,
            "loop_opener": lambda journal: Attachment(),
            "loop_verifier": lambda attachment, expected: self.loop,
            "lease_verifier": lambda *args, **kwargs: {"stopped": True, "pending_jobs": []},
            "mount_observer": lambda target, loop: {
                "mount_id": "322", "mount_namespace_device": 13,
                "mount_namespace_inode": 32, "target": str(self.workspace),
                "filesystem": "ext4", "source": self.loop["path"],
                "major": 7, "minor": 32,
            },
            "syncfs_fn": lambda fd: None,
            "ioctl_fn": self._no_op_ioctl,
            "open_fn": os.open,
        }
        values.update(overrides)
        return values

    def _install_mount_verification(self):
        patcher = mock.patch.object(
            actor, "_verify_live_mount",
            return_value={"mount_id": "322", "target": str(self.workspace)},
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _crash_child(self, dependencies, expected_code):
        pid = os.fork()
        if pid == 0:
            try:
                actor.freeze_and_snapshot_recovery_workspace(
                    self.state_dir, self.run_id, **dependencies
                )
            except BaseException:
                os._exit(99)
            os._exit(0)
        _, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFEXITED(status))
        self.assertEqual(os.WEXITSTATUS(status), expected_code)

    def _retry_and_verify(self):
        result = actor.freeze_and_snapshot_recovery_workspace(
            self.state_dir, self.run_id, **self.dependencies()
        )
        self.assertEqual(result["state"], "recovery_snapshot_verified")
        self.assertTrue(result["filesystem_thawed"])
        journal = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal["state"], "recovery_snapshot_verified")
        self.assertEqual(
            (Path(result["snapshot"]["path"]) / "marker.txt").read_text(encoding="utf-8"),
            "durable recovery payload",
        )
        self.assertTrue((self.state_dir / actor._manifest_name(self.run_id)).is_file())

    def test_process_exit_after_freeze_side_effect_retries_from_freeze_intent(self):
        self._install_mount_verification()

        def freeze_then_die(fd, request):
            if request == actor._FIFREEZE:
                os._exit(81)
            self._no_op_ioctl(fd, request)

        self._crash_child(self.dependencies(ioctl_fn=freeze_then_die), 81)
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "recovery_freeze_intent")
        self._retry_and_verify()

    def test_process_exit_after_manifest_publication_reuses_only_durable_manifest(self):
        self._install_mount_verification()
        original = actor._publish_manifest

        def publish_then_die(*args, **kwargs):
            original(*args, **kwargs)
            os._exit(82)

        with mock.patch.object(actor, "_publish_manifest", side_effect=publish_then_die):
            self._crash_child(self.dependencies(), 82)
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "recovery_frozen")
        self.assertTrue((self.state_dir / actor._manifest_name(self.run_id)).is_file())
        self._retry_and_verify()

    def test_process_exit_after_thaw_before_verified_journal_transition_retries(self):
        self._install_mount_verification()
        original_thaw = actor._thaw_if_frozen

        def thaw_then_die(fd, ioctl_fn):
            original_thaw(fd, ioctl_fn)
            os._exit(84)

        with mock.patch.object(actor, "_thaw_if_frozen", side_effect=thaw_then_die):
            self._crash_child(self.dependencies(), 84)
        journal = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal["state"], "recovery_snapshot_copying")
        destination = actor._snapshot_path(str(self.workspace), self.run_id)
        self.assertTrue((destination / "marker.txt").is_file())
        self._retry_and_verify()

    def test_process_exit_after_snapshot_copy_reconciles_verified_existing_copy(self):
        self._install_mount_verification()
        original_creator = workspace_snapshot.create_verified_snapshot

        def copy_then_die(source, destination):
            original_creator(source, destination)
            os._exit(83)

        self._crash_child(self.dependencies(snapshot_creator=copy_then_die), 83)
        journal = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal["state"], "recovery_snapshot_copying")
        destination = actor._snapshot_path(str(self.workspace), self.run_id)
        self.assertTrue((destination / "marker.txt").is_file())
        self._retry_and_verify()


if __name__ == "__main__":
    unittest.main()
