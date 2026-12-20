import unittest
from decimal import Decimal

from app.toobit_tpsl_lifecycle import (
    ProtectionVerificationError,
    verify_effective_stop_loss,
    verify_effective_stop_loss_from_exchange,
    verify_effective_take_profit,
    verify_effective_take_profit_from_exchange,
    verify_position_available_for_full_protection,
)


class PositionAvailabilityVerificationTests(unittest.TestCase):
    def setUp(self):
        self.payload = {"code": 200, "data": [{
            "symbol": "BTC-SWAP-USDT", "side": "LONG",
            "position": "1", "available": "1",
        }]}

    def test_exact_position_and_available_quantity_pass(self):
        available = verify_position_available_for_full_protection(
            self.payload, symbol="BTC-SWAP-USDT",
            position_side="LONG", quantity="1",
        )
        self.assertEqual(available, Decimal("1"))

    def test_reduced_available_quantity_fails(self):
        self.payload["data"][0]["available"] = "0.8"
        with self.assertRaisesRegex(ProtectionVerificationError, "position_not_fully_available"):
            verify_position_available_for_full_protection(
                self.payload, symbol="BTC-SWAP-USDT",
                position_side="LONG", quantity="1",
            )

    def test_changed_position_quantity_fails(self):
        self.payload["data"][0]["position"] = "1.1"
        with self.assertRaisesRegex(ProtectionVerificationError, "position_quantity_changed"):
            verify_position_available_for_full_protection(
                self.payload, symbol="BTC-SWAP-USDT",
                position_side="LONG", quantity="1",
            )

    def test_ambiguous_position_snapshot_fails(self):
        self.payload["data"].append(dict(self.payload["data"][0]))
        with self.assertRaisesRegex(ProtectionVerificationError, "open_position_missing_or_ambiguous"):
            verify_position_available_for_full_protection(
                self.payload, symbol="BTC-SWAP-USDT",
                position_side="LONG", quantity="1",
            )


class EffectiveStopLossTests(unittest.TestCase):
    def setUp(self):
        self.payload = {
            "code": 200,
            "data": [{
                "orderId": "algo-9001",
                "clientOrderId": "toobit-generated-stop-id",
                "stopOrderType": "STOP_LOSS",
                "status": "ORDER_NEW",
                "symbol": "BTC-SWAP-USDT",
                "positionSide": "LONG",
                "side": "SELL",
                "triggerBy": "MARK_PRICE",
                "origQty": "0.01",
                "stopPrice": "64000",
            }],
        }
        self.expected = dict(
            symbol="BTC-SWAP-USDT",
            position_side="LONG",
            close_side="SELL",
            quantity="0.01",
            stop_price="64000",
            trigger_by="MARK_PRICE",
        )

    def test_omitted_trigger_by_uses_toobit_contract_price_default(self):
        self.payload["data"][0].pop("triggerBy")
        expected = {**self.expected, "trigger_by": "CONTRACT_PRICE"}
        result = verify_effective_stop_loss(self.payload, **expected)
        self.assertEqual(result["verified"], "true")
        self.assertEqual(result["trigger_by"], "CONTRACT_PRICE")

    def test_exact_active_stop_is_verified_with_its_own_exchange_ids(self):
        result = verify_effective_stop_loss(self.payload, **self.expected)
        self.assertEqual(result["verified"], "true")
        self.assertEqual(result["status"], "ORDER_NEW")
        self.assertEqual(result["order_id"], "algo-9001")
        self.assertEqual(result["stop_client_order_id"], "toobit-generated-stop-id")

    def test_missing_stop_fails(self):
        self.payload["data"] = []
        with self.assertRaisesRegex(ProtectionVerificationError, "effective_stop_loss_missing"):
            verify_effective_stop_loss(self.payload, **self.expected)

    def test_stop_without_exchange_order_id_fails_closed(self):
        self.payload["data"][0].pop("orderId")
        with self.assertRaisesRegex(ProtectionVerificationError, "missing_exchange_identity"):
            verify_effective_stop_loss(self.payload, **self.expected)

    def test_stop_without_exchange_client_order_id_fails_closed(self):
        self.payload["data"][0].pop("clientOrderId")
        with self.assertRaisesRegex(ProtectionVerificationError, "missing_exchange_identity"):
            verify_effective_stop_loss(self.payload, **self.expected)

    def test_quantity_or_trigger_mismatch_fails(self):
        self.payload["data"][0]["origQty"] = "0.02"
        with self.assertRaisesRegex(ProtectionVerificationError, "effective_stop_loss_missing"):
            verify_effective_stop_loss(self.payload, **self.expected)

    def test_exact_quantity_is_not_full_protection_when_available_is_reduced(self):
        with self.assertRaisesRegex(ProtectionVerificationError, "effective_stop_loss_missing"):
            verify_effective_stop_loss(
                self.payload, **self.expected, available_quantity="0.009"
            )

    def test_duplicate_matching_stops_fail_as_ambiguous(self):
        self.payload["data"].append(dict(self.payload["data"][0]))
        with self.assertRaisesRegex(ProtectionVerificationError, "effective_stop_loss_ambiguous"):
            verify_effective_stop_loss(self.payload, **self.expected)

    def test_toobit_full_position_stop_is_verified_when_all_contracts_are_available(self):
        self.payload["data"][0]["origQty"] = "0"
        result = verify_effective_stop_loss(
            self.payload, **self.expected, available_quantity="0.01"
        )
        self.assertEqual(result["verified"], "true")
        self.assertEqual(result["full_position_close"], "true")

    def test_full_position_stop_is_rejected_when_some_contracts_are_unavailable(self):
        self.payload["data"][0]["origQty"] = "0"
        with self.assertRaisesRegex(ProtectionVerificationError, "effective_stop_loss_missing"):
            verify_effective_stop_loss(
                self.payload, **self.expected, available_quantity="0.009"
            )

    def test_non_active_stop_fails(self):
        self.payload["data"][0]["status"] = "ORDER_PENDING"
        with self.assertRaisesRegex(ProtectionVerificationError, "effective_stop_loss_missing"):
            verify_effective_stop_loss(self.payload, **self.expected)


