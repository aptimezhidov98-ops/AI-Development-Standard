"""POSIX process-death tests for durable freeze/snapshot recovery boundaries."""
import errno
from contextlib import contextmanager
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



    def _crash_child_after_transition(self, target_state, expected_code):
        pid = os.fork()
        if pid == 0:
            original_session = helper.lifecycle_session

            @contextmanager
            def crash_session(*args, **kwargs):
                with original_session(*args, **kwargs) as session:
                    class SessionProxy:
                        def __getattr__(self, name):
                            return getattr(session, name)

                        def transition(self, expected, new, identity_updates=None):
                            result = session.transition(expected, new, identity_updates)
                            if new == target_state:
                                os._exit(expected_code)
                            return result

                    yield SessionProxy()

            try:
                with mock.patch.object(helper, "lifecycle_session", crash_session):
                    actor.freeze_and_snapshot_recovery_workspace(
                        self.state_dir, self.run_id, **self.dependencies()
                    )
            except BaseException:
                os._exit(99)
            os._exit(0)
        _, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFEXITED(status))
        self.assertEqual(os.WEXITSTATUS(status), expected_code)

    def test_process_exit_after_freeze_intent_before_freeze_retries(self):
        self._install_mount_verification()
        self._crash_child_after_transition("recovery_freeze_intent", 85)
        self.assertEqual(
            helper.read_journal(self.state_dir, self.run_id)["state"],
            "recovery_freeze_intent",
        )
        self._retry_and_verify()

    def test_process_exit_after_snapshot_intent_before_copy_retries(self):
        self._install_mount_verification()
        self._crash_child_after_transition("recovery_snapshot_copying", 86)
        journal = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal["state"], "recovery_snapshot_copying")
        self.assertTrue((self.state_dir / actor._manifest_name(self.run_id)).is_file())
        self.assertFalse(actor._snapshot_path(str(self.workspace), self.run_id).exists())
        self._retry_and_verify()

    def test_process_exit_during_partial_snapshot_copy_preserves_conflict(self):
        self._install_mount_verification()

        def create_partial_then_die(source, destination):
            destination.mkdir()
            (destination / "partial.txt").write_text("incomplete", encoding="utf-8")
            os._exit(87)

        self._crash_child(self.dependencies(snapshot_creator=create_partial_then_die), 87)
        journal = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal["state"], "recovery_snapshot_copying")
        destination = actor._snapshot_path(str(self.workspace), self.run_id)
        self.assertEqual((destination / "partial.txt").read_text(encoding="utf-8"), "incomplete")
        with self.assertRaises((OSError, ValueError)):
            actor.freeze_and_snapshot_recovery_workspace(
                self.state_dir, self.run_id, **self.dependencies()
            )
        self.assertEqual((destination / "partial.txt").read_text(encoding="utf-8"), "incomplete")
        self.assertEqual(
            helper.read_journal(self.state_dir, self.run_id)["state"],
            "recovery_snapshot_copying",
        )

    def test_process_exit_after_snapshot_verification_before_thaw_retries(self):
        self._install_mount_verification()
        original_verify = actor._verify_snapshot_directory

        def verify_then_die(*args, **kwargs):
            result = original_verify(*args, **kwargs)
            os._exit(88)
            return result

        with mock.patch.object(actor, "_verify_snapshot_directory", side_effect=verify_then_die):
            self._crash_child(self.dependencies(), 88)
        journal = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal["state"], "recovery_snapshot_copying")
        destination = actor._snapshot_path(str(self.workspace), self.run_id)
        self.assertTrue((destination / "marker.txt").is_file())
        self._retry_and_verify()

    @unittest.skipUnless(os.name == "posix" and hasattr(os, "fork"), "requires POSIX fork")
    def test_concurrent_snapshot_actors_serialize_and_only_one_commits(self):
        self._install_mount_verification()
        started_read, started_write = os.pipe()
        release_read, release_write = os.pipe()
        second_read, second_write = os.pipe()
        real_creator = workspace_snapshot.create_verified_snapshot

        first_pid = os.fork()
        if first_pid == 0:
            try:
                os.close(started_read)
                os.close(release_write)
                # Do not keep the competing actor's pipe alive in this child.
                os.close(second_read)
                os.close(second_write)

                def pause_after_copy(source, destination):
                    real_creator(source, destination)
                    os.write(started_write, b"1")
                    if os.read(release_read, 1) != b"R":
                        os._exit(91)

                actor.freeze_and_snapshot_recovery_workspace(
                    self.state_dir,
                    self.run_id,
                    **self.dependencies(snapshot_creator=pause_after_copy),
                )
                os._exit(0)
            except BaseException:
                os._exit(92)

        os.close(started_write)
        os.close(release_read)
        self.assertEqual(os.read(started_read, 1), b"1")

        second_pid = os.fork()
        if second_pid == 0:
            try:
                os.close(second_read)
                try:
                    actor.freeze_and_snapshot_recovery_workspace(
                        self.state_dir, self.run_id, **self.dependencies()
                    )
                except BlockingIOError:
                    # Per-run lifecycle locks are deliberately non-blocking:
                    # a competing actor must fail closed without touching state.
                    os.write(second_write, b"L")
                    os._exit(0)
                os.write(second_write, b"S")
                os._exit(93)
            except BaseException as error:
                # Preserve the unexpected child-side failure for the parent;
                # otherwise pipe EOF hides the actual reason for the failure.
                try:
                    os.write(second_write, b"E" + repr(error).encode("utf-8", errors="replace")[:1023])
                finally:
                    os._exit(94)

        os.close(second_write)
        unexpected = None
        try:
            # The first actor deliberately holds both lifecycle locks while
            # the second process attempts the same run. The non-blocking lock
            # must reject the competing actor before it can inspect or mutate
            # the in-progress journal.
            marker = os.read(second_read, 1)
            if marker != b"L":
                detail = os.read(second_read, 1024) if marker == b"E" else b""
                unexpected = f"competing actor did not report lock contention: {marker + detail!r}"
        finally:
            os.write(release_write, b"R")
            os.close(release_write)
        if unexpected is not None:
            _, child_status = os.waitpid(second_pid, 0)
            raise AssertionError(f"{unexpected}; child_status={child_status}")

        _, first_status = os.waitpid(first_pid, 0)
        _, second_status = os.waitpid(second_pid, 0)
        self.assertTrue(os.WIFEXITED(first_status))
        self.assertEqual(os.WEXITSTATUS(first_status), 0)
        self.assertTrue(os.WIFEXITED(second_status))
        self.assertEqual(os.WEXITSTATUS(second_status), 0)
        self.assertEqual(os.read(second_read, 1), b"R")
        os.close(second_read)
        os.close(started_read)

        journal = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal["state"], "recovery_snapshot_verified")
        self.assertEqual(journal["identity"]["current_mount"], 2)
        snapshot = Path(journal["identity"]["snapshot"]["path"])
        self.assertEqual(
            (snapshot / "marker.txt").read_text(encoding="utf-8"),
            "durable recovery payload",
        )

    def test_process_exit_after_verified_journal_transition_leaves_durable_success(self):
        self._install_mount_verification()
        self._crash_child_after_transition("recovery_snapshot_verified", 89)
        journal = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal["state"], "recovery_snapshot_verified")
        self.assertIsNotNone(journal["identity"]["snapshot"])
        destination = Path(journal["identity"]["snapshot"]["path"])
        self.assertEqual(
            (destination / "marker.txt").read_text(encoding="utf-8"),
            "durable recovery payload",
        )

if __name__ == "__main__":
    unittest.main()
