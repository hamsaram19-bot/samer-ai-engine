import unittest

from app.paper_sample_quality import assess_paper_sample


class PaperSampleQualityTests(unittest.TestCase):
    def test_below_30_trades_is_insufficient(self):
        result = assess_paper_sample(29)
        self.assertEqual(result["status"], "INSUFFICIENT_SAMPLE")
        self.assertEqual(result["remaining_to_next_milestone"], 1)
        self.assertFalse(result["profitability_claim_allowed"])

    def test_30_to_99_trades_is_preliminary(self):
        result = assess_paper_sample(30)
        self.assertEqual(result["status"], "PRELIMINARY_SAMPLE")
        self.assertEqual(result["next_sample_milestone"], 100)
        self.assertEqual(result["remaining_to_next_milestone"], 70)

    def test_100_trades_is_extended_but_not_a_profitability_claim(self):
        result = assess_paper_sample(100)
        self.assertEqual(result["status"], "EXTENDED_SAMPLE")
        self.assertIsNone(result["next_sample_milestone"])
        self.assertFalse(result["profitability_claim_allowed"])

    def test_rejects_invalid_counts(self):
        for value in (-1, 1.5, True, "30", None):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    assess_paper_sample(value)


if __name__ == "__main__":
    unittest.main()
