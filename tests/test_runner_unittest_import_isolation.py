"""Regression coverage for trusted unittest bootstrap in generic profiles."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "scripts" / "agent_benchmark_generic.py"


class TrustedUnittestImportIsolationTests(unittest.TestCase):
    def test_workspace_unittest_module_cannot_replace_runner_unittest(self):
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            source = workspace / "src"
            acceptance = workspace / "acceptance_tests"
            source.mkdir()
            acceptance.mkdir()

            marker = workspace / "untrusted-unittest-imported.txt"
            (source / "unittest.py").write_text(
                "from pathlib import Path\\n"
                + f"Path({str(marker)!r}).write_text('loaded')\\n",
                encoding="utf-8",
            )
            (source / "candidate.py").write_text("VALUE = 42\\n", encoding="utf-8")
            (acceptance / "test_candidate.py").write_text(
                "import unittest\\n"
                "from candidate import VALUE\\n"
                "class CandidateTests(unittest.TestCase):\\n"
                "    def test_candidate_value(self):\\n"
                "        self.assertEqual(VALUE, 42)\\n",
                encoding="utf-8",
            )

            environment = os.environ.copy()
            environment["PYTHONPATH"] = str(source)
            result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-S",
                    str(RUNNER),
                    "run-tests",
                    "--workspace",
                    str(workspace),
                ],
                cwd=workspace,
                env=environment,
                text=True,
                capture_output=True,
                check=False,
                timeout=15,
            )

            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Ran 1 test", result.stderr + result.stdout)
            self.assertFalse(
                marker.exists(),
                "workspace unittest.py was imported instead of the trusted stdlib module",
            )


if __name__ == "__main__":
    unittest.main()
