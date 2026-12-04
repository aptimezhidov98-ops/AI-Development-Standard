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
        self._assert_red_green("architecture-project", ["domain/order.py"])


if __name__ == "__main__":
    unittest.main()