if __name__ == "__main__":
    unittest.main()


class EffectiveTakeProfitTests(unittest.TestCase):
    def setUp(self):
        self.payload = {"code": 200, "data": [{
            "orderId": "algo-tp-9001",
            "clientOrderId": "toobit-generated-tp-id",
            "stopOrderType": "TAKE_PROFIT",
            "status": "ORDER_NEW",
            "symbol": "BTC-SWAP-USDT",
            "positionSide": "LONG",
            "side": "SELL",
            "triggerBy": "MARK_PRICE",
            "origQty": "0.01",
            "stopPrice": "68000",
        }]}
        self.expected = dict(symbol="BTC-SWAP-USDT", position_side="LONG",
            close_side="SELL", quantity="0.01", take_profit_price="68000",
            trigger_by="MARK_PRICE")

    def test_full_position_take_profit_is_verified_only_with_available_quantity(self):
        self.payload["data"][0]["origQty"] = "0"
        result = verify_effective_take_profit(
            self.payload, **self.expected, available_quantity="0.01"
        )
        self.assertEqual(result["verified"], "true")
        self.assertEqual(result["full_position_close"], "true")

    def test_omitted_trigger_by_uses_toobit_contract_price_default(self):
        self.payload["data"][0].pop("triggerBy")
        expected = {**self.expected, "trigger_by": "CONTRACT_PRICE"}
        result = verify_effective_take_profit(self.payload, **expected)
        self.assertEqual(result["verified"], "true")
        self.assertEqual(result["trigger_by"], "CONTRACT_PRICE")

    def test_exact_active_take_profit_is_verified(self):
        result = verify_effective_take_profit(self.payload, **self.expected)
        self.assertEqual(result["verified"], "true")
        self.assertEqual(result["order_id"], "algo-tp-9001")

    def test_missing_or_wrong_quantity_take_profit_fails(self):
        self.payload["data"][0]["origQty"] = "0.02"
        with self.assertRaisesRegex(ProtectionVerificationError, "effective_take_profit_missing"):
            verify_effective_take_profit(self.payload, **self.expected)

    def test_take_profit_without_exchange_order_id_fails_closed(self):
        self.payload["data"][0].pop("orderId")
        with self.assertRaisesRegex(ProtectionVerificationError, "missing_exchange_identity"):
            verify_effective_take_profit(self.payload, **self.expected)

    def test_take_profit_without_exchange_client_order_id_fails_closed(self):
        self.payload["data"][0].pop("clientOrderId")
        with self.assertRaisesRegex(ProtectionVerificationError, "missing_exchange_identity"):
            verify_effective_take_profit(self.payload, **self.expected)

    def test_exact_quantity_is_not_full_protection_when_available_is_reduced(self):
        with self.assertRaisesRegex(ProtectionVerificationError, "effective_take_profit_missing"):
            verify_effective_take_profit(
                self.payload, **self.expected, available_quantity="0.009"
            )

    def test_duplicate_take_profit_fails_as_ambiguous(self):
        self.payload["data"].append(dict(self.payload["data"][0]))
        with self.assertRaisesRegex(ProtectionVerificationError, "effective_take_profit_ambiguous"):
            verify_effective_take_profit(self.payload, **self.expected)

    def test_inactive_take_profit_fails(self):
        self.payload["data"][0]["status"] = "ORDER_FILLED"
        with self.assertRaisesRegex(ProtectionVerificationError, "effective_take_profit_missing"):
            verify_effective_take_profit(self.payload, **self.expected)


