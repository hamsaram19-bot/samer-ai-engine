import unittest

from app.toobit_tpsl_lifecycle import (
    ProtectionVerificationError,
    verify_effective_stop_loss,
)


class EffectiveStopLossTests(unittest.TestCase):
    def setUp(self):
        self.payload = {
            "code": 200,
            "data": [{
                "clientOrderId": "samer-live-001",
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
            client_order_id="samer-live-001",
            position_side="LONG",
            close_side="SELL",
            quantity="0.01",
            stop_price="64000",
            trigger_by="MARK_PRICE",
        )

    def test_exact_active_stop_is_verified(self):
        result = verify_effective_stop_loss(self.payload, **self.expected)
        self.assertEqual(result["verified"], "true")
        self.assertEqual(result["status"], "ORDER_NEW")

    def test_missing_stop_fails_closed(self):
        self.payload["data"] = []
        with self.assertRaisesRegex(
            ProtectionVerificationError, "effective_stop_loss_missing_or_ambiguous"
        ):
            verify_effective_stop_loss(self.payload, **self.expected)

    def test_quantity_or_trigger_mismatch_fails_closed(self):
        self.payload["data"][0]["origQty"] = "0.02"
        with self.assertRaisesRegex(ProtectionVerificationError, "mismatch"):
            verify_effective_stop_loss(self.payload, **self.expected)

    def test_duplicate_matching_stops_fail_closed(self):
        self.payload["data"].append(dict(self.payload["data"][0]))
        with self.assertRaisesRegex(ProtectionVerificationError, "ambiguous"):
            verify_effective_stop_loss(self.payload, **self.expected)

    def test_non_active_stop_fails_closed(self):
        self.payload["data"][0]["status"] = "ORDER_PENDING"
        with self.assertRaisesRegex(ProtectionVerificationError, "mismatch"):
            verify_effective_stop_loss(self.payload, **self.expected)


if __name__ == "__main__":
    unittest.main()
