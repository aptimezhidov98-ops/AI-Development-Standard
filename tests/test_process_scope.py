"""Tests for fail-closed read-only cgroup-v2 process-scope observation."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import process_scope


TIMER_UNIT = "benchmark-run-1.timer"
SERVICE_UNIT = "benchmark-run-1.service"
CONTROL_GROUP = "/system.slice/" + SERVICE_UNIT


@unittest.skipUnless(
    process_scope._HAS_SECURE_DIR_OPEN,
    "requires POSIX descriptor-relative no-follow opens",
)
class CgroupV2ProcessScopeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "cgroup"
        self.root.mkdir()
        (self.root / "cgroup.controllers").write_text("cpu memory pids\n", encoding="ascii")
        self.group = self.root / "system.slice" / SERVICE_UNIT
        self.group.mkdir(parents=True)
        self.write_scope()

    def tearDown(self):
        self.temp.cleanup()

    def write_scope(self, *, events="populated 0\nfrozen 0\n", procs="", threads=""):
        (self.group / "cgroup.events").write_text(events, encoding="ascii")
        (self.group / "cgroup.procs").write_text(procs, encoding="ascii")
        (self.group / "cgroup.threads").write_text(threads, encoding="ascii")

    def lease_observation(self, *, timer="inactive", service="inactive", jobs=None, path=CONTROL_GROUP):
        return {
            "timer": {
                "unit": TIMER_UNIT,
                "load_state": "loaded",
                "active_state": timer,
                "triggers": SERVICE_UNIT,
            },
            "service": {
                "unit": SERVICE_UNIT,
                "load_state": "loaded",
                "active_state": service,
                "triggered_by": TIMER_UNIT,
                "control_group": path,
            },
            "pending_jobs": [] if jobs is None else jobs,
        }

    def observe(self, observation=None, root=None):
        return process_scope.inspect_cgroup_v2_process_scope(
            self.lease_observation() if observation is None else observation,
            cgroup_root=self.root if root is None else root,
        )

    def test_exact_empty_scope_is_confirmed(self):
        result = self.observe()
        self.assertTrue(result["empty"])
        self.assertFalse(result["removed"])
        self.assertEqual(result["control_group"], CONTROL_GROUP)
        self.assertEqual(result["process_count"], 0)
        self.assertEqual(result["thread_count"], 0)

    def test_populated_scope_with_direct_process_is_not_empty(self):
        self.write_scope(events="populated 1\nfrozen 0\n", procs="123\n")
        result = self.observe()
        self.assertFalse(result["empty"])
        self.assertEqual(result["process_count"], 1)

    def test_populated_scope_with_direct_thread_is_not_empty(self):
        self.write_scope(events="populated 1\nfrozen 0\n", threads="456\n")
        result = self.observe()
        self.assertFalse(result["empty"])
        self.assertEqual(result["thread_count"], 1)

    def test_populated_descendant_is_not_empty_even_when_direct_lists_are_empty(self):
        self.write_scope(events="populated 1\nfrozen 0\n")
        result = self.observe()
        self.assertFalse(result["empty"])
        self.assertEqual(result["process_count"], 0)
        self.assertEqual(result["thread_count"], 0)

    def test_unpopulated_scope_with_nonempty_process_or_thread_list_is_rejected(self):
        for field, value in (("procs", "123\n"), ("threads", "456\n")):
            with self.subTest(field=field):
                kwargs = {field: value}
                self.write_scope(**kwargs)
                with self.assertRaisesRegex(ValueError, "contradictory"):
                    self.observe()
                self.write_scope()

    def test_malformed_duplicate_or_missing_populated_event_is_rejected(self):
        cases = (
            "populated 0\npopulated 0\n",
            "frozen 0\n",
            "populated yes\n",
            "populated 2\n",
            "unexpected 0\npopulated 0\n",
            "malformed\npopulated 0\n",
        )
        for events in cases:
            with self.subTest(events=events):
                self.write_scope(events=events)
                with self.assertRaises(ValueError):
                    self.observe()

    def test_malformed_or_duplicate_pid_and_tid_lines_are_rejected(self):
        for field, value in (
            ("procs", "0\n"),
            ("procs", "12x\n"),
            ("procs", "123\n123\n"),
            ("procs", "0123\n"),
            ("threads", "-1\n"),
            ("threads", "1\n1\n"),
        ):
            with self.subTest(field=field, value=value):
                self.write_scope(events="populated 1\nfrozen 0\n", **{field: value})
                with self.assertRaises(ValueError):
                    self.observe()

    def test_observer_requires_exact_loaded_timer_service_pair(self):
        observations = []
        bad_timer_load = self.lease_observation()
        bad_timer_load["timer"]["load_state"] = "not-found"
        observations.append(bad_timer_load)
        bad_trigger = self.lease_observation()
        bad_trigger["timer"]["triggers"] = "other.service"
        observations.append(bad_trigger)
        bad_service_load = self.lease_observation()
        bad_service_load["service"]["load_state"] = "not-found"
        observations.append(bad_service_load)
        bad_reverse_trigger = self.lease_observation()
        bad_reverse_trigger["service"]["triggered_by"] = "other.timer"
        observations.append(bad_reverse_trigger)
        for observation in observations:
            with self.subTest(observation=observation):
                with self.assertRaises(ValueError):
                    self.observe(observation)

    def test_post_stop_verified_observation_can_confirm_unloaded_service_scope(self):
        observation = self.lease_observation(path="")
        observation["identity_verified_before_stop"] = True
        observation["timer"]["load_state"] = "not-rechecked"
        observation["service"]["load_state"] = "not-rechecked"
        result = self.observe(observation)
        self.assertTrue(result["empty"])
        self.assertTrue(result["removed"])

    def test_unloaded_unit_observation_requires_pre_stop_identity_proof(self):
        observation = self.lease_observation(path="")
        observation["timer"]["load_state"] = "not-rechecked"
        observation["service"]["load_state"] = "not-rechecked"
        with self.assertRaises(ValueError):
            self.observe(observation)

    def test_empty_control_group_is_empty_only_after_lease_quiescence(self):
        observation = self.lease_observation(path="")
        result = self.observe(observation)
        self.assertTrue(result["empty"])
        self.assertTrue(result["removed"])

        for changed in (
            self.lease_observation(timer="active", path=""),
            self.lease_observation(service="active", path=""),
            self.lease_observation(jobs=[{"unit": SERVICE_UNIT, "type": "start"}], path=""),
        ):
            with self.subTest(observation=changed):
                with self.assertRaises(ValueError):
                    self.observe(changed)

    def test_control_group_path_must_be_canonical_and_bound_to_service_unit(self):
        for path in (
            "system.slice/" + SERVICE_UNIT,
            "/",
            "/system.slice/../" + SERVICE_UNIT,
            "/system.slice//" + SERVICE_UNIT,
            "/system.slice/other.service",
            "/system.slice/" + SERVICE_UNIT + "/",
        ):
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    self.observe(self.lease_observation(path=path))

    def test_symlinked_root_intermediate_and_final_directories_are_rejected(self):
        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        (outside / SERVICE_UNIT).mkdir()
        for name in ("cgroup-root-link",):
            link = Path(self.temp.name) / name
            link.symlink_to(self.root, target_is_directory=True)
            with self.subTest(name=name):
                with self.assertRaises((OSError, ValueError)):
                    self.observe(root=link)

        slice_path = self.root / "system.slice"
        moved = self.root / "system.slice-real"
        slice_path.rename(moved)
        slice_path.symlink_to(outside, target_is_directory=True)
        with self.assertRaises((OSError, ValueError)):
            self.observe()

        slice_path.unlink()
        slice_path.rename(moved) if slice_path.exists() else None
        slice_path.mkdir()
        final = slice_path / SERVICE_UNIT
        final.mkdir()
        final.rmdir()
        final.symlink_to(outside / SERVICE_UNIT, target_is_directory=True)
        with self.assertRaises((OSError, ValueError)):
            self.observe()

    def test_missing_cgroup_is_empty_only_after_inactive_lease_and_no_jobs(self):
        for child in self.group.iterdir():
            child.unlink()
        self.group.rmdir()
        result = self.observe()
        self.assertTrue(result["empty"])
        self.assertTrue(result["removed"])

        for observation in (
            self.lease_observation(timer="active"),
            self.lease_observation(service="active"),
            self.lease_observation(jobs=[{"unit": SERVICE_UNIT, "type": "start"}]),
        ):
            with self.subTest(observation=observation):
                with self.assertRaises(ValueError):
                    self.observe(observation)

    def test_missing_intermediate_cgroup_directory_is_unknown(self):
        for child in self.group.iterdir():
            child.unlink()
        self.group.rmdir()
        self.group.parent.rmdir()
        with self.assertRaisesRegex(ValueError, "ancestor cgroup directory is missing"):
            self.observe()

    def test_missing_cgroup_root_or_missing_cgroup_v2_marker_is_unknown(self):
        with self.assertRaises((OSError, ValueError)):
            self.observe(root=Path(self.temp.name) / "missing")
        marker = self.root / "cgroup.controllers"
        marker.unlink()
        with self.assertRaises(ValueError):
            self.observe()

    def test_population_change_during_observation_is_not_reported_empty(self):
        original = process_scope._read_file_at
        events_reads = 0

        def changing_events(directory_fd, name):
            nonlocal events_reads
            if name == "cgroup.events":
                events_reads += 1
                if events_reads == 1:
                    return "populated 0\nfrozen 0\n"
                return "populated 1\nfrozen 0\n"
            return original(directory_fd, name)

        with mock.patch.object(process_scope, "_read_file_at", side_effect=changing_events):
            with self.assertRaisesRegex(ValueError, "changed during observation"):
                self.observe()

    def test_generic_scope_observer_binds_the_final_component_to_exact_unit(self):
        result = process_scope.inspect_cgroup_v2_scope(
            CONTROL_GROUP, SERVICE_UNIT, cgroup_root=self.root
        )
        self.assertTrue(result["empty"])
        self.assertFalse(result["removed"])
        with self.assertRaisesRegex(ValueError, "expected systemd unit"):
            process_scope.inspect_cgroup_v2_scope(
                CONTROL_GROUP, "other.service", cgroup_root=self.root
            )

    def test_generic_scope_observer_requires_explicit_permission_for_missing_final_cgroup(self):
        for child in self.group.iterdir():
            child.unlink()
        self.group.rmdir()
        with self.assertRaisesRegex(ValueError, "exact cgroup directory is missing"):
            process_scope.inspect_cgroup_v2_scope(
                CONTROL_GROUP, SERVICE_UNIT, cgroup_root=self.root
            )
        result = process_scope.inspect_cgroup_v2_scope(
            CONTROL_GROUP, SERVICE_UNIT, cgroup_root=self.root, allow_missing=True
        )
        self.assertTrue(result["empty"])
        self.assertTrue(result["removed"])

    def test_generic_scope_observer_never_accepts_a_missing_ancestor(self):
        for child in self.group.iterdir():
            child.unlink()
        self.group.rmdir()
        self.group.parent.rmdir()
        with self.assertRaisesRegex(ValueError, "ancestor cgroup directory is missing"):
            process_scope.inspect_cgroup_v2_scope(
                CONTROL_GROUP, SERVICE_UNIT, cgroup_root=self.root, allow_missing=True
            )

    def test_observer_opens_only_read_only_descriptors(self):
        original_open = os.open
        flags_seen = []

        def tracked_open(path, flags, *args, **kwargs):
            flags_seen.append(flags)
            return original_open(path, flags, *args, **kwargs)

        with mock.patch.object(process_scope.os, "open", side_effect=tracked_open):
            self.observe()
        forbidden = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC
        self.assertTrue(flags_seen)
        self.assertFalse(any(flags & forbidden for flags in flags_seen))


if __name__ == "__main__":
    unittest.main()
