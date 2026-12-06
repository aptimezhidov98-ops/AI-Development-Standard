import unittest

from scripts.candidate_scope import (
    candidate_scope_control_group,
    candidate_scope_description,
    candidate_scope_unit,
)


class CandidateScopeIdentityTests(unittest.TestCase):
    def test_unit_name_is_deterministic_for_exact_journal_identity(self):
        token = "a" * 64
        expected = f"agent-candidate-run-123-{token}.scope"
        self.assertEqual(candidate_scope_unit("run-123", token), expected)
        self.assertEqual(candidate_scope_unit("run-123", token), expected)

    def test_control_group_is_derived_from_exact_scope_and_fixed_slice(self):
        token = "a" * 64
        unit = candidate_scope_unit("run-123", token)
        self.assertEqual(
            candidate_scope_control_group("run-123", token),
            "/system.slice/" + unit,
        )

    def test_scope_description_binds_token_without_exposing_it(self):
        token = "a" * 64
        description = candidate_scope_description("run-123", token)
        self.assertIn("run_id=run-123", description)
        self.assertNotIn(token, description)
        self.assertNotEqual(
            description,
            candidate_scope_description("run-123", "b" * 64),
        )

    def test_different_run_tokens_produce_different_scope_units(self):
        first = candidate_scope_unit("run-123", "a" * 64)
        second = candidate_scope_unit("run-123", "b" * 64)
        self.assertNotEqual(first, second)

    def test_different_run_ids_produce_different_scope_units(self):
        token = "a" * 64
        self.assertNotEqual(
            candidate_scope_unit("run-a", token),
            candidate_scope_unit("run-b", token),
        )

    def test_all_valid_run_id_characters_are_preserved(self):
        unit = candidate_scope_unit("A_z.9-run", "0" * 64)
        self.assertEqual(unit, f"agent-candidate-A_z.9-run-{'0' * 64}.scope")

    def test_maximum_valid_run_id_stays_below_systemd_unit_name_limit(self):
        unit = candidate_scope_unit("a" + "x" * 79, "f" * 64)
        self.assertEqual(len(unit.encode("utf-8")), 167)
        self.assertLessEqual(len(unit.encode("utf-8")), 255)

    def test_invalid_run_ids_are_rejected(self):
        for run_id in ("", ".", "..", "-leading", "_leading", "a/b", "a b", "a" * 81, "é"):
            with self.subTest(run_id=run_id):
                with self.assertRaisesRegex(ValueError, "run identifier"):
                    candidate_scope_unit(run_id, "a" * 64)

    def test_invalid_run_token_types_and_values_are_rejected(self):
        for token in ("", "a" * 63, "a" * 65, "A" * 64, "g" * 64, None, 123):
            with self.subTest(token=token):
                with self.assertRaisesRegex(ValueError, "run token"):
                    candidate_scope_unit("run-1", token)

    def test_scope_name_is_not_derived_from_pid_or_caller_supplied_name(self):
        unit = candidate_scope_unit("run-1", "c" * 64)
        self.assertTrue(unit.startswith("agent-candidate-run-1-"))
        self.assertTrue(unit.endswith(".scope"))
        self.assertNotIn("12345", unit)


if __name__ == "__main__":
    unittest.main()
