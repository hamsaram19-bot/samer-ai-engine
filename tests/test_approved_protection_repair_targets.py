import unittest
from types import SimpleNamespace

from fastapi import HTTPException

from app.toobit_atr_protection import (
    _is_duplicate_protection_repair_cycle,
    approved_protection_repair_targets,
)


class ApprovedProtectionRepairTargetsTests(unittest.TestCase):
    def position(self, symbol, side):
        return SimpleNamespace(symbol=symbol, side=side)

    def test_duplicate_worker_lease_conflict_is_benign(self):
        self.assertTrue(_is_duplicate_protection_repair_cycle(
            HTTPException(status_code=409, detail="protection_repair_already_running")
        ))

    def test_other_conflicts_are_not_suppressed(self):
        self.assertFalse(_is_duplicate_protection_repair_cycle(
            HTTPException(status_code=409, detail="target_positions_changed_or_not_unique")
        ))
        self.assertFalse(_is_duplicate_protection_repair_cycle(
            HTTPException(status_code=503, detail="protection_repair_already_running")
        ))

    def test_returns_only_currently_open_allowlisted_symbol_side_pairs(self):
        positions = [
            self.position("BTC-SWAP-USDT", "SHORT"),
            self.position("ASR-SWAP-USDT", "SHORT"),
            self.position("AKT-SWAP-USDT", "LONG"),
        ]
        self.assertEqual(
            approved_protection_repair_targets(positions),
            (("AKT-SWAP-USDT", "LONG"), ("ASR-SWAP-USDT", "SHORT"), ("BTC-SWAP-USDT", "SHORT")),
        )

    def test_accepts_tuple_snapshot_returned_by_exchange_adapter(self):
        positions = (
            self.position("BTC-SWAP-USDT", "SHORT"),
            self.position("BTC-SWAP-USDT", "LONG"),
        )
        self.assertEqual(
            approved_protection_repair_targets(positions),
            (("BTC-SWAP-USDT", "SHORT"),),
        )

    def test_includes_explicitly_approved_io_short_target(self):
        positions = [self.position("IO-SWAP-USDT", "SHORT")]
        self.assertEqual(
            approved_protection_repair_targets(positions),
            (("IO-SWAP-USDT", "SHORT"),),
        )

    def test_includes_explicitly_approved_baby_short_target(self):
        positions = [self.position("BABY-SWAP-USDT", "SHORT")]
        self.assertEqual(
            approved_protection_repair_targets(positions),
            (("BABY-SWAP-USDT", "SHORT"),),
        )

    def test_includes_owner_approved_cetus_short_target(self):
        positions = [self.position("CETUS-SWAP-USDT", "SHORT")]
        self.assertEqual(
            approved_protection_repair_targets(positions),
            (("CETUS-SWAP-USDT", "SHORT"),),
        )

    def test_includes_owner_approved_1000sats_short_target(self):
        positions = [self.position("1000SATS-SWAP-USDT", "SHORT")]
        self.assertEqual(
            approved_protection_repair_targets(positions),
            (("1000SATS-SWAP-USDT", "SHORT"),),
        )

    def test_includes_owner_approved_aevo_short_target(self):
        positions = [self.position("AEVO-SWAP-USDT", "SHORT")]
        self.assertEqual(
            approved_protection_repair_targets(positions),
            (("AEVO-SWAP-USDT", "SHORT"),),
        )

    def test_includes_owner_approved_banana_long_target(self):
        positions = [self.position("BANANA-SWAP-USDT", "LONG")]
        self.assertEqual(
            approved_protection_repair_targets(positions),
            (("BANANA-SWAP-USDT", "LONG"),),
        )

    def test_includes_owner_approved_aixbt_short_target(self):
        positions = [self.position("AIXBT-SWAP-USDT", "SHORT")]
        self.assertEqual(
            approved_protection_repair_targets(positions),
            (("AIXBT-SWAP-USDT", "SHORT"),),
        )

    def test_empty_snapshot_means_no_open_allowlisted_targets(self):
        self.assertEqual(approved_protection_repair_targets([]), ())
        self.assertEqual(approved_protection_repair_targets(()), ())

    def test_duplicate_allowlisted_position_fails_closed(self):
        positions = [
            self.position("BTC-SWAP-USDT", "SHORT"),
            self.position("BTC-SWAP-USDT", "SHORT"),
        ]
        self.assertIsNone(approved_protection_repair_targets(positions))

    def test_invalid_snapshot_fails_closed(self):
        self.assertIsNone(approved_protection_repair_targets(None))
        self.assertIsNone(approved_protection_repair_targets({"positions": []}))
        self.assertIsNone(approved_protection_repair_targets("not-a-snapshot"))


if __name__ == "__main__":
    unittest.main()
