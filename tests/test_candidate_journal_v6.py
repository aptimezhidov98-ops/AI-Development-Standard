"""Schema-v6 candidate lifecycle journal contract tests."""

import tempfile
import unittest
from pathlib import Path

from scripts import ext4_workspace_helper as helper


class CandidateJournalV6Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.temp.name) / "state"
        self.state_dir.mkdir(mode=0o700)

    def tearDown(self):
        self.temp.cleanup()

    def initial(self, run_id="run-v6", token="a" * 64, version=6):
        return {
            "schema_version": version,
            "run_id": run_id,
            "run_token": token,
            "created_at": "2026-12-05T00:00:00+00:00",
            "state": "image_create_intent",
            "revision": 0,
            "identity": {
                "workspace": {
                    "path": "/var/lib/benchmark/workspace",
                    "parent_device": 8,
                    "parent_inode": 100,
                },
                "image": {
                    "path": "/var/lib/benchmark/run.img",
                    "parent_device": 8,
                    "parent_inode": 101,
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

    def mounted_with_lease(self, run_id="run-v6", token="a" * 64):
        record = self.initial(run_id, token)
        helper.write_journal(self.state_dir, run_id, record)
        helper.transition_journal(
            self.state_dir, run_id, "image_create_intent", "image_created",
            {"image": {"device": 8, "inode": 1234, "size": 67108864}},
        )
        helper.transition_journal(self.state_dir, run_id, "image_created", "filesystem_format_intent")
        helper.transition_journal(self.state_dir, run_id, "filesystem_format_intent", "filesystem_formatted")
        helper.transition_journal(self.state_dir, run_id, "filesystem_formatted", "loop_attach_intent")
        helper.transition_journal(
            self.state_dir, run_id, "loop_attach_intent", "loop_attached",
            {"loop": {
                "path": "/dev/loop7", "major": 7, "minor": 7,
                "backing_device": 8, "backing_inode": 1234,
                "offset": 0, "size_limit": 67108864,
            }},
        )
        helper.transition_journal(self.state_dir, run_id, "loop_attached", "mount_intent")
        helper.record_initial_mount(self.state_dir, run_id, {
            "mount_id": "42",
            "mount_namespace_device": 1,
            "mount_namespace_inode": 2,
            "observed_revision": 7,
            "target": "/var/lib/benchmark/workspace",
            "filesystem": "ext4",
            "source": "/dev/loop7",
            "major": 7,
            "minor": 7,
        })
        helper.transition_journal(
            self.state_dir, run_id, "mounted", "lease_armed",
            {"lease": {
                "timer_unit": "benchmark-run.timer",
                "service_unit": "benchmark-run.service",
                "run_token": token,
                "timer_trigger": "benchmark-run.service",
            }},
        )
        return run_id

    def candidate_identity(self, run_id="run-v6", token="a" * 64, revision=9):
        return {
            "scope_unit": f"agent-candidate-{run_id}-{token}.scope",
            "argv_sha256": "b" * 64,
            "adapter_id": "codex-cli",
            "launch_intent_revision": revision,
        }

    def test_schema_v6_initial_journal_is_written_and_read_without_rewriting_v5(self):
        run_id = "run-v6-initial"
        initial = self.initial(run_id)
        helper.write_journal(self.state_dir, run_id, initial)
        self.assertEqual(helper.read_journal(self.state_dir, run_id), initial)
        self.assertEqual(helper.read_journal(self.state_dir, run_id)["schema_version"], 6)

    def test_schema_v5_remains_strict_and_does_not_gain_candidate_field_or_states(self):
        legacy = self.initial("run-v5", version=5)
        legacy["identity"].pop("candidate")
        helper._validate_journal(legacy)
        with self.assertRaisesRegex(ValueError, "unsupported journal schema"):
            helper._validate_journal({**legacy, "schema_version": 9})
        legacy["state"] = "candidate_started"
        with self.assertRaisesRegex(ValueError, "invalid journal lifecycle state"):
            helper._validate_journal(legacy)

    def test_candidate_launch_identity_is_write_once_at_launch_intent(self):
        run_id = self.mounted_with_lease()
        identity = self.candidate_identity(run_id, revision=9)
        started = helper.transition_journal(
            self.state_dir, run_id, "lease_armed", "candidate_launch_intent",
            {"candidate": identity},
        )
        self.assertEqual(started["revision"], 9)
        self.assertEqual(started["identity"]["candidate"], identity)
        with self.assertRaisesRegex(ValueError, "write-once"):
            helper.transition_journal(
                self.state_dir, run_id, "candidate_launch_intent", "candidate_started",
                {"candidate": identity},
            )

    def test_normal_candidate_lifecycle_requires_ordered_verified_transitions(self):
        run_id = self.mounted_with_lease()
        helper.transition_journal(
            self.state_dir, run_id, "lease_armed", "candidate_launch_intent",
            {"candidate": self.candidate_identity(run_id, revision=9)},
        )
        helper.transition_journal(self.state_dir, run_id, "candidate_launch_intent", "candidate_started")
        helper.transition_journal(self.state_dir, run_id, "candidate_started", "candidate_stop_intent")
        stopped = helper.transition_journal(
            self.state_dir, run_id, "candidate_stop_intent", "candidate_stopped"
        )
        self.assertEqual(stopped["identity"]["candidate"]["scope_unit"],
                         f"agent-candidate-{run_id}-{'a' * 64}.scope")
        helper.transition_journal(self.state_dir, run_id, "candidate_stopped", "lease_stop_intent")
        final = helper.transition_journal(self.state_dir, run_id, "lease_stop_intent", "lease_stopped")
        self.assertEqual(final["state"], "lease_stopped")
        self.assertIsNotNone(final["identity"]["candidate"])

    def test_candidate_states_cannot_be_entered_without_v6_identity(self):
        run_id = self.mounted_with_lease()
        with self.assertRaisesRegex(ValueError, "candidate identity"):
            helper.transition_journal(self.state_dir, run_id, "lease_armed", "candidate_launch_intent")
        with self.assertRaisesRegex(ValueError, "invalid lifecycle transition"):
            helper.transition_journal(self.state_dir, run_id, "lease_armed", "candidate_started")

    def test_candidate_identity_rejects_wrong_scope_hash_adapter_and_revision(self):
        run_id = self.mounted_with_lease()
        invalid = [
            {"scope_unit": "other.scope", "argv_sha256": "b" * 64,
             "adapter_id": "codex-cli", "launch_intent_revision": 9},
            {"scope_unit": f"agent-candidate-{run_id}-{'a' * 64}.scope",
             "argv_sha256": "B" * 64, "adapter_id": "codex-cli",
             "launch_intent_revision": 8},
            {"scope_unit": f"agent-candidate-{run_id}-{'a' * 64}.scope",
             "argv_sha256": "b" * 64, "adapter_id": "../codex",
             "launch_intent_revision": 8},
            {"scope_unit": f"agent-candidate-{run_id}-{'a' * 64}.scope",
             "argv_sha256": "b" * 64, "adapter_id": "codex-cli",
             "launch_intent_revision": 7},
        ]
        for candidate in invalid:
            record = helper.read_journal(self.state_dir, run_id)
            record["state"] = "candidate_launch_intent"
            record["revision"] = 9
            record["identity"]["candidate"] = candidate
            with self.subTest(candidate=candidate), self.assertRaises(ValueError):
                helper._validate_journal(record)

    def test_watchdog_must_quiesce_candidate_before_unmount_intent(self):
        run_id = self.mounted_with_lease()
        helper.transition_journal(
            self.state_dir, run_id, "lease_armed", "candidate_launch_intent",
            {"candidate": self.candidate_identity(run_id, revision=9)},
        )
        helper.transition_journal(self.state_dir, run_id, "candidate_launch_intent", "candidate_started")
        helper.transition_journal(self.state_dir, run_id, "candidate_started", "watchdog_expiry_intent")
        with self.assertRaisesRegex(ValueError, "candidate scope"):
            helper.transition_journal(
                self.state_dir, run_id, "watchdog_expiry_intent", "watchdog_unmount_intent"
            )
        helper.transition_journal(
            self.state_dir, run_id, "watchdog_expiry_intent", "watchdog_candidate_stop_intent"
        )
        helper.transition_journal(
            self.state_dir, run_id, "watchdog_candidate_stop_intent", "watchdog_candidate_stopped"
        )
        helper.transition_journal(
            self.state_dir, run_id, "watchdog_candidate_stopped", "watchdog_unmount_intent"
        )
        self.assertEqual(helper.read_journal(self.state_dir, run_id)["state"], "watchdog_unmount_intent")

    def test_watchdog_expiry_racing_with_lease_stop_rechecks_candidate_scope(self):
        run_id = self.mounted_with_lease()
        helper.transition_journal(
            self.state_dir, run_id, "lease_armed", "candidate_launch_intent",
            {"candidate": self.candidate_identity(run_id, revision=9)},
        )
        helper.transition_journal(self.state_dir, run_id, "candidate_launch_intent", "candidate_started")
        helper.transition_journal(self.state_dir, run_id, "candidate_started", "candidate_stop_intent")
        helper.transition_journal(self.state_dir, run_id, "candidate_stop_intent", "candidate_stopped")
        helper.transition_journal(self.state_dir, run_id, "candidate_stopped", "lease_stop_intent")
        helper.transition_journal(
            self.state_dir, run_id, "lease_stop_intent", "watchdog_expiry_intent"
        )
        helper.transition_journal(
            self.state_dir, run_id, "watchdog_expiry_intent", "watchdog_candidate_stop_intent"
        )
        helper.transition_journal(
            self.state_dir, run_id, "watchdog_candidate_stop_intent", "watchdog_candidate_stopped"
        )
        result = helper.transition_journal(
            self.state_dir, run_id, "watchdog_candidate_stopped", "watchdog_unmount_intent"
        )
        self.assertEqual(result["state"], "watchdog_unmount_intent")
        self.assertIsNotNone(result["identity"]["candidate"])

    def test_watchdog_without_candidate_keeps_existing_direct_unmount_path(self):
        run_id = self.mounted_with_lease()
        helper.transition_journal(self.state_dir, run_id, "lease_armed", "watchdog_expiry_intent")
        helper.transition_journal(self.state_dir, run_id, "watchdog_expiry_intent", "watchdog_unmount_intent")
        self.assertEqual(helper.read_journal(self.state_dir, run_id)["state"], "watchdog_unmount_intent")

    def test_v5_journal_cannot_be_silently_promoted_to_v6(self):
        legacy = self.initial("run-legacy", version=5)
        legacy["identity"].pop("candidate")
        legacy["state"] = "lease_armed"
        legacy["revision"] = 7
        legacy["identity"]["image"].update({"device": 8, "inode": 1234, "size": 67108864})
        legacy["identity"]["loop"] = {
            "path": "/dev/loop7", "major": 7, "minor": 7,
            "backing_device": 8, "backing_inode": 1234,
            "offset": 0, "size_limit": 67108864,
        }
        legacy["identity"]["mount_history"] = [{
            "generation": 1, "mount_id": "42",
            "mount_namespace_device": 1, "mount_namespace_inode": 2,
            "observed_revision": 7, "target": "/var/lib/benchmark/workspace",
            "filesystem": "ext4", "source": "/dev/loop7", "major": 7, "minor": 7,
        }]
        legacy["identity"]["current_mount"] = 1
        legacy["identity"]["lease"] = {
            "timer_unit": "benchmark-run.timer", "service_unit": "benchmark-run.service",
            "run_token": "a" * 64, "timer_trigger": "benchmark-run.service",
        }
        helper._validate_journal(legacy)
        legacy_initial = self.initial("run-legacy", version=5)
        legacy_initial["identity"].pop("candidate")
        helper.write_journal(self.state_dir, "run-legacy", legacy_initial)
        with self.assertRaisesRegex(ValueError, "candidate lifecycle requires schema v6"):
            helper.transition_journal(
                self.state_dir, "run-legacy", "image_create_intent", "candidate_launch_intent",
                {"candidate": self.candidate_identity("run-legacy", revision=1)},
            )


if __name__ == "__main__":
    unittest.main()
