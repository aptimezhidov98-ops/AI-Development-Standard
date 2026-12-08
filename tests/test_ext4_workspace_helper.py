"""Unit tests for ext4 workspace lifecycle journal and identity validation."""

import json
import os
import stat
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import ext4_workspace_helper as helper


class Ext4WorkspaceJournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)

    def tearDown(self):
        self.temp.cleanup()

    def initial_record(self, run_id="run-1", token="a" * 64):
        return {
            "schema_version": 5,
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
            },
        }

    def initial_v7_record(self, run_id="run-v7", token="a" * 64):
        record = self.initial_record(run_id, token)
        record["schema_version"] = 7
        record["identity"]["candidate"] = None
        return record

    def initial_v8_record(self, run_id="run-v8", token="a" * 64):
        record = self.initial_v7_record(run_id, token)
        record["schema_version"] = 8
        record["identity"]["workspace"]["target_device"] = 8
        record["identity"]["workspace"]["target_inode"] = 200
        return record

    def test_schema_v8_requires_pinned_workspace_target_identity(self):
        valid = self.initial_v8_record()
        helper._validate_journal(valid)

        for key in ("target_device", "target_inode"):
            malformed = self.initial_v8_record()
            del malformed["identity"]["workspace"][key]
            with self.subTest(missing=key), self.assertRaisesRegex(
                ValueError, "invalid workspace identity fields"
            ):
                helper._validate_journal(malformed)

        for value in (True, -1, "8"):
            malformed = self.initial_v8_record()
            malformed["identity"]["workspace"]["target_inode"] = value
            with self.subTest(value=value), self.assertRaisesRegex(
                ValueError, "workspace target identity"
            ):
                helper._validate_journal(malformed)

    def test_schema_v7_remains_strict_and_does_not_accept_v8_target_fields(self):
        legacy = self.initial_v7_record()
        legacy["identity"]["workspace"]["target_device"] = 8
        legacy["identity"]["workspace"]["target_inode"] = 200
        with self.assertRaisesRegex(ValueError, "invalid workspace identity fields"):
            helper._validate_journal(legacy)

    def test_schema_v7_cannot_enter_recovery_inspection_without_target_identity(self):
        run_id = "run-v7-no-recovery"
        lease = self.prepare_v7_mounted_journal(run_id)
        with helper.lifecycle_session(self.state_dir, run_id) as session:
            session.transition("mounted", "lease_arm_intent", {"lease": lease})
            session.transition("lease_arm_intent", "lease_armed")
            session.transition("lease_armed", "watchdog_expiry_intent")
            session.transition("watchdog_expiry_intent", "watchdog_unmount_intent")
            session.record_verified_unmount(
                "watchdog_unmount_intent", "watchdog_unmounted"
            )
            session.transition("watchdog_unmounted", "watchdog_lease_stop_intent")
            session.transition("watchdog_lease_stop_intent", "watchdog_lease_stopped")
            session.transition("watchdog_lease_stopped", "recovery_required")
            with self.assertRaisesRegex(ValueError, "require schema v8"):
                session.transition(
                    "recovery_required", "recovery_inspection_intent"
                )
            self.assertEqual(session.read()["state"], "recovery_required")

    def test_displaced_directory_identity_is_persisted_at_restore_intent(self):
        record = {
            "image": {},
            "displaced": None,
        }
        displaced = {
            "path": "/var/lib/benchmark/.workspace.recovery-displaced.run-1",
            "device": 8,
            "inode": 200,
        }
        merged = helper._merge_identity(
            record, {"displaced": displaced}, "restore_displace_intent"
        )
        self.assertEqual(merged["displaced"], displaced)
        with self.assertRaisesRegex(ValueError, "write-once"):
            helper._merge_identity(
                merged, {"displaced": displaced}, "workspace_displaced"
            )
        legacy_stage = helper._merge_identity(
            record, {"displaced": displaced}, "workspace_displaced"
        )
        self.assertEqual(legacy_stage["displaced"], displaced)

    def test_schema_v8_journal_preserves_workspace_target_identity_across_transitions(self):
        record = self.initial_v8_record()
        helper.write_journal(self.state_dir, record["run_id"], record)
        with helper.lifecycle_session(self.state_dir, record["run_id"]) as session:
            before = session.read()["identity"]["workspace"]
            after = session.transition(
                "image_create_intent", "image_created",
                {"image": {"device": 8, "inode": 1234, "size": 67108864}},
            )
            self.assertEqual(after["identity"]["workspace"], before)
            with self.assertRaisesRegex(ValueError, "unknown identity category"):
                session.transition(
                    "image_created", "filesystem_format_intent",
                    {"workspace": {**before, "target_inode": 999}},
                )

    def test_capture_and_verify_workspace_identity_pin_target_directory_inode(self):
        parent = self.root / "workspace-parent"
        parent.mkdir(mode=0o700)
        target = parent / "workspace"
        target.mkdir(mode=0o700)
        identity = helper.capture_workspace_identity(target)
        self.assertEqual(identity["path"], str(target))
        self.assertEqual(identity["parent_device"], parent.stat().st_dev)
        self.assertEqual(identity["parent_inode"], parent.stat().st_ino)
        self.assertEqual(identity["target_device"], target.stat().st_dev)
        self.assertEqual(identity["target_inode"], target.stat().st_ino)
        helper.verify_workspace_identity(target, identity)

        replacement = parent / "replacement"
        replacement.mkdir(mode=0o700)
        target.rmdir()
        replacement.rename(target)
        with self.assertRaisesRegex(ValueError, "workspace target directory identity changed"):
            helper.verify_workspace_identity(target, identity)

    def test_capture_workspace_identity_rejects_symlinked_target(self):
        parent = self.root / "workspace-parent"
        parent.mkdir(mode=0o700)
        real = parent / "real"
        real.mkdir(mode=0o700)
        target = parent / "workspace"
        target.symlink_to(real, target_is_directory=True)
        with self.assertRaises((OSError, ValueError)):
            helper.capture_workspace_identity(target)

    def prepare_v7_mounted_journal(self, run_id):
        record = self.initial_v7_record(run_id)
        helper.write_journal(self.state_dir, run_id, record)
        helper.transition_journal(
            self.state_dir, run_id, "image_create_intent", "image_created",
            {"image": {"device": 8, "inode": 1234, "size": 67108864}},
        )
        helper.transition_journal(self.state_dir, run_id, "image_created", "filesystem_format_intent")
        helper.transition_journal(self.state_dir, run_id, "filesystem_format_intent", "filesystem_formatted")
        loop = {
            "path": "/dev/loop7", "major": 7, "minor": 7,
            "backing_device": 8, "backing_inode": 1234,
            "offset": 0, "size_limit": 67108864,
        }
        helper.transition_journal(self.state_dir, run_id, "filesystem_formatted", "loop_attach_intent")
        helper.transition_journal(
            self.state_dir, run_id, "loop_attach_intent", "loop_attached", {"loop": loop}
        )
        helper.transition_journal(self.state_dir, run_id, "loop_attached", "mount_intent")
        mount = {
            "mount_id": "42", "target": "/var/lib/benchmark/workspace",
            "filesystem": "ext4", "source": "/dev/loop7", "major": 7, "minor": 7,
            "mount_namespace_device": 1, "mount_namespace_inode": 2,
        }
        helper.record_initial_mount(self.state_dir, run_id, mount)
        return {
            "timer_unit": f"{run_id}.timer",
            "service_unit": f"{run_id}.service",
            "run_token": "a" * 64,
            "timer_trigger": f"{run_id}.service",
        }

    def observed_mount(self, mount, revision, namespace_device=1, namespace_inode=2):
        return {
            **mount,
            "mount_namespace_device": namespace_device,
            "mount_namespace_inode": namespace_inode,
            "observed_revision": revision,
        }

    def test_journal_is_created_atomically_as_schema_v5_with_shared_lock(self):
        state = self.initial_record()
        path = helper.write_journal(self.state_dir, "run-1", state)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(path.stat().st_uid, os.getuid())
        self.assertEqual(helper.read_journal(self.state_dir, "run-1"), state)
        lock = self.state_dir / ".run-1.lock"
        self.assertTrue(lock.is_file())
        self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o600)
        self.assertEqual(lock.stat().st_nlink, 1)
        self.assertFalse(list(self.state_dir.glob("*.tmp-*")))

    def test_schema_v7_persists_lease_identity_before_arm_confirmation(self):
        run_id = "run-v7-lease"
        lease = self.prepare_v7_mounted_journal(run_id)
        with helper.lifecycle_session(self.state_dir, run_id) as session:
            with self.assertRaisesRegex(ValueError, "invalid lifecycle transition"):
                session.transition("mounted", "lease_armed", {"lease": lease})
            with self.assertRaisesRegex(ValueError, "lease identity"):
                session.transition("mounted", "lease_arm_intent")
            intent = session.transition("mounted", "lease_arm_intent", {"lease": lease})
            self.assertEqual(intent["state"], "lease_arm_intent")
            self.assertEqual(intent["revision"], 8)
            self.assertEqual(intent["identity"]["lease"], lease)
            recovered = helper.read_journal(self.state_dir, run_id)
            self.assertEqual(recovered["state"], "lease_arm_intent")
            self.assertEqual(recovered["identity"]["lease"], lease)
            armed = session.transition("lease_arm_intent", "lease_armed")
            self.assertEqual(armed["state"], "lease_armed")
            self.assertEqual(armed["revision"], 9)

    def test_schema_v7_lease_arm_intent_can_be_preempted_by_watchdog_expiry(self):
        run_id = "run-v7-watchdog"
        lease = self.prepare_v7_mounted_journal(run_id)
        with helper.lifecycle_session(self.state_dir, run_id) as session:
            session.transition("mounted", "lease_arm_intent", {"lease": lease})
            expired = session.transition("lease_arm_intent", "watchdog_expiry_intent")
            self.assertEqual(expired["state"], "watchdog_expiry_intent")
            self.assertEqual(expired["identity"]["lease"], lease)
            unmount_intent = session.transition("watchdog_expiry_intent", "watchdog_unmount_intent")
            self.assertEqual(unmount_intent["state"], "watchdog_unmount_intent")

    def test_schema_v5_and_v6_do_not_accept_the_v7_lease_intent_state(self):
        for version in (5, 6):
            record = self.initial_record(f"run-legacy-{version}")
            if version == 6:
                record["identity"]["candidate"] = None
            record["schema_version"] = version
            record["state"] = "lease_arm_intent"
            with self.subTest(version=version), self.assertRaisesRegex(
                ValueError, "invalid journal lifecycle state"
            ):
                helper._validate_journal(record)

    def test_journal_creation_never_replaces_an_existing_record(self):
        original = self.initial_record("run-no-clobber", "d" * 64)
        helper.write_journal(self.state_dir, "run-no-clobber", original)
        journal = self.state_dir / "run-no-clobber.json"
        before = journal.read_bytes()
        with self.assertRaises(FileExistsError):
            helper.write_journal(self.state_dir, "run-no-clobber", self.initial_record("run-no-clobber", "e" * 64))
        self.assertEqual(journal.read_bytes(), before)
        self.assertEqual(helper.read_journal(self.state_dir, "run-no-clobber"), original)

    def test_unsupported_schema_versions_unknown_keys_and_malformed_identity_are_rejected(self):
        for version in (1, 2, 3, 4, 9, True):
            unsupported = self.initial_record()
            unsupported["schema_version"] = version
            with self.subTest(version=version), self.assertRaisesRegex(ValueError, "unsupported journal schema"):
                helper._validate_journal(unsupported)
        unknown = self.initial_record()
        unknown["unexpected"] = True
        with self.assertRaisesRegex(ValueError, "invalid journal fields"):
            helper._validate_journal(unknown)
        malformed = self.initial_record()
        malformed["identity"]["workspace"]["extra"] = "not-allowed"
        with self.assertRaisesRegex(ValueError, "invalid workspace identity fields"):
            helper._validate_journal(malformed)

    def test_journal_state_must_be_a_string_before_membership_validation(self):
        for invalid_state in (None, [], {}):
            record = self.initial_record()
            record["state"] = invalid_state
            with self.subTest(invalid_state=invalid_state), self.assertRaisesRegex(ValueError, "invalid journal lifecycle state"):
                helper._validate_journal(record)

    def test_initial_journal_requires_exact_run_id_and_initial_state(self):
        with self.assertRaisesRegex(ValueError, "initial journal"):
            helper.write_journal(self.state_dir, "run-1", {**self.initial_record(), "state": "image_created"})
        wrong_id = self.initial_record("another-run")
        with self.assertRaisesRegex(ValueError, "initial journal"):
            helper.write_journal(self.state_dir, "run-1", wrong_id)

    def test_transition_requires_expected_state_and_increments_revision(self):
        helper.write_journal(self.state_dir, "run-transition", self.initial_record("run-transition"))
        updated = helper.transition_journal(
            self.state_dir, "run-transition", "image_create_intent", "image_created",
            {"image": {"device": 8, "inode": 1234, "size": 67108864}},
        )
        self.assertEqual(updated["revision"], 1)
        self.assertEqual(updated["state"], "image_created")
        with self.assertRaisesRegex(ValueError, "expected state mismatch"):
            helper.transition_journal(self.state_dir, "run-transition", "image_create_intent", "filesystem_format_intent")

    def test_transition_rejects_skips_backward_and_terminal_reentry(self):
        run_id = "run-invalid"
        helper.write_journal(self.state_dir, run_id, self.initial_record(run_id))
        with self.assertRaisesRegex(ValueError, "invalid lifecycle transition"):
            helper.transition_journal(self.state_dir, run_id, "image_create_intent", "filesystem_format_intent")
        helper.transition_journal(self.state_dir, run_id, "image_create_intent", "blocked")
        with self.assertRaisesRegex(ValueError, "terminal"):
            helper.transition_journal(self.state_dir, run_id, "blocked", "complete")

    def test_identity_is_write_once_and_only_recorded_at_its_observation_stage(self):
        run_id = "run-identity"
        helper.write_journal(self.state_dir, run_id, self.initial_record(run_id))
        with self.assertRaisesRegex(ValueError, "only be recorded"):
            helper.transition_journal(self.state_dir, run_id, "image_create_intent", "blocked", {"image": {"device": 8, "inode": 1, "size": 2}})
        helper.transition_journal(self.state_dir, run_id, "image_create_intent", "image_created", {"image": {"device": 8, "inode": 123, "size": 67108864}})
        with self.assertRaisesRegex(ValueError, "write-once"):
            helper.transition_journal(self.state_dir, run_id, "image_created", "filesystem_format_intent", {"image": {"device": 8, "inode": 999, "size": 67108864}})
        self.assertEqual(helper.read_journal(self.state_dir, run_id)["identity"]["image"]["inode"], 123)

    def test_run_lock_is_the_same_stable_inode_for_creation_and_transitions(self):
        run_id = "run-lock"
        helper.write_journal(self.state_dir, run_id, self.initial_record(run_id))
        lock_path = self.state_dir / ".run-lock.lock"
        before = (lock_path.stat().st_dev, lock_path.stat().st_ino)
        with helper.run_lock(self.state_dir, run_id, blocking=False):
            with self.assertRaises(BlockingIOError):
                with helper.run_lock(self.state_dir, run_id, blocking=False):
                    pass
        helper.transition_journal(self.state_dir, run_id, "image_create_intent", "blocked")
        after = (lock_path.stat().st_dev, lock_path.stat().st_ino)
        self.assertEqual(before, after)

    def test_lock_contention_fails_closed_without_mutating_journal(self):
        run_id = "run-contention"
        helper.write_journal(self.state_dir, run_id, self.initial_record(run_id))
        with helper.run_lock(self.state_dir, run_id, blocking=False):
            with self.assertRaises(BlockingIOError):
                helper.transition_journal(self.state_dir, run_id, "image_create_intent", "blocked", blocking=False)
        self.assertEqual(helper.read_journal(self.state_dir, run_id)["state"], "image_create_intent")

    def test_workspace_ownership_lock_contention_fails_closed_without_creating_journal(self):
        run_id = "run-ownership-contention"
        record = self.initial_v8_record(run_id)

        with helper.workspace_ownership_lock(self.state_dir):
            with self.assertRaises(BlockingIOError):
                helper.write_journal(self.state_dir, run_id, record)

        self.assertFalse(helper.journal_path(self.state_dir, run_id).exists())

    @unittest.skipUnless(os.name == "posix" and hasattr(os, "fork"), "requires POSIX fork")
    def test_two_processes_cannot_reserve_the_same_workspace(self):
        gate_read, gate_write = os.pipe()
        result_read, result_write = os.pipe()
        run_ids = ("race-owner-a", "race-owner-b")
        children = []

        try:
            for run_id in run_ids:
                pid = os.fork()
                if pid == 0:
                    os.close(gate_write)
                    os.close(result_read)
                    try:
                        if os.read(gate_read, 1) not in (b"g", b"o"):
                            os._exit(91)
                        helper.write_journal(
                            self.state_dir,
                            run_id,
                            self.initial_v8_record(run_id),
                        )
                        outcome = b"S"
                    except BlockingIOError:
                        outcome = b"B"
                    except ValueError as error:
                        outcome = b"C" if "already reserved by another run" in str(error) else b"E"
                    except BaseException:
                        outcome = b"E"
                    os.write(result_write, outcome)
                    os._exit(0)
                children.append(pid)

            os.close(gate_read)
            gate_read = -1
            os.close(result_write)
            result_write = -1
            os.write(gate_write, b"go")
            os.close(gate_write)
            gate_write = -1

            outcomes = b""
            while len(outcomes) < len(run_ids):
                chunk = os.read(result_read, len(run_ids) - len(outcomes))
                if not chunk:
                    break
                outcomes += chunk
            self.assertEqual(len(outcomes), len(run_ids))
            for pid in children:
                _, status = os.waitpid(pid, 0)
                self.assertTrue(os.WIFEXITED(status))
                self.assertEqual(os.WEXITSTATUS(status), 0)

            self.assertEqual(outcomes.count(b"S"), 1)
            self.assertEqual(outcomes.count(b"E"), 0)
            self.assertEqual(outcomes.count(b"B") + outcomes.count(b"C"), 1)
            created = [run_id for run_id in run_ids if helper.journal_path(self.state_dir, run_id).exists()]
            self.assertEqual(len(created), 1)
        finally:
            for fd in (gate_read, gate_write, result_read, result_write):
                if fd >= 0:
                    os.close(fd)
            for pid in children:
                try:
                    os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    pass

    def test_write_journal_rejects_cross_run_workspace_and_image_aliases(self):
        scenarios = (
            "same_workspace_path",
            "same_image_path",
            "workspace_aliases_image_path",
            "workspace_aliases_image_inode",
            "same_directory_entry_through_parent_alias",
        )
        for scenario in scenarios:
            with self.subTest(scenario=scenario):
                state_dir = self.root / scenario
                state_dir.mkdir(mode=0o700)
                owner_id = f"owner-{scenario}"
                candidate_id = f"candidate-{scenario}"
                owner = self.initial_v8_record(owner_id)
                candidate = self.initial_v8_record(candidate_id)

                if scenario == "same_workspace_path":
                    candidate["identity"]["workspace"]["path"] = owner["identity"]["workspace"]["path"]
                elif scenario == "same_image_path":
                    candidate["identity"]["image"]["path"] = owner["identity"]["image"]["path"]
                elif scenario == "workspace_aliases_image_path":
                    candidate["identity"]["workspace"]["path"] = owner["identity"]["image"]["path"]
                elif scenario == "workspace_aliases_image_inode":
                    candidate["identity"]["workspace"].update({"target_device": 8, "target_inode": 7331})
                elif scenario == "same_directory_entry_through_parent_alias":
                    candidate["identity"]["workspace"]["path"] = "/mnt/alias/run.img"
                    candidate["identity"]["workspace"]["parent_device"] = owner["identity"]["image"]["parent_device"]
                    candidate["identity"]["workspace"]["parent_inode"] = owner["identity"]["image"]["parent_inode"]

                helper.write_journal(state_dir, owner_id, owner)
                if scenario == "workspace_aliases_image_inode":
                    with helper.lifecycle_session(state_dir, owner_id) as session:
                        session.transition(
                            "image_create_intent",
                            "image_created",
                            {"image": {"device": 8, "inode": 7331, "size": 67108864}},
                        )
                with self.assertRaisesRegex(ValueError, "already reserved by another run"):
                    helper.write_journal(state_dir, candidate_id, candidate)
                self.assertFalse(helper.journal_path(state_dir, candidate_id).exists())

    def test_lifecycle_session_holds_shared_lock_across_multiple_transitions(self):
        run_id = "run-lifecycle-session"
        helper.write_journal(self.state_dir, run_id, self.initial_record(run_id))

        with helper.lifecycle_session(self.state_dir, run_id) as session:
            self.assertEqual(session.read()["state"], "image_create_intent")
            with self.assertRaises(BlockingIOError):
                with helper.run_lock(self.state_dir, run_id, blocking=False):
                    pass
            created = session.transition(
                "image_create_intent",
                "image_created",
                {"image": {"device": 8, "inode": 1234, "size": 67108864}},
            )
            self.assertEqual(created["revision"], 1)
            formatted = session.transition(
                "image_created", "filesystem_format_intent"
            )
            self.assertEqual(formatted["revision"], 2)
            self.assertEqual(session.read()["state"], "filesystem_format_intent")

        with helper.run_lock(self.state_dir, run_id, blocking=False):
            self.assertEqual(helper.read_journal(self.state_dir, run_id)["revision"], 2)

    def test_journal_rejects_parent_traversal_and_symlink_paths(self):
        traversing_path = self.state_dir / ".." / "state"
        with self.assertRaisesRegex(ValueError, "parent traversal"):
            helper.write_journal(traversing_path, "run-traversal", self.initial_record("run-traversal"))
        link_dir = self.root / "state-link"
        link_dir.symlink_to(self.state_dir, target_is_directory=True)
        with self.assertRaises((ValueError, OSError)):
            helper.write_journal(link_dir, "run-link", self.initial_record("run-link"))

    def test_journal_rejects_corruption_and_unsupported_schema(self):
        path = self.state_dir / "run-corrupt.json"
        path.write_text("{broken", encoding="utf-8")
        path.chmod(0o600)
        with self.assertRaises(ValueError):
            helper.read_journal(self.state_dir, "run-corrupt")
        path.write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
        with self.assertRaises(ValueError):
            helper.read_journal(self.state_dir, "run-corrupt")

    def test_complete_ordered_lifecycle_accepts_every_transition_and_preserves_write_once_identity(self):
        run_id = "run-full-sequence"
        helper.write_journal(self.state_dir, run_id, self.initial_record(run_id))
        image = {"device": 8, "inode": 1234, "size": 67108864}
        loop = {
            "path": "/dev/loop7",
            "major": 7,
            "minor": 7,
            "backing_device": 8,
            "backing_inode": 1234,
            "offset": 0,
            "size_limit": 67108864,
        }
        mount = {
            "mount_id": "42",
            "target": "/var/lib/benchmark/workspace",
            "filesystem": "ext4",
            "source": "/dev/loop7",
            "major": 7,
            "minor": 7,
        }
        snapshot = {"path": "/var/lib/benchmark/workspace.snapshot", "device": 8, "inode": 1235}
        displaced = {"path": "/var/lib/benchmark/workspace.displaced", "device": 8, "inode": 1236}
        steps = [
            ("image_create_intent", "image_created", {"image": image}, "image"),
            ("image_created", "filesystem_format_intent", None, None),
            ("filesystem_format_intent", "filesystem_formatted", None, None),
            ("filesystem_formatted", "loop_attach_intent", None, None),
            ("loop_attach_intent", "loop_attached", {"loop": loop}, "loop"),
            ("loop_attached", "mount_intent", None, None),
            ("mount_intent", "mounted", None, "mount"),
            ("mounted", "lease_armed", {"lease": {"timer_unit": "benchmark-run.timer", "service_unit": "benchmark-run.service", "run_token": "a" * 64, "timer_trigger": "benchmark-run.service"}}, "lease"),
            ("lease_armed", "lease_stop_intent", None, None),
            ("lease_stop_intent", "lease_stopped", None, None),
            ("lease_stopped", "freeze_intent", None, None),
            ("freeze_intent", "frozen", None, None),
            ("frozen", "snapshot_copying", None, None),
            ("snapshot_copying", "snapshot_verified", {"snapshot": snapshot}, "snapshot"),
            ("snapshot_verified", "unmount_intent", None, None),
            ("unmount_intent", "unmounted", None, "unmount"),
            ("unmounted", "loop_detach_intent", None, None),
            ("loop_detach_intent", "loop_detached", None, None),
            ("loop_detached", "restore_displace_intent", None, None),
            ("restore_displace_intent", "workspace_displaced", {"displaced": displaced}, "displaced"),
            ("workspace_displaced", "restore_publish_intent", None, None),
            ("restore_publish_intent", "workspace_restored", None, None),
            ("workspace_restored", "cleanup_intent", None, None),
            ("cleanup_intent", "complete", None, None),
        ]
        for index, (expected, new, updates, category) in enumerate(steps):
            if category == "mount":
                result = helper.record_initial_mount(
                    self.state_dir, run_id, self.observed_mount(mount, index + 1)
                )
            elif category == "unmount":
                result = helper.record_verified_unmount(
                    self.state_dir, run_id, expected, new
                )
            else:
                result = helper.transition_journal(self.state_dir, run_id, expected, new, updates)
            self.assertEqual(result["state"], new)
            self.assertEqual(result["revision"], index + 1)
            if category not in {"mount", "unmount", None}:
                next_expected, next_new, _, _ = steps[index + 1]
                with self.assertRaisesRegex(ValueError, "write-once"):
                    helper.transition_journal(
                        self.state_dir, run_id, next_expected, next_new,
                        {category: updates[category]},
                    )
            elif category == "mount":
                with self.assertRaisesRegex(ValueError, "unknown identity category"):
                    helper.transition_journal(
                        self.state_dir, run_id, "mounted", "lease_armed",
                        {"mount_history": []},
                    )
        final = helper.read_journal(self.state_dir, run_id)
        self.assertEqual(final["state"], "complete")
        self.assertEqual(final["revision"], len(steps))
        self.assertEqual(final["identity"]["loop"], loop)
        self.assertEqual(final["identity"]["current_mount"], None)
        self.assertEqual(final["identity"]["mount_history"], [{
            "generation": 1, **self.observed_mount(mount, 7),
        }])
        self.assertEqual(final["identity"]["snapshot"], snapshot)
        self.assertEqual(final["identity"]["displaced"], displaced)
        self.assertFalse(hasattr(helper, "update_journal"))

    def test_snapshot_identity_can_be_recorded_at_schema_v8_recovery_verification(self):
        snapshot = {
            "path": "/var/lib/benchmark/workspace.snapshot",
            "device": 8,
            "inode": 1235,
        }
        merged = helper._merge_identity(
            {"snapshot": None},
            {"snapshot": snapshot},
            "recovery_snapshot_verified",
        )
        self.assertEqual(merged["snapshot"], snapshot)
        with self.assertRaisesRegex(ValueError, "write-once"):
            helper._merge_identity(
                merged,
                {"snapshot": snapshot},
                "recovery_snapshot_verified",
            )

    def test_watchdog_branch_is_explicit_and_ends_in_recovery_required(self):
        run_id = "run-watchdog-branch"
        helper.write_journal(self.state_dir, run_id, self.initial_v8_record(run_id))
        image = {"device": 8, "inode": 1234, "size": 67108864}
        loop = {
            "path": "/dev/loop7", "major": 7, "minor": 7,
            "backing_device": 8, "backing_inode": 1234,
            "offset": 0, "size_limit": 67108864,
        }
        mount = {
            "mount_id": "42", "target": "/var/lib/benchmark/workspace",
            "filesystem": "ext4", "source": "/dev/loop7", "major": 7, "minor": 7,
        }
        lease = {
            "timer_unit": "benchmark-run.timer",
            "service_unit": "benchmark-run.service",
            "run_token": "a" * 64,
            "timer_trigger": "benchmark-run.service",
        }
        transitions = [
            ("image_create_intent", "image_created", {"image": image}),
            ("image_created", "filesystem_format_intent", None),
            ("filesystem_format_intent", "filesystem_formatted", None),
            ("filesystem_formatted", "loop_attach_intent", None),
            ("loop_attach_intent", "loop_attached", {"loop": loop}),
            ("loop_attached", "mount_intent", None),
            ("mount_intent", "mounted", {"_record_mount": mount}),
            ("mounted", "lease_arm_intent", {"lease": lease}),
            ("lease_arm_intent", "lease_armed", None),
        ]
        for expected, new, updates in transitions:
            if expected == "mount_intent":
                helper.record_initial_mount(
                    self.state_dir, run_id, self.observed_mount(mount, 7)
                )
            else:
                helper.transition_journal(self.state_dir, run_id, expected, new, updates)
        with self.assertRaisesRegex(ValueError, "invalid lifecycle transition"):
            helper.transition_journal(self.state_dir, run_id, "lease_armed", "watchdog_unmounted")
        for expected, new in [
            ("lease_armed", "watchdog_expiry_intent"),
            ("watchdog_expiry_intent", "watchdog_unmount_intent"),
            ("watchdog_unmount_intent", "watchdog_unmounted"),
            ("watchdog_unmounted", "watchdog_lease_stop_intent"),
            ("watchdog_lease_stop_intent", "watchdog_lease_stopped"),
            ("watchdog_lease_stopped", "recovery_required"),
        ]:
            if expected == "watchdog_unmount_intent":
                helper.record_verified_unmount(self.state_dir, run_id, expected, new)
            else:
                helper.transition_journal(self.state_dir, run_id, expected, new)
        final = helper.read_journal(self.state_dir, run_id)
        self.assertEqual(final["state"], "recovery_required")
        self.assertIsNone(final["identity"]["current_mount"])
        self.assertEqual(final["identity"]["mount_history"], [{
            "generation": 1, **self.observed_mount(mount, 7),
        }])
        self.assertEqual(final["identity"]["lease"], lease)

        helper.transition_journal(
            self.state_dir, run_id, "recovery_required", "recovery_inspection_intent"
        )
        helper.transition_journal(
            self.state_dir, run_id, "recovery_inspection_intent", "recovery_inspected"
        )
        helper.transition_journal(
            self.state_dir, run_id, "recovery_inspected", "recovery_mount_intent"
        )
        recovered = helper.record_recovery_mount(
            self.state_dir, run_id, self.observed_mount(mount, 18)
        )
        self.assertEqual(recovered["state"], "recovery_mounted")
        self.assertEqual(recovered["identity"]["current_mount"], 2)
        self.assertEqual(
            [item["generation"] for item in recovered["identity"]["mount_history"]],
            [1, 2],
        )
        self.assertEqual(
            [item["observed_revision"] for item in recovered["identity"]["mount_history"]],
            [7, 19],
        )
        self.assertEqual(
            [item["mount_id"] for item in recovered["identity"]["mount_history"]],
            ["42", "42"],
            "a reused kernel mount ID is valid after verified unmount",
        )

    def test_lease_identity_rejects_wrong_run_token_and_unpaired_units(self):
        record = self.initial_record()
        record["state"] = "lease_armed"
        record["identity"]["image"].update({"device": 8, "inode": 1234, "size": 67108864})
        record["identity"]["loop"] = {
            "path": "/dev/loop7", "major": 7, "minor": 7,
            "backing_device": 8, "backing_inode": 1234,
            "offset": 0, "size_limit": 67108864,
        }
        mount = {
            "mount_id": "42", "target": "/var/lib/benchmark/workspace",
            "filesystem": "ext4", "source": "/dev/loop7", "major": 7, "minor": 7,
        }
        record["revision"] = 7
        record["identity"]["mount_history"] = [{
            "generation": 1, **self.observed_mount(mount, 7),
        }]
        record["identity"]["current_mount"] = 1
        record["identity"]["lease"] = {
            "timer_unit": "benchmark-run.timer", "service_unit": "other.service",
            "run_token": "f" * 64, "timer_trigger": "other.service",
        }
        with self.assertRaisesRegex(ValueError, "lease unit-pair"):
            helper._validate_journal(record)

    def test_nonterminal_state_can_fail_closed_to_blocked_without_losing_observed_identity(self):
        run_id = "run-blocked-mounted"
        helper.write_journal(self.state_dir, run_id, self.initial_record(run_id))
        helper.transition_journal(
            self.state_dir, run_id, "image_create_intent", "image_created",
            {"image": {"device": 8, "inode": 1234, "size": 67108864}},
        )
        helper.transition_journal(self.state_dir, run_id, "image_created", "filesystem_format_intent")
        helper.transition_journal(self.state_dir, run_id, "filesystem_format_intent", "filesystem_formatted")
        helper.transition_journal(self.state_dir, run_id, "filesystem_formatted", "loop_attach_intent")
        loop = {
            "path": "/dev/loop7", "major": 7, "minor": 7,
            "backing_device": 8, "backing_inode": 1234,
            "offset": 0, "size_limit": 67108864,
        }
        helper.transition_journal(self.state_dir, run_id, "loop_attach_intent", "loop_attached", {"loop": loop})
        helper.transition_journal(self.state_dir, run_id, "loop_attached", "mount_intent")
        mount = {
            "mount_id": "42", "target": "/var/lib/benchmark/workspace",
            "filesystem": "ext4", "source": "/dev/loop7", "major": 7, "minor": 7,
        }
        helper.record_initial_mount(
            self.state_dir, run_id, self.observed_mount(mount, 7)
        )
        blocked = helper.transition_journal(self.state_dir, run_id, "mounted", "blocked")
        self.assertEqual(blocked["state"], "blocked")
        self.assertEqual(blocked["identity"]["loop"], loop)
        self.assertEqual(blocked["identity"]["mount_history"][0]["mount_id"], "42")

    def test_workspace_identity_cannot_be_mutated_through_transition_api(self):
        run_id = "run-no-generic-patch"
        helper.write_journal(self.state_dir, run_id, self.initial_record(run_id))
        with self.assertRaisesRegex(ValueError, "unknown identity category"):
            helper.transition_journal(
                self.state_dir, run_id, "image_create_intent", "blocked",
                {"workspace": {"path": "/tmp/replaced", "parent_device": 8, "parent_inode": 999}},
            )
        self.assertEqual(helper.read_journal(self.state_dir, run_id)["identity"]["workspace"]["parent_inode"], 100)

    def test_mount_history_is_append_only_revision_bound_and_current_points_to_latest(self):
        record = self.initial_record()
        record["state"] = "mounted"
        record["revision"] = 1
        record["identity"]["image"].update({"device": 8, "inode": 1234, "size": 67108864})
        record["identity"]["loop"] = {
            "path": "/dev/loop7", "major": 7, "minor": 7,
            "backing_device": 8, "backing_inode": 1234,
            "offset": 0, "size_limit": 67108864,
        }
        mount = {
            "mount_id": "42", "target": "/var/lib/benchmark/workspace",
            "filesystem": "ext4", "source": "/dev/loop7", "major": 7, "minor": 7,
        }
        first = self.observed_mount(mount, 1)
        record["identity"]["mount_history"] = [{"generation": 1, **first}]
        record["identity"]["current_mount"] = 1
        helper._validate_journal(record)

        invalid_type = json.loads(json.dumps(record))
        invalid_type["identity"]["mount_history"][0]["generation"] = True
        with self.assertRaisesRegex(ValueError, "contiguous"):
            helper._validate_journal(invalid_type)

        skipped = json.loads(json.dumps(record))
        skipped["identity"]["mount_history"][0]["generation"] = 2
        with self.assertRaisesRegex(ValueError, "contiguous"):
            helper._validate_journal(skipped)

        bad_namespace = json.loads(json.dumps(record))
        bad_namespace["identity"]["mount_history"][0]["mount_namespace_inode"] = -1
        with self.assertRaisesRegex(ValueError, "namespace identity"):
            helper._validate_journal(bad_namespace)

        bad_revision = json.loads(json.dumps(record))
        bad_revision["identity"]["mount_history"][0]["observed_revision"] = 2
        with self.assertRaisesRegex(ValueError, "observed revisions"):
            helper._validate_journal(bad_revision)

        second = {
            "generation": 2,
            **self.observed_mount({**mount, "mount_id": "43"}, 3),
        }
        valid_history = json.loads(json.dumps(record))
        valid_history["revision"] = 3
        valid_history["identity"]["mount_history"].append(second)
        valid_history["identity"]["current_mount"] = 2
        helper._validate_journal(valid_history)

        # Kernel mount IDs may be reused after a verified unmount; generation
        # and observed revision, not global mount-ID uniqueness, distinguish it.
        reused_id = json.loads(json.dumps(valid_history))
        reused_id["identity"]["mount_history"][1]["mount_id"] = "42"
        helper._validate_journal(reused_id)

        stale_pointer = json.loads(json.dumps(valid_history))
        stale_pointer["identity"]["current_mount"] = 1
        with self.assertRaisesRegex(ValueError, "latest mount generation"):
            helper._validate_journal(stale_pointer)

        for field, invalid_value in (
            ("source", "/dev/loop8"),
            ("major", 8),
            ("minor", 8),
        ):
            mismatched_binding = json.loads(json.dumps(valid_history))
            mismatched_binding["identity"]["mount_history"][1][field] = invalid_value
            with self.subTest(generation_field=field), self.assertRaisesRegex(
                ValueError, "mount generation does not match the recorded loop identity"
            ):
                helper._validate_journal(mismatched_binding)

        for field, invalid_value in (
            ("major", True),
            ("minor", False),
            ("source", ""),
            ("target", "/var/lib/benchmark/other"),
            ("filesystem", "xfs"),
        ):
            invalid_generation = json.loads(json.dumps(record))
            invalid_generation["identity"]["mount_history"][0][field] = invalid_value
            with self.subTest(field=field), self.assertRaisesRegex(
                ValueError, "invalid mount generation identity"
            ):
                helper._validate_journal(invalid_generation)

        for invalid_mount_id in ("0", "00", "٤٢"):
            invalid_generation = json.loads(json.dumps(record))
            invalid_generation["identity"]["mount_history"][0]["mount_id"] = invalid_mount_id
            with self.subTest(mount_id=invalid_mount_id), self.assertRaisesRegex(
                ValueError, "invalid mount generation ID"
            ):
                helper._validate_journal(invalid_generation)

        invalid_container = json.loads(json.dumps(record))
        invalid_container["identity"]["mount_history"] = None
        with self.assertRaisesRegex(ValueError, "mount history must be a list"):
            helper._validate_journal(invalid_container)

        missing_current = json.loads(json.dumps(record))
        missing_current["identity"]["current_mount"] = None
        with self.assertRaisesRegex(ValueError, "current mount must reference"):
            helper._validate_journal(missing_current)

        empty_recovery = json.loads(json.dumps(record))
        empty_recovery["state"] = "recovery_required"
        empty_recovery["identity"]["mount_history"] = []
        empty_recovery["identity"]["current_mount"] = None
        with self.assertRaisesRegex(ValueError, "mount history is required"):
            helper._validate_journal(empty_recovery)


    def test_mount_identity_parser_requires_exact_single_mount(self):
        record = {
            "mount_id": "42",
            "target": "/run/benchmark/workspace",
            "filesystem": "ext4",
            "source": "/dev/loop7",
        }
        mountinfo = (
            "42 30 7:7 / /run/benchmark/workspace rw,relatime - ext4 /dev/loop7 rw\n"
            "43 30 7:8 / /run/benchmark/workspace rw,relatime - ext4 /dev/loop8 rw\n"
        )
        with self.assertRaises(ValueError):
            helper.verify_mount_identity(mountinfo, record)

    def test_mount_identity_parser_rejects_wrong_type_source_and_mount_id(self):
        record = {
            "mount_id": "42",
            "target": "/run/benchmark/workspace",
            "filesystem": "ext4",
            "source": "/dev/loop7",
        }
        for line in (
            "41 30 7:7 / /run/benchmark/workspace rw - ext4 /dev/loop7 rw",
            "42 30 7:7 / /run/benchmark/workspace rw - tmpfs tmpfs rw",
            "42 30 7:7 / /run/benchmark/workspace rw - ext4 /dev/loop8 rw",
        ):
            with self.subTest(line=line), self.assertRaises(ValueError):
                helper.verify_mount_identity(line, record)

    def test_image_identity_checks_device_and_inode_not_path_only(self):
        image = self.root / "workspace.img"
        image.write_bytes(b"image")
        identity = helper.image_identity(image)
        self.assertEqual(identity["device"], image.stat().st_dev)
        self.assertEqual(identity["inode"], image.stat().st_ino)
        replacement = self.root / "replacement.img"
        replacement.write_bytes(b"image")
        with self.assertRaises(ValueError):
            helper.verify_image_identity(replacement, identity)

        image.write_bytes(b"truncated")
        with self.assertRaisesRegex(ValueError, "identity changed"):
            helper.verify_image_identity(image, identity)

    def test_image_identity_rejects_parent_replacement_even_when_image_inode_is_preserved(self):
        parent = self.root / "image-parent"
        parent.mkdir(mode=0o700)
        image = parent / "workspace.img"
        image.write_bytes(b"image")
        image_identity = helper.image_identity(image)
        parent_stat = parent.stat()
        expected = {
            **image_identity,
            "parent_device": parent_stat.st_dev,
            "parent_inode": parent_stat.st_ino,
        }

        displaced = self.root / "displaced-image-parent"
        parent.rename(displaced)
        parent.mkdir(mode=0o700)
        (displaced / image.name).rename(image)

        self.assertEqual(helper.image_identity(image), image_identity)
        with self.assertRaisesRegex(ValueError, "image parent directory identity changed"):
            helper.verify_image_identity(image, expected)

    def test_mkfs_uses_the_open_image_inode_not_a_re_resolved_path(self):
        image = self.root / "pinned.img"
        observed = {}

        def inspect_mkfs(command, check, text, capture_output, pass_fds):
            fd = int(command[-1].rsplit("/", 1)[1])
            self.assertIn(fd, pass_fds)
            info = os.fstat(fd)
            path_info = os.stat(command[-1])
            observed["device"] = info.st_dev
            observed["inode"] = info.st_ino
            self.assertEqual((path_info.st_dev, path_info.st_ino), (info.st_dev, info.st_ino))
            self.assertTrue(command[-1].startswith("/proc/self/fd/"))

        # Simulate the privileged entry point while allowing the test-owned
        # temporary parent directory to pass the host ownership guard.
        with mock.patch.object(helper.os, "geteuid", side_effect=[0, os.getuid(), os.getuid()]):
            identity = helper.create_image(image, 16 * 1024 * 1024, runner=inspect_mkfs)

        self.assertEqual(identity["device"], observed["device"])
        self.assertEqual(identity["inode"], observed["inode"])

    def test_mkfs_uses_configured_inode_limit(self):
        image = self.root / "configured-inodes.img"
        observed = {}

        def inspect_mkfs(command, check, text, capture_output, pass_fds):
            self.assertIn("-N", command)
            observed["inode_limit"] = command[command.index("-N") + 1]
            self.assertIn("-m", command)
            self.assertEqual(command[command.index("-m") + 1], "0")

        with mock.patch.object(helper.os, "geteuid", side_effect=[0, os.getuid(), os.getuid()]):
            helper.create_image(
                image, 64 * 1024 * 1024, runner=inspect_mkfs, inode_limit=4096
            )

        self.assertEqual(observed["inode_limit"], "4096")

    def test_mkfs_rejects_invalid_inode_limits(self):
        for invalid in (True, 0, 127, 1_000_001, "4096"):
            with self.subTest(invalid=invalid):
                image = self.root / f"invalid-inodes-{str(invalid)}.img"
                with mock.patch.object(helper.os, "geteuid", return_value=0):
                    with self.assertRaisesRegex(ValueError, "inode limit"):
                        helper.create_image(image, 16 * 1024 * 1024, inode_limit=invalid)
                self.assertFalse(image.exists())

    def test_image_creation_rejects_parent_traversal(self):
        image_parent = self.root / "nested"
        image_parent.mkdir()
        image = image_parent / ".." / "workspace.img"

        def fake_mkfs(command, check, text, capture_output, pass_fds):
            pass

        with mock.patch.object(helper.os, "geteuid", side_effect=[0, os.getuid(), os.getuid()]):
            with self.assertRaisesRegex(ValueError, "parent traversal"):
                helper.create_image(image, 16 * 1024 * 1024, runner=fake_mkfs)

        self.assertFalse((self.root / "workspace.img").exists())

    def test_image_creation_rejects_symlinked_parent_components(self):
        real_parent = self.root / "real-parent"
        real_parent.mkdir()
        linked_parent = self.root / "linked-parent"
        linked_parent.symlink_to(real_parent, target_is_directory=True)
        image = linked_parent / "workspace.img"

        def fake_mkfs(command, check, text, capture_output, pass_fds):
            pass

        with mock.patch.object(helper.os, "geteuid", side_effect=[0, os.getuid()]):
            with self.assertRaisesRegex(ValueError, "parent directory"):
                helper.create_image(image, 16 * 1024 * 1024, runner=fake_mkfs)

        self.assertFalse((real_parent / "workspace.img").exists())

    def test_image_creation_detects_parent_directory_replacement(self):
        parent = self.root / "workspace-parent"
        parent.mkdir()
        moved_parent = self.root / "workspace-parent-original"
        image = parent / "workspace.img"

        def replace_parent(command, check, text, capture_output, pass_fds):
            os.rename(parent, moved_parent)
            parent.mkdir(mode=0o700)

        with mock.patch.object(helper.os, "geteuid", side_effect=[0, os.getuid(), os.getuid()]):
            with self.assertRaisesRegex(ValueError, "parent directory changed"):
                helper.create_image(image, 16 * 1024 * 1024, runner=replace_parent)

        self.assertFalse(image.exists(), "replacement parent must not receive the image")
        self.assertFalse((moved_parent / "workspace.img").exists(), "partial image in pinned parent must be cleaned")

    def test_image_creation_fsyncs_parent_directory_after_publishing_image(self):
        image = self.root / "durable.img"
        fsynced_directories = []
        real_fsync = os.fsync

        def track_fsync(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                fsynced_directories.append((os.fstat(fd).st_dev, os.fstat(fd).st_ino))
            return real_fsync(fd)

        def fake_mkfs(command, check, text, capture_output, pass_fds):
            fd = int(command[-1].rsplit("/", 1)[1])
            self.assertIn(fd, pass_fds)

        with mock.patch.object(helper.os, "geteuid", side_effect=[0, os.getuid(), os.getuid()]):
            with mock.patch.object(helper.os, "fsync", side_effect=track_fsync):
                helper.create_image(image, 16 * 1024 * 1024, runner=fake_mkfs)

        parent = image.parent.stat()
        self.assertIn(
            (parent.st_dev, parent.st_ino),
            fsynced_directories,
            "publishing a new backing-image directory entry must be followed by parent-directory fsync",
        )

    def test_image_creation_removes_only_its_partial_image_when_formatting_fails(self):
        image = self.root / "partial.img"

        def fail_mkfs(command, check, text, capture_output, pass_fds):
            raise RuntimeError("mkfs failed")

        with mock.patch.object(helper.os, "geteuid", side_effect=[0, os.getuid()]):
            with self.assertRaisesRegex(RuntimeError, "mkfs failed"):
                helper.create_image(image, 16 * 1024 * 1024, runner=fail_mkfs)

        self.assertFalse(image.exists(), "failed formatting must not leave an orphaned partial image")



    def test_loop_config_uses_atomic_configure_and_exact_size_limit(self):
        image_fd = 321
        size_limit = 64 * 1024 * 1024
        payload = helper._build_loop_config(image_fd, size_limit)
        self.assertEqual(len(payload), helper._LOOP_CONFIG_SIZE)
        configured_fd, block_size = struct.unpack_from("<II", payload)
        info = helper._LOOP_INFO64.unpack_from(payload, 8)
        self.assertEqual(configured_fd, image_fd)
        self.assertEqual(block_size, 0)
        self.assertEqual(info[4], size_limit)
        self.assertEqual(info[8], 0)
        self.assertEqual(helper._LOOP_CONFIGURE, 0x4C0A)
        self.assertEqual(helper._LOOP_GET_STATUS64, 0x4C05)

    def test_loop_status_parser_rejects_truncation_and_extracts_kernel_identity(self):
        payload = helper._LOOP_INFO64.pack(
            8, 1234, 0, 0, 67108864, 7, 0, 0, 0,
            b"", b"", b"", 0, 0,
        )
        status = helper._decode_loop_status(payload)
        self.assertEqual(status["backing_device"], 8)
        self.assertEqual(status["backing_inode"], 1234)
        self.assertEqual(status["number"], 7)
        self.assertEqual(status["size_limit"], 67108864)
        with self.assertRaisesRegex(ValueError, "response size"):
            helper._decode_loop_status(payload[:-1])

    def test_mount_identity_verification_includes_kernel_major_minor(self):
        record = {
            "mount_id": "42", "target": "/run/benchmark/workspace",
            "filesystem": "ext4", "source": "/dev/loop7", "major": 7, "minor": 7,
        }
        mountinfo = "42 30 7:7 / /run/benchmark/workspace rw - ext4 /dev/loop7 rw\n"
        self.assertEqual(helper.verify_mount_identity(mountinfo, record)["major"], 7)
        mismatched = {**record, "minor": 8}
        with self.assertRaisesRegex(ValueError, "missing, ambiguous, or changed"):
            helper.verify_mount_identity(mountinfo, mismatched)


    def test_open_recorded_loop_device_reopens_only_the_journaled_binding(self):
        image = self.root / "workspace.img"
        image.write_bytes(b"x" * (16 * 1024 * 1024))
        image_info = helper.image_identity(image)
        dev_root = self.root / "dev"
        dev_root.mkdir()
        loop_node = dev_root / "loop7"
        loop_node.write_bytes(b"")
        sysfs_loop = self.root / "sys" / "block" / "loop7" / "loop"
        sysfs_loop.mkdir(parents=True)
        (sysfs_loop / "backing_file").write_text(str(image), encoding="utf-8")
        (sysfs_loop / "offset").write_text("0", encoding="ascii")
        (sysfs_loop / "sizelimit").write_text(str(image_info["size"]), encoding="ascii")
        (sysfs_loop.parent / "dev").write_text("7:7", encoding="ascii")
        record = {
            "schema_version": 5,
            "run_id": "run-reopen",
            "run_token": "b" * 64,
            "created_at": "2026-12-05T00:00:00+00:00",
            "state": "loop_attached",
            "revision": 5,
            "identity": {
                "workspace": {
                    "path": "/var/lib/benchmark/workspace",
                    "parent_device": 8,
                    "parent_inode": 100,
                },
                "image": {
                    "path": str(image),
                    "parent_device": image.parent.stat().st_dev,
                    "parent_inode": image.parent.stat().st_ino,
                    **image_info,
                    "byte_limit": image_info["size"],
                    "inode_limit": 1024,
                },
                "loop": {
                    "path": "/dev/loop7",
                    "major": 7,
                    "minor": 7,
                    "backing_device": image_info["device"],
                    "backing_inode": image_info["inode"],
                    "offset": 0,
                    "size_limit": image_info["size"],
                },
                "mount_history": [],
                "current_mount": None,
                "lease": None,
                "snapshot": None,
                "displaced": None,
            },
        }
        real_open, real_fstat = os.open, os.fstat
        opened = {}

        def fake_open(path, flags, mode=0o777, dir_fd=None):
            fd = real_open(path, flags, mode, dir_fd=dir_fd)
            if str(path).endswith("loop7"):
                opened["loop"] = fd
            return fd

        def fake_fstat(fd):
            actual = real_fstat(fd)
            if fd == opened.get("loop"):
                return type("Stat", (), {
                    "st_mode": stat.S_IFBLK | 0o600,
                    "st_uid": os.getuid(),
                    "st_dev": actual.st_dev,
                    "st_ino": actual.st_ino,
                    "st_rdev": os.makedev(7, 7),
                })()
            return actual

        payload = helper._LOOP_INFO64.pack(
            image_info["device"], image_info["inode"], 0, 0,
            image_info["size"], 7, 0, 0, 0, b"", b"", b"", 0, 0,
        )

        def fake_ioctl(fd, command, argument=None, mutate_flag=True):
            if command == helper._LOOP_GET_STATUS64:
                argument[:] = payload
                return 0
            raise AssertionError(f"unexpected ioctl {command:#x}")

        with (
            mock.patch.object(helper.os, "geteuid", return_value=0),
            mock.patch.object(helper, "verify_image_identity") as verify_image,
        ):
            attachment = helper.open_recorded_loop_device(
                record, dev_root, self.root / "sys",
                open_fn=fake_open, fstat_fn=fake_fstat, ioctl_fn=fake_ioctl,
            )
            verify_image.assert_called_once_with(image, record["identity"]["image"])
        try:
            self.assertEqual(attachment.path, "/dev/loop7")
            self.assertEqual(attachment.journal_identity(), record["identity"]["loop"])
            self.assertIsNotNone(os.fstat(attachment.fd))
        finally:
            attachment.close()

    def test_open_recorded_loop_device_rejects_replaced_major_minor(self):
        image = self.root / "workspace.img"
        image.write_bytes(b"x" * (16 * 1024 * 1024))
        image_info = helper.image_identity(image)
        dev_root = self.root / "dev"
        dev_root.mkdir()
        (dev_root / "loop7").write_bytes(b"")
        record = {
            "schema_version": 5,
            "run_id": "run-reopen-mismatch",
            "run_token": "c" * 64,
            "created_at": "2026-12-05T00:00:00+00:00",
            "state": "loop_attached",
            "revision": 5,
            "identity": {
                "workspace": {
                    "path": "/var/lib/benchmark/workspace",
                    "parent_device": 8,
                    "parent_inode": 100,
                },
                "image": {
                    "path": str(image),
                    "parent_device": image.parent.stat().st_dev,
                    "parent_inode": image.parent.stat().st_ino,
                    **image_info,
                    "byte_limit": image_info["size"],
                    "inode_limit": 1024,
                },
                "loop": {
                    "path": "/dev/loop7",
                    "major": 7,
                    "minor": 7,
                    "backing_device": image_info["device"],
                    "backing_inode": image_info["inode"],
                    "offset": 0,
                    "size_limit": image_info["size"],
                },
                "mount_history": [],
                "current_mount": None,
                "lease": None,
                "snapshot": None,
                "displaced": None,
            },
        }
        real_open = os.open
        opened = {}

        def fake_open(path, flags, mode=0o777, dir_fd=None):
            fd = real_open(path, flags, mode, dir_fd=dir_fd)
            opened["loop"] = fd
            return fd

        def fake_fstat(fd):
            actual = os.fstat(fd)
            if fd == opened.get("loop"):
                return type("Stat", (), {
                    "st_mode": stat.S_IFBLK | 0o600,
                    "st_uid": os.getuid(),
                    "st_dev": actual.st_dev,
                    "st_ino": actual.st_ino,
                    "st_rdev": os.makedev(7, 8),
                })()
            return actual

        with (
            mock.patch.object(helper.os, "geteuid", return_value=0),
            mock.patch.object(helper, "verify_image_identity") as verify_image,
        ):
            with self.assertRaisesRegex(ValueError, "major/minor"):
                helper.open_recorded_loop_device(
                    record, dev_root, self.root / "sys",
                    open_fn=fake_open, fstat_fn=fake_fstat,
                )
            verify_image.assert_called_once_with(image, record["identity"]["image"])
        self.assertIsNotNone(opened.get("loop"))

    def test_attach_loop_device_configures_and_verifies_pinned_image(self):
        image = self.root / "workspace.img"
        image.write_bytes(b"x" * (16 * 1024 * 1024))
        expected = helper.image_identity(image)
        dev_root = self.root / "dev"
        dev_root.mkdir()
        (dev_root / "loop-control").write_bytes(b"")
        (dev_root / "loop7").write_bytes(b"")
        sysfs_loop = self.root / "sys" / "block" / "loop7" / "loop"
        sysfs_loop.mkdir(parents=True)
        (sysfs_loop / "backing_file").write_text(str(image), encoding="utf-8")
        (sysfs_loop / "offset").write_text("0", encoding="ascii")
        (sysfs_loop / "sizelimit").write_text(str(expected["size"]), encoding="ascii")
        (sysfs_loop.parent / "dev").write_text("7:7", encoding="ascii")

        real_open, real_fstat = os.open, os.fstat
        opened = {}
        def fake_open(path, flags, mode=0o777, dir_fd=None):
            fd = real_open(path, flags, mode, dir_fd=dir_fd)
            if str(path).endswith("loop-control"):
                opened["control"] = fd
            elif str(path).endswith("loop7"):
                opened["loop"] = fd
            return fd

        def fake_fstat(fd):
            actual = real_fstat(fd)
            if fd == opened.get("control"):
                return type("Stat", (), {
                    "st_mode": stat.S_IFCHR | 0o600, "st_uid": os.getuid(),
                    "st_dev": actual.st_dev, "st_ino": actual.st_ino,
                    "st_rdev": os.makedev(10, 237),
                })()
            if fd == opened.get("loop"):
                return type("Stat", (), {
                    "st_mode": stat.S_IFBLK | 0o600, "st_uid": os.getuid(),
                    "st_dev": actual.st_dev, "st_ino": actual.st_ino,
                    "st_rdev": os.makedev(7, 7),
                })()
            return actual

        configured = {}
        status_payload = helper._LOOP_INFO64.pack(
            expected["device"], expected["inode"], 0, 0, expected["size"],
            7, 0, 0, 0, b"", b"", b"", 0, 0,
        )
        def fake_ioctl(fd, command, argument=None, mutate_flag=True):
            if command == helper._LOOP_CTL_GET_FREE:
                return 7
            if command == helper._LOOP_CONFIGURE:
                configured["image_fd"], configured["block_size"] = struct.unpack_from("<II", argument)
                configured["called"] = True
                return 0
            if command == helper._LOOP_GET_STATUS64:
                argument[:] = status_payload
                return 0
            raise AssertionError(f"unexpected ioctl {command:#x}")

        with mock.patch.object(helper.os, "geteuid", side_effect=[0, os.getuid(), os.getuid()]):
            attachment = helper.attach_loop_device(
                image, expected, dev_root, self.root / "sys",
                ioctl_fn=fake_ioctl, open_fn=fake_open, fstat_fn=fake_fstat,
            )
        try:
            self.assertTrue(configured["called"])
            self.assertEqual(Path(attachment.path), dev_root / "loop7")
            self.assertEqual(attachment.journal_identity()["backing_inode"], expected["inode"])
            self.assertIsNotNone(os.fstat(attachment.fd))
        finally:
            attachment.close()

    def test_mount_image_uses_pinned_directory_fd_and_explicit_loop_device(self):
        image = self.root / "mount-image.img"
        image.write_bytes(b"x" * 1024)
        expected = helper.image_identity(image)
        target = self.root / "mount-target"
        target.mkdir(mode=0o700)
        parent_stat = target.parent.stat()
        loop_fd = os.open(image, os.O_RDONLY)
        attachment = helper.LoopDeviceAttachment(
            Path("/dev/loop7"), 7, 7, loop_fd, image, expected
        )
        mountinfo = self.root / "mountinfo"
        mountinfo.write_text(
            f"42 30 7:7 / {target} rw - ext4 /dev/loop7 rw\n",
            encoding="utf-8",
        )
        observed = {}

        def mount_at_fd(source, target_fd):
            observed["source"] = source
            observed["target_fd"] = target_fd
            observed["target_identity"] = (
                os.fstat(target_fd).st_dev, os.fstat(target_fd).st_ino
            )

        try:
            with mock.patch.object(helper, "_require_root"), \
                 mock.patch.object(helper, "verify_image_identity"), \
                 mock.patch.object(helper, "verify_loop_attachment", return_value=attachment.journal_identity()), \
                 mock.patch.object(helper, "_mount_ext4_at_fd", side_effect=mount_at_fd):
                mounted = helper.mount_image(
                    image, target,
                    {
                        "image": expected,
                        "workspace": {
                            "path": str(target),
                            "parent_device": parent_stat.st_dev,
                            "parent_inode": parent_stat.st_ino,
                        },
                    },
                    attachment, mountinfo_path=mountinfo,
                )
            self.assertEqual(observed["source"], "/dev/loop7")
            self.assertEqual(observed["target_identity"], (target.stat().st_dev, target.stat().st_ino))
            self.assertNotIn("loop", "nodev,nosuid")
            self.assertEqual((mounted["major"], mounted["minor"]), (7, 7))
        finally:
            attachment.close()

    def test_open_workspace_target_can_pin_mounted_root_without_comparing_hidden_inode(self):
        parent = self.root / "mounted-workspace-parent"
        parent.mkdir(mode=0o700)
        target = parent / "workspace"
        target.mkdir(mode=0o700)
        parent_stat = parent.stat()
        target_stat = target.stat()
        parent_fd = target_fd = None
        try:
            parent_fd, target_fd, observed = helper._open_workspace_target(
                target,
                {
                    "path": str(target),
                    "parent_device": parent_stat.st_dev,
                    "parent_inode": parent_stat.st_ino,
                    "target_device": target_stat.st_dev + 1,
                    "target_inode": target_stat.st_ino + 1,
                },
                verify_target_identity=False,
            )
            self.assertEqual(observed, (target_stat.st_dev, target_stat.st_ino))
        finally:
            if target_fd is not None:
                os.close(target_fd)
            if parent_fd is not None:
                os.close(parent_fd)

        with self.assertRaisesRegex(ValueError, "parent directory identity changed"):
            helper._open_workspace_target(
                target,
                {
                    "path": str(target),
                    "parent_device": parent_stat.st_dev + 1,
                    "parent_inode": parent_stat.st_ino,
                    "target_device": target_stat.st_dev + 1,
                    "target_inode": target_stat.st_ino + 1,
                },
                verify_target_identity=False,
            )

    def test_open_workspace_target_stays_pinned_after_parent_path_replacement(self):
        parent = self.root / "workspace-parent"
        parent.mkdir(mode=0o700)
        target = parent / "workspace"
        target.mkdir(mode=0o700)
        parent_stat = parent.stat()
        target_stat = target.stat()
        parent_fd, target_fd, identity = helper._open_workspace_target(
            target,

            {

                "path": str(target),

                "parent_device": parent_stat.st_dev,

                "parent_inode": parent_stat.st_ino,

            },

            )
        moved_parent = self.root / "workspace-parent-original"
        replacement_parent = self.root / "workspace-parent-replacement"
        try:
            parent.rename(moved_parent)
            replacement_parent.mkdir(mode=0o700)
            replacement_target = replacement_parent / "workspace"
            replacement_target.mkdir(mode=0o700)
            pinned = os.fstat(target_fd)
            replacement = replacement_target.stat()
            self.assertEqual(identity, (target_stat.st_dev, target_stat.st_ino))
            self.assertEqual((pinned.st_dev, pinned.st_ino), identity)
            self.assertNotEqual((replacement.st_dev, replacement.st_ino), identity)
        finally:
            os.close(target_fd)
            os.close(parent_fd)


class Ext4MountNamespaceObservationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.target = self.root / "workspace"
        self.target.mkdir()
        self.namespace = self.root / "namespace-handle"
        self.namespace.write_bytes(b"pinned namespace test handle")
        self.mountinfo = self.root / "mountinfo"
        self.mountinfo.write_text(
            f"42 30 7:7 / {self.target} rw - ext4 /dev/loop7 rw\n",
            encoding="utf-8",
        )
        self.loop = {"path": "/dev/loop7", "major": 7, "minor": 7}

    def tearDown(self):
        self.temp.cleanup()

    def test_observation_binds_exact_mount_to_open_namespace_identity(self):
        expected = self.namespace.stat()
        result = helper.observe_mount_namespace(
            self.target, self.loop, self.mountinfo, self.namespace
        )
        self.assertEqual(result["mount_id"], "42")
        self.assertEqual(result["target"], str(self.target))
        self.assertEqual(result["filesystem"], "ext4")
        self.assertEqual(result["source"], "/dev/loop7")
        self.assertEqual((result["major"], result["minor"]), (7, 7))
        self.assertEqual(result["mount_namespace_device"], expected.st_dev)
        self.assertEqual(result["mount_namespace_inode"], expected.st_ino)

    def test_observation_fails_closed_for_missing_namespace_handle(self):
        with self.assertRaises(FileNotFoundError):
            helper.observe_mount_namespace(
                self.target, self.loop, self.mountinfo, self.root / "missing-ns"
            )

    def test_observation_fails_closed_for_missing_or_ambiguous_target(self):
        self.mountinfo.write_text("42 30 7:7 / /other rw - ext4 /dev/loop7 rw\n")
        with self.assertRaisesRegex(ValueError, "missing or ambiguous"):
            helper.observe_mount_namespace(
                self.target, self.loop, self.mountinfo, self.namespace
            )
        self.mountinfo.write_text(
            f"42 30 7:7 / {self.target} rw - ext4 /dev/loop7 rw\n"
            f"43 30 7:7 / {self.target} rw - ext4 /dev/loop7 rw\n"
        )
        with self.assertRaisesRegex(ValueError, "missing or ambiguous"):
            helper.observe_mount_namespace(
                self.target, self.loop, self.mountinfo, self.namespace
            )

    def test_observation_rejects_source_and_device_mismatches(self):
        for line in (
            f"42 30 7:8 / {self.target} rw - ext4 /dev/loop7 rw\n",
            f"42 30 7:7 / {self.target} rw - ext4 /dev/loop8 rw\n",
            f"42 30 7:7 / {self.target} rw - xfs /dev/loop7 rw\n",
        ):
            self.mountinfo.write_text(line, encoding="utf-8")
            with self.subTest(line=line), self.assertRaisesRegex(ValueError, "does not match"):
                helper.observe_mount_namespace(
                    self.target, self.loop, self.mountinfo, self.namespace
                )

    def test_observation_closes_namespace_handle_when_mountinfo_open_fails(self):
        opened = []
        real_open = os.open
        def track_open(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            if os.fspath(path) == os.fspath(self.namespace):
                opened.append(fd)
            return fd
        with mock.patch.object(helper.os, "open", side_effect=track_open):
            with self.assertRaises(FileNotFoundError):
                helper.observe_mount_namespace(
                    self.target, self.loop, self.root / "missing-mountinfo", self.namespace
                )
        self.assertEqual(len(opened), 1)
        with self.assertRaises(OSError):
            os.fstat(opened[0])


    def _mount_actor_fixture(self, run_id="run-mount-actor", state="mount_intent"):
        image = self.root / "actor-image.img"
        image.write_bytes(b"x" * 1024)
        image_identity = helper.image_identity(image)
        loop_fd = os.open(image, os.O_RDONLY)
        attachment = helper.LoopDeviceAttachment(
            Path("/dev/loop7"), 7, 7, loop_fd, image, image_identity
        )
        parent = self.target.parent.stat()
        journal = {
            "state": state,
            "identity": {
                "image": image_identity,
                "workspace": {
                    "path": str(self.target),
                    "parent_device": parent.st_dev,
                    "parent_inode": parent.st_ino,
                },
                "loop": attachment.journal_identity(),
            },
        }
        session = mock.Mock()
        session.read.return_value = journal
        session.record_initial_mount.return_value = {"state": "mounted"}
        session.record_recovery_mount.return_value = {"state": "recovery_mounted"}
        context = mock.MagicMock()
        context.__enter__.return_value = session
        context.__exit__.return_value = False
        self.mountinfo.write_text("", encoding="utf-8")
        observation = {
            "mount_id": "42",
            "target": str(self.target),
            "filesystem": "ext4",
            "source": "/dev/loop7",
            "major": 7,
            "minor": 7,
            "mount_namespace_device": 1,
            "mount_namespace_inode": 2,
        }
        return image, attachment, journal, session, context, observation

    def test_mount_actor_holds_lifecycle_lock_through_observation_and_generation_write(self):
        image, attachment, journal, session, context, observation = self._mount_actor_fixture()
        mounted = {key: observation[key] for key in (
            "mount_id", "target", "filesystem", "source", "major", "minor"
        )}
        try:
            with mock.patch.object(helper, "_require_root"), \
                 mock.patch.object(helper, "lifecycle_session", return_value=context) as lock, \
                 mock.patch.object(helper, "mount_image", return_value=mounted) as mount, \
                 mock.patch.object(helper, "observe_mount_namespace", return_value=observation) as observe, \
                 mock.patch.object(helper, "verify_loop_attachment", return_value=attachment.journal_identity()):
                result = helper.mount_image_and_record(
                    self.root, "run-mount-actor", image, self.target, attachment,
                    mountinfo_path=self.mountinfo, namespace_path=self.namespace,
                )
            self.assertEqual(result, {"state": "mounted"})
            lock.assert_called_once_with(self.root, "run-mount-actor")
            mount.assert_called_once()
            observe.assert_called_once_with(
                self.target, attachment.journal_identity(),
                mountinfo_path=self.mountinfo, namespace_path=self.namespace,
            )
            session.record_initial_mount.assert_called_once_with(observation)
        finally:
            attachment.close()

    def test_mount_actor_does_not_record_when_namespace_observation_fails(self):
        image, attachment, journal, session, context, _observation = self._mount_actor_fixture()
        try:
            with mock.patch.object(helper, "_require_root"), \
                 mock.patch.object(helper, "lifecycle_session", return_value=context), \
                 mock.patch.object(helper, "mount_image", return_value={"mount_id": "42"}), \
                 mock.patch.object(helper, "observe_mount_namespace", side_effect=ValueError("unavailable")), \
                 mock.patch.object(helper, "verify_loop_attachment", return_value=attachment.journal_identity()):
                with self.assertRaisesRegex(RuntimeError, "independent namespace verification failed"):
                    helper.mount_image_and_record(
                        self.root, "run-mount-actor", image, self.target, attachment,
                        mountinfo_path=self.mountinfo, namespace_path=self.namespace,
                    )
            session.record_initial_mount.assert_not_called()
        finally:
            attachment.close()

    def test_mount_actor_leaves_observed_mount_untouched_when_journal_write_fails(self):
        image, attachment, journal, session, context, observation = self._mount_actor_fixture()
        session.record_initial_mount.side_effect = OSError("disk full")
        mounted = {key: observation[key] for key in (
            "mount_id", "target", "filesystem", "source", "major", "minor"
        )}
        try:
            with mock.patch.object(helper, "_require_root"), \
                 mock.patch.object(helper, "lifecycle_session", return_value=context), \
                 mock.patch.object(helper, "mount_image", return_value=mounted), \
                 mock.patch.object(helper, "observe_mount_namespace", return_value=observation), \
                 mock.patch.object(helper, "verify_loop_attachment", return_value=attachment.journal_identity()), \
                 mock.patch.object(helper, "unmount_exact") as unmount:
                with self.assertRaisesRegex(RuntimeError, "journal persistence failed"):
                    helper.mount_image_and_record(
                        self.root, "run-mount-actor", image, self.target, attachment,
                        mountinfo_path=self.mountinfo, namespace_path=self.namespace,
                    )
            session.record_initial_mount.assert_called_once_with(observation)
            unmount.assert_not_called()
        finally:
            attachment.close()

    def _unmount_actor_fixture(self, state="unmount_intent"):
        _image, attachment, journal, session, context, observation = self._mount_actor_fixture(
            run_id="run-unmount-actor", state=state
        )
        observation["mount_namespace_device"] = self.namespace.stat().st_dev
        observation["mount_namespace_inode"] = self.namespace.stat().st_ino
        generation = {
            "generation": 1,
            **observation,
            "observed_revision": 5,
        }
        journal["identity"]["mount_history"] = [generation]
        journal["identity"]["current_mount"] = 1
        session.record_verified_unmount.return_value = {"state": "unmounted"}
        return attachment, journal, session, context, observation

    @unittest.skipUnless(os.name == "posix", "requires POSIX flock semantics")
    def test_finalizer_uses_real_journal_lock_observation_and_retry(self):
        run_id = "run-finalizer-integration"
        state_dir = self.root / "integration-state"
        state_dir.mkdir(mode=0o700)
        state_dir.chmod(0o700)

        image = self.root / "integration-image.img"
        image.write_bytes(b"x" * 4096)
        image_stat = image.stat()
        image_parent = image.parent.stat()
        workspace_parent = self.target.parent.stat()
        snapshot = self.root / "integration-snapshot.img"
        snapshot.write_bytes(b"verified snapshot")
        snapshot_stat = snapshot.stat()
        namespace_stat = self.namespace.stat()
        run_token = "b" * 64
        initial = {
            "schema_version": 5,
            "run_id": run_id,
            "run_token": run_token,
            "created_at": "2026-12-05T00:00:00+00:00",
            "state": "image_create_intent",
            "revision": 0,
            "identity": {
                "workspace": {
                    "path": str(self.target),
                    "parent_device": workspace_parent.st_dev,
                    "parent_inode": workspace_parent.st_ino,
                },
                "image": {
                    "path": str(image),
                    "parent_device": image_parent.st_dev,
                    "parent_inode": image_parent.st_ino,
                    "device": None,
                    "inode": None,
                    "size": None,
                    "byte_limit": 4096,
                    "inode_limit": 128,
                },
                "loop": None,
                "mount_history": [],
                "current_mount": None,
                "lease": None,
                "snapshot": None,
                "displaced": None,
            },
        }
        helper.write_journal(state_dir, run_id, initial)
        loop_identity = {
            "path": "/dev/loop7",
            "major": 7,
            "minor": 7,
            "backing_device": image_stat.st_dev,
            "backing_inode": image_stat.st_ino,
            "offset": 0,
            "size_limit": 4096,
        }
        lease_identity = {
            "timer_unit": "integration-run.timer",
            "service_unit": "integration-run.service",
            "run_token": run_token,
            "timer_trigger": "integration-run.service",
        }
        mount_observation = {
            "mount_id": "42",
            "target": str(self.target),
            "filesystem": "ext4",
            "source": "/dev/loop7",
            "major": 7,
            "minor": 7,
            "mount_namespace_device": namespace_stat.st_dev,
            "mount_namespace_inode": namespace_stat.st_ino,
        }
        with helper.lifecycle_session(state_dir, run_id) as session:
            session.transition(
                "image_create_intent", "image_created",
                {"image": {
                    "device": image_stat.st_dev,
                    "inode": image_stat.st_ino,
                    "size": image_stat.st_size,
                }},
            )
            session.transition("image_created", "filesystem_format_intent")
            session.transition("filesystem_format_intent", "filesystem_formatted")
            session.transition("filesystem_formatted", "loop_attach_intent")
            session.transition("loop_attach_intent", "loop_attached", {"loop": loop_identity})
            session.transition("loop_attached", "mount_intent")
            session.record_initial_mount(mount_observation)
            session.transition("mounted", "lease_armed", {"lease": lease_identity})
            session.transition("lease_armed", "lease_stop_intent")
            session.transition("lease_stop_intent", "lease_stopped")
            session.transition("lease_stopped", "freeze_intent")
            session.transition("freeze_intent", "frozen")
            session.transition("frozen", "snapshot_copying")
            session.transition(
                "snapshot_copying", "snapshot_verified",
                {"snapshot": {
                    "path": str(snapshot),
                    "device": snapshot_stat.st_dev,
                    "inode": snapshot_stat.st_ino,
                }},
            )

        self.mountinfo.write_text(
            f"42 30 7:7 / {self.target} rw - ext4 /dev/loop7 rw\n",
            encoding="utf-8",
        )
        before = helper.read_journal(state_dir, run_id)
        self.assertEqual(before["state"], "snapshot_verified")
        self.assertEqual(before["identity"]["current_mount"], 1)

        def fail_unmount_while_lock_is_held(*args, **kwargs):
            with self.assertRaises(BlockingIOError):
                with helper.run_lock(state_dir, run_id, blocking=False):
                    pass
            raise OSError("simulated interruption after intent persistence")

        with (
            mock.patch.object(helper, "_require_root"),
            mock.patch.object(helper, "unmount_exact", side_effect=fail_unmount_while_lock_is_held),
        ):
            with self.assertRaisesRegex(RuntimeError, "exact-generation unmount failed"):
                helper.finalize_workspace_unmount(
                    state_dir, run_id, self.target,
                    mountinfo_path=self.mountinfo, namespace_path=self.namespace,
                )

        interrupted = helper.read_journal(state_dir, run_id)
        self.assertEqual(interrupted["state"], "unmount_intent")
        self.assertEqual(interrupted["revision"], before["revision"] + 1)
        self.assertEqual(interrupted["identity"]["current_mount"], 1)
        with helper.run_lock(state_dir, run_id, blocking=False):
            pass

        def succeed_unmount_while_lock_is_held(*args, **kwargs):
            with self.assertRaises(BlockingIOError):
                with helper.run_lock(state_dir, run_id, blocking=False):
                    pass
            self.mountinfo.write_text("", encoding="utf-8")

        with (
            mock.patch.object(helper, "_require_root"),
            mock.patch.object(helper, "unmount_exact", side_effect=succeed_unmount_while_lock_is_held),
        ):
            result = helper.finalize_workspace_unmount(
                state_dir, run_id, self.target,
                mountinfo_path=self.mountinfo, namespace_path=self.namespace,
            )

        self.assertEqual(result["state"], "unmounted")
        final = helper.read_journal(state_dir, run_id)
        self.assertEqual(final["revision"], before["revision"] + 2)
        self.assertEqual(final["identity"]["current_mount"], None)
        self.assertEqual(len(final["identity"]["mount_history"]), 1)
        self.assertEqual(final["identity"]["mount_history"][0]["mount_id"], "42")
        self.assertEqual(final["identity"]["snapshot"]["inode"], snapshot_stat.st_ino)

    def test_finalizer_holds_one_session_across_intent_and_verified_unmount(self):
        session = mock.MagicMock()
        session.read.return_value = {"state": "snapshot_verified"}
        context = mock.MagicMock()
        context.__enter__.return_value = session
        context.__exit__.return_value = False
        expected = {"state": "unmounted"}
        with (
            mock.patch.object(helper, "_require_root"),
            mock.patch.object(helper, "lifecycle_session", return_value=context) as lock,
            mock.patch.object(helper, "_unmount_image_and_record_at", return_value=expected) as unmount,
        ):
            result = helper.finalize_workspace_unmount(
                self.root, "run-finalizer", self.target,
                mountinfo_path=self.mountinfo, namespace_path=self.namespace,
            )
        self.assertEqual(result, expected)
        lock.assert_called_once_with(self.root, "run-finalizer")
        session.transition.assert_called_once_with("snapshot_verified", "unmount_intent")
        unmount.assert_called_once_with(
            session, self.target,
            mountinfo_path=self.mountinfo, namespace_path=self.namespace,
        )

    def test_finalizer_retries_persisted_unmount_intent_without_retransition(self):
        session = mock.MagicMock()
        session.read.return_value = {"state": "unmount_intent"}
        context = mock.MagicMock()
        context.__enter__.return_value = session
        context.__exit__.return_value = False
        with (
            mock.patch.object(helper, "_require_root"),
            mock.patch.object(helper, "lifecycle_session", return_value=context),
            mock.patch.object(helper, "_unmount_image_and_record_at", return_value={"state": "unmounted"}) as unmount,
        ):
            result = helper.finalize_workspace_unmount(
                self.root, "run-finalizer-retry", self.target,
                mountinfo_path=self.mountinfo, namespace_path=self.namespace,
            )
        self.assertEqual(result, {"state": "unmounted"})
        session.transition.assert_not_called()
        unmount.assert_called_once_with(
            session, self.target,
            mountinfo_path=self.mountinfo, namespace_path=self.namespace,
        )

    def test_unmount_actor_verifies_exact_generation_and_records_only_after_absence(self):
        attachment, journal, session, context, observation = self._unmount_actor_fixture()
        try:
            with mock.patch.object(helper, "_require_root"), \
                 mock.patch.object(helper, "lifecycle_session", return_value=context) as lock, \
                 mock.patch.object(helper, "observe_mount_namespace", return_value=observation) as observe, \
                 mock.patch.object(helper, "unmount_exact") as unmount, \
                 mock.patch.object(helper, "verify_mount_absent_in_namespace", side_effect=[
                     ValueError("mount target remains occupied after unmount"),
                     {
                         "mount_namespace_device": observation["mount_namespace_device"],
                         "mount_namespace_inode": observation["mount_namespace_inode"],
                     },
                 ]) as absent:
                result = helper.unmount_image_and_record(
                    self.root, "run-unmount-actor", self.target,
                    mountinfo_path=self.mountinfo, namespace_path=self.namespace,
                )
            self.assertEqual(result, {"state": "unmounted"})
            lock.assert_called_once_with(self.root, "run-unmount-actor")
            observe.assert_called_once_with(
                self.target, journal["identity"]["loop"],
                mountinfo_path=self.mountinfo, namespace_path=self.namespace,
            )
            unmount.assert_called_once_with(
                self.target,
                {"mount": {key: observation[key] for key in (
                    "mount_id", "target", "filesystem", "source", "major", "minor"
                )}, "workspace": journal["identity"]["workspace"]},
                mountinfo_path=self.mountinfo,
            )
            self.assertEqual(absent.call_count, 2)
            absent.assert_called_with(
                self.target, observation["mount_namespace_device"],
                observation["mount_namespace_inode"],
                mountinfo_path=self.mountinfo, namespace_path=self.namespace,
            )
            session.record_verified_unmount.assert_called_once_with("unmount_intent", "unmounted")
        finally:
            attachment.close()

    def test_unmount_actor_refuses_a_different_live_mount_generation(self):
        attachment, journal, session, context, observation = self._unmount_actor_fixture()
        changed = dict(observation, mount_id="99")
        try:
            with mock.patch.object(helper, "_require_root"), \
                 mock.patch.object(helper, "lifecycle_session", return_value=context), \
                 mock.patch.object(helper, "observe_mount_namespace", return_value=changed), \
                 mock.patch.object(helper, "verify_mount_absent_in_namespace", side_effect=ValueError("mount target remains occupied after unmount")), \
                 mock.patch.object(helper, "unmount_exact") as unmount:
                with self.assertRaisesRegex(ValueError, "does not match"):
                    helper.unmount_image_and_record(
                        self.root, "run-unmount-actor", self.target,
                        mountinfo_path=self.mountinfo, namespace_path=self.namespace,
                    )
            unmount.assert_not_called()
            session.record_verified_unmount.assert_not_called()
        finally:
            attachment.close()

    def test_unmount_actor_keeps_current_pointer_when_absence_is_not_proven(self):
        attachment, journal, session, context, observation = self._unmount_actor_fixture()
        try:
            with mock.patch.object(helper, "_require_root"), \
                 mock.patch.object(helper, "lifecycle_session", return_value=context), \
                 mock.patch.object(helper, "observe_mount_namespace", return_value=observation), \
                 mock.patch.object(helper, "unmount_exact"), \
                 mock.patch.object(helper, "verify_mount_absent_in_namespace", side_effect=[
                     ValueError("mount target remains occupied after unmount"),
                     ValueError("occupied"),
                 ]):
                with self.assertRaisesRegex(RuntimeError, "absence or target vacancy"):
                    helper.unmount_image_and_record(
                        self.root, "run-unmount-actor", self.target,
                        mountinfo_path=self.mountinfo, namespace_path=self.namespace,
                    )
            session.record_verified_unmount.assert_not_called()
        finally:
            attachment.close()

    def test_unmount_actor_keeps_current_pointer_when_journal_write_fails(self):
        attachment, journal, session, context, observation = self._unmount_actor_fixture()
        session.record_verified_unmount.side_effect = OSError("disk full")
        try:
            with mock.patch.object(helper, "_require_root"), \
                 mock.patch.object(helper, "lifecycle_session", return_value=context), \
                 mock.patch.object(helper, "observe_mount_namespace", return_value=observation), \
                 mock.patch.object(helper, "unmount_exact"), \
                 mock.patch.object(helper, "verify_mount_absent_in_namespace", side_effect=[
                     ValueError("mount target remains occupied after unmount"),
                     {},
                 ]):
                with self.assertRaisesRegex(RuntimeError, "journal persistence failed"):
                    helper.unmount_image_and_record(
                        self.root, "run-unmount-actor", self.target,
                        mountinfo_path=self.mountinfo, namespace_path=self.namespace,
                    )
            session.record_verified_unmount.assert_called_once_with("unmount_intent", "unmounted")
        finally:
            attachment.close()

    def test_watchdog_unmount_actor_records_watchdog_terminal_state(self):
        attachment, journal, session, context, observation = self._unmount_actor_fixture(
            state="watchdog_unmount_intent"
        )
        session.record_verified_unmount.return_value = {"state": "watchdog_unmounted"}
        try:
            with mock.patch.object(helper, "_require_root"), \
                 mock.patch.object(helper, "lifecycle_session", return_value=context), \
                 mock.patch.object(helper, "observe_mount_namespace", return_value=observation), \
                 mock.patch.object(helper, "unmount_exact"), \
                 mock.patch.object(helper, "verify_mount_absent_in_namespace", return_value={}):
                result = helper.unmount_image_and_record(
                    self.root, "run-unmount-actor", self.target,
                    mountinfo_path=self.mountinfo, namespace_path=self.namespace,
                )
            self.assertEqual(result, {"state": "watchdog_unmounted"})
            session.record_verified_unmount.assert_called_once_with(
                "watchdog_unmount_intent", "watchdog_unmounted"
            )
        finally:
            attachment.close()

    def test_absence_verification_requires_same_namespace_and_empty_target(self):
        expected = self.namespace.stat()
        self.mountinfo.write_text("", encoding="utf-8")
        result = helper.verify_mount_absent_in_namespace(
            self.target, expected.st_dev, expected.st_ino,
            self.mountinfo, self.namespace,
        )
        self.assertEqual(result, {
            "mount_namespace_device": expected.st_dev,
            "mount_namespace_inode": expected.st_ino,
        })
        self.mountinfo.write_text(
            f"43 30 7:7 / {self.target} rw - ext4 /dev/loop7 rw\n",
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "remains occupied"):
            helper.verify_mount_absent_in_namespace(
                self.target, expected.st_dev, expected.st_ino,
                self.mountinfo, self.namespace,
            )
        with self.assertRaisesRegex(ValueError, "not in the recorded"):
            helper.verify_mount_absent_in_namespace(
                self.target, expected.st_dev, expected.st_ino + 1,
                self.mountinfo, self.namespace,
            )

    def test_observation_rejects_calling_thread_namespace_change_after_mountinfo_read(self):
        expected = self.namespace.stat()
        real_stat = os.stat

        def changed_namespace(path, *args, **kwargs):
            if os.fspath(path) == os.fspath(self.namespace):
                return type("ChangedStat", (), {
                    "st_dev": expected.st_dev,
                    "st_ino": expected.st_ino + 1,
                })()
            return real_stat(path, *args, **kwargs)

        with mock.patch.object(helper.os, "stat", side_effect=changed_namespace):
            with self.assertRaisesRegex(ValueError, "calling thread mount namespace changed"):
                helper.observe_mount_namespace(
                    self.target, self.loop, self.mountinfo, self.namespace
                )


class Ext4LoopDeviceIntegrationTests(unittest.TestCase):
    @unittest.skipUnless(
        os.geteuid() == 0 and Path("/dev/loop-control").exists(),
        "requires root and Linux loop-control device",
    )
    def test_real_loop_configure_explicit_mount_verify_unmount_and_detach(self):
        with tempfile.TemporaryDirectory(prefix="ext4-loop-probe-") as directory:
            root = Path(directory)
            image = root / "workspace.img"
            target = root / "workspace"
            target.mkdir(mode=0o700)
            image_identity = helper.create_image(image, 64 * 1024 * 1024)
            attachment = None
            mounted = None
            workspace_identity = {
                "path": str(target),
                "parent_device": target.parent.stat().st_dev,
                "parent_inode": target.parent.stat().st_ino,
            }
            journal_identity = {"image": image_identity, "workspace": workspace_identity}
            try:
                attachment = helper.attach_loop_device(image, image_identity)
                mounted = helper.mount_image(
                    image, target, journal_identity, attachment
                )
                (target / "loop-probe.txt").write_text("explicit loop mount verified", encoding="utf-8")
                helper.unmount_exact(
                    target, {"mount": mounted, "workspace": workspace_identity}
                )
                mounted = None
                helper.detach_loop_device(attachment, image_identity)
                attachment = None
            finally:
                if mounted is not None:
                    helper.unmount_exact(
                        target, {"mount": mounted, "workspace": workspace_identity}
                    )
                if attachment is not None:
                    helper.detach_loop_device(attachment, image_identity)
            self.assertTrue(image.is_file())


    @unittest.skipUnless(
        os.geteuid() == 0 and Path("/dev/loop-control").exists(),
        "requires root and Linux loop-control device",
    )
    def test_real_loop_mount_journal_finalizer_recovers_after_unmount_before_journal_write(self):
        with tempfile.TemporaryDirectory(prefix="ext4-journal-finalizer-") as directory:
            root = Path(directory)
            state_dir = root / "state"
            state_dir.mkdir(mode=0o700)
            target = root / "workspace"
            target.mkdir(mode=0o700)
            image = root / "workspace.img"
            snapshot = root / "snapshot.img"
            run_id = "run-real-finalizer"
            run_token = "c" * 64
            image_parent = image.parent.stat()
            workspace_parent = target.parent.stat()
            image_identity = helper.create_image(
                image, 64 * 1024 * 1024, inode_limit=1024
            )
            initial = {
                "schema_version": 5,
                "run_id": run_id,
                "run_token": run_token,
                "created_at": "2026-12-05T00:00:00+00:00",
                "state": "image_create_intent",
                "revision": 0,
                "identity": {
                    "workspace": {
                        "path": str(target),
                        "parent_device": workspace_parent.st_dev,
                        "parent_inode": workspace_parent.st_ino,
                    },
                    "image": {
                        "path": str(image),
                        "parent_device": image_parent.st_dev,
                        "parent_inode": image_parent.st_ino,
                        "device": None,
                        "inode": None,
                        "size": None,
                        "byte_limit": 64 * 1024 * 1024,
                        "inode_limit": 1024,
                    },
                    "loop": None,
                    "mount_history": [],
                    "current_mount": None,
                    "lease": None,
                    "snapshot": None,
                    "displaced": None,
                },
            }
            attachment = None
            try:
                helper.write_journal(state_dir, run_id, initial)
                with helper.lifecycle_session(state_dir, run_id) as session:
                    session.transition(
                        "image_create_intent",
                        "image_created",
                        {
                            "image": {
                                "device": image_identity["device"],
                                "inode": image_identity["inode"],
                                "size": image_identity["size"],
                            }
                        },
                    )
                    session.transition("image_created", "filesystem_format_intent")
                    session.transition("filesystem_format_intent", "filesystem_formatted")
                    session.transition("filesystem_formatted", "loop_attach_intent")

                attachment = helper.attach_loop_device(image, image_identity)
                with helper.lifecycle_session(state_dir, run_id) as session:
                    session.transition(
                        "loop_attach_intent",
                        "loop_attached",
                        {"loop": attachment.journal_identity()},
                    )
                    session.transition("loop_attached", "mount_intent")

                mounted_journal = helper.mount_image_and_record(
                    state_dir, run_id, image, target, attachment
                )
                self.assertEqual(mounted_journal["state"], "mounted")
                self.assertEqual(mounted_journal["identity"]["current_mount"], 1)
                (target / "candidate-data.txt").write_text(
                    "real kernel mount and journal", encoding="utf-8"
                )

                # The finalizer's preconditions are represented in the journal.
                # Timer ownership, filesystem freeze, and snapshot creation are
                # not actors in this integration test; the snapshot identity is
                # a prepared fixture, not evidence that those actors exist.
                snapshot.write_bytes(b"prepared snapshot fixture")
                snapshot_stat = snapshot.stat()
                lease = {
                    "timer_unit": "real-finalizer.timer",
                    "service_unit": "real-finalizer.service",
                    "run_token": run_token,
                    "timer_trigger": "real-finalizer.service",
                }
                with helper.lifecycle_session(state_dir, run_id) as session:
                    session.transition("mounted", "lease_armed", {"lease": lease})
                    session.transition("lease_armed", "lease_stop_intent")
                    session.transition("lease_stop_intent", "lease_stopped")
                    session.transition("lease_stopped", "freeze_intent")
                    session.transition("freeze_intent", "frozen")
                    session.transition("frozen", "snapshot_copying")
                    session.transition(
                        "snapshot_copying",
                        "snapshot_verified",
                        {
                            "snapshot": {
                                "path": str(snapshot),
                                "device": snapshot_stat.st_dev,
                                "inode": snapshot_stat.st_ino,
                            }
                        },
                    )

                real_absence_verifier = helper.verify_mount_absent_in_namespace

                def interrupt_after_real_unmount(*args, **kwargs):
                    # Run the genuine namespace/target-vacancy verifier first,
                    # then simulate process loss before the journal write.
                    real_absence_verifier(*args, **kwargs)
                    raise OSError("simulated interruption after kernel unmount")

                with mock.patch.object(
                    helper,
                    "verify_mount_absent_in_namespace",
                    side_effect=interrupt_after_real_unmount,
                ):
                    with self.assertRaisesRegex(
                        RuntimeError, "same-namespace absence or target vacancy"
                    ):
                        helper.finalize_workspace_unmount(state_dir, run_id, target)

                interrupted = helper.read_journal(state_dir, run_id)
                self.assertEqual(interrupted["state"], "unmount_intent")
                self.assertEqual(interrupted["identity"]["current_mount"], 1)
                self.assertEqual(len(interrupted["identity"]["mount_history"]), 1)
                helper.verify_mount_absent_in_namespace(
                    target,
                    interrupted["identity"]["mount_history"][-1]["mount_namespace_device"],
                    interrupted["identity"]["mount_history"][-1]["mount_namespace_inode"],
                )

                # Retry must reconcile the already-absent exact mount, not
                # attempt a second unmount or guess from a pathname.
                finalized = helper.finalize_workspace_unmount(state_dir, run_id, target)
                self.assertEqual(finalized["state"], "unmounted")
                self.assertIsNone(finalized["identity"]["current_mount"])
                self.assertEqual(len(finalized["identity"]["mount_history"]), 1)
                self.assertEqual(
                    finalized["identity"]["mount_history"][0]["mount_id"],
                    interrupted["identity"]["mount_history"][0]["mount_id"],
                )
                self.assertEqual(
                    finalized["identity"]["snapshot"]["inode"], snapshot_stat.st_ino
                )
                self.assertEqual(
                    (root / "workspace.img").stat().st_ino, image_identity["inode"]
                )
            finally:
                if attachment is not None:
                    # Cleanup is restricted to the exact loop identity created
                    # above. Never detach while a matching mount is still live.
                    try:
                        observation = helper.observe_mount_namespace(
                            target, attachment.journal_identity()
                        )
                    except ValueError:
                        observation = None
                    if observation is not None:
                        helper.unmount_exact(
                            target,
                            {
                                "mount": {
                                    key: observation[key]
                                    for key in (
                                        "mount_id", "target", "filesystem",
                                        "source", "major", "minor",
                                    )
                                },
                                "workspace": {
                                    "path": str(target),
                                    "parent_device": workspace_parent.st_dev,
                                    "parent_inode": workspace_parent.st_ino,
                                },
                            },
                        )
                    helper.detach_loop_device(attachment, image_identity)


if __name__ == "__main__":
    unittest.main()
