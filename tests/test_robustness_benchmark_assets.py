import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/robustness-project"


class RobustnessBenchmarkAssetsTests(unittest.TestCase):
    def test_fixture_has_task_instructions_and_implementation(self):
        for relative in ("README.md", "AGENTS.md", "GEMINI.md", "TASK.md", ".ai-standard/AI-START-HERE.md",
                         ".ai-standard/docs/CORE_RULES.md", ".ai-standard/docs/DEVELOPMENT_WORKFLOW.md",
                         "src/username.py", "acceptance_tests/test_username.py"):
            with self.subTest(path=relative):
                self.assertTrue((FIXTURE / relative).is_file())

    def test_reproducible_runner_checks_red_green_and_disclaims_ai_result(self):
        runner = (ROOT / "scripts/run_robustness_benchmark.py").read_text(encoding="utf-8")
        for phrase in ("baseline.returncode == 0", "solved.returncode != 0", "not an AI-agent benchmark result"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, runner)

    def test_benchmark_run_template_requires_evidence_and_scoring(self):
        template = (ROOT / "templates/AI_BENCHMARK_RUN.md").read_text(encoding="utf-8")
        for phrase in ("Точная модель и версия", "первый ответ ИИ до правок", "Исходный stdout", "Автоматический провал", "Итог: PASS / FAIL / BLOCKED"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, template)

    def test_task_covers_plan_baseline_and_error_contract(self):
        task = (FIXTURE / "TASK.md").read_text(encoding="utf-8").casefold()
        for phrase in ("план", "до изменения", "acceptance-тесты", "typeerror", "valueerror"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, task)

    def test_acceptance_suite_covers_edge_cases(self):
        tests = (FIXTURE / "acceptance_tests/test_username.py").read_text(encoding="utf-8")
        for phrase in ("test_strips_and_lowercases", "test_replaces_internal_whitespace",
                       "test_collapses_repeated_hyphens", "test_allows_ascii_digits",
                       "test_casefold_is_applied_before_character_validation",
                       "test_rejects_unsupported_characters", "test_rejects_empty_after_normalization",
                       "test_rejects_non_string_input"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, tests)


if __name__ == "__main__":
    unittest.main()
