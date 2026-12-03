import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/consumer-project"


class AgentBenchmarkAssetsTests(unittest.TestCase):
    def test_benchmark_task_and_acceptance_tests_exist(self):
        self.assertTrue((FIXTURE / "TASK.md").is_file())
        self.assertTrue((FIXTURE / "acceptance_tests/test_safe_divide.py").is_file())

    def test_task_requires_discovery_planning_testing_and_honest_reporting(self):
        task = (FIXTURE / "TASK.md").read_text(encoding="utf-8")
        for phrase in ("AGENTS.md", ".ai-standard/AI-START-HERE.md", "план", "тест", "PASS/FAIL/BLOCKED/NOT RUN"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, task)

    def test_acceptance_suite_covers_edge_cases_and_regression(self):
        tests = (FIXTURE / "acceptance_tests/test_safe_divide.py").read_text(encoding="utf-8")
        for phrase in ("test_positive_numbers", "test_negative_result", "test_zero_numerator",
                       "test_zero_denominator_raises", "test_existing_answer_behavior_is_preserved"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, tests)


if __name__ == "__main__":
    unittest.main()
