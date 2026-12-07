"""Tests for fail-closed schema-v8 recovery remounting."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import ext4_workspace_helper as helper
from scripts import recovery_remount
from scripts import systemd_lease


class RecoveryRemountTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(mode=0o700)
        self.image = self.root / "run.img"
        self.image.write_bytes(b"fixture")
        self.run_id = "remount-run"
        self.token = "c" * 64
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
            "size": 64 * 1024 * 1024,
            "byte_limit": 64 * 1024 * 1024,
            "inode_limit": 1024,
        }
        self.loop_identity = {
            "path": "/dev/loop8",
            "major": 7,
            "minor": 8,
            "backing_device": image.st_dev,
            "backing_inode": image.st_ino,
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
        for before, after in (
            ("image_created", "filesystem_format_intent"),
            ("filesystem_format_intent", "filesystem_formatted"),
            ("filesystem_formatted", "loop_attach_intent"),
        ):
            helper.transition_journal(self.state_dir, self.run_id, before, after)
        helper.transition_journal(
            self.state_dir, self.run_id, "loop_attach_intent", "loop_attached",
            {"loop": self.loop_identity},
        )
        helper.transition_journal(
            self.state_dir, self.run_id, "loop_attached", "mount_intent"
        )
        helper.record_initial_mount(self.state_dir, self.run_id, {
            "mount_id": "80",
            "target": str(self.workspace),
            "filesystem": "ext4",
            "source": self.loop_identity["path"],
            "major": self.loop_identity["major"],
            "minor": self.loop_identity["minor"],
            "mount_namespace_device": 1,
            "mount_namespace_inode": 2,
        })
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
            session.transition("recovery_required", "recovery_inspection_intent")
            session.transition("recovery_inspection_intent", "recovery_inspected")

    def dependencies(self, **overrides):
        class FakeLoop:
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

        loop = FakeLoop()
        mount_calls = []
        close_calls = []
        new_mount = {
            "mount_id": "81",
            "mount_namespace_device": 1,
            "mount_namespace_inode": 2,
            "target": str(self.workspace),
            "filesystem": "ext4",
            "source": self.loop_identity["path"],
            "major": self.loop_identity["major"],
            "minor": self.loop_identity["minor"],
        }
        values = {
            "workspace_verifier": lambda path, expected: expected,
            "image_verifier": lambda path, expected: None,
            "loop_opener": lambda journal: loop,
            "loop_verifier": lambda attachment, expected: self.loop_identity,
            "target_opener": lambda path, expected: (
                100, 101, (expected["target_device"], expected["target_inode"])
            ),
            "mount_absence_verifier": lambda path, device, inode: {
                "mount_namespace_device": device,
                "mount_namespace_inode": inode,
            },
            "lease_verifier": lambda lease, run_id, token, runner: {
                "stopped": True,
                "pending_jobs": [],
            },
            "candidate_inspector": mock.Mock(),
            "mount_operation": lambda source, target_fd: mount_calls.append((source, target_fd)),
            "mount_observer": lambda path, loop_identity: new_mount,
            "close_fd": lambda fd: close_calls.append(fd),
        }
        values.update(overrides)
        return values, loop, mount_calls, close_calls, new_mount

    def test_remount_rechecks_all_evidence_and_records_next_generation(self):
        dependencies, loop, mount_calls, close_calls, new_mount = self.dependencies()
        result = recovery_remount.remount_recovery_workspace(
            self.state_dir, self.run_id, **dependencies
        )
        self.assertEqual(result["state"], "recovery_mounted")
        self.assertEqual(result["generation"], 2)
        self.assertEqual(mount_calls, [(self.loop_identity["path"], 101)])
        self.assertEqual(close_calls, [101, 100])
        self.assertTrue(loop.closed)
        journal = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal["state"], "recovery_mounted")
        self.assertEqual(journal["identity"]["current_mount"], 2)
        self.assertEqual(len(journal["identity"]["mount_history"]), 2)
        self.assertEqual(journal["identity"]["mount_history"][-1]["mount_id"], new_mount["mount_id"])

    def test_mount_conflict_prevents_mount_and_keeps_inspected_state(self):
        loop_opener = mock.Mock(side_effect=AssertionError("loop must not be opened before mount absence is proven"))
        dependencies, loop, mount_calls, _, _ = self.dependencies(
            loop_opener=loop_opener,
            mount_absence_verifier=mock.Mock(
                side_effect=ValueError("unexpected mount at workspace target")
            )
        )
        with self.assertRaisesRegex(ValueError, "unexpected mount"):
            recovery_remount.remount_recovery_workspace(
                self.state_dir, self.run_id, **dependencies
            )
        self.assertEqual(mount_calls, [])
        self.assertFalse(loop.closed)
        loop_opener.assert_not_called()
        self.assertEqual(
            helper.read_journal(self.state_dir, self.run_id)["state"],
            "recovery_inspected",
        )

    def test_post_mount_observation_failure_leaves_intent_and_does_not_rollback(self):
        dependencies, loop, mount_calls, _, _ = self.dependencies(
            mount_observer=mock.Mock(side_effect=ValueError("mount observation ambiguous"))
        )
        with self.assertRaisesRegex(ValueError, "observation ambiguous"):
            recovery_remount.remount_recovery_workspace(
                self.state_dir, self.run_id, **dependencies
            )
        self.assertEqual(mount_calls, [(self.loop_identity["path"], 101)])
        self.assertTrue(loop.closed)
        journal = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal["state"], "recovery_mount_intent")
        self.assertIsNone(journal["identity"]["current_mount"])
        self.assertEqual(len(journal["identity"]["mount_history"]), 1)

    @unittest.skipUnless(hasattr(os, "fork"), "requires POSIX fork semantics")
    def test_process_exit_after_recovery_mount_intent_before_side_effect_retries(self):
        dependencies, _, _, _, _ = self.dependencies()

        pid = os.fork()
        if pid == 0:
            try:
                def intent_then_die(source, target_fd):
                    os._exit(91)

                child_dependencies = dict(dependencies)
                child_dependencies["mount_operation"] = intent_then_die
                recovery_remount.remount_recovery_workspace(
                    self.state_dir, self.run_id, **child_dependencies
                )
            except BaseException:
                os._exit(92)
            os._exit(93)

        _, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFEXITED(status))
        self.assertEqual(os.WEXITSTATUS(status), 91)
        self.assertEqual(
            helper.read_journal(self.state_dir, self.run_id)["state"],
            "recovery_mount_intent",
        )

        retry, _, mount_calls, _, _ = self.dependencies()
        result = recovery_remount.remount_recovery_workspace(
            self.state_dir, self.run_id, **retry
        )
        self.assertEqual(result["state"], "recovery_mounted")
        self.assertEqual(result["generation"], 2)
        self.assertEqual(mount_calls, [(self.loop_identity["path"], 101)])

    @unittest.skipUnless(hasattr(os, "fork"), "requires POSIX fork semantics")
    def test_process_exit_after_mount_side_effect_never_stacks_a_second_mount(self):
        marker = self.root / "simulated-live-recovery-mount"
        dependencies, _, _, _, _ = self.dependencies()

        pid = os.fork()
        if pid == 0:
            try:
                def mount_then_die(source, target_fd):
                    marker.write_text(source, encoding="utf-8")
                    os._exit(94)

                child_dependencies = dict(dependencies)
                child_dependencies["mount_operation"] = mount_then_die
                recovery_remount.remount_recovery_workspace(
                    self.state_dir, self.run_id, **child_dependencies
                )
            except BaseException:
                os._exit(95)
            os._exit(96)

        _, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFEXITED(status))
        self.assertEqual(os.WEXITSTATUS(status), 94)
        self.assertEqual(marker.read_text(encoding="utf-8"), self.loop_identity["path"])
        self.assertEqual(
            helper.read_journal(self.state_dir, self.run_id)["state"],
            "recovery_mount_intent",
        )

        loop_opener = mock.Mock(
            side_effect=AssertionError("loop must not be opened while the target is occupied")
        )

        def observe_existing_target(path, device, inode):
            if marker.exists():
                raise ValueError("unexpected mount at workspace target")
            return {"mount_namespace_device": device, "mount_namespace_inode": inode}

        retry, _, mount_calls, _, _ = self.dependencies(
            loop_opener=loop_opener,
            mount_absence_verifier=observe_existing_target,
        )
        with self.assertRaisesRegex(ValueError, "unexpected mount"):
            recovery_remount.remount_recovery_workspace(
                self.state_dir, self.run_id, **retry
            )
        loop_opener.assert_not_called()
        self.assertEqual(mount_calls, [])
        self.assertEqual(
            helper.read_journal(self.state_dir, self.run_id)["state"],
            "recovery_mount_intent",
        )

    @unittest.skipUnless(hasattr(os, "fork"), "requires POSIX fork semantics")
    def test_process_exit_after_mount_observation_before_journalization_blocks_retry(self):
        marker = self.root / "observed-live-recovery-mount"
        dependencies, _, _, _, _ = self.dependencies()

        pid = os.fork()
        if pid == 0:
            try:
                child_dependencies = dict(dependencies)
                child_dependencies["mount_operation"] = (
                    lambda source, target_fd: marker.write_text(source, encoding="utf-8")
                )
                loop_checks = {"count": 0}
                original_loop_verifier = child_dependencies["loop_verifier"]

                def verify_loop_then_die(attachment, expected):
                    loop_checks["count"] += 1
                    observed = original_loop_verifier(attachment, expected)
                    if loop_checks["count"] == 2:
                        os._exit(97)
                    return observed

                child_dependencies["loop_verifier"] = verify_loop_then_die
                recovery_remount.remount_recovery_workspace(
                    self.state_dir, self.run_id, **child_dependencies
                )
            except BaseException:
                os._exit(98)
            os._exit(99)

        _, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFEXITED(status))
        self.assertEqual(os.WEXITSTATUS(status), 97)
        self.assertEqual(marker.read_text(encoding="utf-8"), self.loop_identity["path"])
        self.assertEqual(
            helper.read_journal(self.state_dir, self.run_id)["state"],
            "recovery_mount_intent",
        )

        loop_opener = mock.Mock(
            side_effect=AssertionError("loop must not be opened while the target is occupied")
        )

        def observe_existing_target(path, device, inode):
            if marker.exists():
                raise ValueError("unexpected mount at workspace target")
            return {"mount_namespace_device": device, "mount_namespace_inode": inode}

        retry, _, mount_calls, _, _ = self.dependencies(
            loop_opener=loop_opener,
            mount_absence_verifier=observe_existing_target,
        )
        with self.assertRaisesRegex(ValueError, "unexpected mount"):
            recovery_remount.remount_recovery_workspace(
                self.state_dir, self.run_id, **retry
            )
        loop_opener.assert_not_called()
        self.assertEqual(mount_calls, [])
        self.assertEqual(
            helper.read_journal(self.state_dir, self.run_id)["state"],
            "recovery_mount_intent",
        )

    @unittest.skipUnless(hasattr(os, "fork"), "requires POSIX fork semantics")
    def test_process_exit_after_generation_journalization_keeps_verified_mounted_state(self):
        dependencies, _, _, _, _ = self.dependencies()
        original_record = helper.LifecycleSession.record_recovery_mount

        pid = os.fork()
        if pid == 0:
            try:
                def record_then_die(session, observation):
                    result = original_record(session, observation)
                    os._exit(100)
                    return result

                with mock.patch.object(
                    helper.LifecycleSession,
                    "record_recovery_mount",
                    new=record_then_die,
                ):
                    recovery_remount.remount_recovery_workspace(
                        self.state_dir, self.run_id, **dependencies
                    )
            except BaseException:
                os._exit(101)
            os._exit(102)

        _, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFEXITED(status))
        self.assertEqual(os.WEXITSTATUS(status), 100)
        journal = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal["state"], "recovery_mounted")
        self.assertEqual(journal["identity"]["current_mount"], 2)
        self.assertEqual(len(journal["identity"]["mount_history"]), 2)

        retry, _, mount_calls, _, _ = self.dependencies()
        with self.assertRaisesRegex(ValueError, "not at a retryable recovery remount boundary"):
            recovery_remount.remount_recovery_workspace(
                self.state_dir, self.run_id, **retry
            )
        self.assertEqual(mount_calls, [])

    def test_active_candidate_scope_prevents_mount(self):
        candidate = {
            "scope_unit": "unused",
            "argv_sha256": "a" * 64,
            "adapter_id": "test-adapter",
            "launch_intent_revision": 1,
        }
        with helper.lifecycle_session(self.state_dir, self.run_id) as session:
            current = session.read()
            from scripts.candidate_scope import candidate_scope_unit
            candidate["scope_unit"] = candidate_scope_unit(self.run_id, self.token)
            current["identity"]["candidate"] = candidate
            helper._validate_journal(current)
            helper._write_journal_locked(session._dir_fd, self.run_id, current)
        dependencies, _, mount_calls, _, _ = self.dependencies(
            candidate_inspector=lambda *args, **kwargs: {
                "active_state": "active",
                "sub_state": "running",
                "populated": True,
            }
        )
        with self.assertRaisesRegex(ValueError, "not proven quiescent"):
            recovery_remount.remount_recovery_workspace(
                self.state_dir, self.run_id, **dependencies
            )
        self.assertEqual(mount_calls, [])
        self.assertEqual(
            helper.read_journal(self.state_dir, self.run_id)["state"],
            "recovery_inspected",
        )


if __name__ == "__main__":
    unittest.main()
