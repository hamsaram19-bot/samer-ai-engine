import unittest
from decimal import Decimal

from app.position_sync import parse_futures_positions
from app.position_reconciliation import (
    PositionReconciliationError,
    compare_position_snapshots,
)


def exchange_row(symbol="BTC-SWAP-USDT", side="LONG", position="10"):
    return {
        "symbol": symbol, "side": side, "avgPrice": "50000",
        "position": position, "available": position, "leverage": "2",
        "markPrice": "51000", "unrealizedPnL": "0", "marginType": "ISOLATED",
    }


class PositionReconciliationTests(unittest.TestCase):
    def test_exact_match(self):
        actual = parse_futures_positions([exchange_row()])
        result = compare_position_snapshots(actual, {("BTC-SWAP-USDT", "LONG"): "10"})
        self.assertEqual(result["status"], "MATCH")
        self.assertEqual(result["discrepancies"], [])

    def test_detects_quantity_and_missing_position(self):
        actual = parse_futures_positions([exchange_row(position="8")])
        result = compare_position_snapshots(
            actual,
            {("BTC-SWAP-USDT", "LONG"): "10", ("ETH-SWAP-USDT", "SHORT"): "2"},
        )
        self.assertEqual(result["status"], "MISMATCH")
        self.assertEqual(len(result["discrepancies"]), 2)

    def test_tolerance_is_explicit(self):
        actual = parse_futures_positions([exchange_row(position="10.01")])
        result = compare_position_snapshots(
            actual, {("BTC-SWAP-USDT", "LONG"): "10"},
            tolerance=Decimal("0.02"),
        )
        self.assertEqual(result["status"], "MATCH")

    def test_rejects_invalid_expected_quantity(self):
        actual = parse_futures_positions([])
        for value in ("NaN", "-1", True, None):
            with self.subTest(value=value):
                with self.assertRaises(PositionReconciliationError):
                    compare_position_snapshots(actual, {("BTC-SWAP-USDT", "LONG"): value})

    def test_rejects_invalid_side_key(self):
        with self.assertRaisesRegex(PositionReconciliationError, "invalid_expected_position_key"):
            compare_position_snapshots((), {("BTC-SWAP-USDT", "BOTH"): "1"})


if __name__ == "__main__":
    unittest.main()
