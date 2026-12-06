"""POSIX process-death tests for the watchdog service-exit reconciliation boundary."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from scripts import (
    ext4_workspace_helper as helper,
    systemd_lease,
    watchdog_recovery,
)


@unittest.skipUnless(
    os.name == "posix" and hasattr(os, "fork"),
    "requires POSIX fork semantics to simulate abrupt process death",
)
class WatchdogRecoveryProcessCrashTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.workspace_parent = self.root / "workspaces"
        self.image_parent = self.root / "images"
        self.workspace_parent.mkdir(mode=0o700)
        self.image_parent.mkdir(mode=0o700)
        self.run_id = f"watchdog-exit-crash-{os.getpid()}"
        self.token = "c" * 64
        self.workspace = self.workspace_parent / self.run_id
        self.workspace.mkdir(mode=0o700)
        self.image = self.image_parent / f"{self.run_id}.img"
        helper.create_initial_workspace_journal(
            self.state_dir, self.run_id, self.workspace, self.image,
            16 * 1024 * 1024, 128, run_token=self.token,
        )
        with self.image.open("wb") as stream:
            stream.truncate(16 * 1024 * 1024)
        image_stat = self.image.stat()
        image_identity = {
            "device": image_stat.st_dev,
            "inode": image_stat.st_ino,
            "size": image_stat.st_size,
        }
        loop = {
            "path": "/dev/loop27", "major": 7, "minor": 27,
            "backing_device": image_stat.st_dev,
            "backing_inode": image_stat.st_ino,
            "offset": 0, "size_limit": image_stat.st_size,
        }
        lease = systemd_lease.systemd_lease_identity(self.run_id, self.token)
        mount = {
            "mount_id": "527", "target": str(self.workspace),
            "filesystem": "ext4", "source": loop["path"],
            "major": 7, "minor": 27,
            "mount_namespace_device": 17, "mount_namespace_inode": 27,
        }
        with helper.lifecycle_session(self.state_dir, self.run_id) as session:
            session.transition(
                "image_create_intent", "image_created",
                {"image": image_identity},
            )
            session.transition("image_created", "filesystem_format_intent")
            session.transition("filesystem_format_intent", "filesystem_formatted")
            session.transition("filesystem_formatted", "loop_attach_intent")
            session.transition("loop_attach_intent", "loop_attached", {"loop": loop})
            session.transition("loop_attached", "mount_intent")
            session.record_initial_mount(mount)
            session.transition("mounted", "lease_arm_intent", {"lease": lease})
            session.transition("lease_arm_intent", "lease_armed")
            session.transition("lease_armed", "watchdog_expiry_intent")
            session.transition("watchdog_expiry_intent", "watchdog_unmount_intent")
            session.record_verified_unmount(
                "watchdog_unmount_intent", "watchdog_unmounted"
            )
            session.transition("watchdog_unmounted", "watchdog_lease_stop_intent")

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def _stopped_proof(*args, **kwargs):
        return {"stopped": True, "pending_jobs": []}

    def _retry_and_verify(self, expected_state, expected_revision_delta):
        before = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(before["state"], expected_state)
        with helper.lifecycle_session(self.state_dir, self.run_id) as session:
            with mock.patch.object(
                systemd_lease, "verify_watchdog_lease_stopped",
                side_effect=self._stopped_proof,
            ):
                result = watchdog_recovery.reconcile_watchdog_service_exit(session)
            after = session.read()
        self.assertEqual(result["state"], "recovery_required")
        self.assertTrue(result["recovery_required"])
        self.assertEqual(after["state"], "recovery_required")
        self.assertEqual(
            after["revision"], before["revision"] + expected_revision_delta
        )
        return after

    def _crash_child(self, point, exit_code):
        pid = os.fork()
        if pid == 0:
            try:
                original_transition = watchdog_recovery._transition_verified
                proof_calls = 0

                def proof(*args, **kwargs):
                    nonlocal proof_calls
                    proof_calls += 1
                    if point == "after_first_proof" and proof_calls == 1:
                        os._exit(exit_code)
                    if point == "after_intermediate_transition_before_second_proof" and proof_calls == 2:
                        os._exit(exit_code)
                    return self._stopped_proof(*args, **kwargs)

                def transition(session, expected, new):
                    if point == "after_second_proof_before_final_transition" and new == "recovery_required":
                        os._exit(exit_code)
                    result = original_transition(session, expected, new)
                    if point == "after_final_transition" and new == "recovery_required":
                        os._exit(exit_code)
                    return result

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
                        watchdog_recovery.reconcile_watchdog_service_exit(session)
            except BaseException:
                os._exit(99)
            os._exit(0)
        _, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFEXITED(status))
        self.assertEqual(os.WEXITSTATUS(status), exit_code)

    def test_process_exit_after_first_systemd_proof_retries_from_stop_intent(self):
        self._crash_child("after_first_proof", 81)
        self._retry_and_verify("watchdog_lease_stop_intent", 2)

    def test_process_exit_after_intermediate_transition_retries_from_stopped(self):
        self._crash_child(
            "after_intermediate_transition_before_second_proof", 82
        )
        self._retry_and_verify("watchdog_lease_stopped", 1)

    def test_process_exit_after_second_systemd_proof_retries_from_stopped(self):
        self._crash_child("after_second_proof_before_final_transition", 83)
        self._retry_and_verify("watchdog_lease_stopped", 1)

    def test_process_exit_after_recovery_required_transition_is_idempotent(self):
        self._crash_child("after_final_transition", 84)
        journal = helper.read_journal(self.state_dir, self.run_id)
        self.assertEqual(journal["state"], "recovery_required")
        recovered = self._retry_and_verify("recovery_required", 0)
        self.assertEqual(recovered["revision"], journal["revision"])


if __name__ == "__main__":
    unittest.main()
