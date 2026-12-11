"""Tests for the journal-bound production watchdog expiry actor."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import ext4_workspace_helper as journal
from scripts import systemd_lease, watchdog_expiry, watchdog_recovery
from scripts.candidate_scope import candidate_scope_unit


RUN_ID = "watchdog-actor-test"
TOKEN = "a" * 64
EXECUTABLE = "/usr/bin/python3"
ARGV = [EXECUTABLE, "/opt/watchdog_expiry.py", "--state-dir", "/var/lib/benchmark/state",
        "--run-id", RUN_ID, "--run-token", TOKEN]
WORKSPACE = "/var/lib/benchmark/workspace"


class WatchdogExpiryActorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.temp.name) / "state"
        self.state_dir.mkdir(mode=0o700)
        self._create_mounted_journal()
        self.events = []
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

    def tearDown(self):
        self.temp.cleanup()

    def _create_mounted_journal(self, *, finish_arm=True):
        record = {
            "schema_version": 7,
            "run_id": RUN_ID,
            "run_token": TOKEN,
            "created_at": "2026-12-06T00:00:00+00:00",
            "state": "image_create_intent",
            "revision": 0,
            "identity": {
                "workspace": {"path": WORKSPACE, "parent_device": 8, "parent_inode": 100},
                "image": {
                    "path": "/var/lib/benchmark/run.img",
                    "parent_device": 8, "parent_inode": 101,
                    "device": None, "inode": None, "size": None,
                    "byte_limit": 67108864, "inode_limit": 1024,
                },
                "loop": None, "mount_history": [], "current_mount": None,
                "lease": None, "snapshot": None, "displaced": None,
                "candidate": None,
            },
        }
        journal.write_journal(self.state_dir, RUN_ID, record)
        journal.transition_journal(
            self.state_dir, RUN_ID, "image_create_intent", "image_created",
            {"image": {"device": 8, "inode": 1234, "size": 67108864}},
        )
        journal.transition_journal(self.state_dir, RUN_ID, "image_created", "filesystem_format_intent")
        journal.transition_journal(self.state_dir, RUN_ID, "filesystem_format_intent", "filesystem_formatted")
        loop = {
            "path": "/dev/loop7", "major": 7, "minor": 7,
            "backing_device": 8, "backing_inode": 1234,
            "offset": 0, "size_limit": 67108864,
        }
        journal.transition_journal(self.state_dir, RUN_ID, "filesystem_formatted", "loop_attach_intent")
        journal.transition_journal(
            self.state_dir, RUN_ID, "loop_attach_intent", "loop_attached", {"loop": loop}
        )
        journal.transition_journal(self.state_dir, RUN_ID, "loop_attached", "mount_intent")
        journal.record_initial_mount(self.state_dir, RUN_ID, {
            "mount_id": "42", "target": WORKSPACE, "filesystem": "ext4",
            "source": "/dev/loop7", "major": 7, "minor": 7,
            "mount_namespace_device": 1, "mount_namespace_inode": 2,
        })
        lease = systemd_lease.systemd_lease_identity(RUN_ID, TOKEN)
        journal.transition_journal(
            self.state_dir, RUN_ID, "mounted", "lease_arm_intent", {"lease": lease}
        )
        if finish_arm:
            journal.transition_journal(self.state_dir, RUN_ID, "lease_arm_intent", "lease_armed")

    def _add_candidate(self):
        with journal.lifecycle_session(self.state_dir, RUN_ID) as session:
            before = session.read()
            candidate = {
                "scope_unit": candidate_scope_unit(RUN_ID, TOKEN),
                "argv_sha256": "b" * 64,
                "adapter_id": "test-agent",
                "launch_intent_revision": before["revision"] + 1,
            }
            session.transition("lease_armed", "candidate_launch_intent", {"candidate": candidate})
            session.transition("candidate_launch_intent", "candidate_started")
            return candidate

    def _proof(self, lease, run_id, executable, argv, **kwargs):
        self.events.append(("proof", kwargs.get("runner")))
        self.assertEqual(lease, systemd_lease.systemd_lease_identity(RUN_ID, TOKEN))
        self.assertEqual(run_id, RUN_ID)
        self.assertEqual(executable, EXECUTABLE)
        self.assertEqual(argv, ARGV)
        return {"timer": {"last_trigger_monotonic_usec": 123}, "service": {"main_pid": 123}}

    def _stop_timer(self, lease, run_id, executable, argv, **kwargs):
        state = journal.read_journal(self.state_dir, RUN_ID)["state"]
        self.events.append(("stop_timer", state))
        self.assertEqual(state, "watchdog_expiry_intent")
        return {"timer_stop_verified": True}

    def _unmount(self, session, target):
        self.events.append(("unmount", session.read()["state"], str(target)))
        self.assertEqual(session.read()["state"], "watchdog_unmount_intent")
        self.assertEqual(str(target), WORKSPACE)
        return session.record_verified_unmount(
            "watchdog_unmount_intent", "watchdog_unmounted"
        )

    def _finalizer_quiesce(self, run_id, run_token, **kwargs):
        self.events.append(("quiesce_finalizer", run_id))
        self.assertEqual(run_id, RUN_ID)
        self.assertEqual(run_token, TOKEN)
        return {"quiesced": True, "empty": True}

    def _finalizer_inspect(self, run_id, run_token, **kwargs):
        self.events.append(("inspect_finalizer", run_id))
        self.assertEqual(run_id, RUN_ID)
        self.assertEqual(run_token, TOKEN)
        return {"empty": True, "populated": False}

    def _run(self, session, **kwargs):
        defaults = {
            "fired_invocation_inspector": self._proof,
            "timer_stopper": self._stop_timer,
            "finalizer_quiescer": self._finalizer_quiesce,
            "finalizer_inspector": self._finalizer_inspect,
            "unmount_actor": self._unmount,
        }
        defaults.update(kwargs)
        return watchdog_expiry._run_watchdog_expiry(
            session, EXECUTABLE, ARGV, **defaults
        )

    def test_expiry_from_lease_armed_persists_intent_before_timer_stop_and_unmount(self):
        with journal.lifecycle_session(self.state_dir, RUN_ID) as session:
            result = self._run(session)
            self.assertEqual(result["journal"]["state"], "watchdog_lease_stop_intent")
            self.assertTrue(result["service_exit_required"])
            self.assertEqual([event[0] for event in self.events], [
                "proof", "stop_timer", "quiesce_finalizer", "inspect_finalizer", "unmount",
            ])
            self.assertEqual(self.events[1], ("stop_timer", "watchdog_expiry_intent"))
            self.assertEqual(session.read()["identity"]["current_mount"], None)

    def test_arm_race_from_lease_arm_intent_is_handled_without_claiming_lease_armed(self):
        (self.state_dir / f"{RUN_ID}.json").unlink()
        self._create_mounted_journal(finish_arm=False)
        with journal.lifecycle_session(self.state_dir, RUN_ID) as session:
            self.assertEqual(session.read()["state"], "lease_arm_intent")
            result = self._run(session)
            self.assertEqual(result["journal"]["state"], "watchdog_lease_stop_intent")
            self.assertEqual(self.events[0][0], "proof")
            self.assertEqual(self.events[1], ("stop_timer", "watchdog_expiry_intent"))

    def test_candidate_is_quiesced_and_rechecked_before_exact_workspace_unmount(self):
        candidate = self._add_candidate()

        def quiesce(session, **kwargs):
            self.events.append(("quiesce", session.read()["state"]))
            self.assertEqual(session.read()["state"], "watchdog_candidate_stop_intent")
            return {"quiesced": True, "empty": True}

        def inspect(identity, run_id, token, cgroup_root, runner):
            self.events.append(("inspect_candidate", identity["scope_unit"]))
            self.assertEqual(identity, candidate)
            return {"empty": True, "populated": False}

        with journal.lifecycle_session(self.state_dir, RUN_ID) as session:
            result = self._run(
                session,
                candidate_quiescer=quiesce,
                candidate_inspector=inspect,
            )
            self.assertEqual(result["journal"]["state"], "watchdog_lease_stop_intent")
            names = [event[0] for event in self.events]
            self.assertLess(names.index("quiesce"), names.index("inspect_candidate"))
            self.assertLess(names.index("inspect_candidate"), names.index("quiesce_finalizer"))
            self.assertLess(names.index("quiesce_finalizer"), names.index("inspect_finalizer"))
            self.assertLess(names.index("inspect_finalizer"), names.index("unmount"))
            self.assertEqual(session.read()["identity"]["candidate"], candidate)

    def test_finalizer_scope_is_quiesced_and_rechecked_before_unmount(self):
        with journal.lifecycle_session(self.state_dir, RUN_ID) as session:
            result = self._run(session)
            self.assertEqual(result["journal"]["state"], "watchdog_lease_stop_intent")
            names = [event[0] for event in self.events]
            self.assertLess(names.index("quiesce_finalizer"), names.index("inspect_finalizer"))
            self.assertLess(names.index("inspect_finalizer"), names.index("unmount"))

    def test_nonempty_finalizer_scope_blocks_watchdog_unmount(self):
        def not_quiesced(run_id, run_token, **kwargs):
            self.events.append(("quiesce_finalizer_failed", run_id))
            return {"quiesced": False, "empty": False}

        with journal.lifecycle_session(self.state_dir, RUN_ID) as session:
            with self.assertRaisesRegex(RuntimeError, "finalizer scope quiescence"):
                self._run(session, finalizer_quiescer=not_quiesced)
            self.assertEqual(session.read()["state"], "watchdog_unmount_intent")
            self.assertNotIn("unmount", [event[0] for event in self.events])

    def test_pending_finalizer_launcher_defers_unmount_for_fresh_lock_retry(self):
        def pending(run_id, run_token, **kwargs):
            self.events.append(("finalizer_pending", run_id))
            return {
                "quiesced": False, "empty": True,
                "launch_pending": True, "launcher_gone": False,
            }

        with journal.lifecycle_session(self.state_dir, RUN_ID) as session:
            result = self._run(session, finalizer_quiescer=pending)
            self.assertTrue(result["deferred"])
            self.assertEqual(result["journal"]["state"], "watchdog_unmount_intent")
            self.assertEqual(session.read()["state"], "watchdog_unmount_intent")
            self.assertNotIn("unmount", [event[0] for event in self.events])
            self.assertNotIn("inspect_finalizer", [event[0] for event in self.events])

    def test_failed_timer_proof_has_no_journal_or_cleanup_side_effect(self):
        before = journal.read_journal(self.state_dir, RUN_ID)

        def reject(*args, **kwargs):
            self.events.append(("proof_failed",))
            raise ValueError("timer firing cannot be proved")

        with journal.lifecycle_session(self.state_dir, RUN_ID) as session:
            with self.assertRaisesRegex(ValueError, "cannot be proved"):
                self._run(session, fired_invocation_inspector=reject)
            self.assertEqual(session.read(), before)
            self.assertEqual(self.events, [("proof_failed",)])

    def test_failed_unmount_leaves_durable_unmount_intent_for_reconciliation(self):
        def fail_unmount(session, target):
            self.events.append(("unmount_failed", session.read()["state"]))
            raise OSError("simulated interruption")

        with journal.lifecycle_session(self.state_dir, RUN_ID) as session:
            with self.assertRaisesRegex(OSError, "interruption"):
                self._run(session, unmount_actor=fail_unmount)
            self.assertEqual(session.read()["state"], "watchdog_unmount_intent")
            self.assertEqual(self.events[-1], ("unmount_failed", "watchdog_unmount_intent"))

    def test_service_exit_intent_is_terminal_for_in_service_actor(self):
        with journal.lifecycle_session(self.state_dir, RUN_ID) as session:
            session.transition("lease_armed", "watchdog_expiry_intent")
            session.transition("watchdog_expiry_intent", "watchdog_unmount_intent")
            session.record_verified_unmount("watchdog_unmount_intent", "watchdog_unmounted")
            session.transition("watchdog_unmounted", "watchdog_lease_stop_intent")
            before = session.read()
            result = self._run(session)
            self.assertEqual(result["journal"], before)
            self.assertTrue(result["service_exit_required"])
            self.assertEqual(self.events, [])

    def _advance_to_watchdog_lease_stop_intent(self):
        with journal.lifecycle_session(self.state_dir, RUN_ID) as session:
            session.transition("lease_armed", "watchdog_expiry_intent")
            session.transition("watchdog_expiry_intent", "watchdog_unmount_intent")
            session.record_verified_unmount(
                "watchdog_unmount_intent", "watchdog_unmounted"
            )
            session.transition("watchdog_unmounted", "watchdog_lease_stop_intent")

    def _stopped_systemctl(self, *, active_unit=None, pending_jobs=""):
        lease = systemd_lease.systemd_lease_identity(RUN_ID, TOKEN)

        def runner(command, **kwargs):
            if "show" in command:
                unit = command[-1]
                load_state = "not-found"
                active_state = "inactive"
                sub_state = "dead"
                if unit == lease["timer_unit"]:
                    output = "\n".join((
                        f"Id={unit}",
                        f"LoadState={load_state}",
                        f"ActiveState={active_state}",
                        f"SubState={sub_state}",
                    ))
                elif unit == lease["service_unit"]:
                    if active_unit == "service":
                        load_state = "loaded"
                        active_state = "active"
                        sub_state = "running"
                    output = "\n".join((
                        f"Id={unit}",
                        f"LoadState={load_state}",
                        f"ActiveState={active_state}",
                        f"SubState={sub_state}",
                        "ControlGroup=/system.slice/" + unit if load_state == "loaded" else "ControlGroup=",
                    ))
                else:
                    raise AssertionError("unexpected systemd unit")
                return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")
            if "list-jobs" in command:
                return subprocess.CompletedProcess(
                    command, 0, stdout=pending_jobs, stderr=""
                )
            raise AssertionError("post-exit reconciler must be read-only")

        return runner

    def test_external_reconciler_verifies_exit_twice_before_recovery_required(self):
        self._advance_to_watchdog_lease_stop_intent()
        runner = self._stopped_systemctl()
        with journal.lifecycle_session(self.state_dir, RUN_ID) as session:
            before = session.read()
            result = watchdog_recovery.reconcile_watchdog_service_exit(
                session, runner=runner
            )
            after = session.read()
            self.assertEqual(result["state"], "recovery_required")
            self.assertTrue(result["recovery_required"])
            self.assertEqual(after["state"], "recovery_required")
            self.assertEqual(after["revision"], before["revision"] + 2)

    def test_external_reconciler_rejects_active_service_or_pending_job_without_advancing(self):
        self._advance_to_watchdog_lease_stop_intent()
        for runner in (
            self._stopped_systemctl(active_unit="service"),
            self._stopped_systemctl(
                pending_jobs="41 " + systemd_lease.systemd_lease_identity(
                    RUN_ID, TOKEN
                )["timer_unit"] + " start waiting"
            ),
        ):
            with journal.lifecycle_session(self.state_dir, RUN_ID) as session:
                before = session.read()
                with self.assertRaises(ValueError):
                    watchdog_recovery.reconcile_watchdog_service_exit(
                        session, runner=runner
                    )
                self.assertEqual(session.read(), before)

    def test_external_reconciler_resumes_from_stopped_and_is_idempotent(self):
        self._advance_to_watchdog_lease_stop_intent()
        with journal.lifecycle_session(self.state_dir, RUN_ID) as session:
            session.transition(
                "watchdog_lease_stop_intent", "watchdog_lease_stopped"
            )
            stopped_revision = session.read()["revision"]
            result = watchdog_recovery.reconcile_watchdog_service_exit(
                session, runner=self._stopped_systemctl()
            )
            self.assertEqual(result["state"], "recovery_required")
            recovered = session.read()
            self.assertEqual(recovered["revision"], stopped_revision + 1)
            repeated = watchdog_recovery.reconcile_watchdog_service_exit(
                session, runner=self._stopped_systemctl()
            )
            self.assertEqual(repeated["state"], "recovery_required")
            self.assertEqual(session.read(), recovered)


    def _advance_to_watchdog_expiry_intent(self, *, candidate=False):
        if candidate:
            self._add_candidate()
            source = "candidate_started"
        else:
            source = "lease_armed"
        with journal.lifecycle_session(self.state_dir, RUN_ID) as session:
            session.transition(source, "watchdog_expiry_intent")

    def _record_external_unmount(self, session, target):
        self.assertEqual(session.read()["state"], "watchdog_unmount_intent")
        self.assertEqual(str(target), WORKSPACE)
        return session.record_verified_unmount("watchdog_unmount_intent", "watchdog_unmounted")

    def test_external_controller_resumes_interrupted_expiry_without_candidate(self):
        self._advance_to_watchdog_expiry_intent()
        proof = {"stopped": True, "pending_jobs": []}
        with journal.lifecycle_session(self.state_dir, RUN_ID) as session:
            with mock.patch.object(systemd_lease, "verify_watchdog_lease_stopped", return_value=proof) as verify:
                result = watchdog_recovery.reconcile_interrupted_watchdog_expiry(
                    session, unmount_actor=self._record_external_unmount
                )
            self.assertEqual(result["state"], "recovery_required")
            self.assertTrue(result["recovery_required"])
            self.assertEqual(session.read()["state"], "recovery_required")
            self.assertEqual(verify.call_count, 3)

    def test_external_controller_quiesces_candidate_before_unmount(self):
        candidate = self._add_candidate()
        with journal.lifecycle_session(self.state_dir, RUN_ID) as session:
            session.transition("candidate_started", "watchdog_expiry_intent")
        events = []
        def quiesce(session, **kwargs):
            events.append("quiesce")
            self.assertEqual(session.read()["state"], "watchdog_candidate_stop_intent")
            return {"quiesced": True, "empty": True}
        def inspect(identity, run_id, token, cgroup_root, runner):
            events.append("inspect")
            self.assertEqual(identity, candidate)
            return {"empty": True, "populated": False}
        def unmount(session, target):
            events.append("unmount")
            return self._record_external_unmount(session, target)
        with journal.lifecycle_session(self.state_dir, RUN_ID) as session:
            with mock.patch.object(systemd_lease, "verify_watchdog_lease_stopped", return_value={"stopped": True, "pending_jobs": []}):
                result = watchdog_recovery.reconcile_interrupted_watchdog_expiry(
                    session, candidate_quiescer=quiesce, candidate_inspector=inspect, unmount_actor=unmount
                )
            self.assertEqual(result["state"], "recovery_required")
            self.assertEqual(events[0], "quiesce")
            self.assertEqual(events[-1], "unmount")
            self.assertGreaterEqual(events.count("inspect"), 2)

    def test_external_recovery_quiesces_finalizer_scope_before_unmount(self):
        self._advance_to_watchdog_expiry_intent()
        events = []

        def quiesce(run_id, token, **kwargs):
            events.append("quiesce_finalizer")
            self.assertEqual((run_id, token), (RUN_ID, TOKEN))
            return {"quiesced": True, "empty": True}

        def inspect(run_id, token, **kwargs):
            events.append("inspect_finalizer")
            self.assertEqual((run_id, token), (RUN_ID, TOKEN))
            return {"empty": True, "populated": False}

        def unmount(session, target):
            events.append("unmount")
            return self._record_external_unmount(session, target)

        with journal.lifecycle_session(self.state_dir, RUN_ID) as session:
            with (
                mock.patch.object(systemd_lease, "verify_watchdog_lease_stopped",
                                  return_value={"stopped": True, "pending_jobs": []}),
                mock.patch.object(watchdog_recovery.finalizer_process_scope,
                                  "quiesce_finalizer_scope", side_effect=quiesce),
                mock.patch.object(watchdog_recovery.finalizer_process_scope,
                                  "inspect_finalizer_scope", side_effect=inspect),
            ):
                result = watchdog_recovery.reconcile_interrupted_watchdog_expiry(
                    session, unmount_actor=unmount
                )
        self.assertEqual(result["state"], "recovery_required")
        self.assertEqual(events, ["quiesce_finalizer", "inspect_finalizer", "unmount"])

    def test_external_recovery_defers_unmount_until_finalizer_launcher_exits(self):
        self._advance_to_watchdog_expiry_intent()
        with journal.lifecycle_session(self.state_dir, RUN_ID) as session:
            with (
                mock.patch.object(systemd_lease, "verify_watchdog_lease_stopped",
                                  return_value={"stopped": True, "pending_jobs": []}),
                mock.patch.object(
                    watchdog_recovery.finalizer_process_scope,
                    "quiesce_finalizer_scope",
                    return_value={
                        "quiesced": False, "empty": True,
                        "launcher_pending": True, "launcher_gone": False,
                    },
                ),
            ):
                result = watchdog_recovery.reconcile_interrupted_watchdog_expiry(
                    session, unmount_actor=self._record_external_unmount
                )
            self.assertTrue(result["deferred"])
            self.assertTrue(result["finalizer_pending"])
            self.assertEqual(session.read()["state"], "watchdog_unmount_intent")

    def test_external_recovery_blocks_unmount_when_finalizer_scope_is_not_empty(self):
        self._advance_to_watchdog_expiry_intent()
        with journal.lifecycle_session(self.state_dir, RUN_ID) as session:
            with (
                mock.patch.object(systemd_lease, "verify_watchdog_lease_stopped",
                                  return_value={"stopped": True, "pending_jobs": []}),
                mock.patch.object(watchdog_recovery.finalizer_process_scope,
                                  "quiesce_finalizer_scope",
                                  return_value={"quiesced": False, "empty": False}),
            ):
                with self.assertRaisesRegex(RuntimeError, "finalizer scope quiescence"):
                    watchdog_recovery.reconcile_interrupted_watchdog_expiry(
                        session, unmount_actor=self._record_external_unmount
                    )
            self.assertEqual(session.read()["state"], "watchdog_unmount_intent")

    def test_external_controller_fails_closed_when_timer_or_service_is_not_stopped(self):
        self._advance_to_watchdog_expiry_intent()
        before = journal.read_journal(self.state_dir, RUN_ID)
        def reject(*args, **kwargs):
            raise ValueError("watchdog timer is still active")
        with journal.lifecycle_session(self.state_dir, RUN_ID) as session:
            with mock.patch.object(systemd_lease, "verify_watchdog_lease_stopped", side_effect=reject):
                with self.assertRaisesRegex(ValueError, "still active"):
                    watchdog_recovery.reconcile_interrupted_watchdog_expiry(
                        session, unmount_actor=self._record_external_unmount
                    )
            self.assertEqual(session.read(), before)


    def test_external_reconciler_uses_timer_only_stop_when_command_identity_is_supplied(self):
        self._advance_to_watchdog_expiry_intent()
        stopped = {
            "stopped": True, "service_active": False,
            "timer_stop_performed": True, "pending_jobs": [],
        }
        with journal.lifecycle_session(self.state_dir, RUN_ID) as session:
            with (
                mock.patch.object(
                    systemd_lease,
                    "stop_watchdog_timer_for_external_recovery",
                    return_value=stopped,
                ) as stop_timer,
                mock.patch.object(
                    systemd_lease,
                    "verify_watchdog_lease_stopped",
                    return_value={"stopped": True, "pending_jobs": []},
                ) as verify_stopped,
            ):
                result = watchdog_recovery.reconcile_interrupted_watchdog_expiry(
                    session,
                    expected_executable=EXECUTABLE,
                    expected_argv=ARGV,
                    unmount_actor=self._record_external_unmount,
                )
        self.assertEqual(result["state"], "recovery_required")
        stop_timer.assert_called_once_with(
            journal.read_journal(self.state_dir, RUN_ID)["identity"]["lease"],
            RUN_ID,
            TOKEN,
            EXECUTABLE,
            ARGV,
            runner=subprocess.run,
        )
        self.assertEqual(verify_stopped.call_count, 2)

    def test_external_reconciler_defers_without_journal_changes_while_service_is_active(self):
        self._advance_to_watchdog_expiry_intent()
        before = journal.read_journal(self.state_dir, RUN_ID)
        active = {
            "stopped": False, "service_active": True,
            "timer_stop_performed": False,
        }
        with journal.lifecycle_session(self.state_dir, RUN_ID) as session:
            with (
                mock.patch.object(
                    systemd_lease,
                    "stop_watchdog_timer_for_external_recovery",
                    return_value=active,
                ) as stop_timer,
                mock.patch.object(
                    systemd_lease, "verify_watchdog_lease_stopped"
                ) as verify_stopped,
            ):
                result = watchdog_recovery.reconcile_interrupted_watchdog_expiry(
                    session,
                    expected_executable=EXECUTABLE,
                    expected_argv=ARGV,
                    unmount_actor=self._record_external_unmount,
                )
            self.assertEqual(session.read(), before)
        self.assertTrue(result["deferred"])
        self.assertTrue(result["service_active"])
        self.assertFalse(result["recovery_required"])
        stop_timer.assert_called_once()
        verify_stopped.assert_not_called()

    def test_external_reconciler_requires_expected_executable_and_argv_together(self):
        self._advance_to_watchdog_expiry_intent()
        with journal.lifecycle_session(self.state_dir, RUN_ID) as session:
            with self.assertRaisesRegex(ValueError, "must be provided together"):
                watchdog_recovery.reconcile_interrupted_watchdog_expiry(
                    session, expected_executable=EXECUTABLE
                )



if __name__ == "__main__":
    unittest.main()
