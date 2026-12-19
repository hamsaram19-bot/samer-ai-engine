import unittest
from decimal import Decimal

from app.live_execution import (
    ContractFilters,
    InvalidOrderIntent,
    LiveExecutionBlocked,
    LocalOrderReconciliationBook,
    OrderLifecycleError,
    OrderState,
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

    def test_market_quantity_order_needs_no_client_reference_price(self):
        order = prepare_order_intent(
            symbol="ETHUSDT", side="SELL", order_type="MARKET",
            quantity="0.01", client_order_id="samer_002", filters=FILTERS,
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

    def test_quantity_order_does_not_apply_value_quantity_min_notional(self):
        order = prepare_order_intent(
            symbol="BTCUSDT", side="BUY", order_type="LIMIT",
            quantity="0.01", price="100", client_order_id="samer_007",
            filters=ContractFilters(
                tick_size=Decimal("0.1"), step_size=Decimal("0.001"),
                min_qty=Decimal("0.001"), max_qty=Decimal("100"),
                min_notional=Decimal("5000"),
            ),
        )
        self.assertEqual(order.quantity, "0.01")

    def test_filters_load_directly_from_toobit_contract_spec(self):
        filters = ContractFilters.from_toobit_spec({
            "quantity_unit": "contracts",
            "lot_size_unit": "underlying_asset",
            "inverse": False,
            "can_open": True,
            "tick_size_price": "0.1",
            "step_size_underlying": "0.001",
            "min_qty_underlying": "0.001",
            "max_qty_underlying": "100",
            "min_notional_usdt": "0",
            "contract_multiplier": "0.01",
            "quantity_precision_step": "0.1",
        })
        order = prepare_order_intent(
            symbol="ETHUSDT", side="BUY", order_type="LIMIT",
            quantity="0.1", price="2000", client_order_id="spec_loaded_01",
            filters=filters,
        )
        self.assertEqual(order.quantity, "0.1")

    def test_filters_reject_unexpected_toobit_quantity_units(self):
        with self.assertRaisesRegex(InvalidOrderIntent, "invalid_toobit_contract_spec"):
            ContractFilters.from_toobit_spec({
                "quantity_unit": "underlying_asset",
                "lot_size_unit": "contracts",
            })

    def test_filters_reject_contracts_that_are_not_openable(self):
        spec = {
            "quantity_unit": "contracts",
            "lot_size_unit": "underlying_asset",
            "inverse": False,
            "can_open": False,
        }
        with self.assertRaisesRegex(InvalidOrderIntent, "invalid_toobit_contract_spec"):
            ContractFilters.from_toobit_spec(spec)

    def test_toobit_contract_quantity_converts_to_underlying_lot_size(self):
        filters = ContractFilters(
            tick_size=Decimal("0.1"),
            step_size=Decimal("0.001"),
            min_qty=Decimal("0.001"),
            max_qty=Decimal("100"),
            contract_multiplier=Decimal("0.01"),
            min_qty_underlying=Decimal("0.001"),
            max_qty_underlying=Decimal("100"),
            step_size_underlying=Decimal("0.001"),
            quantity_precision=Decimal("0.1"),
        )
        order = prepare_order_intent(
            symbol="ETHUSDT", side="BUY", order_type="LIMIT",
            quantity="0.19", price="2000", client_order_id="toobit_qty_01",
            filters=filters,
        )
        self.assertEqual(order.quantity, "0.1")
        self.assertEqual(Decimal(order.quantity) * filters.contract_multiplier, Decimal("0.001"))

    def test_toobit_contract_quantity_rejects_underlying_step_mismatch(self):
        filters = ContractFilters(
            tick_size=Decimal("0.1"),
            step_size=Decimal("0.001"),
            min_qty=Decimal("0.001"),
            max_qty=Decimal("100"),
            contract_multiplier=Decimal("0.012"),
            min_qty_underlying=Decimal("0.001"),
            max_qty_underlying=Decimal("100"),
            step_size_underlying=Decimal("0.001"),
            quantity_precision=Decimal("0.1"),
        )
        with self.assertRaisesRegex(InvalidOrderIntent, "quantity_outside_exchange_filters"):
            prepare_order_intent(
                symbol="ETHUSDT", side="BUY", order_type="LIMIT",
                quantity="0.25", price="2000", client_order_id="toobit_qty_02",
                filters=filters,
            )


    def _intent(self, client_order_id="ledger_001"):
        return prepare_order_intent(
            symbol="BTCUSDT", side="BUY", order_type="LIMIT",
            quantity="1", price="100", client_order_id=client_order_id,
            filters=ContractFilters(
                tick_size=Decimal("0.1"), step_size=Decimal("0.001"),
                min_qty=Decimal("0.001"), max_qty=Decimal("100"),
            ),
        )

    def test_duplicate_client_id_is_idempotent_and_conflicting_intent_rejected(self):
        book = LocalOrderReconciliationBook()
        first = book.register_submission(self._intent())
        second = book.register_submission(self._intent())
        self.assertIs(first, second)
        with self.assertRaisesRegex(OrderLifecycleError, "client_order_id_conflict"):
            book.register_submission(prepare_order_intent(
                symbol="ETHUSDT", side="BUY", order_type="LIMIT",
                quantity="1", price="100", client_order_id="ledger_001",
                filters=ContractFilters(Decimal("0.1"), Decimal("0.001"), Decimal("0.001"), Decimal("100")),
            ))

    def test_partial_fill_then_full_fill_is_monotonic(self):
        book = LocalOrderReconciliationBook()
        book.register_submission(self._intent())
        partial = book.apply_exchange_update("ledger_001", status="PARTIALLY_FILLED", executed_quantity="0.4")
        self.assertEqual(partial.state, OrderState.PARTIALLY_FILLED)
        filled = book.apply_exchange_update("ledger_001", status="FILLED", executed_quantity="1")
        self.assertEqual(filled.state, OrderState.FILLED)
        self.assertEqual(filled.executed_quantity, Decimal("1"))

    def test_rejects_fill_regression_and_overfill(self):
        book = LocalOrderReconciliationBook()
        book.register_submission(self._intent())
        book.apply_exchange_update("ledger_001", status="PARTIALLY_FILLED", executed_quantity="0.4")
        with self.assertRaisesRegex(OrderLifecycleError, "executed_quantity_regressed"):
            book.apply_exchange_update("ledger_001", status="PARTIALLY_FILLED", executed_quantity="0.3")
        with self.assertRaisesRegex(OrderLifecycleError, "executed_quantity_exceeds_original"):
            book.apply_exchange_update("ledger_001", status="FILLED", executed_quantity="1.1")

    def test_acknowledgement_does_not_clear_pending_cancel(self):
        book = LocalOrderReconciliationBook()
        book.register_submission(self._intent())
        book.acknowledge("ledger_001", "exchange-1")
        book.request_cancel("ledger_001")
        book.acknowledge("ledger_001", "exchange-1")
        self.assertEqual(book.get("ledger_001").state, OrderState.CANCEL_PENDING)

    def test_partial_fill_racing_with_cancel_preserves_pending_cancel(self):
        book = LocalOrderReconciliationBook()
        book.register_submission(self._intent())
        book.acknowledge("ledger_001", "exchange-1")
        book.request_cancel("ledger_001")
        updated = book.apply_exchange_update(
            "ledger_001", status="PARTIALLY_FILLED", executed_quantity="0.25"
        )
        self.assertEqual(updated.state, OrderState.CANCEL_PENDING)
        self.assertEqual(updated.executed_quantity, Decimal("0.25"))
        canceled = book.apply_exchange_update(
            "ledger_001", status="CANCELED", executed_quantity="0.25"
        )
        self.assertEqual(canceled.state, OrderState.CANCELED)


    def test_cancel_intent_survives_unknown_then_new_exchange_update(self):
        book = LocalOrderReconciliationBook()
        book.register_submission(self._intent())
        book.acknowledge("ledger_001", "exchange-1")
        book.request_cancel("ledger_001")
        book.mark_unknown("ledger_001")
        self.assertEqual(book.get("ledger_001").state, OrderState.UNKNOWN)
        updated = book.apply_exchange_update(
            "ledger_001", status="NEW", executed_quantity="0"
        )
        self.assertEqual(updated.state, OrderState.CANCEL_PENDING)
        self.assertTrue(updated.cancel_requested)

    def test_cancel_intent_survives_unknown_then_partial_fill(self):
        book = LocalOrderReconciliationBook()
        book.register_submission(self._intent())
        book.acknowledge("ledger_001", "exchange-1")
        book.request_cancel("ledger_001")
        book.mark_unknown("ledger_001")
        updated = book.apply_exchange_update(
            "ledger_001", status="PARTIALLY_FILLED", executed_quantity="0.2"
        )
        self.assertEqual(updated.state, OrderState.CANCEL_PENDING)
        self.assertEqual(updated.executed_quantity, Decimal("0.2"))


    def test_partial_fill_survives_unknown_then_late_acknowledgement(self):
        book = LocalOrderReconciliationBook()
        book.register_submission(self._intent())
        book.acknowledge("ledger_001", "exchange-1")
        book.apply_exchange_update(
            "ledger_001", status="PARTIALLY_FILLED", executed_quantity="0.35"
        )
        book.mark_unknown("ledger_001")
        acknowledged = book.acknowledge("ledger_001", "exchange-1")
        self.assertEqual(acknowledged.state, OrderState.PARTIALLY_FILLED)
        self.assertEqual(acknowledged.executed_quantity, Decimal("0.35"))

    def test_partial_fill_and_cancel_intent_survive_unknown_then_late_ack(self):
        book = LocalOrderReconciliationBook()
        book.register_submission(self._intent())
        book.acknowledge("ledger_001", "exchange-1")
        book.apply_exchange_update(
            "ledger_001", status="PARTIALLY_FILLED", executed_quantity="0.35"
        )
        book.request_cancel("ledger_001")
        book.mark_unknown("ledger_001")
        acknowledged = book.acknowledge("ledger_001", "exchange-1")
        self.assertEqual(acknowledged.state, OrderState.CANCEL_PENDING)
        self.assertEqual(acknowledged.executed_quantity, Decimal("0.35"))

    def test_cancel_race_allows_final_canceled_quantity_to_include_partial_fill(self):
        book = LocalOrderReconciliationBook()
        book.register_submission(self._intent())
        book.acknowledge("ledger_001", "exchange-1")
        book.request_cancel("ledger_001")
        canceled = book.apply_exchange_update("ledger_001", status="CANCELED", executed_quantity="0.25")
        self.assertEqual(canceled.state, OrderState.CANCELED)
        self.assertEqual(canceled.executed_quantity, Decimal("0.25"))

    def test_unknown_state_requires_reconciliation_and_terminal_state_is_immutable(self):
        book = LocalOrderReconciliationBook()
        book.register_submission(self._intent())
        self.assertEqual(book.mark_unknown("ledger_001").state, OrderState.UNKNOWN)
        book.apply_exchange_update("ledger_001", status="NEW", executed_quantity="0")
        book.apply_exchange_update("ledger_001", status="FILLED", executed_quantity="1")
        with self.assertRaisesRegex(OrderLifecycleError, "terminal_order_update_conflict"):
            book.apply_exchange_update("ledger_001", status="CANCELED", executed_quantity="1")

    def test_rejects_invalid_fill_state_combinations(self):
        book = LocalOrderReconciliationBook()
        book.register_submission(self._intent())
        with self.assertRaisesRegex(OrderLifecycleError, "filled_quantity_mismatch"):
            book.apply_exchange_update("ledger_001", status="FILLED", executed_quantity="0.5")
        with self.assertRaisesRegex(OrderLifecycleError, "rejected_order_has_execution"):
            book.apply_exchange_update("ledger_001", status="REJECTED", executed_quantity="0.1")
        with self.assertRaisesRegex(OrderLifecycleError, "invalid_partial_fill_quantity"):
            book.apply_exchange_update("ledger_001", status="PARTIALLY_FILLED", executed_quantity="1")

    def test_cancel_is_not_allowed_before_acknowledgement(self):
        book = LocalOrderReconciliationBook()
        book.register_submission(self._intent())
        with self.assertRaisesRegex(OrderLifecycleError, "cancel_not_allowed_in_current_state"):
            book.request_cancel("ledger_001")

    def test_exchange_order_id_cannot_change(self):
        book = LocalOrderReconciliationBook()
        book.register_submission(self._intent())
        book.acknowledge("ledger_001", "exchange-1")
        with self.assertRaisesRegex(OrderLifecycleError, "exchange_order_id_conflict"):
            book.acknowledge("ledger_001", "exchange-2")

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
