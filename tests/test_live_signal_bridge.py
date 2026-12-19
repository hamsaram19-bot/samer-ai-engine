import unittest
from decimal import Decimal

from app.live_signal_bridge import (
    LiveSignalPreflightError,
    _clean_credential,
    _d,
    _floor_step,
    prepare_live_signal,
)


class LiveSignalBridgeTests(unittest.IsolatedAsyncioTestCase):
    def test_credential_cleanup_preserves_valid_key_characters(self):
        self.assertEqual(
            _clean_credential("  tRnfV-123\\t\\r\\n\\v\\f "),
            "tRnfV-123",
        )

    def test_floor_step_uses_decimal_rounding_down(self):
        self.assertEqual(
            _floor_step(Decimal("1.239"), Decimal("0.01")),
            Decimal("1.23"),
        )

    def test_floor_step_rejects_non_positive_step(self):
        with self.assertRaisesRegex(LiveSignalPreflightError, "invalid_exchange_quantity_step"):
            _floor_step(Decimal("1"), Decimal("0"))

    def test_decimal_parser_rejects_nan_and_boolean(self):
        with self.assertRaises(LiveSignalPreflightError):
            _d("NaN", "value")
        with self.assertRaises(LiveSignalPreflightError):
            _d(True, "value")

    async def test_invalid_signal_fails_before_credentials_or_network(self):
        with self.assertRaisesRegex(LiveSignalPreflightError, "invalid_futures_symbol"):
            await prepare_live_signal({
                "symbol": "not-a-contract",
                "side": "LONG",
                "entry_price": "100",
                "atr": "2",
            })


if __name__ == "__main__":
    unittest.main()
