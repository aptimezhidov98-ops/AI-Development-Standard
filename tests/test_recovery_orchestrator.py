"""Tests for state-driven schema-v8 recovery orchestration."""

import unittest
from pathlib import Path
from unittest import mock

from scripts import recovery_orchestrator as orchestrator


class RecoveryOrchestratorTests(unittest.TestCase):
    def setUp(self):
        self.state = {"schema_version": 8, "run_id": "run-1", "state": "recovery_required", "revision": 0}
        self.calls = []

    def reader(self, state_dir, run_id):
        self.assertEqual(run_id, "run-1")
        return dict(self.state)

    def actor(self, name, next_state):
        def invoke(state_dir, run_id):
            self.calls.append(name)
            self.state["state"] = next_state
            self.state["revision"] += 1
            return {"state": next_state}
        return invoke

    def actors(self):
        return {
            "journal_reader": self.reader,
            "inspection_actor": self.actor("inspection", "recovery_inspected"),
            "remount_actor": self.actor("remount", "recovery_mounted"),
            "snapshot_actor": self.actor("snapshot", "recovery_snapshot_verified"),
            "unmount_actor": self.actor("unmount", "loop_detached"),
            "restore_actor": self.actor("restore", "workspace_restored"),
            "cleanup_actor": self.actor("cleanup", "complete"),
        }

    def test_runs_all_stages_in_order_and_verifies_terminal_state(self):
        result = orchestrator.recover_workspace_to_completion(
            Path("/state"), "run-1", **self.actors()
        )
        self.assertEqual(
            self.calls,
            ["inspection", "remount", "snapshot", "unmount", "restore", "cleanup"],
        )
        self.assertEqual(result["state"], "complete")
        self.assertTrue(result["recovery_complete"])
        self.assertFalse(result["workspace_ready"])
        self.assertFalse(result["quota_enabled"])
        self.assertEqual(result["revision"], 6)

    def test_resume_from_each_stage_does_not_repeat_prior_actors(self):
        cases = [
            ("recovery_inspected", ["remount", "snapshot", "unmount", "restore", "cleanup"]),
            ("recovery_mounted", ["snapshot", "unmount", "restore", "cleanup"]),
            ("recovery_snapshot_verified", ["unmount", "restore", "cleanup"]),
            ("loop_detached", ["restore", "cleanup"]),
            ("workspace_restored", ["cleanup"]),
            ("cleanup_intent", ["cleanup"]),
            ("complete", ["cleanup"]),
        ]
        for initial_state, expected_calls in cases:
            with self.subTest(state=initial_state):
                self.state = {
                    "schema_version": 8,
                    "run_id": "run-1",
                    "state": initial_state,
                    "revision": 10,
                }
                self.calls = []
                orchestrator.recover_workspace_to_completion(
                    Path("/state"), "run-1", **self.actors()
                )
                self.assertEqual(self.calls, expected_calls)

    def test_actor_failure_stops_before_later_stages(self):
        values = self.actors()
        values["remount_actor"] = mock.Mock(side_effect=OSError("mount failed"))
        with self.assertRaisesRegex(OSError, "mount failed"):
            orchestrator.recover_workspace_to_completion(
                Path("/state"), "run-1", **values
            )
        self.assertEqual(self.calls, ["inspection"])
        self.assertEqual(self.state["state"], "recovery_inspected")

    def test_actor_no_progress_is_rejected(self):
        values = self.actors()
        values["inspection_actor"] = lambda state_dir, run_id: {"state": "recovery_inspected"}
        with self.assertRaisesRegex(RuntimeError, "not confirmed by the durable journal"):
            orchestrator.recover_workspace_to_completion(
                Path("/state"), "run-1", **values
            )
        self.assertEqual(self.state["state"], "recovery_required")

    def test_wrong_actor_result_is_rejected(self):
        values = self.actors()
        values["inspection_actor"] = lambda state_dir, run_id: {"state": "complete"}
        with self.assertRaisesRegex(RuntimeError, "did not report expected state"):
            orchestrator.recover_workspace_to_completion(
                Path("/state"), "run-1", **values
            )
        self.assertEqual(self.state["state"], "recovery_required")

    def test_unknown_state_fails_closed_without_dispatch(self):
        self.state["state"] = "mystery_state"
        values = self.actors()
        with self.assertRaisesRegex(ValueError, "not a supported recovery boundary"):
            orchestrator.recover_workspace_to_completion(
                Path("/state"), "run-1", **values
            )
        self.assertEqual(self.calls, [])

    def test_invalid_or_wrong_run_journal_is_rejected(self):
        values = self.actors()
        values["journal_reader"] = lambda state_dir, run_id: {
            "schema_version": 7, "run_id": run_id, "state": "recovery_required"
        }
        with self.assertRaisesRegex(ValueError, "exact schema-v8"):
            orchestrator.recover_workspace_to_completion(
                Path("/state"), "run-1", **values
            )
        self.assertEqual(self.calls, [])

    def test_missing_durable_progress_after_actor_is_rejected(self):
        values = self.actors()
        values["inspection_actor"] = lambda state_dir, run_id: {
            "state": "recovery_inspected"
        }
        reads = 0

        def stale_reader(state_dir, run_id):
            nonlocal reads
            reads += 1
            if reads == 1:
                return dict(self.state)
            return dict(self.state, state="recovery_inspection_intent")

        values["journal_reader"] = stale_reader
        with self.assertRaisesRegex(RuntimeError, "not confirmed by the durable journal"):
            orchestrator.recover_workspace_to_completion(
                Path("/state"), "run-1", **values
            )
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
