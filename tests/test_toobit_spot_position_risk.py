import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from app.toobit_spot_position_risk import SQLiteSpotPositionRisk, SpotPositionRiskError


class SpotPositionRiskTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "spot-position-risk.sqlite")
        self.book = SQLiteSpotPositionRisk(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def open_fill(self, **overrides):
        values = dict(
            position_id="pos-btc-1", exchange_order_id="order-buy-1",
            exchange_trade_id="trade-buy-1", symbol="BTCUSDT",
            base_asset="BTC", quote_asset="USDT", quantity="0.01",
            price="100000", stop_loss_price="99000", take_profit_price="102000",
        )
        values.update(overrides)
        return self.book.record_open_fill(**values)

    def test_open_fill_records_fee_and_slippage_adjusted_stop_risk(self):
        result = self.open_fill()
        self.assertTrue(result["recorded"])
        # 0.01 * (1000 + 100000 * 14 / 10000) = 11.4 USDT
        self.assertEqual(Decimal(self.book.open_risk_quote()), Decimal("11.4"))
        self.assertEqual(len(self.book.list_open_positions()), 1)

    def test_duplicate_exchange_trade_is_idempotent(self):
        self.open_fill()
        again = self.open_fill()
        self.assertFalse(again["recorded"])
        self.assertEqual(Decimal(self.book.open_risk_quote()), Decimal("11.4"))

    def test_conflicting_trade_id_is_rejected(self):
        self.open_fill()
        with self.assertRaisesRegex(SpotPositionRiskError, "reused"):
            self.open_fill(quantity="0.02")

    def test_partial_buy_fills_update_weighted_average_and_risk(self):
        self.open_fill()
        result = self.open_fill(
            exchange_order_id="order-buy-2", exchange_trade_id="trade-buy-2",
            quantity="0.01", price="100500",
        )
        position = result["position"]
        self.assertEqual(Decimal(position["quantity"]), Decimal("0.02"))
        self.assertEqual(Decimal(position["entry_price"]), Decimal("100250"))
        self.assertGreater(Decimal(position["risk_quote"]), Decimal("20"))

    def test_sell_fill_reduces_managed_open_risk(self):
        self.open_fill()
        result = self.book.record_close_fill(
            position_id="pos-btc-1", exchange_order_id="order-sell-1",
            exchange_trade_id="trade-sell-1", quantity="0.004", price="101000",
        )
        self.assertTrue(result["recorded"])
        self.assertEqual(Decimal(result["position"]["quantity"]), Decimal("0.006"))
        self.assertEqual(Decimal(self.book.open_risk_quote()), Decimal("6.84"))

    def test_full_close_removes_open_risk(self):
        self.open_fill()
        self.book.record_close_fill(
            position_id="pos-btc-1", exchange_order_id="order-sell-1",
            exchange_trade_id="trade-sell-1", quantity="0.01", price="101000",
        )
        self.assertEqual(self.book.open_risk_quote(), Decimal("0"))
        self.assertEqual(self.book.list_open_positions(), [])

    def test_over_close_is_rejected(self):
        self.open_fill()
        with self.assertRaisesRegex(SpotPositionRiskError, "exceeds"):
            self.book.record_close_fill(
                position_id="pos-btc-1", exchange_order_id="order-sell-1",
                exchange_trade_id="trade-sell-1", quantity="0.02", price="101000",
            )

    def test_invalid_stop_target_geometry_is_rejected(self):
        with self.assertRaisesRegex(SpotPositionRiskError, "geometry"):
            self.open_fill(stop_loss_price="100000")

    def test_only_one_open_managed_position_per_symbol(self):
        self.open_fill()
        with self.assertRaisesRegex(SpotPositionRiskError, "already_open"):
            self.open_fill(
                position_id="pos-btc-2", exchange_order_id="order-buy-2",
                exchange_trade_id="trade-buy-2",
            )

    def test_position_risk_survives_restart(self):
        self.open_fill()
        reopened = SQLiteSpotPositionRisk(self.path)
        self.assertEqual(reopened.open_risk_quote(), Decimal("11.4"))


if __name__ == "__main__":
    unittest.main()
