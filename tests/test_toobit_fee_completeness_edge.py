import unittest
from decimal import Decimal

from app.toobit_live_adapter import _summarize_history_positions


class PartialFeeCompletenessTests(unittest.TestCase):
    def test_one_missing_fee_keeps_fee_total_unknown_but_preserves_exchange_gross(self):
        row = {
            "id": "p-fee-1",
            "status": "CLOSED",
            "realizedPnL": "2.10",
            "realizedPnlWithoutFee": "2.50",
            "openFee": "0.20",
            "closeFee": None,
            "unrealizedPnL": "0",
        }
        summary = _summarize_history_positions([row])
        self.assertFalse(summary["fee_data_complete"])
        self.assertEqual(summary["fee_missing_rows"], 1)
        self.assertIsNone(summary["reported_open_and_close_fees"])
        self.assertTrue(summary["gross_pnl_complete"])
        self.assertEqual(summary["gross_profit"], Decimal("2.50"))
        self.assertEqual(summary["realized_net_pnl"], Decimal("2.10"))


if __name__ == "__main__":
    unittest.main()
