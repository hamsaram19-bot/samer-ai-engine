import unittest
from decimal import Decimal

from app.toobit_live_adapter import _summarize_history_positions


class ClosedTradeHistorySummaryTests(unittest.TestCase):
    def row(self, **overrides):
        row = {
            "id": "p-1",
            "status": "CLOSED",
            "realizedPnL": "1.25",
            "realizedPnlWithoutFee": "1.50",
            "openFee": "0.10",
            "closeFee": "0.15",
            "unrealizedPnL": "0",
        }
        row.update(overrides)
        return row

    def test_missing_fees_are_unknown_not_zero(self):
        result = _summarize_history_positions([
            self.row(openFee=None, closeFee=None, realizedPnlWithoutFee=None)
        ])
        self.assertIsNone(result["reported_open_and_close_fees"])
        self.assertFalse(result["fee_data_complete"])
        self.assertEqual(result["fee_missing_rows"], 1)
        self.assertIsNone(result["gross_profit"])
        self.assertIsNone(result["gross_loss"])
        self.assertFalse(result["gross_pnl_complete"])
        self.assertEqual(result["realized_net_pnl"], Decimal("1.25"))

    def test_exchange_gross_pnl_can_be_reported_when_fee_fields_are_missing(self):
        result = _summarize_history_positions([
            self.row(openFee=None, closeFee=None)
        ])
        self.assertFalse(result["fee_data_complete"])
        self.assertTrue(result["gross_pnl_complete"])
        self.assertEqual(result["gross_profit"], Decimal("1.50"))
        self.assertEqual(result["gross_loss"], Decimal("0"))

    def test_partial_close_is_in_realized_total_but_not_closed_win_rate(self):
        result = _summarize_history_positions([
            self.row(),
            self.row(
                id="p-2", status="PARTIAL_CLOSE", realizedPnL="-0.40",
                realizedPnlWithoutFee="-0.50", unrealizedPnL="0.20",
            ),
        ])
        self.assertEqual(result["closed_count"], 1)
        self.assertEqual(result["partial_close_count"], 1)
        self.assertEqual(result["win_count"], 1)
        self.assertEqual(result["realized_net_pnl"], Decimal("0.85"))
        self.assertEqual(result["partial_unrealized_pnl"], Decimal("0.20"))


if __name__ == "__main__":
    unittest.main()