class ExchangeStopLossVerificationTests(unittest.IsolatedAsyncioTestCase):
    class FakeClient:
        def __init__(self, *, position="0.01", available="0.01", orig_qty="0"):
            self.position = position
            self.available = available
            self.orig_qty = orig_qty

        async def get_positions(self, *, symbol, side):
            return {"code": 200, "data": [{
                "symbol": symbol, "side": side,
                "position": self.position, "available": self.available,
            }]}

        async def list_open_algo_orders(self, *, symbol):
            return {"code": 200, "source": "V1_OPEN_ORDERS_FALLBACK", "data": [{
                "orderId": "algo-1", "clientOrderId": "sl-1",
                "symbol": symbol, "positionSide": "LONG", "side": "SELL",
                "status": "ORDER_NEW", "stopOrderType": "STOP_LOSS",
                "triggerBy": "MARK_PRICE", "origQty": self.orig_qty,
                "stopPrice": "64000",
            }]}

    async def test_full_position_stop_requires_matching_live_position_snapshot(self):
        result = await verify_effective_stop_loss_from_exchange(
            self.FakeClient(), symbol="BTC-SWAP-USDT", position_side="LONG",
            close_side="SELL", quantity="0.01", stop_price="64000",
            trigger_by="MARK_PRICE",
        )
        self.assertEqual(result["verified"], "true")
        self.assertEqual(result["full_position_close"], "true")
        self.assertEqual(result["source"], "V1_OPEN_ORDERS_FALLBACK")
        self.assertEqual(result["available_quantity"], "0.01")

    async def test_stop_verification_fails_if_available_position_is_smaller(self):
        with self.assertRaisesRegex(ProtectionVerificationError, "position_not_fully_available"):
            await verify_effective_stop_loss_from_exchange(
                self.FakeClient(available="0.009"),
                symbol="BTC-SWAP-USDT", position_side="LONG",
                close_side="SELL", quantity="0.01", stop_price="64000",
                trigger_by="MARK_PRICE",
            )

    async def test_stop_verification_fails_if_position_quantity_changed(self):
        with self.assertRaisesRegex(ProtectionVerificationError, "position_quantity_changed"):
            await verify_effective_stop_loss_from_exchange(
                self.FakeClient(position="0.02"),
                symbol="BTC-SWAP-USDT", position_side="LONG",
                close_side="SELL", quantity="0.01", stop_price="64000",
                trigger_by="MARK_PRICE",
            )


class ExchangeTakeProfitVerificationTests(unittest.IsolatedAsyncioTestCase):
    class FakeClient:
        async def get_positions(self, *, symbol, side):
            return {"code": 200, "data": [{
                "symbol": symbol, "side": side,
                "position": "0.01", "available": "0.01",
            }]}

        async def list_open_algo_orders(self, *, symbol):
            return {"code": 200, "source": "V1_OPEN_ORDERS_FALLBACK", "data": [{
                "orderId": "algo-tp-1", "clientOrderId": "tp-1",
                "symbol": symbol, "positionSide": "LONG", "side": "SELL",
                "status": "ORDER_NEW", "stopOrderType": "TAKE_PROFIT",
                "triggerBy": "MARK_PRICE", "origQty": "0",
                "stopPrice": "68000",
            }]}

    async def test_full_position_take_profit_requires_live_position_snapshot(self):
        result = await verify_effective_take_profit_from_exchange(
            self.FakeClient(), symbol="BTC-SWAP-USDT", position_side="LONG",
            close_side="SELL", quantity="0.01", take_profit_price="68000",
            trigger_by="MARK_PRICE",
        )
        self.assertEqual(result["verified"], "true")
        self.assertEqual(result["full_position_close"], "true")
        self.assertEqual(result["source"], "V1_OPEN_ORDERS_FALLBACK")
