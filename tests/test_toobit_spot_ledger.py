import tempfile
import unittest
from pathlib import Path

from app.toobit_spot_ledger import (
    SQLiteSpotOrderLedger, SpotIdempotencyConflict, SpotLedgerError, SpotStateConflict,
)


class SpotLedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.temp.name) / "spot.sqlite3")
        self.ledger = SQLiteSpotOrderLedger(self.path)

    def tearDown(self):
        self.temp.cleanup()

    def intent(self, **overrides):
        values = dict(idempotency_key="intent-1", client_order_id="samer-spot-1",
                      symbol="BTCUSDT", side="BUY", order_type="LIMIT",
                      quantity="0.001", price="50000")
        values.update(overrides)
        return self.ledger.register_intent(**values)

    def test_persists_across_reopen_and_idempotent_replay(self):
        first = self.intent()
        again = SQLiteSpotOrderLedger(self.path).register_intent(
            idempotency_key="intent-1", client_order_id="samer-spot-1",
            symbol="BTCUSDT", side="BUY", order_type="LIMIT", quantity="0.001", price="50000")
        self.assertEqual(first, again)
        self.assertEqual(SQLiteSpotOrderLedger(self.path).get_order("intent-1").state, "INTENT")

    def test_conflicting_idempotency_payload_is_rejected(self):
        self.intent()
        with self.assertRaises(SpotIdempotencyConflict):
            self.intent(quantity="0.002")

    def test_market_buy_stores_quote_spend_from_api_quantity(self):
        order = self.ledger.register_intent(idempotency_key="m1", client_order_id="m1",
            symbol="BTCUSDT", side="BUY", order_type="MARKET", quantity="25")
        self.assertEqual(order.quantity, "25")
        self.assertEqual(order.quote_quantity, "25")

    def test_market_buy_rejects_mismatched_quote_spend(self):
        with self.assertRaisesRegex(SpotLedgerError, "must_match"):
            self.ledger.register_intent(idempotency_key="m2", client_order_id="m2",
                symbol="BTCUSDT", side="BUY", order_type="MARKET", quantity="25", quote_quantity="24")

    def test_ambiguous_submission_cannot_be_retried(self):
        self.intent()
        self.ledger.mark_submitting("intent-1")
        self.ledger.mark_unknown("intent-1")
        with self.assertRaises(SpotStateConflict):
            self.ledger.mark_submitting("intent-1")

    def test_cumulative_fill_is_monotonic_and_bounded(self):
        self.intent()
        self.ledger.mark_submitting("intent-1")
        self.ledger.record_exchange_update(idempotency_key="intent-1", state="PARTIALLY_FILLED",
            exchange_order_id="ex-1", executed_quantity="0.0004")
        with self.assertRaisesRegex(SpotStateConflict, "regression"):
            self.ledger.record_exchange_update(idempotency_key="intent-1", state="OPEN",
                exchange_order_id="ex-1", executed_quantity="0")
        with self.assertRaisesRegex(SpotStateConflict, "overfill"):
            self.ledger.record_exchange_update(idempotency_key="intent-1", state="FILLED",
                exchange_order_id="ex-1", executed_quantity="0.002")

    def test_filled_requires_exact_total_and_terminal_is_immutable(self):
        self.intent()
        self.ledger.mark_submitting("intent-1")
        self.ledger.record_exchange_update(idempotency_key="intent-1", state="FILLED",
            exchange_order_id="ex-1", executed_quantity="0.001")
        with self.assertRaises(SpotStateConflict):
            self.ledger.record_exchange_update(idempotency_key="intent-1", state="CANCELED",
                exchange_order_id="ex-1", executed_quantity="0.001")

    def test_fill_deduplicates_and_requires_exact_order_link(self):
        self.intent()
        self.ledger.mark_submitting("intent-1")
        self.ledger.record_exchange_update(idempotency_key="intent-1", state="FILLED",
            exchange_order_id="ex-1", executed_quantity="0.001")
        fill = dict(exchange_trade_id="trade-1", exchange_order_id="ex-1",
            client_order_id="samer-spot-1", symbol="BTCUSDT", side="BUY",
            quantity="0.001", price="50000", quote_quantity="50",
            commission="0.05", commission_asset="USDT")
        self.assertTrue(self.ledger.record_fill(**fill))
        self.assertFalse(self.ledger.record_fill(**fill))
        self.assertEqual(len(self.ledger.list_fills("ex-1")), 1)
        fill["exchange_order_id"] = "wrong"
        with self.assertRaisesRegex(SpotLedgerError, "exact_order"):
            self.ledger.record_fill(**fill)

    def test_sell_cannot_use_quote_quantity_and_market_cannot_have_price(self):
        with self.assertRaises(SpotLedgerError):
            self.ledger.register_intent(idempotency_key="s1", client_order_id="s1",
                symbol="BTCUSDT", side="SELL", order_type="MARKET", quantity="0.001", quote_quantity="50")
        with self.assertRaises(SpotLedgerError):
            self.ledger.register_intent(idempotency_key="m3", client_order_id="m3",
                symbol="BTCUSDT", side="BUY", order_type="MARKET", quantity="50", price="50000")


if __name__ == "__main__":
    unittest.main()
