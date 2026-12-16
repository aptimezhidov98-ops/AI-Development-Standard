"""Unit tests for the schema-v8 recovery freeze/snapshot actor."""

from contextlib import contextmanager
import errno
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from scripts import recovery_freeze_snapshot as actor
from scripts import systemd_lease


class FakeSession:
    def __init__(self, journal, events):
        self.journal = journal
        self.events = events

    def read(self):
        return {
            **self.journal,
            "identity": {
                **self.journal["identity"],
                "snapshot": self.journal["identity"]["snapshot"],
            },
        }

    def transition(self, expected, new, identity_updates=None):
        if self.journal["state"] != expected:
            raise ValueError("unexpected test journal state")
        self.events.append(("transition", expected, new))
        self.journal["state"] = new
        self.journal["revision"] += 1
        if identity_updates:
            self.journal["identity"].update(identity_updates)
        return self.read()


class RecoveryFreezeSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(mode=0o700)
        (self.workspace / "result.txt").write_text("durable candidate result", encoding="utf-8")
        self.image = self.root / "workspace.img"
        self.image.write_bytes(b"image")
        self.run_id = "recovery-snapshot-run"
        self.token = "d" * 64
        parent = self.root.stat()
        target = self.workspace.stat()
        image = self.image.stat()
        self.workspace_identity = {
            "path": str(self.workspace),
            "parent_device": parent.st_dev,
            "parent_inode": parent.st_ino,
            "target_device": target.st_dev,
            "target_inode": target.st_ino,
        }
        self.image_identity = {
            "path": str(self.image),
            "parent_device": parent.st_dev,
            "parent_inode": parent.st_ino,
            "device": image.st_dev,
            "inode": image.st_ino,
            "size": image.st_size,
        }
        self.loop = {
            "path": "/dev/loop9", "major": 7, "minor": 9,
            "backing_device": image.st_dev, "backing_inode": image.st_ino,
            "offset": 0, "size_limit": 64 * 1024 * 1024,
        }
        self.lease = systemd_lease.systemd_lease_identity(self.run_id, self.token)
        self.generation = {
            "generation": 2,
            "mount_id": "92",
            "mount_namespace_device": 1,
            "mount_namespace_inode": 2,
            "observed_revision": 20,
            "target": str(self.workspace),
            "filesystem": "ext4",
            "source": self.loop["path"],
            "major": 7,
            "minor": 9,
        }
        self.journal = {
            "schema_version": 8,
            "run_id": self.run_id,
            "run_token": self.token,
            "state": "recovery_mounted",
            "revision": 20,
            "identity": {
                "workspace": self.workspace_identity,
                "image": self.image_identity,
                "loop": self.loop,
                "mount_history": [dict(self.generation, generation=1, mount_id="91",
                                       observed_revision=7), self.generation],
                "current_mount": 2,
                "lease": self.lease,
                "snapshot": None,
                "displaced": None,
                "candidate": None,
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

        parent_fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        target_fd = os.open(self.workspace, os.O_RDONLY | os.O_DIRECTORY)

        def target_opener(path, expected, **kwargs):
            return os.dup(parent_fd), os.dup(target_fd), (
                expected["target_device"], expected["target_inode"]
            )

        class Loop:
            def __init__(self, events):
                self.events = events

            def close(self):
                self.events.append("loop-close")

        loop_attachment = Loop(self.events)
        values = {
            "workspace_verifier": mock.Mock(),
            "image_verifier": lambda path, expected: None,
            "loop_opener": lambda journal: loop_attachment,
            "loop_verifier": lambda attachment, expected: self.loop,
            "lease_verifier": lambda *args, **kwargs: {"stopped": True, "pending_jobs": []},
            "candidate_inspector": mock.Mock(),
            "mount_observer": lambda *args: {},
            "syncfs_fn": lambda fd: self.events.append("syncfs"),
            "ioctl_fn": self.ioctl,
            "open_fn": os.open,
        }
        values.update(overrides)
        self.addCleanup(os.close, parent_fd)
        self.addCleanup(os.close, target_fd)
        patches = (
            mock.patch.object(actor.helper, "workspace_ownership_lock", ownership_lock),
            mock.patch.object(actor.helper, "lifecycle_session", lifecycle_session),
            mock.patch.object(actor.helper, "assert_workspace_unowned"),
            mock.patch.object(actor.helper, "_open_workspace_target", side_effect=target_opener),
            mock.patch.object(actor, "_verify_live_mount", side_effect=lambda *a, **k: {"mount_id": "92"}),
        )
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        return values

    def ioctl(self, fd, request):
        self.events.append("freeze" if request == actor._FIFREEZE else "thaw")

    def test_freeze_manifest_snapshot_thaw_and_journal_order(self):
        dependencies = self.dependencies()
        result = actor.freeze_and_snapshot_recovery_workspace(
            self.state_dir, self.run_id, **dependencies
        )
        self.assertEqual(result["state"], "recovery_snapshot_verified")
        self.assertEqual(self.session.journal["identity"]["snapshot"], result["snapshot"])
        self.assertEqual(self.session.journal["identity"]["current_mount"], 2)
        self.assertEqual(
            [event for event in self.events if isinstance(event, tuple) and event[0] == "transition"],
            [
                ("transition", "recovery_mounted", "recovery_freeze_intent"),
                ("transition", "recovery_freeze_intent", "recovery_frozen"),
                ("transition", "recovery_frozen", "recovery_snapshot_copying"),
                ("transition", "recovery_snapshot_copying", "recovery_snapshot_verified"),
            ],
        )
        self.assertLess(self.events.index("ownership-enter"), self.events.index("lifecycle-enter"))
        self.assertLess(self.events.index("syncfs"), self.events.index("freeze"))
        self.assertLess(self.events.index("freeze"), self.events.index("thaw"))
        self.assertTrue((self.state_dir / actor._manifest_name(self.run_id)).is_file())
        self.assertEqual(
            (Path(result["snapshot"]["path"]) / "result.txt").read_text(encoding="utf-8"),
            "durable candidate result",
        )

    def test_stage_observer_reports_allowlisted_snapshot_substages_in_order(self):
        stages = []
        result = actor.freeze_and_snapshot_recovery_workspace(
            self.state_dir, self.run_id,
            **self.dependencies(stage_observer=stages.append),
        )
        self.assertEqual(result["state"], "recovery_snapshot_verified")
        self.assertEqual(stages[0], "validate_run_id")
        self.assertLess(stages.index("freeze_filesystem"), stages.index("create_snapshot"))
        self.assertLess(stages.index("create_snapshot"), stages.index("thaw_filesystem"))
        self.assertTrue(all(stage in actor._DIAGNOSTIC_STAGES for stage in stages))

    def test_normal_failure_keeps_original_stage_despite_cleanup(self):
        self._prepare_normal_finalization()
        stages = []
        dependencies = self.dependencies(
            stage_observer=stages.append,
            syncfs_fn=mock.Mock(side_effect=OSError("sync failed")),
        )
        with self.assertRaisesRegex(OSError, "sync failed"):
            actor.freeze_and_snapshot_recovery_workspace(
                self.state_dir, self.run_id, mounted_owner_uid=1001, **dependencies
            )
        self.assertEqual(stages[-1], "sync_filesystem")
        self.assertIn("loop-close", self.events)
        self.assertEqual(actor.helper._open_workspace_target.call_args.kwargs[
            "mounted_owner_uid"], 1001)

    def test_recovery_rejects_normal_launcher_override(self):
        with self.assertRaisesRegex(ValueError, "normal"):
            actor.freeze_and_snapshot_recovery_workspace(
                self.state_dir, self.run_id, mounted_owner_uid=1001, **self.dependencies()
            )

    def test_stage_observer_rejects_non_allowlisted_stage(self):
        with self.assertRaisesRegex(ValueError, "not allowlisted"):
            actor._observe_stage(lambda stage: None, "secret-run-token")

    def test_retry_accepts_complete_existing_snapshot_only_after_manifest_verification(self):
        dependencies = self.dependencies()
        real_creator = actor.workspace_snapshot.create_verified_snapshot

        def create_then_interrupt(source, destination):
            real_creator(source, destination)
            raise RuntimeError("simulated process loss after completed copy")

        dependencies["snapshot_creator"] = create_then_interrupt
        with self.assertRaisesRegex(RuntimeError, "simulated process loss"):
            actor.freeze_and_snapshot_recovery_workspace(
                self.state_dir, self.run_id, **dependencies
            )
        destination = actor._snapshot_path(str(self.workspace), self.run_id)
        self.assertTrue((destination / "result.txt").is_file())
        self.assertEqual(self.session.journal["state"], "recovery_snapshot_copying")

        retry_dependencies = self.dependencies()
        def retry_ioctl(fd, request):
            if request == actor._FITHAW:
                raise OSError(errno.EINVAL, "filesystem already thawed")
            self.events.append("freeze" if request == actor._FIFREEZE else "thaw")
        retry_dependencies["ioctl_fn"] = retry_ioctl
        retry_dependencies["snapshot_creator"] = mock.Mock(
            side_effect=AssertionError("complete existing snapshot must not be recopied")
        )
        result = actor.freeze_and_snapshot_recovery_workspace(
            self.state_dir, self.run_id, **retry_dependencies
        )
        self.assertEqual(result["state"], "recovery_snapshot_verified")
        retry_dependencies["snapshot_creator"].assert_not_called()

    def test_snapshot_destination_cannot_alias_another_run_workspace(self):
        destination = actor._snapshot_path(str(self.workspace), self.run_id)
        (self.state_dir / "other.json").write_text("fixture", encoding="utf-8")
        other_journal = {
            "identity": {
                "workspace": {"path": str(destination)},
                "image": {"path": str(self.root / "other.img")},
                "snapshot": None,
                "displaced": None,
            }
        }
        state_fd = os.open(self.state_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with mock.patch.object(
                actor.helper, "_read_journal_at", return_value=other_journal
            ):
                with self.assertRaisesRegex(ValueError, "reserved by another run"):
                    actor._assert_snapshot_unreserved(
                        state_fd, self.run_id, destination
                    )
        finally:
            os.close(state_fd)

    def test_preexisting_snapshot_without_durable_manifest_is_not_adopted(self):
        destination = actor._snapshot_path(str(self.workspace), self.run_id)
        destination.mkdir(mode=0o700)
        sentinel = destination / "keep.txt"
        sentinel.write_text("unowned data", encoding="utf-8")
        dependencies = self.dependencies()

        with self.assertRaisesRegex(ValueError, "without a durable source manifest"):
            actor.freeze_and_snapshot_recovery_workspace(
                self.state_dir, self.run_id, **dependencies
            )

        self.assertEqual(sentinel.read_text(encoding="utf-8"), "unowned data")
        self.assertFalse((self.state_dir / actor._manifest_name(self.run_id)).exists())
        self.assertEqual(self.session.journal["state"], "recovery_frozen")

    def test_partial_snapshot_is_preserved_and_never_overwritten(self):
        dependencies = self.dependencies()
        destination = actor._snapshot_path(str(self.workspace), self.run_id)

        def create_partial(source, target):
            target.mkdir(mode=0o700)
            (target / "untrusted-partial").write_text("keep", encoding="utf-8")
            raise OSError("interrupted partial copy")

        dependencies["snapshot_creator"] = create_partial
        with self.assertRaisesRegex(OSError, "partial copy"):
            actor.freeze_and_snapshot_recovery_workspace(
                self.state_dir, self.run_id, **dependencies
            )
        partial = destination / "untrusted-partial"
        self.assertEqual(partial.read_text(encoding="utf-8"), "keep")
        self.assertEqual(self.session.journal["state"], "recovery_snapshot_copying")

        retry = self.dependencies()
        retry["snapshot_verifier"] = mock.Mock(
            side_effect=ValueError("snapshot verification failed")
        )
        retry["ioctl_fn"] = lambda fd, request: (
            (_ for _ in ()).throw(OSError(errno.EINVAL, "already thawed"))
            if request == actor._FITHAW else self.events.append("freeze")
        )
        with self.assertRaisesRegex(ValueError, "snapshot verification failed"):
            actor.freeze_and_snapshot_recovery_workspace(
                self.state_dir, self.run_id, **retry
            )
        self.assertEqual(partial.read_text(encoding="utf-8"), "keep")
        self.assertEqual(self.session.journal["state"], "recovery_snapshot_copying")


    def test_enospc_during_snapshot_copy_keeps_intent_partial_data_and_thaws(self):
        dependencies = self.dependencies()
        destination = actor._snapshot_path(str(self.workspace), self.run_id)

        def exhaust_space(source, target):
            target.mkdir(mode=0o700)
            (target / "partial.bin").write_bytes(b"partial snapshot data")
            raise OSError(errno.ENOSPC, "No space left on device")

        dependencies["snapshot_creator"] = exhaust_space
        with self.assertRaises(OSError) as raised:
            actor.freeze_and_snapshot_recovery_workspace(
                self.state_dir, self.run_id, **dependencies
            )

        self.assertEqual(raised.exception.errno, errno.ENOSPC)
        self.assertEqual(
            (destination / "partial.bin").read_bytes(),
            b"partial snapshot data",
        )
        self.assertEqual(self.session.journal["state"], "recovery_snapshot_copying")
        self.assertIsNone(self.session.journal["identity"]["snapshot"])
        self.assertTrue((self.state_dir / actor._manifest_name(self.run_id)).is_file())
        self.assertLess(self.events.index("freeze"), self.events.index("thaw"))

        retry = self.dependencies()
        retry["snapshot_creator"] = mock.Mock(
            side_effect=AssertionError("partial snapshot must never be overwritten")
        )
        retry["snapshot_verifier"] = mock.Mock(
            side_effect=ValueError("snapshot verification failed")
        )
        retry["ioctl_fn"] = lambda fd, request: (
            (_ for _ in ()).throw(OSError(errno.EINVAL, "already thawed"))
            if request == actor._FITHAW else self.events.append("freeze")
        )
        with self.assertRaisesRegex(ValueError, "snapshot verification failed"):
            actor.freeze_and_snapshot_recovery_workspace(
                self.state_dir, self.run_id, **retry
            )
        retry["snapshot_creator"].assert_not_called()
        self.assertEqual(
            (destination / "partial.bin").read_bytes(),
            b"partial snapshot data",
        )
        self.assertEqual(self.session.journal["state"], "recovery_snapshot_copying")
        self.assertIsNone(self.session.journal["identity"]["snapshot"])

    def test_syncfs_failure_does_not_create_freeze_intent_or_freeze(self):
        dependencies = self.dependencies()
        dependencies["syncfs_fn"] = mock.Mock(side_effect=OSError("syncfs failed"))

        with self.assertRaisesRegex(OSError, "syncfs failed"):
            actor.freeze_and_snapshot_recovery_workspace(
                self.state_dir, self.run_id, **dependencies
            )

        self.assertEqual(self.session.journal["state"], "recovery_mounted")
        self.assertFalse(any(isinstance(event, str) and event == "freeze" for event in self.events))
        self.assertFalse((self.state_dir / actor._manifest_name(self.run_id)).exists())

    def test_freeze_ioctl_failure_preserves_durable_intent(self):
        dependencies = self.dependencies()

        def fail_freeze(fd, request):
            if request == actor._FIFREEZE:
                raise OSError("freeze ioctl failed")
            self.events.append("thaw")

        dependencies["ioctl_fn"] = fail_freeze
        with self.assertRaisesRegex(OSError, "freeze ioctl failed"):
            actor.freeze_and_snapshot_recovery_workspace(
                self.state_dir, self.run_id, **dependencies
            )

        self.assertEqual(self.session.journal["state"], "recovery_freeze_intent")
        self.assertNotIn("thaw", self.events)
        self.assertFalse((self.state_dir / actor._manifest_name(self.run_id)).exists())

    def test_manifest_publication_failure_thaws_and_keeps_frozen_boundary(self):
        dependencies = self.dependencies()
        with mock.patch.object(
            actor, "_publish_manifest", side_effect=OSError("manifest fsync failed")
        ):
            with self.assertRaisesRegex(OSError, "manifest fsync failed"):
                actor.freeze_and_snapshot_recovery_workspace(
                    self.state_dir, self.run_id, **dependencies
                )

        self.assertEqual(self.session.journal["state"], "recovery_frozen")
        self.assertLess(self.events.index("freeze"), self.events.index("thaw"))
        self.assertFalse((self.state_dir / actor._manifest_name(self.run_id)).exists())

    def test_source_change_after_snapshot_copy_is_not_marked_verified(self):
        dependencies = self.dependencies()
        real_creator = actor.workspace_snapshot.create_verified_snapshot

        def create_then_mutate(source, destination):
            real_creator(source, destination)
            (self.workspace / "result.txt").write_text("changed after copy", encoding="utf-8")

        dependencies["snapshot_creator"] = create_then_mutate
        with self.assertRaisesRegex(ValueError, "changed during recovery snapshot"):
            actor.freeze_and_snapshot_recovery_workspace(
                self.state_dir, self.run_id, **dependencies
            )

        self.assertEqual(self.session.journal["state"], "recovery_snapshot_copying")
        self.assertEqual((self.workspace / "result.txt").read_text(encoding="utf-8"), "changed after copy")
        self.assertLess(self.events.index("freeze"), self.events.index("thaw"))
        self.assertIsNone(self.session.journal["identity"]["snapshot"])

    def test_ambiguous_thaw_failure_never_records_snapshot_verified(self):
        dependencies = self.dependencies()
        attempts = []

        def fail_thaw(fd, request):
            if request == actor._FIFREEZE:
                self.events.append("freeze")
                return
            attempts.append(request)
            raise OSError("thaw result is ambiguous")

        dependencies["ioctl_fn"] = fail_thaw
        with self.assertRaisesRegex(RuntimeError, "failed to release the recovery filesystem freeze"):
            actor.freeze_and_snapshot_recovery_workspace(
                self.state_dir, self.run_id, **dependencies
            )

        self.assertEqual(len(attempts), 2)
        self.assertEqual(self.session.journal["state"], "recovery_snapshot_copying")
        self.assertIsNone(self.session.journal["identity"]["snapshot"])

    def test_mount_generation_mismatch_fails_before_sync_or_freeze(self):
        dependencies = self.dependencies()
        dependencies["syncfs_fn"] = mock.Mock()
        with mock.patch.object(
            actor, "_verify_live_mount", side_effect=ValueError("mount generation changed")
        ):
            with self.assertRaisesRegex(ValueError, "mount generation changed"):
                actor.freeze_and_snapshot_recovery_workspace(
                    self.state_dir, self.run_id, **dependencies
                )

        dependencies["syncfs_fn"].assert_not_called()
        self.assertEqual(self.session.journal["state"], "recovery_mounted")
        self.assertNotIn("freeze", self.events)


    def _prepare_normal_finalization(self):
        identity = self.session.journal["identity"]
        initial_generation = dict(
            identity["mount_history"][0],
            generation=1,
        )
        identity["mount_history"] = [initial_generation]
        identity["current_mount"] = 1
        self.session.journal["state"] = "lease_stopped"

    def test_normal_finalization_freezes_and_snapshots_from_lease_stopped(self):
        self._prepare_normal_finalization()
        dependencies = self.dependencies()

        result = actor.freeze_and_snapshot_recovery_workspace(
            self.state_dir, self.run_id, **dependencies
        )

        self.assertEqual(result["state"], "snapshot_verified")
        self.assertEqual(self.session.journal["state"], "snapshot_verified")
        self.assertEqual(self.session.journal["identity"]["current_mount"], 1)
        self.assertEqual(self.session.journal["identity"]["snapshot"], result["snapshot"])
        transitions = [
            event for event in self.events
            if isinstance(event, tuple) and event[0] == "transition"
        ]
        self.assertEqual(
            transitions,
            [
                ("transition", "lease_stopped", "freeze_intent"),
                ("transition", "freeze_intent", "frozen"),
                ("transition", "frozen", "snapshot_copying"),
                ("transition", "snapshot_copying", "snapshot_verified"),
            ],
        )
        self.assertLess(self.events.index("syncfs"), self.events.index("freeze"))
        self.assertLess(self.events.index("freeze"), self.events.index("thaw"))
        self.assertEqual(
            (Path(result["snapshot"]["path"]) / "result.txt").read_text(encoding="utf-8"),
            "durable candidate result",
        )

    def test_normal_finalization_retry_reuses_manifest_and_never_overwrites_partial_snapshot(self):
        self._prepare_normal_finalization()
        dependencies = self.dependencies()
        real_creator = actor.workspace_snapshot.create_verified_snapshot

        def create_then_interrupt(source, destination):
            real_creator(source, destination)
            raise RuntimeError("simulated process interruption after snapshot copy")

        dependencies["snapshot_creator"] = create_then_interrupt
        with self.assertRaisesRegex(RuntimeError, "simulated process interruption"):
            actor.freeze_and_snapshot_recovery_workspace(
                self.state_dir, self.run_id, **dependencies
            )
        destination = actor._snapshot_path(str(self.workspace), self.run_id)
        self.assertEqual(self.session.journal["state"], "snapshot_copying")

        retry = self.dependencies()
        retry["snapshot_creator"] = mock.Mock(
            side_effect=AssertionError("existing snapshot must not be recopied")
        )
        result = actor.freeze_and_snapshot_recovery_workspace(
            self.state_dir, self.run_id, **retry
        )
        self.assertEqual(result["state"], "snapshot_verified")
        retry["snapshot_creator"].assert_not_called()
        self.assertEqual(
            (destination / "result.txt").read_text(encoding="utf-8"),
            "durable candidate result",
        )

    def test_normal_finalization_requires_candidate_scope_to_be_inactive_and_empty(self):
        self._prepare_normal_finalization()
        self.session.journal["identity"]["candidate"] = {
            "scope_unit": "candidate-test.scope",
            "argv_sha256": "a" * 64,
            "adapter_id": "test-agent",
            "launch_intent_revision": 9,
        }
        dependencies = self.dependencies()
        dependencies["candidate_inspector"] = lambda *args, **kwargs: {
            "active_state": "inactive",
            "sub_state": "dead",
            "populated": False,
            "empty": False,
        }
        with self.assertRaisesRegex(ValueError, "quiescent and empty"):
            actor.freeze_and_snapshot_recovery_workspace(
                self.state_dir, self.run_id, **dependencies
            )
        self.assertEqual(self.session.journal["state"], "lease_stopped")
        self.assertNotIn("freeze", self.events)



if __name__ == "__main__":
    unittest.main()
