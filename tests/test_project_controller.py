"""Cross-platform regression cases for the offline project controller."""
import copy
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import project_controller as pc


HEAD = "a" * 40
REPO = "example/project"
POLICY = {"budget": 3, "models": [
    {"name": "small", "level": "light", "cost": 1, "available": True},
    {"name": "large", "level": "strict", "cost": 3, "available": True},
]}


def task(*files, event="pull_request"):
    return {"repository": REPO, "head": HEAD, "event": event, "files": list(files),
            "runs": [], "checks": []}


def run(number=1, **overrides):
    data = dict(id=number, head_sha=HEAD, path=pc.CI, event="pull_request",
                status="completed", conclusion="success", repository={"full_name": REPO})
    return dict(data, **overrides)


class ControllerTests(unittest.TestCase):
    def test_docs_require_ci_and_select_cheapest_available(self):
        item = task("README.md")
        self.assertEqual(pc.plan(item, POLICY)["next"], "wait:ci")
        item["runs"] = [run()]
        result = pc.plan(item, POLICY)
        self.assertEqual(result["next"], "human_review")
        self.assertEqual(result["model"], "small")

    def test_mixed_and_sensitive_changes_never_downgrade(self):
        for path in ("scripts/recovery_freeze_snapshot.py", ".github/workflows/test.yml",
                     "scripts/ext4_workspace_helper.py", "scripts/workspace_helper.py",
                     "scripts/watchdog_expiry.py", "scripts/normal_finalization_coordinator.py"):
            item = task("README.md", path)
            item["runs"] = [run()]
            result = pc.plan(item, POLICY)
            self.assertEqual(result["mode"], "strict")
            self.assertEqual(result["model"], "large")
            self.assertNotEqual(result["next"], "complete")

    def test_no_model_or_budget_is_not_permission_to_downgrade(self):
        item = task("scripts/workspace_helper.py")
        for policy in (dict(POLICY, budget=1), {"budget": 0, "models": []}):
            self.assertIsNone(pc.plan(item, policy)["model"])
        policy = copy.deepcopy(POLICY)
        policy["models"][1]["available"] = False
        self.assertIsNone(pc.plan(item, policy)["model"])

    def test_stale_cross_repo_wrong_event_and_unrelated_runs_do_not_count(self):
        item = task("README.md")
        item["runs"] = [run(1, head_sha="b"*40), run(2, event="push"),
                        run(3, repository={"full_name": "other/repo"}), run(4, path="fake")]
        self.assertEqual(pc.plan(item, POLICY)["next"], "wait:ci")

    def test_newest_attempt_wins_and_cancel_is_not_pass(self):
        item = task("src/app.py")
        item["runs"] = [run(2, status="in_progress", conclusion=None), run(1)]
        self.assertEqual(pc.plan(item, POLICY)["next"], "wait:ci")
        item["runs"] = [run(1), run(2, conclusion="cancelled")]
        self.assertEqual(pc.plan(item, POLICY)["next"], "inspect:ci")

    def test_gate_e_separate_from_main_ci(self):
        item = task("scripts/recovery_freeze_snapshot.py", event="push")
        item["runs"] = [run(1, event="push", head_branch="main")]
        self.assertEqual(pc.plan(item, POLICY)["next"], "request_gate_e_approval")
        item["runs"].append(run(2, path=pc.GATE, event="workflow_dispatch",
                                head_branch="main", conclusion="failure"))
        self.assertEqual(pc.plan(item, POLICY)["next"], "inspect:gate_e")
        item["runs"][1]["conclusion"] = "success"
        self.assertEqual(pc.plan(item, POLICY)["next"], "human_review")
        item["runs"][0]["head_branch"] = "feature"
        self.assertEqual(pc.plan(item, POLICY)["next"], "wait:ci")

    def test_android_needs_build_and_tests_for_same_head(self):
        item = task("app/src/main/AndroidManifest.xml")
        item["runs"] = [run()]
        self.assertEqual(pc.plan(item, POLICY)["next"], "wait:android_build")
        item["checks"] = [dict(repository=REPO, name="android_build", head_sha=HEAD, conclusion="success")]
        self.assertEqual(pc.plan(item, POLICY)["next"], "wait:android_tests")
        item["checks"].append(dict(repository=REPO, name="android_tests", head_sha="c"*40, conclusion="success"))
        self.assertEqual(pc.plan(item, POLICY)["next"], "wait:android_tests")

    def test_android_check_lifecycle_preserves_conclusion_only_inputs(self):
        for status_fields, expected_state, expected_next in (
            ({"status": "in_progress", "conclusion": None}, "pending", "wait"),
            ({"status": "queued", "conclusion": None}, "pending", "wait"),
            ({"conclusion": None}, "pending", "wait"),
            ({"status": "in_progress", "conclusion": "success"}, "pending", "wait"),
            ({"status": "completed", "conclusion": "cancelled"}, "failed", "inspect"),
            ({"status": "completed", "conclusion": None}, "failed", "inspect"),
            ({"status": "completed", "conclusion": "success"}, "success", None),
            ({"conclusion": "success"}, "success", None),
            ({"conclusion": "failure"}, "failed", "inspect"),
        ):
            for name in ("android_build", "android_tests"):
                with self.subTest(name=name, fields=status_fields):
                    item = task("app/src/main/AndroidManifest.xml")
                    item["runs"] = [run()]
                    item["checks"] = [
                        dict(repository=REPO, head_sha=HEAD, name=check_name,
                             **(status_fields if name == check_name else {"conclusion": "success"}))
                        for check_name in ("android_build", "android_tests")
                    ]
                    result = pc.plan(item, POLICY)
                    self.assertEqual(result["checks"][name], expected_state)
                    action = f"{expected_next}:{name}" if expected_next else "human_review"
                    self.assertEqual(result["next"], action)

    def test_invalid_inputs_are_rejected(self):
        for change in ({"head": "abc"}, {"files": []}, {"files": ["../readme.md"]},
                       {"event": "merge"}, {"files": ["docs\\x.md"]}):
            with self.assertRaises(ValueError):
                pc.plan(dict(task("README.md"), **change), POLICY)
        with self.assertRaises(ValueError):
            pc.plan(task("README.md"), dict(POLICY, budget=True))

    def test_explicit_strict_profile_is_a_floor(self):
        item = dict(task("README.md"), minimum="strict")
        self.assertEqual(pc.plan(item, POLICY)["model"], "large")
        self.assertEqual(pc.plan(task("src/app.py"), POLICY)["mode"], "standard")


