import unittest
from types import SimpleNamespace

from app.toobit_atr_protection import approved_protection_repair_targets


class ApprovedProtectionRepairTargetsTests(unittest.TestCase):
    def position(self, symbol, side):
        return SimpleNamespace(symbol=symbol, side=side)

    def test_returns_only_currently_open_allowlisted_symbol_side_pairs(self):
        positions = [
            self.position("AKT-SWAP-USDT", "SHORT"),
            self.position("ALICE-SWAP-USDT", "SHORT"),
            self.position("AKT-SWAP-USDT", "LONG"),
            self.position("BTC-SWAP-USDT", "SHORT"),
        ]
        self.assertEqual(
            approved_protection_repair_targets(positions),
            (("AKT-SWAP-USDT", "SHORT"), ("ALICE-SWAP-USDT", "SHORT")),
        )

    def test_accepts_tuple_snapshot_returned_by_exchange_adapter(self):
        positions = (
            self.position("AKT-SWAP-USDT", "SHORT"),
            self.position("BTC-SWAP-USDT", "LONG"),
        )
        self.assertEqual(
            approved_protection_repair_targets(positions),
            (("AKT-SWAP-USDT", "SHORT"),),
        )

    def test_empty_snapshot_means_no_open_allowlisted_targets(self):
        self.assertEqual(approved_protection_repair_targets([]), ())
        self.assertEqual(approved_protection_repair_targets(()), ())

    def test_duplicate_allowlisted_position_fails_closed(self):
        positions = [
            self.position("AKT-SWAP-USDT", "SHORT"),
            self.position("AKT-SWAP-USDT", "SHORT"),
        ]
        self.assertIsNone(approved_protection_repair_targets(positions))

    def test_invalid_snapshot_fails_closed(self):
        self.assertIsNone(approved_protection_repair_targets(None))
        self.assertIsNone(approved_protection_repair_targets({"positions": []}))
        self.assertIsNone(approved_protection_repair_targets("not-a-snapshot"))


if __name__ == "__main__":
    unittest.main()
