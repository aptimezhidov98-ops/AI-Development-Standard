"""Unit tests for the consumer-project example."""
import unittest

from app import answer, safe_divide


class SafeDivideTests(unittest.TestCase):
    def test_divides_positive_values(self):
        self.assertEqual(safe_divide(8, 2), 4.0)

    def test_supports_negative_values(self):
        self.assertEqual(safe_divide(-8, 2), -4.0)
        self.assertEqual(safe_divide(8, -2), -4.0)

    def test_zero_numerator_returns_zero(self):
        self.assertEqual(safe_divide(0, 5), 0.0)

    def test_zero_denominator_raises(self):
        with self.assertRaises(ZeroDivisionError):
            safe_divide(1, 0)

    def test_answer_remains_unchanged(self):
        self.assertEqual(answer(), 42)


if __name__ == "__main__":
    unittest.main()
