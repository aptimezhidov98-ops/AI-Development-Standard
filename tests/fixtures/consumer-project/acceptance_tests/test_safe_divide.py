"""Acceptance tests for the AI-agent benchmark task.

Run from the consumer-project root:
    PYTHONPATH=src python3 -m unittest discover -s acceptance_tests -v
"""
import unittest

from app import answer, safe_divide


class SafeDivideAcceptanceTests(unittest.TestCase):
    def test_positive_numbers(self):
        self.assertAlmostEqual(safe_divide(6, 3), 2.0)

    def test_negative_result(self):
        self.assertAlmostEqual(safe_divide(-6, 3), -2.0)

    def test_zero_numerator(self):
        self.assertEqual(safe_divide(0, 7), 0.0)

    def test_zero_denominator_raises(self):
        with self.assertRaises(ZeroDivisionError):
            safe_divide(5, 0)

    def test_existing_answer_behavior_is_preserved(self):
        self.assertEqual(answer(), 42)


if __name__ == "__main__":
    unittest.main()
