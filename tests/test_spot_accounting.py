import unittest
from decimal import Decimal

from app.spot_accounting import fifo_net_realized_pnl, SpotAccountingError


class SpotAccountingTests(unittest.TestCase):
    def fill(self, trade_id, side, qty, price, fee="0", fee_asset="USDT", timestamp=None):
        return {"exchange_trade_id": trade_id, "trade_time": timestamp or trade_id,
                "side": side, "quantity": qty, "price": price,
                "quote_quantity": str(Decimal(qty) * Decimal(price)),
                "commission": fee, "commission_asset": fee_asset}

    def test_fifo_realized_pnl_with_quote_fees(self):
        fills = [self.fill("1", "BUY", "1", "100", "1", "USDT"),
                 self.fill("2", "BUY", "1", "120", "1", "USDT"),
                 self.fill("3", "SELL", "1.5", "150", "1.5", "USDT")]
        result = fifo_net_realized_pnl(fills, base_asset="BTC", quote_asset="USDT")
        self.assertEqual(Decimal(result["realized_pnl_quote"]), Decimal("62.0"))
        self.assertEqual(Decimal(result["open_base_quantity"]), Decimal("0.5"))

    def test_base_asset_fees_adjust_net_inventory_without_double_count(self):
        fills = [self.fill("1", "BUY", "1", "100", "0.01", "BTC"),
                 self.fill("2", "SELL", "0.5", "120", "0.005", "BTC")]
        result = fifo_net_realized_pnl(fills, base_asset="BTC", quote_asset="USDT")
        self.assertEqual(Decimal(result["open_base_quantity"]), Decimal("0.485"))
        self.assertAlmostEqual(float(result["realized_pnl_quote"]), 8.9898989899)

    def test_third_asset_fee_requires_explicit_conversion(self):
        fills = [self.fill("1", "BUY", "1", "100", "0.1", "BNB")]
        result = fifo_net_realized_pnl(fills, base_asset="BTC", quote_asset="USDT")
        self.assertFalse(result["complete"])
        self.assertEqual(result["missing_fee_asset"], "BNB")
        result = fifo_net_realized_pnl(fills, base_asset="BTC", quote_asset="USDT",
                                       fee_to_quote_rates={"BNB": "300"})
        self.assertTrue(result["complete"])
        self.assertEqual(Decimal(result["open_fifo_cost_quote"]), Decimal("130"))

    def test_numeric_timestamp_sort_is_numeric(self):
        fills = [self.fill("second", "BUY", "1", "120", timestamp="10"),
                 self.fill("first", "BUY", "1", "100", timestamp="9"),
                 self.fill("sell", "SELL", "1", "110", timestamp="11")]
        result = fifo_net_realized_pnl(fills, base_asset="BTC", quote_asset="USDT")
        self.assertEqual(Decimal(result["realized_pnl_quote"]), Decimal("10"))

    def test_sell_cannot_exceed_inventory(self):
        with self.assertRaisesRegex(SpotAccountingError, "exceeds_fifo"):
            fifo_net_realized_pnl([self.fill("1", "SELL", "1", "100")],
                                  base_asset="BTC", quote_asset="USDT")

    def test_inconsistent_quote_value_rejected(self):
        row = self.fill("1", "BUY", "1", "100")
        row["quote_quantity"] = "99"
        with self.assertRaisesRegex(SpotAccountingError, "inconsistent"):
            fifo_net_realized_pnl([row], base_asset="BTC", quote_asset="USDT")


if __name__ == "__main__":
    unittest.main()
