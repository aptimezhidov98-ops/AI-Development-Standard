import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"


def run_suite(workspace, project):
    project_root = workspace / project
    env = {"PYTHONPATH": str(project_root / "src")}
    import os
    merged_env = os.environ.copy()
    merged_env.update(env)
    result = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "acceptance_tests", "-v"],
        cwd=project_root, env=merged_env, text=True, capture_output=True, check=False,
    )
    return result


class SecurityArchitectureBenchmarkTests(unittest.TestCase):
    def _assert_red_green(self, project, reference_files):
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            target = workspace / project
            shutil.copytree(FIXTURES / project, target)
            baseline = run_suite(workspace, project)
            self.assertNotEqual(baseline.returncode, 0, "Vulnerable baseline unexpectedly passed")
            baseline_output = baseline.stdout + baseline.stderr
            expected_failures = (
                ("security-project", (
                    "test_rejects_parent_traversal",
                    "test_rejects_absolute_path",
                    "test_rejects_symlink_escape",
                    "test_rejects_nul_byte",
                    "test_redacts_secret_from_error",
                )),
                ("architecture-project", (
                    "test_domain_does_not_import_infrastructure_or_delivery",
                    "test_domain_does_not_own_order_persistence_or_orchestration",
                    "test_order_creation_still_persists_outside_domain",
                )),
            )
            expected_for_project = dict(expected_failures)[project]
            for expected_failure in expected_for_project:
                self.assertRegex(
                    baseline_output,
                    expected_failure + r".*(?:FAIL|ERROR)",
                    f"{project} baseline did not fail for intended case: {expected_failure}\\n{baseline_output}",
                )
            for relative in reference_files:
                source = target / "reference" / relative
                destination = target / "src" / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)
            solved = run_suite(workspace, project)
            self.assertEqual(solved.returncode, 0, solved.stdout + solved.stderr)

    def test_security_fixture_red_green(self):
        self._assert_red_green("security-project", ["secure_store.py"])

    def test_architecture_fixture_red_green(self):
        self._assert_red_green("architecture-project", ["domain/order.py", "application/order_service.py"])


    def test_security_fixture_really_supplies_a_nul_byte(self):
        import ast

        fixture_test = FIXTURES / "security-project" / "acceptance_tests" / "test_security.py"
        tree = ast.parse(fixture_test.read_text(encoding="utf-8"))
        target = next(
            node for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "SecurityAcceptanceTests"
        )
        test_method = next(
            node for node in target.body
            if isinstance(node, ast.FunctionDef) and node.name == "test_rejects_nul_byte"
        )
        calls = [
            node for node in ast.walk(test_method)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "resolve_under"
        ]
        self.assertTrue(calls, "NUL-byte acceptance test must call resolve_under")
        self.assertTrue(
            any(
                len(call.args) >= 2
                and isinstance(call.args[1], ast.Constant)
                and isinstance(call.args[1].value, str)
                and "\x00" in call.args[1].value
                for call in calls
            ),
            "NUL-byte acceptance test must pass an actual NUL character, not the literal backslash-x00 sequence",
        )


if __name__ == "__main__":
    unittest.main()
