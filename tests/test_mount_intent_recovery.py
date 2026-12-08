"""Adversarial tests for exact-namespace recovery of an interrupted initial mount."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import ext4_workspace_helper as helper
from scripts import mount_namespace_witness
from scripts import mount_intent_recovery
from scripts import systemd_lease


class FakeAttachment:
    def __init__(self, identity):
        self.identity = identity
        self.closed = False

    def journal_identity(self):
        return dict(self.identity)

    def close(self):
        self.closed = True


class MountIntentRecoveryTests(unittest.TestCase):
    BYTE_LIMIT = 16 * 1024 * 1024
    INODE_LIMIT = 128

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state_dir = self.root / "state"
        self.workspace_parent = self.root / "workspaces"
        self.image_parent = self.root / "images"
        for path in (self.state_dir, self.workspace_parent, self.image_parent):
            path.mkdir(mode=0o700)
        self.run_id = "mount-intent-recovery"
        self.token = "d" * 64
        self.workspace = self.workspace_parent / self.run_id
        self.workspace.mkdir(mode=0o700)
        self.image = self.image_parent / f"{self.run_id}.img"
        self.namespace = {"device": 9, "inode": 99001}
        self.mountinfo = self.root / "mountinfo"
        self.mountinfo.write_text("", encoding="utf-8")
        self._create_mount_intent()

    def tearDown(self):
        self.temp.cleanup()

    def _create_mount_intent(self):
        initial = helper.create_initial_workspace_journal(
            self.state_dir,
            self.run_id,
            self.workspace,
            self.image,
            self.BYTE_LIMIT,
            self.INODE_LIMIT,
            run_token=self.token,
        )
        with self.image.open("wb") as stream:
            stream.truncate(self.BYTE_LIMIT)
        image = self.image.stat()
        image_parent = self.image_parent.stat()
        self.workspace_identity = initial["identity"]["workspace"]
        self.image_identity = {
            "path": str(self.image),
            "parent_device": image_parent.st_dev,
            "parent_inode": image_parent.st_ino,
            "device": image.st_dev,
            "inode": image.st_ino,
            "size": self.BYTE_LIMIT,
            "byte_limit": self.BYTE_LIMIT,
            "inode_limit": self.INODE_LIMIT,
        }
        self.loop_identity = {
            "path": "/dev/loop17",
            "major": 7,
            "minor": 17,
            "backing_device": image.st_dev,
            "backing_inode": image.st_ino,
            "offset": 0,
            "size_limit": self.BYTE_LIMIT,
        }
        self.attachment = FakeAttachment(self.loop_identity)
        self.mount_observation = {
            "mount_id": "44",
            "mount_namespace_device": self.namespace["device"],
            "mount_namespace_inode": self.namespace["inode"],
            "target": str(self.workspace),
            "filesystem": "ext4",
            "source": self.loop_identity["path"],
            "major": self.loop_identity["major"],
            "minor": self.loop_identity["minor"],
        }
        helper.transition_journal(
            self.state_dir, self.run_id, "image_create_intent", "image_created",
            {"image": {
                "device": self.image_identity["device"],
                "inode": self.image_identity["inode"],
                "size": self.image_identity["size"],
            }},
        )
        helper.transition_journal(
            self.state_dir, self.run_id, "image_created", "filesystem_format_intent"
        )
        helper.transition_journal(
            self.state_dir, self.run_id, "filesystem_format_intent", "filesystem_formatted"
        )
        helper.transition_journal(
            self.state_dir, self.run_id, "filesystem_formatted", "loop_attach_intent"
        )
        helper.transition_journal(
            self.state_dir, self.run_id, "loop_attach_intent", "loop_attached",
            {"loop": self.loop_identity},
        )
        with helper.workspace_ownership_lock(self.state_dir) as state_dir_fd:
            with helper.lifecycle_session(self.state_dir, self.run_id) as session:
                mount_namespace_witness.publish_witness_at(
                    state_dir_fd, session.read(), self.namespace
                )
        helper.transition_journal(
            self.state_dir, self.run_id, "loop_attached", "mount_intent"
        )

    def _mountinfo_line(self, observation=None):
        value = observation or self.mount_observation
        return (
            f'{value["mount_id"]} 25 {value["major"]}:{value["minor"]} / '
            f'{value["target"]} rw,relatime - {value["filesystem"]} '
            f'{value["source"]} rw\n'
        )

    def dependencies(self, **overrides):
        mount_calls = []
        close_calls = []

        def mount_operation(source, target_fd):
            mount_calls.append((source, target_fd))
            self.mountinfo.write_text(self._mountinfo_line(), encoding="utf-8")

        values = {
            "namespace_capturer": lambda path: dict(self.namespace),
            "image_verifier": lambda path, expected: None,
            "loop_discoverer": lambda image_path, image_identity, dev_root, sysfs_root: self.attachment,
            "loop_verifier": lambda attachment, expected, *args, **kwargs: dict(self.loop_identity),
            "workspace_verifier": lambda target, expected, mountinfo_path: dict(expected),
            "target_opener": lambda target, expected: (
                100, 101, (expected["target_device"], expected["target_inode"])
            ),
            "mountinfo_reader": lambda path: self.mountinfo.read_text(encoding="utf-8"),
            "mount_operation": mount_operation,
            "mount_observer": lambda *args, **kwargs: dict(self.mount_observation),
            "close_fd": lambda fd: close_calls.append(fd),
        }
        values.update(overrides)
        return values, mount_calls, close_calls

    def run_recovery(self, **overrides):
        dependencies, mount_calls, close_calls = self.dependencies(**overrides)
        result = mount_intent_recovery.reconcile_initial_mount_intent(
            self.state_dir,
            self.run_id,
            self.workspace,
            self.image,
            self.BYTE_LIMIT,
            self.INODE_LIMIT,
            **dependencies,
        )
        return result, mount_calls, close_calls

    def _record_mount_intent_as_mounted(self):
        helper.record_initial_mount(
            self.state_dir, self.run_id, self.mount_observation
        )

    def verify_recorded_mount(self, **overrides):
        dependencies = {
            "namespace_capturer": lambda path: dict(self.namespace),
            "image_verifier": lambda path, expected: None,
            "loop_discoverer": lambda image_path, image_identity, dev_root, sysfs_root: self.attachment,
            "loop_verifier": lambda attachment, expected, *args, **kwargs: dict(self.loop_identity),
            "mountinfo_reader": lambda path: self.mountinfo.read_text(encoding="utf-8"),
            "mount_observer": lambda *args, **kwargs: dict(self.mount_observation),
        }
        dependencies.update(overrides)
        with helper.workspace_ownership_lock(self.state_dir) as state_dir_fd:
            with helper.lifecycle_session(self.state_dir, self.run_id) as session:
                return mount_intent_recovery.verify_recorded_initial_mount_at(
                    state_dir_fd,
                    session,
                    self.workspace,
                    self.image,
                    self.BYTE_LIMIT,
                    self.INODE_LIMIT,
                    **dependencies,
                )

    def test_recorded_mounted_state_is_read_only_verified_against_generation_one(self):
        self._record_mount_intent_as_mounted()
        self.mountinfo.write_text(self._mountinfo_line(), encoding="utf-8")
        before = helper.read_journal(self.state_dir, self.run_id)
        result = self.verify_recorded_mount()

        self.assertEqual(result["state"], "mounted")
        self.assertEqual(result["mount"]["mount_id"], "44")
        self.assertEqual(result["loop"], self.loop_identity)
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id), before)
        self.assertTrue(self.attachment.closed)

    def test_recorded_mount_verification_rejects_namespace_or_mount_mismatch(self):
        self._record_mount_intent_as_mounted()
        self.mountinfo.write_text(self._mountinfo_line(), encoding="utf-8")
        loop_discoverer = mock.Mock(side_effect=AssertionError("loop scan must not run"))
        with self.assertRaisesRegex(ValueError, "namespace"):
            self.verify_recorded_mount(
                namespace_capturer=lambda path: {"device": 9, "inode": 99002},
                loop_discoverer=loop_discoverer,
            )
        loop_discoverer.assert_not_called()

        wrong = dict(self.mount_observation, source="/dev/loop18")
        self.mountinfo.write_text(self._mountinfo_line(wrong), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "mount"):
            self.verify_recorded_mount()
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "mounted")

    def test_exact_existing_mount_is_adopted_without_mounting_again(self):
        self.mountinfo.write_text(self._mountinfo_line(), encoding="utf-8")
        result, mount_calls, close_calls = self.run_recovery()

        self.assertEqual(result["state"], "mounted")
        self.assertEqual(result["mount_generation"], 1)
        self.assertEqual(mount_calls, [])
        self.assertEqual(close_calls, [])
        self.assertTrue(self.attachment.closed)
        journal = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal["state"], "mounted")
        self.assertEqual(journal["identity"]["current_mount"], 1)
        self.assertEqual(len(journal["identity"]["mount_history"]), 1)
        self.assertEqual(journal["identity"]["mount_history"][0]["mount_id"], "44")

    def test_vacant_target_retries_mount_only_in_the_witnessed_namespace(self):
        result, mount_calls, close_calls = self.run_recovery()

        self.assertEqual(result["state"], "mounted")
        self.assertEqual(mount_calls, [(self.loop_identity["path"], 101)])
        self.assertEqual(close_calls, [101, 100])
        self.assertTrue(self.attachment.closed)
        journal = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal["state"], "mounted")
        self.assertEqual(journal["identity"]["mount_history"][0]["mount_namespace_inode"], 99001)

    def test_namespace_mismatch_fails_before_loop_or_mount_side_effect(self):
        loop_discoverer = mock.Mock(side_effect=AssertionError("loop scan must not run"))
        with self.assertRaisesRegex(ValueError, "namespace"):
            self.run_recovery(
                namespace_capturer=lambda path: {"device": 9, "inode": 99002},
                loop_discoverer=loop_discoverer,
            )
        loop_discoverer.assert_not_called()
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "mount_intent")
        self.assertFalse(self.attachment.closed)

    def test_missing_witness_is_operator_review_only(self):
        (self.state_dir / mount_namespace_witness.witness_name(self.run_id)).unlink()
        loop_discoverer = mock.Mock(side_effect=AssertionError("loop scan must not run"))
        with self.assertRaisesRegex(ValueError, "witness"):
            self.run_recovery(loop_discoverer=loop_discoverer)
        loop_discoverer.assert_not_called()
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "mount_intent")

    def test_mismatched_or_duplicate_target_mounts_fail_closed(self):
        wrong = dict(self.mount_observation, source="/dev/loop18")
        self.mountinfo.write_text(self._mountinfo_line(wrong), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "mount"):
            self.run_recovery()
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "mount_intent")
        self.assertFalse(self.attachment.closed)

        for changes in (
            {"filesystem": "xfs"},
            {"major": 8},
            {"minor": 18},
        ):
            wrong = dict(self.mount_observation, **changes)
            self.mountinfo.write_text(self._mountinfo_line(wrong), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "mount"):
                self.run_recovery()
            self.assertEqual(
                helper.read_journal(self.state_dir, self.run_id)["state"], "mount_intent"
            )

        self.mountinfo.write_text(
            self._mountinfo_line() + self._mountinfo_line(dict(self.mount_observation, mount_id="45")),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "ambiguous|multiple|duplicate"):
            self.run_recovery()
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "mount_intent")

    def test_mount_observation_from_another_namespace_is_rejected(self):
        self.mountinfo.write_text(self._mountinfo_line(), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "witnessed mount namespace"):
            self.run_recovery(
                mount_observer=lambda *args, **kwargs: dict(
                    self.mount_observation, mount_namespace_inode=99002
                )
            )
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "mount_intent")
        self.assertTrue(self.attachment.closed)

    def test_changed_image_or_loop_identity_fails_without_mount(self):
        with self.assertRaisesRegex(ValueError, "image"):
            self.run_recovery(image_verifier=mock.Mock(side_effect=ValueError("image identity changed")))
        self.assertEqual(self.mountinfo.read_text(encoding="utf-8"), "")
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "mount_intent")

        with self.assertRaisesRegex(ValueError, "loop"):
            self.run_recovery(
                loop_verifier=lambda attachment, expected, *args, **kwargs: dict(self.loop_identity, minor=99)
            )
        self.assertEqual(self.mountinfo.read_text(encoding="utf-8"), "")
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "mount_intent")

    def test_changed_workspace_identity_fails_without_mount(self):
        with self.assertRaisesRegex(ValueError, "workspace"):
            self.run_recovery(
                workspace_verifier=mock.Mock(side_effect=ValueError("workspace identity changed"))
            )
        self.assertEqual(self.mountinfo.read_text(encoding="utf-8"), "")
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "mount_intent")

    @unittest.skipUnless(hasattr(os, "fork"), "requires POSIX process semantics")
    def test_process_death_after_witness_validation_before_mount_retries_safely(self):
        exit_code = 82
        pid = os.fork()
        if pid == 0:
            try:
                dependencies, _, _ = self.dependencies(
                    mountinfo_reader=lambda path: os._exit(exit_code)
                )
                mount_intent_recovery.reconcile_initial_mount_intent(
                    self.state_dir, self.run_id, self.workspace, self.image,
                    self.BYTE_LIMIT, self.INODE_LIMIT, **dependencies,
                )
            except BaseException:
                os._exit(99)
            os._exit(0)

        _, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFEXITED(status))
        self.assertEqual(os.WEXITSTATUS(status), exit_code)
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "mount_intent")
        self.assertEqual(self.mountinfo.read_text(encoding="utf-8"), "")

        result, mount_calls, _ = self.run_recovery()
        self.assertEqual(result["state"], "mounted")
        self.assertFalse(result["adopted_existing_mount"])
        self.assertEqual(mount_calls, [(self.loop_identity["path"], 101)])
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["identity"]["current_mount"], 1)

    @unittest.skipUnless(hasattr(os, "fork"), "requires POSIX process semantics")
    def test_process_death_after_mount_side_effect_is_adopted_on_retry(self):
        exit_code = 83
        pid = os.fork()
        if pid == 0:
            try:
                def mount_then_die(source, target_fd):
                    self.mountinfo.write_text(self._mountinfo_line(), encoding="utf-8")
                    os._exit(exit_code)

                dependencies, _, _ = self.dependencies(mount_operation=mount_then_die)
                mount_intent_recovery.reconcile_initial_mount_intent(
                    self.state_dir, self.run_id, self.workspace, self.image,
                    self.BYTE_LIMIT, self.INODE_LIMIT, **dependencies,
                )
            except BaseException:
                os._exit(99)
            os._exit(0)

        _, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFEXITED(status))
        self.assertEqual(os.WEXITSTATUS(status), exit_code)
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "mount_intent")
        self.assertTrue(self.mountinfo.read_text(encoding="utf-8").strip())

        result, mount_calls, _ = self.run_recovery()
        self.assertEqual(result["state"], "mounted")
        self.assertEqual(mount_calls, [])
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["identity"]["current_mount"], 1)

    @unittest.skipUnless(hasattr(os, "fork"), "requires POSIX process semantics")
    def test_process_death_after_observation_before_journalization_is_adopted_on_retry(self):
        exit_code = 85
        pid = os.fork()
        if pid == 0:
            try:
                self.mountinfo.write_text(self._mountinfo_line(), encoding="utf-8")

                def die_before_record(session, observation):
                    os._exit(exit_code)

                dependencies, _, _ = self.dependencies()
                with mock.patch.object(
                    helper.LifecycleSession, "record_initial_mount",
                    autospec=True, side_effect=die_before_record,
                ):
                    mount_intent_recovery.reconcile_initial_mount_intent(
                        self.state_dir, self.run_id, self.workspace, self.image,
                        self.BYTE_LIMIT, self.INODE_LIMIT, **dependencies,
                    )
            except BaseException:
                os._exit(99)
            os._exit(0)

        _, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFEXITED(status))
        self.assertEqual(os.WEXITSTATUS(status), exit_code)
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "mount_intent")

        result, mount_calls, _ = self.run_recovery()
        self.assertEqual(result["state"], "mounted")
        self.assertTrue(result["adopted_existing_mount"])
        self.assertEqual(mount_calls, [])
        journal = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal["identity"]["current_mount"], 1)

    @unittest.skipUnless(hasattr(os, "fork"), "requires POSIX process semantics")
    def test_process_death_after_journalization_leaves_verified_mounted_state(self):
        exit_code = 84
        original = helper.LifecycleSession.record_initial_mount

        def record_then_die(session, observation):
            result = original(session, observation)
            os._exit(exit_code)
            return result

        pid = os.fork()
        if pid == 0:
            try:
                self.mountinfo.write_text(self._mountinfo_line(), encoding="utf-8")
                dependencies, _, _ = self.dependencies()
                with mock.patch.object(
                    helper.LifecycleSession, "record_initial_mount",
                    autospec=True, side_effect=record_then_die,
                ):
                    mount_intent_recovery.reconcile_initial_mount_intent(
                        self.state_dir, self.run_id, self.workspace, self.image,
                        self.BYTE_LIMIT, self.INODE_LIMIT, **dependencies,
                    )
            except BaseException:
                os._exit(99)
            os._exit(0)

        _, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFEXITED(status))
        self.assertEqual(os.WEXITSTATUS(status), exit_code)
        journal = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal["state"], "mounted")
        self.assertEqual(journal["identity"]["current_mount"], 1)
        self.assertEqual(len(journal["identity"]["mount_history"]), 1)


if __name__ == "__main__":
    unittest.main()
