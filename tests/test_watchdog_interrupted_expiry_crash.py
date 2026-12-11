"""Process-crash matrix for external recovery of interrupted watchdog expiry."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from scripts import ext4_workspace_helper as helper
from scripts import systemd_lease, watchdog_recovery
from scripts.candidate_scope import candidate_scope_unit


@unittest.skipUnless(
    os.name == "posix" and hasattr(os, "fork"),
    "requires POSIX fork semantics to simulate abrupt process death",
)
class InterruptedWatchdogExpiryCrashTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(mode=0o700)
        self.image = self.root / "workspace.img"
        self.run_id = f"watchdog-reconcile-crash-{os.getpid()}"
        self.token = "e" * 64
        self.unmount_marker = self.root / "unmounted"
        self.quiesce_marker = self.root / "candidate-quiesced"
        self.finalizer_quiesce_patch = mock.patch.object(
            watchdog_recovery.finalizer_process_scope,
            "quiesce_finalizer_scope",
            return_value={"quiesced": True, "empty": True},
        )
        self.finalizer_inspect_patch = mock.patch.object(
            watchdog_recovery.finalizer_process_scope,
            "inspect_finalizer_scope",
            return_value={"empty": True, "populated": False},
        )
        self.finalizer_quiesce_patch.start()
        self.finalizer_inspect_patch.start()
        self.addCleanup(self.finalizer_quiesce_patch.stop)
        self.addCleanup(self.finalizer_inspect_patch.stop)
        self._create_expiry_intent()

    def tearDown(self):
        self.temp.cleanup()

    def _create_expiry_intent(self, *, candidate=False):
        loop_identity = {
            "path": "/dev/loop37", "major": 7, "minor": 37,
            "backing_device": 8, "backing_inode": 1234,
            "offset": 0, "size_limit": 16 * 1024 * 1024,
        }
        initial = {
            "schema_version": 7,
            "run_id": self.run_id,
            "run_token": self.token,
            "created_at": "2026-12-07T00:00:00+00:00",
            "state": "image_create_intent",
            "revision": 0,
            "identity": {
                "workspace": {
                    "path": str(self.workspace),
                    "parent_device": self.workspace.parent.stat().st_dev,
                    "parent_inode": self.workspace.parent.stat().st_ino,
                },
                "image": {
                    "path": str(self.image),
                    "parent_device": self.image.parent.stat().st_dev,
                    "parent_inode": self.image.parent.stat().st_ino,
                    "device": None, "inode": None, "size": None,
                    "byte_limit": 16 * 1024 * 1024, "inode_limit": 128,
                },
                "loop": None,
                "mount_history": [], "current_mount": None,
                "lease": None, "snapshot": None, "displaced": None,
                "candidate": None,
            },
        }
        helper.write_journal(self.state_dir, self.run_id, initial)
        lease = systemd_lease.systemd_lease_identity(self.run_id, self.token)
        with helper.lifecycle_session(self.state_dir, self.run_id) as session:
            session.transition(
                "image_create_intent", "image_created",
                {"image": {"device": 8, "inode": 1234, "size": 16 * 1024 * 1024}},
            )
            session.transition("image_created", "filesystem_format_intent")
            session.transition("filesystem_format_intent", "filesystem_formatted")
            session.transition("filesystem_formatted", "loop_attach_intent")
            session.transition(
                "loop_attach_intent", "loop_attached",
                {"loop": loop_identity},
            )
            session.transition("loop_attached", "mount_intent")
            session.record_initial_mount({
                "mount_id": "737", "target": str(self.workspace),
                "filesystem": "ext4", "source": "/dev/loop37",
                "major": 7, "minor": 37,
                "mount_namespace_device": 17, "mount_namespace_inode": 37,
            })
            session.transition("mounted", "lease_arm_intent", {"lease": lease})
            session.transition("lease_arm_intent", "lease_armed")
            if candidate:
                candidate_identity = {
                    "scope_unit": candidate_scope_unit(self.run_id, self.token),
                    "argv_sha256": "f" * 64,
                    "adapter_id": "crash-matrix-test",
                    "launch_intent_revision": session.read()["revision"] + 1,
                }
                session.transition(
                    "lease_armed", "candidate_launch_intent",
                    {"candidate": candidate_identity},
                )
                session.transition("candidate_launch_intent", "candidate_started")
            session.transition(
                "candidate_started" if candidate else "lease_armed",
                "watchdog_expiry_intent",
            )

    @staticmethod
    def _stopped_proof(*args, **kwargs):
        return {"stopped": True, "pending_jobs": []}

    def _quiesce(self, session, *, crash=False, **kwargs):
        self.quiesce_marker.touch(exist_ok=True)
        if crash and not self.quiesce_marker.with_suffix(".crashed").exists():
            self.quiesce_marker.with_suffix(".crashed").touch()
            os._exit(91)
        return {"quiesced": True, "empty": True}

    def _inspect(self, identity, run_id, token, cgroup_root, runner):
        return {"empty": True, "populated": False}

    def _unmount(self, session, target, *, crash_before_record=False, crash_after_record=False):
        self.assertEqual(str(target), str(self.workspace))
        self.unmount_marker.touch(exist_ok=True)
        if crash_before_record and not self.unmount_marker.with_suffix(".crashed").exists():
            self.unmount_marker.with_suffix(".crashed").touch()
            os._exit(92)
        result = session.record_verified_unmount(
            "watchdog_unmount_intent", "watchdog_unmounted"
        )
        if crash_after_record:
            os._exit(93)
        return result

    def _crash_child(self, point, *, candidate=False):
        pid = os.fork()
        if pid == 0:
            try:
                original_transition = watchdog_recovery._transition_verified

                def transition(session, expected, new):
                    result = original_transition(session, expected, new)
                    if point == f"after:{new}":
                        os._exit(90)
                    return result

                def proof(*args, **kwargs):
                    if point == "after:first-systemd-proof":
                        os._exit(94)
                    return self._stopped_proof(*args, **kwargs)

                with helper.lifecycle_session(self.state_dir, self.run_id) as session:
                    with (
                        mock.patch.object(
                            systemd_lease, "verify_watchdog_lease_stopped",
                            side_effect=proof,
                        ),
                        mock.patch.object(
                            watchdog_recovery, "_transition_verified",
                            side_effect=transition,
                        ),
                    ):
                        kwargs = {
                            "unmount_actor": lambda s, t: self._unmount(
                                s, t,
                                crash_before_record=point == "after:unmount-side-effect",
                                crash_after_record=point == "after:watchdog_unmounted",
                            ),
                        }
                        if candidate:
                            kwargs.update({
                                "candidate_quiescer": lambda s, **kw: self._quiesce(
                                    s, crash=point == "after:candidate-quiesce"
                                ),
                                "candidate_inspector": self._inspect,
                            })
                        watchdog_recovery.reconcile_interrupted_watchdog_expiry(
                            session, **kwargs
                        )
            except BaseException:
                os._exit(99)
            os._exit(0)
        _, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFEXITED(status))
        expected_exit = {
            "after:unmount-side-effect": 92,
            "after:watchdog_unmounted": 93,
            "after:candidate-quiesce": 91,
            "after:first-systemd-proof": 94,
        }.get(point, 90)
        self.assertEqual(os.WEXITSTATUS(status), expected_exit)

    def _resume(self, *, candidate=False):
        with helper.lifecycle_session(self.state_dir, self.run_id) as session:
            kwargs = {
                "unmount_actor": self._unmount,
            }
            if candidate:
                kwargs.update({
                    "candidate_quiescer": self._quiesce,
                    "candidate_inspector": self._inspect,
                })
            with mock.patch.object(
                systemd_lease, "verify_watchdog_lease_stopped",
                side_effect=self._stopped_proof,
            ):
                result = watchdog_recovery.reconcile_interrupted_watchdog_expiry(
                    session, **kwargs
                )
            self.assertEqual(result["state"], "recovery_required")
            self.assertTrue(result["recovery_required"])
            self.assertIsNone(session.read()["identity"]["current_mount"])
            return session.read()

    def test_crash_after_initial_systemd_proof_retries_from_expiry_intent(self):
        self._crash_child("after:first-systemd-proof")
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "watchdog_expiry_intent")
        self.assertEqual(self._resume()["state"], "recovery_required")

    def test_crash_after_unmount_intent_transition_resumes(self):
        self._crash_child("after:watchdog_unmount_intent")
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "watchdog_unmount_intent")
        self.assertEqual(self._resume()["state"], "recovery_required")

    def test_crash_after_unmount_side_effect_before_journal_resumes_idempotently(self):
        self._crash_child("after:unmount-side-effect")
        self.assertTrue(self.unmount_marker.exists())
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "watchdog_unmount_intent")
        self.assertEqual(self._resume()["state"], "recovery_required")

    def test_crash_after_unmount_journalization_resumes(self):
        self._crash_child("after:watchdog_unmounted")
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "watchdog_unmounted")
        self.assertEqual(self._resume()["state"], "recovery_required")

    def test_crash_after_lease_stop_intent_resumes(self):
        self._crash_child("after:watchdog_lease_stop_intent")
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "watchdog_lease_stop_intent")
        self.assertEqual(self._resume()["state"], "recovery_required")

    def test_crash_after_lease_stopped_transition_resumes(self):
        self._crash_child("after:watchdog_lease_stopped")
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "watchdog_lease_stopped")
        self.assertEqual(self._resume()["state"], "recovery_required")

    def test_crash_after_recovery_required_is_idempotent(self):
        self._crash_child("after:recovery_required")
        before = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(before["state"], "recovery_required")
        after = self._resume()
        self.assertEqual(after, before)

    def test_crash_after_candidate_stop_intent_transition_resumes(self):
        (self.state_dir / f"{self.run_id}.json").unlink()
        self._create_expiry_intent(candidate=True)
        self._crash_child("after:watchdog_candidate_stop_intent", candidate=True)
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "watchdog_candidate_stop_intent")
        self.assertEqual(self._resume(candidate=True)["state"], "recovery_required")

    def test_crash_after_candidate_stopped_transition_resumes(self):
        (self.state_dir / f"{self.run_id}.json").unlink()
        self._create_expiry_intent(candidate=True)
        self._crash_child("after:watchdog_candidate_stopped", candidate=True)
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "watchdog_candidate_stopped")
        self.assertEqual(self._resume(candidate=True)["state"], "recovery_required")

    def test_candidate_quiesce_side_effect_is_retryable_after_process_death(self):
        (self.state_dir / f"{self.run_id}.json").unlink()
        self._create_expiry_intent(candidate=True)
        self._crash_child("after:candidate-quiesce", candidate=True)
        self.assertTrue(self.quiesce_marker.exists())
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "watchdog_candidate_stop_intent")
        self.assertEqual(self._resume(candidate=True)["state"], "recovery_required")


if __name__ == "__main__":
    unittest.main()
