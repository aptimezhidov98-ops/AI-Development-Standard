"""Tests for journal-first candidate launch intent preparation."""

import os
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from scripts import candidate_lifecycle
from scripts.candidate_adapter import build_candidate_launch_spec
from scripts.candidate_scope import candidate_scope_unit


RUN_ID = "candidate-test"
TOKEN = "a" * 64


class FakeSession:
    def __init__(self, workspace, *, state="lease_armed", revision=8, schema_version=6):
        self._run_id = RUN_ID
        self._dir_fd = 10
        self.journal = {
            "schema_version": schema_version,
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

    def test_rejects_unsupported_schema_or_non_lease_armed_state_before_preflight(self):
        for state, version in (("mounted", 6), ("lease_armed", 5), ("lease_armed", 9)):
            session = FakeSession(self.workspace, state=state, schema_version=version)
            with self.subTest(state=state, version=version):
                with self.assertRaises(ValueError):
                    self.record(session=session)
                self.assertEqual(session.transitions, [])
        self.assertEqual(self.preflight_calls, [])

    def test_schema_v7_lease_armed_journal_uses_candidate_intent_contract(self):
        session = FakeSession(self.workspace, schema_version=7)
        result = self.record(session=session)
        self.assertEqual(result["schema_version"], 7)
        self.assertEqual(result["state"], "candidate_launch_intent")
        self.assertEqual(result["revision"], 9)
        self.assertEqual(session.transitions[0][0:2], (
            "lease_armed", "candidate_launch_intent"
        ))

    def test_schema_v8_lease_armed_journal_uses_candidate_intent_contract(self):
        session = FakeSession(self.workspace, schema_version=8)
        result = self.record(session=session)
        self.assertEqual(result["schema_version"], 8)
        self.assertEqual(result["state"], "candidate_launch_intent")
        self.assertEqual(result["revision"], 9)
        self.assertEqual(session.transitions[0][0:2], (
            "lease_armed", "candidate_launch_intent"
        ))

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


    def test_real_lifecycle_session_persists_intent_through_schema_v8_journal(self):
        from scripts import ext4_workspace_helper as helper
        from scripts import systemd_lease

        state_dir = self.workspace / "state-v8"
        workspace = self.workspace / "workspace-v8"
        image_parent = self.workspace / "images-v8"
        state_dir.mkdir(mode=0o700)
        workspace.mkdir(mode=0o700)
        image_parent.mkdir(mode=0o700)
        image_path = image_parent / "workspace.img"
        run_id = "candidate-v8-real-session"
        token = "d" * 64
        byte_limit = 64 * 1024 * 1024
        inode_limit = 1024

        helper.create_initial_workspace_journal(
            state_dir, run_id, workspace, image_path, byte_limit, inode_limit,
            run_token=token,
        )
        image_fd = os.open(
            image_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600
        )
        try:
            os.ftruncate(image_fd, byte_limit)
            image_stat = os.fstat(image_fd)
        finally:
            os.close(image_fd)

        helper.transition_journal(
            state_dir, run_id, "image_create_intent", "image_created",
            {"image": {
                "device": image_stat.st_dev,
                "inode": image_stat.st_ino,
                "size": image_stat.st_size,
            }},
        )
        helper.transition_journal(
            state_dir, run_id, "image_created", "filesystem_format_intent"
        )
        helper.transition_journal(
            state_dir, run_id, "filesystem_format_intent", "filesystem_formatted"
        )
        helper.transition_journal(
            state_dir, run_id, "filesystem_formatted", "loop_attach_intent"
        )
        helper.transition_journal(
            state_dir, run_id, "loop_attach_intent", "loop_attached",
            {"loop": {
                "path": "/dev/loop7",
                "major": 7,
                "minor": 7,
                "backing_device": image_stat.st_dev,
                "backing_inode": image_stat.st_ino,
                "offset": 0,
                "size_limit": byte_limit,
            }},
        )
        helper.transition_journal(
            state_dir, run_id, "loop_attached", "mount_intent"
        )
        helper.record_initial_mount(state_dir, run_id, {
            "mount_id": "42",
            "mount_namespace_device": 1,
            "mount_namespace_inode": 2,
            "observed_revision": 7,
            "target": str(workspace),
            "filesystem": "ext4",
            "source": "/dev/loop7",
            "major": 7,
            "minor": 7,
        })
        lease = systemd_lease.systemd_lease_identity(run_id, token)
        helper.transition_journal(
            state_dir, run_id, "mounted", "lease_arm_intent", {"lease": lease}
        )
        helper.transition_journal(
            state_dir, run_id, "lease_arm_intent", "lease_armed"
        )

        spec = build_candidate_launch_spec(
            adapter_id="test-agent",
            executable=str(self.executable),
            executable_version="1.0.0",
            argv=(str(self.executable), "--version"),
            workspace=workspace,
            working_directory=workspace,
            environment_names=("LANG",),
        )
        preflight = []
        with helper.lifecycle_session(state_dir, run_id) as session:
            result = candidate_lifecycle.record_candidate_launch_intent(
                session,
                spec,
                availability_check=lambda rid, supplied_token: preflight.append(
                    (rid, supplied_token)
                ),
            )

        self.assertEqual(result["schema_version"], 8)
        self.assertEqual(result["state"], "candidate_launch_intent")
        self.assertEqual(result["revision"], 10)
        persisted = helper.read_journal(state_dir, run_id)
        self.assertEqual(persisted["state"], "candidate_launch_intent")
        self.assertEqual(
            persisted["identity"]["candidate"]["argv_sha256"], spec.argv_sha256
        )
        self.assertEqual(preflight, [(run_id, token)])
        self.assertTrue(image_path.is_file())


    def candidate_state_session(self, state, *, schema_version=6):
        session = FakeSession(
            self.workspace, state=state, revision=9, schema_version=schema_version
        )
        session.journal["identity"]["candidate"] = {
            "scope_unit": candidate_scope_unit(RUN_ID, TOKEN),
            "argv_sha256": "b" * 64,
            "adapter_id": "test-agent",
            "launch_intent_revision": 9,
        }
        return session

    def test_candidate_started_requires_active_populated_exact_scope(self):
        session = self.candidate_state_session("candidate_launch_intent")
        observation = {
            "unit": candidate_scope_unit(RUN_ID, TOKEN),
            "active_state": "active",
            "populated": True,
            "empty": False,
        }
        with mock.patch.object(candidate_lifecycle, "inspect_candidate_scope", return_value=observation) as inspect:
            result = candidate_lifecycle.mark_candidate_started(session)

        inspect.assert_called_once_with(
            session.journal["identity"]["candidate"],
            RUN_ID,
            TOKEN,
            Path("/sys/fs/cgroup"),
            candidate_lifecycle.subprocess.run,
        )
        self.assertEqual(result["journal"]["state"], "candidate_started")
        self.assertEqual(result["journal"]["revision"], 10)

    def test_candidate_started_accepts_schema_v8_journal(self):
        session = self.candidate_state_session(
            "candidate_launch_intent", schema_version=8
        )
        observation = {
            "unit": candidate_scope_unit(RUN_ID, TOKEN),
            "active_state": "active",
            "populated": True,
            "empty": False,
        }
        with mock.patch.object(
            candidate_lifecycle, "inspect_candidate_scope", return_value=observation
        ):
            result = candidate_lifecycle.mark_candidate_started(session)
        self.assertEqual(result["journal"]["schema_version"], 8)
        self.assertEqual(result["journal"]["state"], "candidate_started")

    def test_candidate_started_refuses_inactive_or_empty_scope(self):
        for observation in (
            {"active_state": "inactive", "populated": False, "empty": True},
            {"active_state": "active", "populated": False, "empty": True},
        ):
            session = self.candidate_state_session("candidate_launch_intent")
            with self.subTest(observation=observation):
                with mock.patch.object(candidate_lifecycle, "inspect_candidate_scope", return_value=observation):
                    with self.assertRaisesRegex(ValueError, "not active and populated"):
                        candidate_lifecycle.mark_candidate_started(session)
                self.assertEqual(session.journal["state"], "candidate_launch_intent")
                self.assertEqual(session.transitions, [])

    def test_stop_persists_intent_before_quiescing_and_then_records_stopped(self):
        session = self.candidate_state_session("candidate_started")

        def quiesce(active_session, **kwargs):
            self.assertIs(active_session, session)
            self.assertEqual(active_session.journal["state"], "candidate_stop_intent")
            return {"quiesced": True, "empty": True}

        with mock.patch.object(candidate_lifecycle, "quiesce_candidate_scope", side_effect=quiesce):
            result = candidate_lifecycle.stop_candidate(session)

        self.assertEqual(result["journal"]["state"], "candidate_stopped")
        self.assertEqual(result["journal"]["revision"], 11)
        self.assertEqual(
            [transition[:2] for transition in session.transitions],
            [("candidate_started", "candidate_stop_intent"),
             ("candidate_stop_intent", "candidate_stopped")],
        )

    def test_quiescence_failure_leaves_durable_stop_intent_for_reconciliation(self):
        session = self.candidate_state_session("candidate_launch_intent")
        with mock.patch.object(
            candidate_lifecycle,
            "quiesce_candidate_scope",
            side_effect=ValueError("candidate scope still populated"),
        ):
            with self.assertRaisesRegex(ValueError, "still populated"):
                candidate_lifecycle.stop_candidate(session)

        self.assertEqual(session.journal["state"], "candidate_stop_intent")
        self.assertEqual(len(session.transitions), 1)

    def test_stop_accepts_schema_v8_journal(self):
        session = self.candidate_state_session(
            "candidate_started", schema_version=8
        )
        with mock.patch.object(
            candidate_lifecycle,
            "quiesce_candidate_scope",
            return_value={"quiesced": True, "empty": True},
        ):
            result = candidate_lifecycle.stop_candidate(session)
        self.assertEqual(result["journal"]["schema_version"], 8)
        self.assertEqual(result["journal"]["state"], "candidate_stopped")

    def test_stop_can_resume_from_existing_stop_intent(self):
        session = self.candidate_state_session("candidate_stop_intent")
        with mock.patch.object(
            candidate_lifecycle,
            "quiesce_candidate_scope",
            return_value={"quiesced": True, "empty": True},
        ):
            result = candidate_lifecycle.stop_candidate(session)

        self.assertEqual(result["journal"]["state"], "candidate_stopped")
        self.assertEqual(len(session.transitions), 1)
        self.assertEqual(session.transitions[0][1], "candidate_stopped")



if __name__ == "__main__":
    unittest.main()