class CodexRunTests(unittest.TestCase):
    def test_selects_and_passes_model_and_effort_to_codex(self):
        for path, model, effort in (
            ("docs/notes.md", "gpt-6.2-sol", "low"),
            ("src/app.py", "gpt-6.2-sol", "medium"),
            (".github/workflows/test.yml", "gpt-6.3-astra", "high"),
        ):
            with self.subTest(path=path), patch.object(pc.subprocess, "run") as process:
                process.return_value = subprocess.CompletedProcess([], 0, stdout="Analysis complete\n")
                item = task(path)
                item["runs"] = [run(conclusion="failure", unexpected="private metadata")]
                result = pc.run_codex({"task": item, "prompt": "--analyse $(do-not-expand)"})

                command = process.call_args.args[0]
                options = process.call_args.kwargs
                self.assertEqual(command[:4], ["codex", "-a", "never", "exec"])
                self.assertIn("--ignore-user-config", command)
                self.assertIn("--ephemeral", command)
                self.assertEqual(command[command.index("--sandbox") + 1], "read-only")
                self.assertEqual(command[command.index("--model") + 1], model)
                self.assertIn(f'model_reasoning_effort="{effort}"', command)
                for feature in ("hooks", "plugins", "shell_tool", "unified_exec"):
                    self.assertIn(("--disable", feature), zip(command, command[1:]))
                self.assertEqual(command[-1], "-")
                self.assertNotEqual(Path(options["cwd"]), Path.cwd())
                self.assertFalse(Path(options["cwd"]).exists())
                self.assertIn("--analyse $(do-not-expand)", options["input"])
                self.assertIn("inspect:ci", options["input"])
                self.assertNotIn("private metadata", options["input"])
                self.assertEqual(result["checks"], {"ci": "failed"})
                self.assertEqual(result["codex"], {"effort": effort, "response": "Analysis complete"})

    def test_run_command_returns_json(self):
        data = {"task": task("src/app.py"), "prompt": "Summarize"}
        with TemporaryDirectory() as workdir:
            path = Path(workdir) / "task.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            output = io.StringIO()
            with (patch.object(sys, "argv", ["project_controller.py", "run", str(path)]),
                  patch.object(pc.subprocess, "run") as process, redirect_stdout(output)):
                process.return_value = subprocess.CompletedProcess([], 0, stdout="Analysis complete")
                self.assertEqual(pc.main(), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["model"], "gpt-6.2-sol")
        self.assertEqual(result["codex"], {"effort": "medium", "response": "Analysis complete"})

    def test_invalid_or_unroutable_inputs_do_not_launch_codex(self):
        item = task("scripts/workspace_helper.py")
        with patch.object(pc.subprocess, "run") as process:
            for data in (
                {"task": item, "prompt": " "},
                {"task": item, "prompt": "Summarize", "policy": dict(POLICY, budget=1)},
                {"task": task("README.md"), "prompt": "Summarize", "policy": {
                    "budget": 1, "models": [
                        {"name": "--oss", "level": "light", "cost": 1, "available": True},
                    ],
                }},
            ):
                with self.subTest(data=data), self.assertRaises(ValueError):
                    pc.run_codex(data)
            process.assert_not_called()

    def test_process_failures_return_no_model_answer(self):
        data = {"task": task("README.md"), "prompt": "Summarize"}
        cases = (
            (subprocess.CompletedProcess([], 5, stdout="partial"), "exit code 5"),
            (subprocess.CompletedProcess([], 0, stdout=" "), "empty response"),
            (subprocess.TimeoutExpired([], 1), "timed out"),
            (FileNotFoundError(), "Codex CLI not found"),
        )
        for outcome, message in cases:
            with self.subTest(message=message), patch.object(pc.subprocess, "run") as process:
                if isinstance(outcome, Exception):
                    process.side_effect = outcome
                else:
                    process.return_value = outcome
                with self.assertRaisesRegex(ValueError, message):
                    pc.run_codex(data)
                process.assert_called_once()


