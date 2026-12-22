import unittest
from decimal import Decimal

from app.position_sync import PositionSnapshotError, parse_futures_positions


def row(**overrides):
    value = {
        "symbol": "BTC-SWAP-USDT", "side": "LONG", "avgPrice": "50000",
        "position": "10", "available": "8", "leverage": "2",
        "markPrice": "51000", "unrealizedPnL": "10.5", "marginType": "ISOLATED",
    }
    value.update(overrides)
    return value


class FuturesPositionParserTests(unittest.TestCase):
    def test_parses_contract_units_without_converting_to_base_asset(self):
        positions = parse_futures_positions([row()])
        self.assertEqual(len(positions), 1)
        self.assertEqual(positions[0].contracts, Decimal("10"))
        self.assertEqual(positions[0].available_contracts, Decimal("8"))
        self.assertEqual(positions[0].unrealized_pnl, Decimal("10.5"))

    def test_tracks_presence_of_exchange_pnl_fields(self):
        positions = parse_futures_positions([row(realizedPnL="-0.35")])
        self.assertTrue(positions[0].unrealized_pnl_reported)
        self.assertTrue(positions[0].realized_pnl_reported)
        missing = parse_futures_positions([{
            key: value for key, value in row().items()
            if key not in {"unrealizedPnL", "realizedPnL"}
        }])
        self.assertFalse(missing[0].unrealized_pnl_reported)
        self.assertFalse(missing[0].realized_pnl_reported)

    def test_parses_exchange_realized_pnl(self):
        positions = parse_futures_positions([row(realizedPnL="-0.35")])
        self.assertEqual(positions[0].realized_pnl, Decimal("-0.35"))

    def test_empty_snapshot_is_valid(self):
        self.assertEqual(parse_futures_positions([]), ())

    def test_zero_positions_are_omitted(self):
        self.assertEqual(parse_futures_positions([row(position="0", available="0")]), ())

    def test_rejects_non_list_payload(self):
        with self.assertRaisesRegex(PositionSnapshotError, "positions_payload_must_be_list"):
            parse_futures_positions({"positions": []})

    def test_rejects_available_quantity_above_position(self):
        with self.assertRaisesRegex(PositionSnapshotError, "available_exceeds_position"):
            parse_futures_positions([row(position="2", available="3")])

    def test_rejects_duplicate_symbol_and_side(self):
        with self.assertRaisesRegex(PositionSnapshotError, "duplicate_position"):
            parse_futures_positions([row(), row()])

    def test_rejects_invalid_decimal_and_non_finite_values(self):
        for value in ("NaN", "Infinity", "-1", True, None, "bad"):
            with self.subTest(value=value):
                with self.assertRaises(PositionSnapshotError):
                    parse_futures_positions([row(position=value)])

    def test_rejects_unknown_side_and_symbol(self):
        for changes in ({"side": "BOTH"}, {"symbol": "BTCUSDT"}):
            with self.subTest(changes=changes):
                with self.assertRaises(PositionSnapshotError):
                    parse_futures_positions([row(**changes)])

    def test_rejects_non_finite_unrealized_pnl(self):
        with self.assertRaisesRegex(PositionSnapshotError, "invalid_unrealizedPnL"):
            parse_futures_positions([row(unrealizedPnL="NaN")])

    def test_rejects_invalid_margin_type(self):
        with self.assertRaisesRegex(PositionSnapshotError, "invalid_margin_type"):
            parse_futures_positions([row(marginType="UNKNOWN")])


if __name__ == "__main__":
    unittest.main()
