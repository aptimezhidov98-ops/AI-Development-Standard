"""Tests for the normal-finalization watchdog lease gate."""

from contextlib import contextmanager
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from scripts import finalization_lease
from scripts.candidate_scope import candidate_scope_unit
from scripts.systemd_lease import systemd_lease_identity


RUN_ID = "finalize-lease-test"
TOKEN = "b" * 64


class FakeSession:
    def __init__(self, state="lease_armed", candidate=None, events=None):
        self._run_id = RUN_ID
        self._dir_fd = 42
        self.events = events if events is not None else []
        self.journal = {
            "schema_version": 8,
            "run_id": RUN_ID,
            "run_token": TOKEN,
            "state": state,
            "revision": 20,
            "identity": {
                "lease": systemd_lease_identity(RUN_ID, TOKEN),
                "candidate": candidate,
            },
        }

    def read(self):
        return {
            **self.journal,
            "identity": dict(self.journal["identity"]),
        }

    def transition(self, expected, new, updates=None):
        if self.journal["state"] != expected:
            raise ValueError("unexpected transition state")
        self.events.append(("transition", expected, new))
        self.journal["state"] = new
        self.journal["revision"] += 1
        if updates:
            self.journal["identity"].update(updates)
        return self.read()


class FinalizationLeaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.temp.name).resolve()
        self.events = []
        self.session = FakeSession(events=self.events)
        self.runner = mock.Mock()
        self.executable = sys.executable
        self.arguments = (
            str(Path(finalization_lease.__file__).with_name("watchdog_expiry.py").resolve()),
            "--state-dir",
            str(self.state_dir),
        )
        self.stopped = {"stopped": True, "pending_jobs": []}

    def tearDown(self):
        self.temp.cleanup()

    def locks(self, session=None):
        session = session or self.session

        @contextmanager
        def ownership_lock(path):
            self.events.append("ownership-enter")
            yield 41
            self.events.append("ownership-exit")

        @contextmanager
        def lifecycle_session(path, run_id):
            self.events.append("lifecycle-enter")
            yield session
            self.events.append("lifecycle-exit")

        return ownership_lock, lifecycle_session

    def call(self, session=None, **overrides):
        ownership_lock, lifecycle_session = self.locks(session)
        values = {
            "runner": self.runner,
            "candidate_inspector": lambda *args, **kwargs: {
                "active_state": "inactive",
                "sub_state": "dead",
                "populated": False,
                "empty": True,
            },
            "lease_stopper": self.stopper,
            "lease_verifier": self.verifier,
        }
        values.update(overrides)
        with (
            mock.patch.object(finalization_lease.helper, "workspace_ownership_lock", ownership_lock),
            mock.patch.object(finalization_lease.helper, "lifecycle_session", lifecycle_session),
        ):
            return finalization_lease.stop_watchdog_lease_for_finalization(
                self.state_dir,
                RUN_ID,
                watchdog_executable=self.executable,
                watchdog_arguments=self.arguments,
                **values,
            )

    def stopper(self, lease, run_id, token, executable, argv, *, runner):
        self.events.append(("stop-timer", lease, run_id, token, executable, tuple(argv)))
        return {**self.stopped, "service_active": False, "timer_stop_performed": True}

    def verifier(self, lease, run_id, token, *, runner):
        self.events.append(("verify-stopped", lease, run_id, token))
        return self.stopped

    def test_persists_stop_intent_before_stopping_timer_and_verifies_afterward(self):
        result = self.call()
        self.assertEqual(result["state"], "lease_stopped")
        self.assertEqual(result["revision"], 22)
        names = [event[0] if isinstance(event, tuple) else event for event in self.events]
        self.assertLess(names.index("transition"), names.index("stop-timer"))
        self.assertLess(names.index("stop-timer"), names.index("verify-stopped"))
        self.assertEqual(self.session.journal["state"], "lease_stopped")

    def test_defers_when_watchdog_service_is_active_without_claiming_lease_stopped(self):
        def active_service(*args, **kwargs):
            self.events.append("stop-timer")
            return {
                "stopped": False,
                "service_active": True,
                "timer_stop_performed": True,
            }

        result = self.call(lease_stopper=active_service)
        self.assertTrue(result["deferred"])
        self.assertEqual(result["state"], "lease_stop_intent")
        self.assertEqual(self.session.journal["state"], "lease_stop_intent")
        self.assertFalse(any(
            isinstance(event, tuple) and event[0] == "transition"
            and event[2] == "lease_stopped"
            for event in self.events
        ))

    def test_retries_existing_stop_intent_without_rewriting_intent(self):
        self.session.journal["state"] = "lease_stop_intent"
        before_revision = self.session.journal["revision"]
        result = self.call()
        self.assertEqual(result["state"], "lease_stopped")
        self.assertEqual(self.session.journal["revision"], before_revision + 1)
        self.assertFalse(any(
            isinstance(event, tuple) and event[0] == "transition"
            and event[2] == "lease_stop_intent"
            for event in self.events
        ))

    def test_candidate_scope_must_be_stopped_before_lease_finalization(self):
        candidate = {
            "scope_unit": candidate_scope_unit(RUN_ID, TOKEN),
            "argv_sha256": "a" * 64,
            "adapter_id": "test-agent",
            "launch_intent_revision": 9,
        }
        session = FakeSession(state="candidate_started", candidate=candidate, events=self.events)
        with self.assertRaisesRegex(ValueError, "candidate_stopped"):
            self.call(session=session)
        self.assertFalse(any(
            isinstance(event, tuple) and event[0] == "stop-timer"
            for event in self.events
        ))

    def test_candidate_scope_must_be_independently_empty(self):
        candidate = {
            "scope_unit": candidate_scope_unit(RUN_ID, TOKEN),
            "argv_sha256": "a" * 64,
            "adapter_id": "test-agent",
            "launch_intent_revision": 9,
        }
        session = FakeSession(state="candidate_stopped", candidate=candidate, events=self.events)
        def populated(*args, **kwargs):
            return {
                "active_state": "active",
                "sub_state": "running",
                "populated": True,
                "empty": False,
            }
        with self.assertRaisesRegex(ValueError, "not independently proven"):
            self.call(session=session, candidate_inspector=populated)
        self.assertEqual(session.journal["state"], "candidate_stopped")
        self.assertFalse(any(
            isinstance(event, tuple) and event[0] == "stop-timer"
            for event in self.events
        ))

    def test_candidate_stopped_state_requires_immutable_candidate_identity(self):
        session = FakeSession(state="candidate_stopped", candidate=None, events=self.events)
        with self.assertRaisesRegex(ValueError, "no immutable candidate"):
            self.call(session=session)

    def test_mismatched_lease_identity_blocks_before_timer_stop(self):
        self.session.journal["identity"]["lease"]["timer_unit"] = "other.timer"
        with self.assertRaisesRegex(ValueError, "exact run identity"):
            self.call()
        self.assertFalse(any(
            isinstance(event, tuple) and event[0] == "stop-timer"
            for event in self.events
        ))

    def test_already_stopped_lease_is_read_only_verified(self):
        self.session.journal["state"] = "lease_stopped"
        result = self.call()
        self.assertTrue(result["already_stopped"])
        self.assertEqual(result["state"], "lease_stopped")
        self.assertFalse(any(
            isinstance(event, tuple) and event[0] == "stop-timer"
            for event in self.events
        ))
        self.assertEqual(self.session.journal["revision"], 20)


if __name__ == "__main__":
    unittest.main()