class GitHubResponseTests(unittest.TestCase):
    def test_paginated_response_does_not_reach_json_decoding(self):
        with patch("scripts.project_controller_github.urlopen") as urlopen:
            response = urlopen.return_value.__enter__.return_value
            response.headers = {"Link": '<https://api.github.com/next>; rel="next"'}
            with self.assertRaisesRegex(ValueError, "complete GitHub page"):
                pc.read_public("commits/main")
            response.read.assert_not_called()


class LiveMainTests(unittest.TestCase):
    def setUp(self):
        self.commit = {"sha": HEAD, "files": [
            {"filename": "NOTES.md", "previous_filename": "scripts/workspace_helper.py"}
        ]}
        self.runs = {"total_count": 1, "workflow_runs": [
            run(1, repository={"full_name": pc.REPO}, event="push", head_branch="main")
        ]}

    def test_rename_cannot_hide_sensitive_path(self):
        from unittest.mock import Mock
        read = Mock(side_effect=[self.commit, self.runs, self.commit])
        self.assertEqual(pc.live_main(read)["next"], "request_gate_e_approval")
        self.assertIn(HEAD, read.call_args_list[1].args[0])

    def test_moving_head_or_truncated_results_block(self):
        from unittest.mock import Mock
        with self.assertRaises(ValueError):
            pc.live_main(Mock(side_effect=[self.commit, self.runs, {"sha": "b"*40}]))
        with self.assertRaises(ValueError):
            pc.live_main(Mock(side_effect=[self.commit, dict(self.runs, total_count=2),
                                           self.commit]))


