"""Cross-platform regression cases for the offline project controller."""
import copy
import unittest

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
