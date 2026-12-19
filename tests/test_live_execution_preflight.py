import unittest
from decimal import Decimal

from app.live_execution import (
    ContractFilters,
    InvalidOrderIntent,
    LiveExecutionBlocked,
    LIVE_SUBMISSION_IMPLEMENTED,
    TESTNET_CERTIFIED,
    INDEPENDENT_KILL_SWITCH_CERTIFIED,
    ToobitExecutionAdapter,
    normalize_futures_symbol,
    prepare_order_intent,
)


FILTERS = ContractFilters(
    tick_size=Decimal("0.1"),
    step_size=Decimal("0.001"),
    min_qty=Decimal("0.001"),
    max_qty=Decimal("100"),
    min_notional=Decimal("0"),
)


class ToobitExecutionPreflightTests(unittest.TestCase):
    def test_symbol_aliases_normalize_to_canonical_contract(self):
        self.assertEqual(normalize_futures_symbol("BTCUSDT"), "BTC-SWAP-USDT")
        self.assertEqual(normalize_futures_symbol("TBV_BTCUSDT"), "BTC-SWAP-USDT")
        self.assertEqual(normalize_futures_symbol("btc-swap-usdt"), "BTC-SWAP-USDT")

    def test_malformed_symbol_is_rejected(self):
        for symbol in ("BTC", "../BTCUSDT", "BTC/USDT", ""):
            with self.subTest(symbol=symbol):
                with self.assertRaisesRegex(InvalidOrderIntent, "invalid_futures_symbol"):
                    normalize_futures_symbol(symbol)

    def test_limit_order_is_normalized_to_exchange_steps(self):
        order = prepare_order_intent(
            symbol="BTCUSDT", side="buy", order_type="limit",
            quantity="0.01299", price="100.29", client_order_id="samer_001",
            filters=FILTERS,
        )
        self.assertEqual(order.symbol, "BTC-SWAP-USDT")
        self.assertEqual(order.side, "BUY")
        self.assertEqual(order.order_type, "LIMIT")
        self.assertEqual(order.quantity, "0.012")
        self.assertEqual(order.price, "100.2")

    def test_market_order_requires_a_reference_price_for_min_notional(self):
        order = prepare_order_intent(
            symbol="ETHUSDT", side="SELL", order_type="MARKET",
            quantity="0.01", market_reference_price="2000",
            client_order_id="samer_002", filters=FILTERS,
        )
        self.assertEqual(order.price, None)
        self.assertEqual(order.quantity, "0.01")

    def test_rejects_bad_side_type_and_client_id(self):
        base = dict(symbol="BTCUSDT", quantity="0.01", client_order_id="ok-1", filters=FILTERS)
        for kwargs, error in (
            ({"side": "LONG", "order_type": "LIMIT", "price": "100"}, "invalid_side"),
            ({"side": "BUY", "order_type": "STOP", "price": "100"}, "invalid_order_type"),
            ({"side": "BUY", "order_type": "LIMIT", "price": "100", "client_order_id": "bad id"}, "invalid_client_order_id"),
        ):
            with self.subTest(error=error):
                values = {**base, **kwargs}
                with self.assertRaisesRegex(InvalidOrderIntent, error):
                    prepare_order_intent(**values)

    def test_rejects_non_finite_zero_negative_and_boolean_quantity(self):
        for quantity in ("NaN", "Infinity", "0", "-1", True, None):
            with self.subTest(quantity=quantity):
                with self.assertRaises(InvalidOrderIntent):
                    prepare_order_intent(
                        symbol="BTCUSDT", side="BUY", order_type="LIMIT",
                        quantity=quantity, price="100", client_order_id="samer_003",
                        filters=FILTERS,
                    )

    def test_rejects_quantity_outside_exchange_filters(self):
        with self.assertRaisesRegex(InvalidOrderIntent, "quantity_outside_exchange_filters"):
            prepare_order_intent(
                symbol="BTCUSDT", side="BUY", order_type="LIMIT",
                quantity="0.0009", price="100", client_order_id="samer_004",
                filters=FILTERS,
            )

    def test_rejects_limit_price_below_tick_and_market_price_field(self):
        with self.assertRaises(InvalidOrderIntent):
            prepare_order_intent(
                symbol="BTCUSDT", side="BUY", order_type="LIMIT",
                quantity="1", price="0.01", client_order_id="samer_005",
                filters=FILTERS,
            )
        with self.assertRaisesRegex(InvalidOrderIntent, "market_order_must_not_include_limit_price"):
            prepare_order_intent(
                symbol="BTCUSDT", side="BUY", order_type="MARKET",
                quantity="1", price="100", market_reference_price="100",
                client_order_id="samer_006", filters=FILTERS,
            )

    def test_rejects_below_minimum_notional(self):
        with self.assertRaisesRegex(InvalidOrderIntent, "notional_below_exchange_minimum"):
            prepare_order_intent(
                symbol="BTCUSDT", side="BUY", order_type="LIMIT",
                quantity="0.01", price="100", client_order_id="samer_007",
                filters=ContractFilters(
                    tick_size=Decimal("0.1"), step_size=Decimal("0.001"),
                    min_qty=Decimal("0.001"), max_qty=Decimal("100"),
                    min_notional=Decimal("5"),
                ),
            )

    def test_live_capabilities_are_not_enabled_by_environment_or_credentials(self):
        self.assertFalse(LIVE_SUBMISSION_IMPLEMENTED)
        self.assertFalse(TESTNET_CERTIFIED)
        self.assertFalse(INDEPENDENT_KILL_SWITCH_CERTIFIED)

    def test_submit_and_cancel_always_fail_closed(self):
        import asyncio
        adapter = ToobitExecutionAdapter()
        order = adapter.prepare(
            symbol="BTCUSDT", side="BUY", order_type="LIMIT",
            quantity="0.1", price="100", client_order_id="samer_008",
            filters=FILTERS,
        )
        with self.assertRaisesRegex(LiveExecutionBlocked, "LIVE_SUBMISSION_NOT_IMPLEMENTED"):
            asyncio.run(adapter.submit(order))
        with self.assertRaises(LiveExecutionBlocked):
            asyncio.run(adapter.cancel("BTC-SWAP-USDT", "samer_008"))


if __name__ == "__main__":
    unittest.main()
