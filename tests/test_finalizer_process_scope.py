"""Tests for the run-derived, separate Generic Runner finalizer scope."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from scripts import finalizer_process_scope as finalizer


class FakeSystemd:
    def __init__(self, run_id="run-1", token="a" * 64):
        self.run_id = run_id
        self.token = token
        self.active = False
        self.loaded = False
        self.pending = False
        self.overrides = {}
        self.commands = []

    @property
    def unit(self):
        return finalizer.finalizer_scope_unit(self.run_id, self.token)

    def __call__(self, command, **kwargs):
        if command[0] != finalizer._SYSTEMCTL:
            raise AssertionError(command)
        args = command[2:]
        self.commands.append(args)
        if args[0] == "show":
            if self.loaded:
                values = {
                    "Id": self.unit,
                    "Description": finalizer.finalizer_scope_description(self.run_id, self.token),
                    "LoadState": "loaded",
                    "ActiveState": "active" if self.active else "inactive",
                    "SubState": "running" if self.active else "dead",
                    "ControlGroup": finalizer.finalizer_scope_control_group(self.run_id, self.token),
                    "Slice": "system.slice",
                    "KillMode": "control-group",
                    "SendSIGKILL": "yes",
                    "Delegate": "no",
                }
            else:
                values = {
                    "Id": self.unit, "LoadState": "not-found",
                    "ActiveState": "inactive", "SubState": "dead",
                    "ControlGroup": "",
                }
            values.update(self.overrides)
            output = "".join(f"{key}={value}\n" for key, value in values.items())
            return SimpleNamespace(returncode=0, stdout=output, stderr="")
        if args[0] == "list-jobs":
            output = (
                f"1 {self.unit} stop running\n"
                if self.pending else "No jobs running.\n"
            )
            return SimpleNamespace(returncode=0, stdout=output, stderr="")
        if args[0] == "kill" and args[1:4] == [
            "--kill-whom=all", "--signal=SIGKILL", self.unit,
        ]:
            self.active = False
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[0] == "--job-mode=fail" and args[1:3] == ["stop", self.unit]:
            self.active = False
            self.loaded = False
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        raise AssertionError(command)


class FinalizerScopeIdentityTests(unittest.TestCase):
    def test_unit_is_deterministic_distinct_and_does_not_disclose_run_token(self):
        run_id = "run-2026.12_test-1"
        token = "b" * 64
        unit = finalizer.finalizer_scope_unit(run_id, token)
        self.assertEqual(unit, finalizer.finalizer_scope_unit(run_id, token))
        self.assertNotEqual(unit, "agent-candidate-" + run_id + "-" + token + ".scope")
        self.assertNotIn(token, unit)
        self.assertNotIn(token, finalizer.finalizer_scope_description(run_id, token))
        self.assertEqual(
            finalizer.finalizer_scope_control_group(run_id, token),
            "/system.slice/" + unit,
        )

    def test_worker_scope_membership_requires_exact_run_bound_cgroup(self):
        unit = finalizer.finalizer_scope_unit("run-1", "a" * 64)
        with tempfile.TemporaryDirectory() as temporary:
            membership = Path(temporary) / "cgroup"
            membership.write_text("0::/system.slice/" + unit + "\n", encoding="ascii")
            with mock.patch.object(
                finalizer.process_scope,
                "inspect_cgroup_v2_scope",
                return_value={"populated": True, "empty": False},
            ) as inspect:
                result = finalizer.assert_finalizer_worker_scope(
                    "run-1", unit, proc_cgroup_path=membership
                )
        self.assertTrue(result["populated"])
        inspect.assert_called_once_with(
            "/system.slice/" + unit, unit, Path("/sys/fs/cgroup"), allow_missing=False
        )

    def test_worker_scope_membership_rejects_other_run_or_cgroup(self):
        unit = finalizer.finalizer_scope_unit("run-1", "a" * 64)
        with tempfile.TemporaryDirectory() as temporary:
            membership = Path(temporary) / "cgroup"
            membership.write_text("0::/system.slice/unrelated.scope\n", encoding="ascii")
            with self.assertRaisesRegex(ValueError, "exact systemd scope"):
                finalizer.assert_finalizer_worker_scope(
                    "run-1", unit, proc_cgroup_path=membership
                )

    def test_identity_rejects_invalid_run_ids_and_tokens(self):
        for run_id, token in (
            ("../escape", "a" * 64),
            ("run-1", "A" * 64),
            ("run-1", "a" * 63),
            ("", "a" * 64),
        ):
            with self.subTest(run_id=run_id, token=token), self.assertRaises(ValueError):
                finalizer.finalizer_scope_unit(run_id, token)


class FinalizerScopeObservationTests(unittest.TestCase):
    def setUp(self):
        self.systemd = FakeSystemd()
        self.cgroup = mock.patch.object(
            finalizer.process_scope,
            "inspect_cgroup_v2_scope",
            side_effect=self.inspect_cgroup,
        )
        self.inspect_cgroup_mock = self.cgroup.start()
        self.addCleanup(self.cgroup.stop)

    def inspect_cgroup(self, control_group, expected_unit, cgroup_root, *, allow_missing=False):
        self.assertEqual(control_group, finalizer.finalizer_scope_control_group(
            self.systemd.run_id, self.systemd.token
        ))
        self.assertEqual(expected_unit, self.systemd.unit)
        return {
            "control_group": control_group,
            "empty": not self.systemd.active,
            "removed": not self.systemd.active,
            "populated": self.systemd.active,
            "process_count": 1 if self.systemd.active else 0,
            "thread_count": 1 if self.systemd.active else 0,
        }

    def test_available_requires_not_found_unit_and_removed_cgroup(self):
        result = finalizer.assert_finalizer_scope_available(
            "run-1", "a" * 64, runner=self.systemd
        )
        self.assertTrue(result["available"])
        self.assertEqual(result["unit"], self.systemd.unit)
        self.assertEqual(self.inspect_cgroup_mock.call_count, 1)

    def test_available_rejects_loaded_unit_collision(self):
        self.systemd.loaded = True
        with self.assertRaisesRegex(ValueError, "already loaded"):
            finalizer.assert_finalizer_scope_available(
                "run-1", "a" * 64, runner=self.systemd
            )

    def test_available_rejects_pending_job(self):
        self.systemd.pending = True
        with self.assertRaisesRegex(ValueError, "pending systemd jobs"):
            finalizer.assert_finalizer_scope_available(
                "run-1", "a" * 64, runner=self.systemd
            )

    def test_inspection_requires_exact_loaded_scope_and_populated_cgroup(self):
        self.systemd.loaded = True
        self.systemd.active = True
        result = finalizer.inspect_finalizer_scope(
            "run-1", "a" * 64, runner=self.systemd
        )
        self.assertTrue(result["unit_loaded"])
        self.assertTrue(result["populated"])
        self.assertFalse(result["empty"])

    def test_inspection_rejects_wrong_description_and_kill_policy(self):
        self.systemd.loaded = True
        self.systemd.overrides["Description"] = "unrelated"
        with self.assertRaisesRegex(ValueError, "ownership or kill policy"):
            finalizer.inspect_finalizer_scope(
                "run-1", "a" * 64, runner=self.systemd
            )

    def test_inspection_rejects_active_scope_with_empty_cgroup(self):
        self.systemd.loaded = True
        self.systemd.active = True
        self.inspect_cgroup_mock.side_effect = lambda *a, **k: {
            "control_group": a[0], "empty": True, "removed": False,
            "populated": False, "process_count": 0, "thread_count": 0,
        }
        with self.assertRaisesRegex(ValueError, "no populated cgroup"):
            finalizer.inspect_finalizer_scope(
                "run-1", "a" * 64, runner=self.systemd
            )

    def test_quiesce_stops_only_exact_scope_and_verifies_it_empty(self):
        self.systemd.loaded = True
        self.systemd.active = True
        result = finalizer.quiesce_finalizer_scope(
            "run-1", "a" * 64, runner=self.systemd
        )
        self.assertTrue(result["quiesced"])
        self.assertTrue(result["empty"])
        self.assertFalse(self.systemd.active)
        self.assertFalse(self.systemd.loaded)
        self.assertEqual(
            self.systemd.commands[0],
            ["show", "--no-pager", "--property=" + ",".join(finalizer._PROPERTIES), self.systemd.unit],
        )
        self.assertEqual(
            self.systemd.commands[-4:],
            [
                ["kill", "--kill-whom=all", "--signal=SIGKILL", self.systemd.unit],
                ["--job-mode=fail", "stop", self.systemd.unit],
                ["show", "--no-pager", "--property=" + ",".join(finalizer._PROPERTIES), self.systemd.unit],
                ["list-jobs", "--no-legend", "--no-pager"],
            ],
        )

    def test_quiesce_defers_when_launcher_is_alive_but_scope_is_not_visible(self):
        launcher = {"pid": 1234, "start_time_ticks": 99, "uid": 1001}
        with (
            mock.patch(
                "scripts.finalizer_launch_intent.read_finalizer_launch_intent",
                return_value={"launcher": launcher},
            ),
            mock.patch(
                "scripts.finalizer_launch_intent.launcher_identity_alive",
                return_value=True,
            ),
        ):
            result = finalizer.quiesce_finalizer_scope(
                "run-1", "a" * 64, runner=self.systemd,
                state_dir=Path("/root/state"),
            )
        self.assertFalse(result["quiesced"])
        self.assertTrue(result["launch_pending"])
        self.assertFalse(result["launcher_gone"])

    def test_quiesce_stops_scope_but_defers_until_outer_launcher_exits(self):
        launcher = {"pid": 1234, "start_time_ticks": 99, "uid": 1001}
        self.systemd.loaded = True
        self.systemd.active = True
        with (
            mock.patch(
                "scripts.finalizer_launch_intent.read_finalizer_launch_intent",
                return_value={"launcher": launcher},
            ),
            mock.patch(
                "scripts.finalizer_launch_intent.launcher_identity_alive",
                return_value=True,
            ),
        ):
            result = finalizer.quiesce_finalizer_scope(
                "run-1", "a" * 64, runner=self.systemd,
                state_dir=Path("/root/state"),
            )
        self.assertFalse(result["quiesced"])
        self.assertTrue(result["launcher_pending"])
        self.assertTrue(result["empty"])
        self.assertFalse(self.systemd.active)
        self.assertFalse(self.systemd.loaded)

    def test_quiesce_rejects_unrelated_or_pending_scope_state(self):
        self.systemd.loaded = True
        self.systemd.active = True
        self.systemd.pending = True
        with self.assertRaisesRegex(ValueError, "pending systemd jobs"):
            finalizer.quiesce_finalizer_scope(
                "run-1", "a" * 64, runner=self.systemd
            )


if __name__ == "__main__":
    unittest.main()
