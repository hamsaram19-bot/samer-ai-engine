import unittest
from decimal import Decimal

from fastapi import HTTPException

from app import toobit_live_adapter as adapter
from app.live_signal_bridge import _validate_symbol_leverage


class ManualLeverageTests(unittest.TestCase):
    def test_non_openable_contract_is_rejected(self):
        for status in ("ONLINE", "API_TRADE_FORBIDDEN", "OPEN_FORBIDDEN", "OFFLINE"):
            with self.subTest(status=status):
                with self.assertRaises(HTTPException) as raised:
                    adapter._require_openable_contract({"status": status, "can_open": False})
                self.assertEqual(raised.exception.status_code, 409)

    def test_close_forbidden_contract_is_rejected_for_protected_entry(self):
        with self.assertRaises(HTTPException) as raised:
            adapter._require_openable_contract({
                "status": "CLOSE_FORBIDDEN", "can_open": True, "can_close": False
            })
        self.assertEqual(raised.exception.status_code, 409)

    def test_missing_close_permission_fails_closed(self):
        with self.assertRaises(HTTPException):
            adapter._require_openable_contract({"status": "TRADING", "can_open": True})

    def test_owner_selected_leverage_is_not_capped_in_application(self):
        self.assertEqual(
            _validate_symbol_leverage(
                [{"symbolId": "BTC-SWAP-USDT", "leverage": "10"}],
                "BTC-SWAP-USDT",
            ),
            Decimal("10"),
        )


if __name__ == "__main__":
    unittest.main()
