import unittest

from app.toobit_tpsl_lifecycle import (
    ProtectionVerificationError,
    verify_effective_stop_loss,
    verify_effective_take_profit,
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

    def test_quantity_or_trigger_mismatch_fails(self):
        self.payload["data"][0]["origQty"] = "0.02"
        with self.assertRaisesRegex(ProtectionVerificationError, "effective_stop_loss_missing"):
            verify_effective_stop_loss(self.payload, **self.expected)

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

    def test_exact_active_take_profit_is_verified(self):
        result = verify_effective_take_profit(self.payload, **self.expected)
        self.assertEqual(result["verified"], "true")
        self.assertEqual(result["order_id"], "algo-tp-9001")

    def test_missing_or_wrong_quantity_take_profit_fails(self):
        self.payload["data"][0]["origQty"] = "0.02"
        with self.assertRaisesRegex(ProtectionVerificationError, "effective_take_profit_missing"):
            verify_effective_take_profit(self.payload, **self.expected)

    def test_duplicate_take_profit_fails_as_ambiguous(self):
        self.payload["data"].append(dict(self.payload["data"][0]))
        with self.assertRaisesRegex(ProtectionVerificationError, "effective_take_profit_ambiguous"):
            verify_effective_take_profit(self.payload, **self.expected)

    def test_inactive_take_profit_fails(self):
        self.payload["data"][0]["status"] = "ORDER_FILLED"
        with self.assertRaisesRegex(ProtectionVerificationError, "effective_take_profit_missing"):
            verify_effective_take_profit(self.payload, **self.expected)
