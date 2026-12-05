"""Tests for journal-first candidate launch intent preparation."""

import tempfile
import unittest
from pathlib import Path

from scripts import candidate_lifecycle
from scripts.candidate_adapter import build_candidate_launch_spec
from scripts.candidate_scope import candidate_scope_unit


RUN_ID = "candidate-test"
TOKEN = "a" * 64


class FakeSession:
    def __init__(self, workspace, *, state="lease_armed", revision=8):
        self._run_id = RUN_ID
        self._dir_fd = 10
        self.journal = {
            "schema_version": 6,
            "run_id": RUN_ID,
            "run_token": TOKEN,
            "state": state,
            "revision": revision,
            "identity": {
                "workspace": {"path": str(workspace)},
                "candidate": None,
            },
        }
        self.transitions = []

    def read(self):
        return {
            **self.journal,
            "identity": {
                **self.journal["identity"],
                "workspace": dict(self.journal["identity"]["workspace"]),
                "candidate": self.journal["identity"]["candidate"],
            },
        }

    def transition(self, expected, new, updates=None):
        if self.journal["state"] != expected:
            raise ValueError("state mismatch")
        self.transitions.append((expected, new, updates))
        self.journal["state"] = new
        self.journal["revision"] += 1
        if updates:
            self.journal["identity"].update(updates)
        return self.read()


class CandidateLaunchIntentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.temp.name).resolve()
        self.executable = self.workspace / "agent"
        self.executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.executable.chmod(0o700)
        self.session = FakeSession(self.workspace)
        self.spec = build_candidate_launch_spec(
            adapter_id="test-agent",
            executable=str(self.executable),
            executable_version="1.0.0",
            argv=(str(self.executable), "--version"),
            workspace=self.workspace,
            working_directory=self.workspace,
            environment_names=("LANG",),
        )
        self.preflight_calls = []

    def tearDown(self):
        self.temp.cleanup()

    def preflight(self, run_id, token):
        self.preflight_calls.append((run_id, token))
        return {"available": True}

    def record(self, session=None, spec=None, availability_check=None):
        kwargs = {"session": session or self.session, "spec": spec or self.spec}
        if availability_check is not None:
            kwargs["availability_check"] = availability_check
        else:
            kwargs["availability_check"] = self.preflight
        return candidate_lifecycle.record_candidate_launch_intent(**kwargs)

    def test_persists_exact_identity_and_revision_after_preflight(self):
        result = self.record()
        candidate = result["identity"]["candidate"]
        self.assertEqual(result["state"], "candidate_launch_intent")
        self.assertEqual(result["revision"], 9)
        self.assertEqual(candidate, {
            "scope_unit": candidate_scope_unit(RUN_ID, TOKEN),
            "argv_sha256": self.spec.argv_sha256,
            "adapter_id": "test-agent",
            "launch_intent_revision": 9,
        })
        self.assertEqual(self.preflight_calls, [(RUN_ID, TOKEN)])
        self.assertEqual(len(self.session.transitions), 1)

    def test_rejects_non_v6_or_non_lease_armed_state_before_preflight(self):
        for state, version in (("mounted", 6), ("lease_armed", 5)):
            session = FakeSession(self.workspace, state=state)
            session.journal["schema_version"] = version
            with self.subTest(state=state, version=version):
                with self.assertRaises(ValueError):
                    self.record(session=session)
                self.assertEqual(session.transitions, [])
        self.assertEqual(self.preflight_calls, [])

    def test_preflight_collision_leaves_journal_unchanged(self):
        before = self.session.read()

        def collision(run_id, token):
            raise ValueError("candidate scope unit name is already loaded")

        with self.assertRaisesRegex(ValueError, "already loaded"):
            self.record(availability_check=collision)
        self.assertEqual(self.session.read(), before)
        self.assertEqual(self.session.transitions, [])

    def test_workspace_must_match_journal_identity(self):
        other = self.workspace / "other"
        other.mkdir()
        spec = build_candidate_launch_spec(
            adapter_id="test-agent",
            executable=str(self.executable),
            executable_version="1.0.0",
            argv=(str(self.executable),),
            workspace=other,
            working_directory=other,
        )
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.record(spec=spec)
        self.assertEqual(self.session.transitions, [])
        self.assertEqual(self.preflight_calls, [])

    def test_executable_change_after_spec_creation_is_rejected(self):
        self.executable.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "specification changed"):
            self.record()
        self.assertEqual(self.session.transitions, [])
        self.assertEqual(self.preflight_calls, [])

    def test_journal_change_during_preflight_is_rejected(self):
        def racing_preflight(run_id, token):
            self.session.journal["revision"] += 1

        with self.assertRaisesRegex(ValueError, "journal changed"):
            self.record(availability_check=racing_preflight)
        self.assertEqual(self.session.transitions, [])
        self.assertEqual(self.session.journal["state"], "lease_armed")

    def test_requires_lifecycle_session_interface(self):
        with self.assertRaisesRegex(ValueError, "LifecycleSession"):
            self.record(session=object())

    def test_intent_verification_failure_never_reports_launch_success(self):
        class BrokenReadback(FakeSession):
            def __init__(self, workspace):
                super().__init__(workspace)
                self.read_count = 0

            def read(self):
                self.read_count += 1
                result = super().read()
                if self.read_count >= 3:
                    result["state"] = "lease_armed"
                return result

        session = BrokenReadback(self.workspace)
        with self.assertRaisesRegex(RuntimeError, "could not be verified"):
            self.record(session=session)
        self.assertEqual(session.journal["state"], "candidate_launch_intent")
        self.assertEqual(len(session.transitions), 1)


    def test_real_lifecycle_session_persists_intent_through_schema_v6_journal(self):
        import os
        from scripts import ext4_workspace_helper as helper

        state_dir = self.workspace / "state"
        state_dir.mkdir(mode=0o700)
        run_id = "candidate-real-session"
        token = "c" * 64
        parent_stat = self.workspace.stat()
        image_path = state_dir / "workspace.img"
        image_parent_stat = state_dir.stat()
        record = {
            "schema_version": 6,
            "run_id": run_id,
            "run_token": token,
            "created_at": "2026-12-06T00:00:00+00:00",
            "state": "image_create_intent",
            "revision": 0,
            "identity": {
                "workspace": {
                    "path": str(self.workspace),
                    "parent_device": parent_stat.st_dev,
                    "parent_inode": parent_stat.st_ino,
                },
                "image": {
                    "path": str(image_path),
                    "parent_device": image_parent_stat.st_dev,
                    "parent_inode": image_parent_stat.st_ino,
                    "device": None,
                    "inode": None,
                    "size": None,
                    "byte_limit": 67108864,
                    "inode_limit": 1024,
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
        helper.write_journal(state_dir, run_id, record)
        helper.transition_journal(
            state_dir, run_id, "image_create_intent", "image_created",
            {"image": {"device": parent_stat.st_dev, "inode": parent_stat.st_ino, "size": 67108864}},
        )
        helper.transition_journal(state_dir, run_id, "image_created", "filesystem_format_intent")
        helper.transition_journal(state_dir, run_id, "filesystem_format_intent", "filesystem_formatted")
        helper.transition_journal(state_dir, run_id, "filesystem_formatted", "loop_attach_intent")
        helper.transition_journal(
            state_dir, run_id, "loop_attach_intent", "loop_attached",
            {"loop": {
                "path": "/dev/loop7", "major": 7, "minor": 7,
                "backing_device": parent_stat.st_dev, "backing_inode": parent_stat.st_ino,
                "offset": 0, "size_limit": 67108864,
            }},
        )
        helper.transition_journal(state_dir, run_id, "loop_attached", "mount_intent")
        helper.record_initial_mount(state_dir, run_id, {
            "mount_id": "42",
            "mount_namespace_device": 1,
            "mount_namespace_inode": 2,
            "observed_revision": 7,
            "target": str(self.workspace),
            "filesystem": "ext4",
            "source": "/dev/loop7",
            "major": 7,
            "minor": 7,
        })
        helper.transition_journal(
            state_dir, run_id, "mounted", "lease_armed",
            {"lease": {
                "timer_unit": "benchmark-real.timer",
                "service_unit": "benchmark-real.service",
                "run_token": token,
                "timer_trigger": "benchmark-real.service",
            }},
        )

        preflight = []
        with helper.lifecycle_session(state_dir, run_id) as session:
            result = candidate_lifecycle.record_candidate_launch_intent(
                session,
                self.spec,
                availability_check=lambda rid, supplied_token: preflight.append((rid, supplied_token)),
            )
            self.assertEqual(result["state"], "candidate_launch_intent")
            self.assertEqual(result["revision"], 9)

        persisted = helper.read_journal(state_dir, run_id)
        self.assertEqual(persisted["state"], "candidate_launch_intent")
        self.assertEqual(persisted["identity"]["candidate"]["argv_sha256"], self.spec.argv_sha256)
        self.assertEqual(persisted["identity"]["candidate"]["adapter_id"], "test-agent")
        self.assertEqual(preflight, [(run_id, token)])
        self.assertFalse(image_path.exists())


if __name__ == "__main__":
    unittest.main()
