"""Tests for state-driven normal finalization ordering and deferral."""

from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
import unittest
from unittest import mock

from scripts import normal_finalization_coordinator as coordinator


class FakeSession:
    def __init__(self, owner):
        self.owner = owner
        self._run_id = "run-1"
        self._dir_fd = 10

    def read(self):
        return deepcopy(self.owner.journal)

    def transition(self, expected, new_state):
        if self.owner.journal["state"] != expected:
            raise ValueError("unexpected transition source")
        self.owner.journal["state"] = new_state
        self.owner.journal["revision"] += 1
        return self.read()


class NormalFinalizationCoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.locked = False
        self.journal = {
            "schema_version": 8,
            "run_id": "run-1",
            "run_token": "a" * 64,
            "state": "lease_armed",
            "revision": 10,
            "identity": {
                "lease": {"timer_unit": "timer", "service_unit": "service"},
                "candidate": None,
                "mount_history": [{"generation": 1}],
            },
        }

    @contextmanager
    def _session(self, state_dir, run_id):
        self.assertEqual(run_id, "run-1")
        self.assertFalse(self.locked)
        self.locked = True
        try:
            yield FakeSession(self)
        finally:
            self.locked = False

    def _actor(self, name, next_state):
        def run(state_dir, run_id):
            self.assertFalse(self.locked, f"{name} actor called while lifecycle lock held")
            self.events.append(name)
            self.journal["state"] = next_state
            self.journal["revision"] += 1
            return {"state": next_state}
        return run

    def _run(self, **overrides):
        defaults = {
            "journal_reader": lambda state_dir, run_id: deepcopy(self.journal),
            "session_factory": self._session,
            "intent_reader": lambda *args, **kwargs: {
                "launcher": {"pid": 4321, "start_time_ticks": 123, "uid": 1001},
                "scope_unit": "agent-finalizer-run-1-" + "a" * 64 + ".scope",
                "state": "launch_intent",
            },
            "launcher_checker": lambda identity: identity == {
                "pid": 4321, "start_time_ticks": 123, "uid": 1001,
            },
            "finalizer_inspector": lambda *args, **kwargs: {
                "empty": True, "populated": False, "active_state": "inactive",
            },
            "lease_stopper": self._lease_stop,
            "lease_verifier": self._lease_verify,
            "snapshot_actor": self._actor("snapshot", "snapshot_verified"),
            "unmount_actor": self._actor("unmount", "loop_detached"),
            "restore_actor": self._actor("restore", "workspace_restored"),
            "cleanup_actor": self._actor("cleanup", "complete"),
        }
        defaults.update(overrides)
        with mock.patch.object(
            coordinator.systemd_lease,
            "_watchdog_command",
            return_value=("/usr/bin/python3", ["/usr/lib/runner/watchdog_expiry.py"]),
        ):
            return coordinator.finalize_normal_workspace(
                Path("/var/lib/runner/state"), "run-1", 4321, 1001, **defaults
            )

    def _lease_stop(self, lease, run_id, token, executable, argv, *, runner):
        self.assertFalse(self.locked, "watchdog timer stop must run without lifecycle lock")
        self.events.append("lease_stop")
        self.assertEqual((run_id, token), ("run-1", "a" * 64))
        self.assertEqual(executable, "/usr/bin/python3")
        return {"stopped": True, "pending_jobs": [], "service_active": False}

    def _lease_verify(self, lease, run_id, token, *, runner):
        self.events.append("lease_verify")
        return {"stopped": True, "pending_jobs": []}

    def test_normal_path_stops_lease_then_runs_existing_actors_in_order(self):
        result = self._run()
        self.assertEqual(result["state"], "complete")
        self.assertTrue(result["finalization_complete"])
        self.assertEqual(
            self.events,
            ["lease_stop", "lease_verify", "snapshot", "unmount", "restore", "cleanup"],
        )
        self.assertFalse(self.locked)

    def test_candidate_scope_is_stopped_before_watchdog_lease(self):
        self.journal["state"] = "candidate_started"
        self.journal["identity"]["candidate"] = {"unit": "candidate.scope"}
        events = []

        def quiesce(session, **kwargs):
            self.assertTrue(self.locked)
            self.assertEqual(session.read()["state"], "candidate_stop_intent")
            events.append("candidate_quiesce")
            return {"quiesced": True, "empty": True}

        def inspect(identity, run_id, token, cgroup_root, runner):
            events.append("candidate_inspect")
            return {"empty": True, "populated": False}

        result = self._run(candidate_quiescer=quiesce, candidate_inspector=inspect)
        self.assertEqual(result["state"], "complete")
        self.assertEqual(
            events,
            ["candidate_quiesce", "candidate_inspect"],
        )
        self.assertEqual(
            self.events,
            ["lease_stop", "lease_verify", "snapshot", "unmount", "restore", "cleanup"],
        )

    def test_active_watchdog_service_defers_after_durable_lease_stop_intent(self):
        def active_service(*args, **kwargs):
            self.assertFalse(self.locked)
            self.events.append("lease_service_active")
            return {"stopped": False, "service_active": True}

        result = self._run(lease_stopper=active_service)
        self.assertTrue(result["deferred"])
        self.assertFalse(result["finalization_complete"])
        self.assertEqual(self.journal["state"], "lease_stop_intent")
        self.assertEqual(self.events, ["lease_service_active"])
        self.assertFalse(self.locked)

    def test_active_finalizer_scope_defers_before_any_lifecycle_transition(self):
        def active_scope(*args, **kwargs):
            return {
                "empty": False, "populated": True, "active_state": "active",
            }

        result = self._run(finalizer_inspector=active_scope)
        self.assertTrue(result["deferred"])
        self.assertEqual(self.journal["state"], "lease_armed")
        self.assertEqual(self.events, [])

    def test_wrong_launcher_identity_is_rejected_before_resource_changes(self):
        with self.assertRaisesRegex(ValueError, "recorded live launcher"):
            self._run(launcher_checker=lambda identity: False)
        self.assertEqual(self.journal["state"], "lease_armed")
        self.assertEqual(self.events, [])

    def test_watchdog_takeover_is_handed_to_recovery_without_normal_actors(self):
        self.journal["state"] = "watchdog_unmount_intent"
        result = self._run()
        self.assertTrue(result["deferred"])
        self.assertTrue(result["recovery_handoff"])
        self.assertEqual(self.events, [])

    def test_actor_must_publish_and_durably_retain_exact_next_state(self):
        with self.assertRaisesRegex(RuntimeError, "did not report snapshot_verified"):
            self._run(snapshot_actor=lambda *args: {"state": "lease_stopped"})
        self.assertEqual(self.journal["state"], "lease_stop_intent")

    def test_complete_state_uses_only_read_only_cleanup_verification(self):
        self.journal["state"] = "complete"
        result = self._run()
        self.assertEqual(result["state"], "complete")
        self.assertTrue(result["finalization_complete"])
        self.assertEqual(self.events, ["cleanup"])


if __name__ == "__main__":
    unittest.main()
