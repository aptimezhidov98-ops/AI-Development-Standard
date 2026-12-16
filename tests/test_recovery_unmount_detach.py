"""Tests for exact-generation recovery unmount and loop detach."""
from contextlib import contextmanager
import errno
import json
import os
import stat
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from scripts import (
    ext4_workspace_helper as helper,
    recovery_freeze_snapshot,
    recovery_unmount_detach as actor,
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
        if new == "unmounted":
            self.journal["identity"]["current_mount"] = None
        if identity_updates:
            self.journal["identity"].update(identity_updates)
        return self.read()


class RecoveryUnmountDetachTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(mode=0o700)
        (self.workspace / "answer.txt").write_text("preserved", encoding="utf-8")
        self.image = self.root / "workspace.img"
        self.image.write_bytes(b"backing-image")
        self.run_id = "recovery-unmount-run"
        self.token = "e" * 64
        self.snapshot_path = recovery_freeze_snapshot._snapshot_path(
            str(self.workspace), self.run_id
        )
        entries = workspace_snapshot.inventory_tree(self.workspace)
        workspace_snapshot.create_verified_snapshot(self.workspace, self.snapshot_path)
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
        parent = self.root.stat()
        image = self.image.stat()
        snap = self.snapshot_path.stat()
        self.loop = {
            "path": "/dev/loop17", "major": 7, "minor": 17,
            "backing_device": image.st_dev, "backing_inode": image.st_ino,
            "offset": 0, "size_limit": image.st_size,
        }
        self.generation = {
            "generation": 2, "mount_id": "222",
            "mount_namespace_device": 10, "mount_namespace_inode": 20,
            "observed_revision": 30, "target": str(self.workspace),
            "filesystem": "ext4", "source": self.loop["path"],
            "major": 7, "minor": 17,
        }
        self.snapshot = {
            "path": str(self.snapshot_path), "device": snap.st_dev, "inode": snap.st_ino,
        }
        self.lease = systemd_lease.systemd_lease_identity(self.run_id, self.token)
        self.journal = {
            "schema_version": 8, "run_id": self.run_id, "run_token": self.token,
            "state": "recovery_snapshot_verified", "revision": 30,
            "identity": {
                "workspace": {
                    "path": str(self.workspace), "parent_device": parent.st_dev,
                    "parent_inode": parent.st_ino, "target_device": self.workspace.stat().st_dev,
                    "target_inode": self.workspace.stat().st_ino,
                },
                "image": {
                    "path": str(self.image), "parent_device": parent.st_dev,
                    "parent_inode": parent.st_ino, "device": image.st_dev,
                    "inode": image.st_ino, "size": image.st_size,
                },
                "loop": self.loop, "mount_history": [
                    dict(self.generation, generation=1, mount_id="111", observed_revision=5),
                    self.generation,
                ],
                "current_mount": 2, "lease": self.lease, "snapshot": self.snapshot,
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

        events = self.events

        class Attachment:
            def __init__(self):
                self.closed = False
                self.events = events

            def close(self):
                self.closed = True
                self.events.append("loop-close")

        attachment = Attachment()
        values = {
            "image_verifier": lambda *args: self.events.append("image-verified"),
            "loop_opener": lambda journal: attachment,
            "loop_verifier": lambda opened, expected: self.loop,
            "loop_detacher": lambda opened, expected: (
                self.events.append("loop-detach"), opened.close()
            ),
            "detached_verifier": lambda loop: {
                "path": loop["path"], "major": loop["major"],
                "minor": loop["minor"], "detached": True,
            },
            "mount_absence_verifier": lambda *args: self.events.append("mount-absent"),
            "lease_verifier": lambda *args, **kwargs: {
                "stopped": True, "pending_jobs": [],
            },
            "candidate_inspector": mock.Mock(),
            "unmount_operation": self.unmount,
            "snapshot_verifier": lambda entries, path: workspace_snapshot.verify_snapshot(entries, path),
        }
        values.update(overrides)
        patches = (
            mock.patch.object(helper, "workspace_ownership_lock", ownership_lock),
            mock.patch.object(helper, "lifecycle_session", lifecycle_session),
            mock.patch.object(helper, "assert_workspace_unowned"),
        )
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        return values, attachment

    def unmount(self, session, target):
        self.events.append("exact-unmount")
        session.transition("unmount_intent", "unmounted")

    @unittest.skipUnless(
        os.name == "posix" and hasattr(os, "fork"),
        "requires POSIX process isolation",
    )
    def test_concurrent_recovery_actor_process_fails_closed_on_ownership_lock(self):
        real_ownership_lock = helper.workspace_ownership_lock
        values, attachment = self.dependencies()
        unmount = mock.Mock()
        values["unmount_operation"] = unmount
        result_read, result_write = os.pipe()

        try:
            with mock.patch.object(
                helper, "workspace_ownership_lock", real_ownership_lock
            ):
                with real_ownership_lock(self.state_dir):
                    pid = os.fork()
                    if pid == 0:
                        os.close(result_read)
                        try:
                            actor.unmount_and_detach_recovery_workspace(
                                self.state_dir, self.run_id, **values
                            )
                        except BlockingIOError:
                            os.write(result_write, b"B")
                            os._exit(0)
                        except BaseException:
                            os.write(result_write, b"E")
                            os._exit(1)
                        else:
                            os.write(result_write, b"S")
                            os._exit(0)
                    os.close(result_write)
                    result_write = -1
                    outcome = os.read(result_read, 1)
                    _, status = os.waitpid(pid, 0)
                    self.assertTrue(os.WIFEXITED(status))
                    self.assertEqual(os.WEXITSTATUS(status), 0)
            self.assertEqual(outcome, b"B")
            self.assertEqual(self.events, [])
            unmount.assert_not_called()
            self.assertFalse(attachment.closed)
        finally:
            for fd in (result_read, result_write):
                if fd >= 0:
                    os.close(fd)

    def test_detached_verifier_accepts_kernel_unbound_device_without_loop_sysfs_dir(self):
        sysfs_root = self.root / "sys"
        sysfs_block = sysfs_root / "block" / "loop17"
        sysfs_block.mkdir(parents=True)
        (sysfs_block / "dev").write_text("7:17", encoding="ascii")
        close = mock.Mock()

        def ioctl(fd, request, payload, mutate):
            raise OSError(errno.ENXIO, "loop device is not configured")

        result = actor._verify_recorded_loop_detached(
            self.loop,
            sysfs_root=sysfs_root,
            open_fn=lambda *args: 91,
            close_fn=close,
            fstat_fn=lambda fd: SimpleNamespace(
                st_mode=stat.S_IFBLK, st_rdev=os.makedev(7, 17)
            ),
            ioctl_fn=ioctl,
        )
        self.assertTrue(result["detached"])
        close.assert_called_once_with(91)

    def test_detached_verifier_rejects_nonempty_sysfs_backing_file(self):
        sysfs_root = self.root / "sys"
        sysfs_loop = sysfs_root / "block" / "loop17" / "loop"
        sysfs_loop.mkdir(parents=True)
        (sysfs_loop.parent / "dev").write_text("7:17", encoding="ascii")
        (sysfs_loop / "backing_file").write_text("/var/tmp/foreign.img", encoding="utf-8")
        close = mock.Mock()

        with self.assertRaisesRegex(ValueError, "remains attached in sysfs"):
            actor._verify_recorded_loop_detached(
                self.loop,
                sysfs_root=sysfs_root,
                open_fn=lambda *args: 92,
                close_fn=close,
                fstat_fn=lambda fd: SimpleNamespace(
                    st_mode=stat.S_IFBLK, st_rdev=os.makedev(7, 17)
                ),
                ioctl_fn=mock.Mock(),
            )
        close.assert_called_once_with(92)

    def test_exact_unmount_then_detach_and_durable_order(self):
        dependencies, attachment = self.dependencies()
        result = actor.unmount_and_detach_recovery_workspace(
            self.state_dir, self.run_id, **dependencies
        )
        self.assertEqual(result["state"], "loop_detached")
        self.assertEqual(self.session.journal["identity"]["current_mount"], None)
        self.assertEqual(
            [event for event in self.events if isinstance(event, tuple)],
            [
                ("transition", "recovery_snapshot_verified", "unmount_intent"),
                ("transition", "unmount_intent", "unmounted"),
                ("transition", "unmounted", "loop_detach_intent"),
                ("transition", "loop_detach_intent", "loop_detached"),
            ],
        )
        self.assertLess(self.events.index("ownership-enter"), self.events.index("lifecycle-enter"))
        self.assertLess(self.events.index("exact-unmount"), self.events.index("loop-detach"))
        self.assertTrue(attachment.closed)

    def test_unmount_failure_keeps_durable_intent_and_never_detaches(self):
        dependencies, _ = self.dependencies(
            unmount_operation=mock.Mock(side_effect=RuntimeError("unmount ambiguous"))
        )
        with self.assertRaisesRegex(RuntimeError, "unmount ambiguous"):
            actor.unmount_and_detach_recovery_workspace(
                self.state_dir, self.run_id, **dependencies
            )
        self.assertEqual(self.session.journal["state"], "unmount_intent")
        self.assertFalse(any(event == "loop-detach" for event in self.events))

    def test_loop_detach_failure_keeps_intent_and_never_claims_success(self):
        dependencies, _ = self.dependencies(
            loop_detacher=mock.Mock(side_effect=OSError("detach ambiguous"))
        )
        with self.assertRaisesRegex(OSError, "detach ambiguous"):
            actor.unmount_and_detach_recovery_workspace(
                self.state_dir, self.run_id, **dependencies
            )
        self.assertEqual(self.session.journal["state"], "loop_detach_intent")

    def test_retry_after_detach_only_accepts_proven_unbound_device(self):
        self.session.journal["state"] = "loop_detach_intent"
        self.session.journal["identity"]["current_mount"] = None
        dependencies, _ = self.dependencies(
            loop_opener=mock.Mock(side_effect=AssertionError("must not reopen as attached")),
            loop_detacher=mock.Mock(side_effect=AssertionError("must not repeat detach")),
        )
        result = actor.unmount_and_detach_recovery_workspace(
            self.state_dir, self.run_id, **dependencies
        )
        self.assertTrue(result["reconciled"])
        dependencies["loop_opener"].assert_not_called()
        dependencies["loop_detacher"].assert_not_called()
        self.assertEqual(self.session.journal["state"], "loop_detached")

    def test_retry_with_still_attached_loop_fails_closed(self):
        self.session.journal["state"] = "loop_detach_intent"
        self.session.journal["identity"]["current_mount"] = None
        dependencies, _ = self.dependencies(
            detached_verifier=mock.Mock(side_effect=ValueError("still attached"))
        )
        with self.assertRaisesRegex(ValueError, "still attached"):
            actor.unmount_and_detach_recovery_workspace(
                self.state_dir, self.run_id, **dependencies
            )
        self.assertEqual(self.session.journal["state"], "loop_detach_intent")

    def test_snapshot_identity_mismatch_blocks_before_unmount(self):
        self.session.journal["identity"]["snapshot"]["inode"] += 1
        dependencies, _ = self.dependencies()
        with self.assertRaisesRegex(ValueError, "snapshot directory identity changed"):
            actor.unmount_and_detach_recovery_workspace(
                self.state_dir, self.run_id, **dependencies
            )
        self.assertEqual(self.session.journal["state"], "recovery_snapshot_verified")
        self.assertNotIn("exact-unmount", self.events)

    def test_snapshot_content_corruption_blocks_before_unmount_and_detach(self):
        snapshot_file = self.snapshot_path / "marker.txt"
        snapshot_file.write_text("tampered recovery payload", encoding="utf-8")
        dependencies, _ = self.dependencies()

        with self.assertRaisesRegex(ValueError, "snapshot verification failed"):
            actor.unmount_and_detach_recovery_workspace(
                self.state_dir, self.run_id, **dependencies
            )

        self.assertEqual(self.session.journal["state"], "recovery_snapshot_verified")
        self.assertNotIn("exact-unmount", self.events)
        self.assertNotIn("loop-detach", self.events)
        self.assertEqual(snapshot_file.read_text(encoding="utf-8"), "tampered recovery payload")

    def test_truncated_snapshot_file_blocks_before_unmount_and_detach(self):
        snapshot_file = self.snapshot_path / "marker.txt"
        snapshot_file.write_bytes(b"")
        dependencies, _ = self.dependencies()

        with self.assertRaisesRegex(ValueError, "snapshot verification failed"):
            actor.unmount_and_detach_recovery_workspace(
                self.state_dir, self.run_id, **dependencies
            )

        self.assertEqual(self.session.journal["state"], "recovery_snapshot_verified")
        self.assertNotIn("exact-unmount", self.events)
        self.assertNotIn("loop-detach", self.events)
        self.assertEqual(snapshot_file.read_bytes(), b"")

    def test_watchdog_must_be_quiescent_before_unmount(self):
        dependencies, _ = self.dependencies(
            lease_verifier=lambda *args, **kwargs: {
                "stopped": False, "pending_jobs": [],
            }
        )
        with self.assertRaisesRegex(ValueError, "watchdog lease is not proven quiescent"):
            actor.unmount_and_detach_recovery_workspace(
                self.state_dir, self.run_id, **dependencies
            )
        self.assertNotIn("exact-unmount", self.events)

    def test_loop_identity_mismatch_blocks_before_unmount(self):
        dependencies, _ = self.dependencies(
            loop_verifier=lambda *args: {**self.loop, "minor": 99}
        )
        with self.assertRaisesRegex(ValueError, "differs from immutable journal"):
            actor.unmount_and_detach_recovery_workspace(
                self.state_dir, self.run_id, **dependencies
            )
        self.assertNotIn("exact-unmount", self.events)

    def test_mount_absence_failure_blocks_detach(self):
        self.session.journal["state"] = "unmounted"
        self.session.journal["identity"]["current_mount"] = None
        dependencies, _ = self.dependencies(
            mount_absence_verifier=mock.Mock(side_effect=ValueError("mount still present"))
        )
        with self.assertRaisesRegex(ValueError, "mount still present"):
            actor.unmount_and_detach_recovery_workspace(
                self.state_dir, self.run_id, **dependencies
            )
        self.assertEqual(self.session.journal["state"], "unmounted")
        self.assertNotIn("loop-detach", self.events)


    def _use_normal_initial_generation(self, state="snapshot_verified"):
        self.session.journal["state"] = state
        self.session.journal["identity"]["mount_history"] = [
            dict(self.generation, generation=1, mount_id="111", observed_revision=5)
        ]
        self.session.journal["identity"]["current_mount"] = (
            1 if state in {"snapshot_verified", "unmount_intent"} else None
        )

    def test_normal_unmount_forwards_exact_owner(self):
        self._use_normal_initial_generation()
        dependencies, _ = self.dependencies()

        def unmount(session, target, *, mounted_owner_uid):
            self.assertEqual(mounted_owner_uid, 1001)
            return self.unmount(session, target)

        dependencies["unmount_operation"] = unmount
        actor.unmount_and_detach_recovery_workspace(
            self.state_dir, self.run_id, mounted_owner_uid=1001, **dependencies
        )
        self.assertIn("exact-unmount", self.events)

    def test_normal_snapshot_unmounts_and_detaches_exact_initial_generation(self):
        self._use_normal_initial_generation()
        dependencies, attachment = self.dependencies()
        result = actor.unmount_and_detach_recovery_workspace(
            self.state_dir, self.run_id, **dependencies
        )
        self.assertEqual(result["state"], "loop_detached")
        self.assertEqual(result["mount_generation"], 1)
        self.assertEqual(self.session.journal["identity"]["current_mount"], None)
        self.assertEqual(
            [event for event in self.events if isinstance(event, tuple)],
            [
                ("transition", "snapshot_verified", "unmount_intent"),
                ("transition", "unmount_intent", "unmounted"),
                ("transition", "unmounted", "loop_detach_intent"),
                ("transition", "loop_detach_intent", "loop_detached"),
            ],
        )
        self.assertLess(self.events.index("exact-unmount"), self.events.index("loop-detach"))
        self.assertTrue(attachment.closed)

    def test_normal_unmount_intent_retry_keeps_generation_one(self):
        self._use_normal_initial_generation("unmount_intent")
        dependencies, _ = self.dependencies()
        result = actor.unmount_and_detach_recovery_workspace(
            self.state_dir, self.run_id, **dependencies
        )
        self.assertEqual(result["state"], "loop_detached")
        self.assertEqual(result["mount_generation"], 1)
        self.assertEqual(
            self.session.journal["state"], "loop_detached"
        )

    def test_normal_snapshot_rejects_recovery_mount_history_before_side_effects(self):
        self.session.journal["state"] = "snapshot_verified"
        dependencies, _ = self.dependencies()
        with self.assertRaisesRegex(ValueError, "normal snapshot state cannot consume a recovery mount history"):
            actor.unmount_and_detach_recovery_workspace(
                self.state_dir, self.run_id, **dependencies
            )
        self.assertNotIn("exact-unmount", self.events)
        self.assertNotIn("loop-detach", self.events)


if __name__ == "__main__":
    unittest.main()