class ComparisonTests(unittest.TestCase):
    def rows(self):
        row = dict(task="T1", base=HEAD, model="m", trial=1, passed=True,
                   seconds=30, tokens=50, interventions=1, regressions=0, defects=1)
        return [dict(row, arm="baseline"), dict(row, arm="standard", seconds=24,
                                               passed=False, tokens=44, defects=2)]

    def test_paired_differences_include_failures(self):
        result = pc.compare(self.rows())
        self.assertEqual(result["pairs"], 1)
        self.assertEqual(result["delta"]["seconds"], -6)
        self.assertEqual(result["delta"]["passed"], -1)
        self.assertEqual(result["delta"]["defects"], 1)

    def test_missing_duplicate_unmatched_and_invalid_metrics_rejected(self):
        a, b = self.rows()
        for rows in ([], [a], [a, a, b], [a, dict(b, model="other")],
                     [a, dict(b, base="d"*40)], [a, dict(b, tokens=-1)],
                     [a, dict(b, seconds=float("nan"))], [a, dict(b, passed=1)]):
            with self.assertRaises(ValueError):
                pc.compare(rows)


class LivePullRequestTests(unittest.TestCase):
    def setUp(self):
        self.pr = {
            "number": 33, "state": "open", "draft": True, "changed_files": 1,
            "head": {"sha": HEAD, "ref": "feature"},
            "base": {"sha": "b" * 40, "ref": "main"},
        }
        self.files = [{"filename": "notes.md", "previous_filename": "scripts/workspace_helper.py"}]
        self.run = run(repository={"full_name": pc.REPO},
                       pull_requests=[{"number": 33, "head": {"sha": HEAD}}])

    def read(self, *runs, current=None):
        from unittest.mock import Mock
        page = {"workflow_runs": list(runs), "total_count": len(runs)}
        return Mock(side_effect=[self.pr, self.files, page, current or self.pr])

    def test_pr_command_reports_latest_attempt_without_codex(self):
        retry = dict(self.run, run_attempt=2, conclusion="failure")
        read = self.read(self.run, retry, dict(self.run, id=3, pull_requests=[]))
        output = io.StringIO()
        with (patch.object(sys, "argv", ["project_controller.py", "pr", "33"]),
              patch.object(pc, "read_public", read), patch.object(pc.subprocess, "run") as process,
              redirect_stdout(output)):
            self.assertEqual(pc.main(), 0)
        process.assert_not_called()
        result = json.loads(output.getvalue())
        self.assertEqual(result["next"], "inspect:ci")
        self.assertEqual(result["run_id"], 1)
        self.assertEqual(result["attempt"], 2)
        self.assertTrue(result["requires_gate_e_on_main"])
        self.assertEqual(read.call_args_list[0].args[0], "pulls/33")
        self.assertIn(HEAD, read.call_args_list[2].args[0])

    def test_unrelated_run_cannot_confirm_ci(self):
        other = dict(self.run, pull_requests=[{"number": 34, "head": {"sha": HEAD}}])
        result = pc.live_pr(33, self.read(other, dict(self.run, id=2, head_sha="c" * 40)))
        self.assertIsNone(result["run_id"])
        self.assertEqual(result["next"], "wait:ci")

    def test_moving_head_base_or_incomplete_files_stop_the_report(self):
        for field in ("head", "base"):
            current = copy.deepcopy(self.pr)
            current[field]["sha"] = "c" * 40
            with self.assertRaises(ValueError):
                pc.live_pr(33, self.read(self.run, current=current))
        self.pr["changed_files"] = 2
        with self.assertRaises(ValueError):
            pc.live_pr(33, self.read(self.run))

    def test_wait_emits_one_report_and_reads_files_once(self):
        missing = {"workflow_runs": [], "total_count": 0}
        pending = {"workflow_runs": [dict(self.run, status="queued")], "total_count": 1}
        done = {"workflow_runs": [dict(self.run, run_attempt=2)], "total_count": 1}
        replies = [self.pr, self.files, missing, self.pr, pending, self.pr, done, self.pr]
        output = io.StringIO()
        argv = ["controller", "pr", "33", "--wait", "120", "--head", HEAD]
        with (patch.object(sys, "argv", argv), redirect_stdout(output),
              patch.object(pc, "read_public", side_effect=replies) as read,
              patch.object(pc.time, "sleep") as sleep, patch.object(pc.subprocess, "run") as process):
            self.assertEqual(pc.main(), 0)
        process.assert_not_called()
        self.assertEqual(read.call_count, 8)
        self.assertEqual(sleep.call_count, 2)
        result = json.loads(output.getvalue())
        self.assertEqual(result["attempt"], 2)
        self.assertEqual(result["checks"]["ci"], "success")

    def test_wait_stops_on_mismatched_head_and_on_changes_between_polls(self):
        from unittest.mock import Mock
        read = Mock(return_value=self.pr)
        with self.assertRaisesRegex(ValueError, "expected HEAD"):
            pc.live_pr(33, read, wait=120, expected_head="b" * 40)
        read.assert_called_once()
        changed = dict(self.pr, head={"ref": "feature", "sha": "c" * 40})
        pages = [self.pr, self.files, {"workflow_runs": [], "total_count": 0}, self.pr,
                 {"workflow_runs": [self.run], "total_count": 1}, changed]
        with patch.object(pc.time, "sleep"), self.assertRaisesRegex(ValueError, "stable PR"):
            pc.live_pr(33, Mock(side_effect=pages), wait=120)

    def test_wait_never_starts_another_poll_at_deadline(self):
        read = self.read(dict(self.run, status="queued"))
        with (patch.object(pc.time, "monotonic", side_effect=[100, 100, 109, 110]),
              patch.object(pc.time, "sleep") as sleep):
            result = pc.live_pr(33, read, wait=10)
        self.assertEqual(result["checks"]["ci"], "pending")
        self.assertEqual(read.call_count, 4)
        sleep.assert_called_once_with(1)

    def test_wait_expires_while_loading_pr_metadata(self):
        from unittest.mock import Mock
        read = Mock(side_effect=[self.pr, self.files])
        with patch.object(pc.time, "monotonic", side_effect=[100, 110]):
            result = pc.live_pr(33, read, wait=10)
        self.assertEqual(result["checks"]["ci"], "missing")
        self.assertEqual(read.call_count, 2)

    def test_wait_exit_codes_for_failure_and_timeout(self):
        argv = ["controller", "pr", "33", "--wait", "10"]
        for read, code, state in ((self.read(dict(self.run, conclusion="failure")), 3, "failed"),
                                  (self.read(), 4, "missing")):
            output = io.StringIO()
            with (patch.object(sys, "argv", argv), redirect_stdout(output),
                  patch.object(pc, "read_public", read),
                  patch.object(pc.time, "monotonic", side_effect=[0, 1, 11])):
                self.assertEqual(pc.main(), code)
            self.assertEqual(json.loads(output.getvalue())["checks"]["ci"], state)


