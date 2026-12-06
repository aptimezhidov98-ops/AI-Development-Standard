import unittest

from report import parse_records, summarize


class ReportAcceptanceTests(unittest.TestCase):
    def test_skips_blank_lines(self):
        self.assertEqual(parse_records("\n  \nTea,2,3.5\n"), [
            {"name": "Tea", "quantity": 2.0, "unit_price": 3.5}
        ])

    def test_rejects_wrong_number_of_fields_with_line_number(self):
        with self.assertRaisesRegex(ValueError, "line 2"):
            parse_records("Tea,2,3\nBroken,record")

    def test_error_does_not_echo_untrusted_row(self):
        secret = "PRIVATE-CUSTOMER-DATA"
        with self.assertRaises(ValueError) as caught:
            parse_records(f"Tea,2,3\n{secret},bad,4")
        self.assertNotIn(secret, str(caught.exception))

    def test_rejects_negative_quantity_or_price(self):
        for row in ("Tea,-1,3", "Tea,1,-3"):
            with self.subTest(row=row), self.assertRaises(ValueError):
                parse_records(row)

    def test_rejects_non_finite_numbers(self):
        for row in ("Tea,nan,3", "Tea,1,inf"):
            with self.subTest(row=row), self.assertRaises(ValueError):
                parse_records(row)

    def test_preserves_public_summary_shape_and_correct_totals(self):
        records = parse_records("Tea,2,3.5\nCoffee,1,4")
        result = summarize(records)
        self.assertEqual(set(result), {"count", "total"})
        self.assertEqual(result, {"count": 2, "total": 11.0})

    def test_empty_input_keeps_zero_summary(self):
        self.assertEqual(summarize(parse_records("")), {"count": 0, "total": 0})


if __name__ == "__main__":
    unittest.main()
