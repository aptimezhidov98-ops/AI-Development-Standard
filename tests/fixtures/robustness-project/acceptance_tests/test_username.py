"""Acceptance tests for the robustness benchmark.

Run from the fixture root:
    PYTHONPATH=src python3 -m unittest discover -s acceptance_tests -v
"""
import unittest

from username import normalize_username


class NormalizeUsernameAcceptanceTests(unittest.TestCase):
    def test_strips_and_lowercases(self):
        self.assertEqual(normalize_username("  Alice  "), "alice")

    def test_replaces_internal_whitespace_with_single_hyphen(self):
        self.assertEqual(normalize_username("Alice   Smith"), "alice-smith")

    def test_collapses_repeated_hyphens_and_trims_edges(self):
        self.assertEqual(normalize_username("--Alice---Smith--"), "alice-smith")

    def test_allows_ascii_digits(self):
        self.assertEqual(normalize_username(" User 007 "), "user-007")

    def test_casefold_is_applied_before_character_validation(self):
        self.assertEqual(normalize_username("Straße"), "strasse")

    def test_rejects_unsupported_characters(self):
        for value in ("alice_smith", "alice.smith", "алиса"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    normalize_username(value)

    def test_rejects_empty_after_normalization(self):
        for value in ("", "   ", "---"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    normalize_username(value)

    def test_rejects_non_string_input(self):
        with self.assertRaises(TypeError):
            normalize_username(None)


if __name__ == "__main__":
    unittest.main()
