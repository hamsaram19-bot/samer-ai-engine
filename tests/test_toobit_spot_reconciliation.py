import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from app.toobit_spot_ledger import SQLiteSpotOrderLedger
from app.toobit_spot_reconciliation import reconcile_exact_order, SpotReconciliationError
from app.toobit_spot_position_risk import SQLiteSpotPositionRisk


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

    def test_exact_buy_fills_update_managed_position_risk(self):
        risk = SQLiteSpotPositionRisk(str(Path(self.temp.name) / "risk.db"))
        result = reconcile_exact_order(
            self.ledger, "k1", self.order(), [self.trade()],
            managed_position_risk=risk, managed_position_id="btc-position-1",
            base_asset="BTC", quote_asset="USDT",
            stop_loss_price="49000", take_profit_price="52000",
        )
        self.assertEqual(result["managed_position_updates"], 1)
        position = risk.list_open_positions()[0]
        self.assertEqual(position["quantity"], "0.001")
        self.assertEqual(position["entry_price"], "50000")
        self.assertGreater(Decimal(position["risk_quote"]), Decimal("1"))

    def test_managed_buy_fill_uses_net_base_after_base_asset_fee(self):
        risk = SQLiteSpotPositionRisk(str(Path(self.temp.name) / "risk-base-fee.db"))
        result = reconcile_exact_order(
            self.ledger, "k1", self.order(), [self.trade(commission="0.000001", commissionAsset="BTC")],
            managed_position_risk=risk, managed_position_id="btc-position-net",
            base_asset="BTC", quote_asset="USDT",
            stop_loss_price="49000", take_profit_price="52000",
        )
        self.assertEqual(result["managed_position_updates"], 1)
        self.assertEqual(risk.list_open_positions()[0]["quantity"], "0.000999")

    def test_duplicate_exact_fill_does_not_double_count_managed_position(self):
        risk = SQLiteSpotPositionRisk(str(Path(self.temp.name) / "risk-duplicate.db"))
        kwargs = dict(
            managed_position_risk=risk, managed_position_id="btc-position-duplicate",
            base_asset="BTC", quote_asset="USDT",
            stop_loss_price="49000", take_profit_price="52000",
        )
        reconcile_exact_order(self.ledger, "k1", self.order(), [self.trade()], **kwargs)
        again = reconcile_exact_order(self.ledger, "k1", self.order(), [self.trade()], **kwargs)
        self.assertEqual(again["managed_position_updates"], 0)
        self.assertEqual(risk.list_open_positions()[0]["quantity"], "0.001")

    def test_exact_sell_fill_reduces_managed_position_quantity(self):
        risk = SQLiteSpotPositionRisk(str(Path(self.temp.name) / "risk-sell.db"))
        reconcile_exact_order(
            self.ledger, "k1", self.order(), [self.trade()],
            managed_position_risk=risk, managed_position_id="btc-position-sell",
            base_asset="BTC", quote_asset="USDT",
            stop_loss_price="49000", take_profit_price="52000",
        )
        self.ledger.register_intent(
            idempotency_key="sell-k1", client_order_id="samer-spot-sell-1",
            symbol="BTCUSDT", side="SELL", order_type="LIMIT",
            quantity="0.0005", price="51000",
        )
        self.ledger.mark_submitting("sell-k1")
        result = reconcile_exact_order(
            self.ledger, "sell-k1",
            dict(clientOrderId="samer-spot-sell-1", orderId="ex-sell-1",
                 symbol="BTCUSDT", side="SELL", status="FILLED",
                 executedQty="0.0005"),
            [dict(id="trade-sell-1", orderId="ex-sell-1", symbol="BTCUSDT",
                  isBuyer=False, qty="0.0005", price="51000",
                  commission="0.025", commissionAsset="USDT",
                  time="1766600001000")],
            managed_position_risk=risk, managed_position_id="btc-position-sell",
            base_asset="BTC", quote_asset="USDT",
            stop_loss_price="49000", take_profit_price="52000",
        )
        self.assertEqual(result["managed_position_updates"], 1)
        self.assertEqual(risk.list_open_positions()[0]["quantity"], "0.0005")

    def test_managed_reconciliation_requires_explicit_protection(self):
        risk = SQLiteSpotPositionRisk(str(Path(self.temp.name) / "risk-protection.db"))
        with self.assertRaisesRegex(SpotReconciliationError, "protection_prices_required"):
            reconcile_exact_order(
                self.ledger, "k1", self.order(), [self.trade()],
                managed_position_risk=risk, managed_position_id="btc-position-protection",
                base_asset="BTC", quote_asset="USDT",
            )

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
