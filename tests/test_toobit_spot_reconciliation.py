import tempfile
import unittest
from pathlib import Path

from app.toobit_spot_ledger import SQLiteSpotOrderLedger
from app.toobit_spot_reconciliation import reconcile_exact_order, SpotReconciliationError


class SpotReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.ledger = SQLiteSpotOrderLedger(str(Path(self.temp.name) / "spot.db"))
        self.ledger.register_intent(idempotency_key="k1", client_order_id="samer-spot-1",
            symbol="BTCUSDT", side="BUY", order_type="LIMIT", quantity="0.002", price="50000")
        self.ledger.mark_submitting("k1")

    def tearDown(self):
        self.temp.cleanup()

    def order(self, **kw):
        value = dict(clientOrderId="samer-spot-1", orderId="ex-1", symbol="BTCUSDT",
                     side="BUY", status="PARTIALLY_FILLED", executedQty="0.001")
        value.update(kw)
        return value

    def trade(self, **kw):
        value = dict(id="trade-1", orderId="ex-1", symbol="BTCUSDT", isBuyer=True,
                     qty="0.001", price="50000", commission="0.05",
                     commissionAsset="USDT", time="1766600000000")
        value.update(kw)
        return value

    def test_exact_order_and_trade_reconcile(self):
        result = reconcile_exact_order(self.ledger, "k1", self.order(), [self.trade()])
        self.assertEqual(result["state"], "PARTIALLY_FILLED")
        self.assertTrue(result["fills_complete"])
        self.assertEqual(result["new_fills_recorded"], 1)
        again = reconcile_exact_order(self.ledger, "k1", self.order(), [self.trade()])
        self.assertEqual(again["new_fills_recorded"], 0)

    def test_client_id_mismatch_fails_closed(self):
        with self.assertRaisesRegex(SpotReconciliationError, "client_order_id_mismatch"):
            reconcile_exact_order(self.ledger, "k1", self.order(clientOrderId="other"), [])

    def test_wrong_symbol_side_or_order_id_trade_is_not_attached(self):
        result = reconcile_exact_order(self.ledger, "k1", self.order(), [
            self.trade(orderId="other"), self.trade(id="t2", symbol="ETHUSDT"),
            self.trade(id="t3", isBuyer=False)])
        self.assertEqual(result["new_fills_recorded"], 0)
        self.assertEqual(result["unmatched_trade_rows"], 3)
        self.assertFalse(result["fills_complete"])

    def test_trade_quantity_does_not_match_order_cumulative_quantity(self):
        result = reconcile_exact_order(self.ledger, "k1", self.order(), [self.trade(qty="0.0005")])
        self.assertFalse(result["fills_complete"])

    def test_unknown_status_fails_closed(self):
        with self.assertRaisesRegex(SpotReconciliationError, "unsupported_exchange_order_status"):
            reconcile_exact_order(self.ledger, "k1", self.order(status="MYSTERY"), [])

    def test_terminal_exchange_order_is_not_rewritten(self):
        reconcile_exact_order(self.ledger, "k1", self.order(status="FILLED", executedQty="0.002"),
            [self.trade(qty="0.002")])
        with self.assertRaises(SpotReconciliationError):
            reconcile_exact_order(self.ledger, "k1", self.order(status="CANCELED", executedQty="0.002"), [])


if __name__ == "__main__":
    unittest.main()
