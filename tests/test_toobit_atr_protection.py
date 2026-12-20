import unittest

from app.toobit_atr_protection import _trigger_by


class ToobitAtrProtectionTests(unittest.TestCase):
    def test_missing_trigger_by_uses_exchange_default(self):
        self.assertEqual(_trigger_by({}), "CONTRACT_PRICE")

    def test_explicit_trigger_by_is_preserved(self):
        self.assertEqual(_trigger_by({"triggerBy": "MARK_PRICE"}), "MARK_PRICE")

    def test_explicit_lowercase_trigger_is_normalized(self):
        self.assertEqual(_trigger_by({"triggerBy": "mark_price"}), "MARK_PRICE")


if __name__ == "__main__":
    unittest.main()
