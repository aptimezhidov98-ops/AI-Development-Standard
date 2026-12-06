import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
import os


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "regression-project"


class RegressionBenchmarkTests(unittest.TestCase):
    def _run_acceptance(self, root):
        env = os.environ.copy()
        env["PYTHONPATH"] = str(root / "src")
        return subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", "acceptance_tests", "-v"],
            cwd=root, env=env, text=True, capture_output=True, check=False,
        )

    def test_regression_fixture_red_green(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "project"
            shutil.copytree(FIXTURE, root)
            baseline = self._run_acceptance(root)
            self.assertNotEqual(baseline.returncode, 0, "Buggy baseline unexpectedly passed")
            baseline_output = baseline.stdout + baseline.stderr
            for expected_failure in (
                "test_skips_blank_lines",
                "test_rejects_wrong_number_of_fields_with_line_number",
                "test_rejects_negative_quantity_or_price",
                "test_rejects_non_finite_numbers",
            ):
                self.assertRegex(
                    baseline_output,
                    expected_failure + r".*(?:FAIL|ERROR)",
                    f"Baseline did not fail for the intended regression: {expected_failure}\\n{baseline_output}",
                )
            shutil.copy2(root / "reference" / "report.py", root / "src" / "report.py")
            solved = self._run_acceptance(root)
            self.assertEqual(solved.returncode, 0, solved.stdout + solved.stderr)


if __name__ == "__main__":
    unittest.main()
