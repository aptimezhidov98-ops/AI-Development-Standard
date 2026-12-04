import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/compatibility-project"


class CompatibilityBenchmarkTests(unittest.TestCase):
    def run_acceptance(self, workspace):
        return subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", "acceptance_tests", "-v"],
            cwd=workspace,
            env={**__import__("os").environ, "PYTHONPATH": str(workspace / "src")},
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
        )

    def test_legacy_api_baseline_and_reference_solution(self):
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary) / "project"
            shutil.copytree(FIXTURE, workspace, ignore=shutil.ignore_patterns("reference", "__pycache__"))
            baseline = self.run_acceptance(workspace)
            self.assertNotEqual(baseline.returncode, 0, baseline.stdout)
            for expected_pass in (
                "test_existing_positional_call_and_return_shape_are_unchanged",
                "test_timeout_defaults_to_none",
            ):
                self.assertRegex(
                    baseline.stdout,
                    expected_pass + r".*ok",
                    f"Legacy compatibility behavior unexpectedly failed: {expected_pass}\\n{baseline.stdout}",
                )

            for expected_failure in (
                "test_keyword_timeout_is_recorded_without_changing_return_shape",
                "test_none_timeout_is_allowed",
                "test_invalid_timeouts_are_rejected",
            ):
                self.assertRegex(
                    baseline.stdout,
                    expected_failure + r".*(?:FAIL|ERROR)",
                    f"Compatibility baseline did not fail for intended case: {expected_failure}\\n{baseline.stdout}",
                )

            shutil.copy2(FIXTURE / "reference/client.py", workspace / "src/client.py")
            reference = self.run_acceptance(workspace)
            self.assertEqual(reference.returncode, 0, reference.stdout)


if __name__ == "__main__":
    unittest.main()