class CiLogTests(unittest.TestCase):
    def test_extracts_unique_errors_from_actions_and_cli_logs(self):
        data = (
            b"Compile\tBuild\t2026-12-17T10:00:00Z normal output\n"
            b"Compile\tBuild\t2026-12-17T10:00:01Z \x1b[31m##[error]compile failed\x1b[0m\n"
            b"Compile\tBuild\t2026-12-17T10:00:02Z ##[error]compile failed\n"
            b"Warning: previous job failed to upload its cache\n"
            b"Run tests\tTest\t2026-12-17T10:00:03Z E   AssertionError: wrong value\n"
            b"tests.c:5:4: error: invalid type\n"
            b"RuntimeError: build tool failed\n"
        )
        result = pc.summarize_ci_log(io.BytesIO(data))
        self.assertEqual(result["errors"], [
            "Compile > Build | ##[error]compile failed",
            "Run tests > Test | E   AssertionError: wrong value",
            "tests.c:5:4: error: invalid type",
            "RuntimeError: build tool failed",
        ])
        self.assertFalse(result["truncated"])

    def test_deduplicates_visible_messages_after_truncation(self):
        prefix = "Error: " + "x" * 390
        lines = [prefix + "a" * 10, prefix + "b" * 10, "Error: another failure"]
        result = pc.extract_ci_errors("\n".join(lines).encode())
        self.assertEqual(result["errors"], [prefix + "...", lines[-1]])
        self.assertTrue(result["truncated"])

    def test_bounds_and_empty_log(self):
        self.assertEqual(pc.summarize_ci_log(io.BytesIO(b"build started\n")),
                         {"errors": [], "truncated": False})
        lines = [f"Error: {i} " + "x" * 800 for i in range(25)]
        result = pc.summarize_ci_log(io.BytesIO("\n".join(lines).encode()))
        self.assertEqual(len(result["errors"]), 20)
        self.assertLessEqual(max(map(len, result["errors"])), 400)
        self.assertTrue(result["truncated"])
        with self.assertRaisesRegex(ValueError, "8 MiB"):
            pc.summarize_ci_log(io.BytesIO(b"a" * (8 * 1024 * 1024 + 1)))

    def test_logs_cli_reads_file_and_emits_only_json(self):
        with TemporaryDirectory() as workdir:
            path = Path(workdir) / "job.txt"
            path.write_bytes(b"##[error]test failed\n")
            output = io.StringIO()
            with (patch.object(sys, "argv", ["controller", "logs", str(path)]),
                  patch.object(pc.subprocess, "run") as process, redirect_stdout(output)):
                self.assertEqual(pc.main(), 0)
        process.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())["errors"], ["##[error]test failed"])

    def test_log_cache_reuses_only_same_run_attempt_head_and_bytes(self):
        log = b"##[error]compile failed\n"
        with TemporaryDirectory() as workdir:
            cache = Path(workdir) / "cache"
            key = (HEAD, 42, 1)
            first = pc.summarize_ci_log(io.BytesIO(log), cache=cache, identity=key)
            self.assertFalse(first["cache_hit"])
            with patch.object(pc, "extract_ci_errors", wraps=pc.extract_ci_errors) as extract:
                repeat = pc.summarize_ci_log(io.BytesIO(log), cache=cache, identity=key)
                extract.assert_not_called()
            self.assertEqual(repeat, dict(first, cache_hit=True))
            for variant, data in (
                (("b" * 40, 42, 1), log), ((HEAD, 43, 1), log), ((HEAD, 42, 2), log),
                (key, b"##[error]different failure\n"),
            ):
                with self.subTest(variant=variant, data=data):
                    result = pc.summarize_ci_log(io.BytesIO(data), cache=cache, identity=variant)
                    self.assertFalse(result["cache_hit"])

    def test_log_cache_recovers_from_invalid_entry_via_cli(self):
        with TemporaryDirectory() as workdir:
            root = Path(workdir)
            path = root / "job.txt"
            path.write_bytes(b"##[error]test failed\n")
            cache = root / "cache"
            argv = ["controller", "logs", str(path), "--cache", str(cache),
                    "--head", HEAD, "--run-id", "42", "--attempt", "1"]
            for index, hit in enumerate((False, False, True)):
                output = io.StringIO()
                with patch.object(sys, "argv", argv), redirect_stdout(output):
                    self.assertEqual(pc.main(), 0)
                self.assertEqual(json.loads(output.getvalue())["cache_hit"], hit)
                if index == 0:
                    entry, = cache.iterdir()
                    entry.write_text("{", encoding="utf-8")
            self.assertEqual(list(cache.iterdir()), [entry])
