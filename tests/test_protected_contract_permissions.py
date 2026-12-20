import unittest
from fastapi import HTTPException

from app.live_signal_bridge import LiveSignalPreflightError, _require_openable_contract as bridge_guard
from app.toobit_live_adapter import _require_openable_contract as adapter_guard


class ProtectedContractPermissionTests(unittest.TestCase):
    def test_trading_contract_allows_protected_entry(self):
        spec = {"status": "TRADING", "can_open": True, "can_close": True}
        bridge_guard(spec)
        adapter_guard(spec)

    def test_close_forbidden_contract_is_rejected_by_both_live_gates(self):
        spec = {"status": "CLOSE_FORBIDDEN", "can_open": True, "can_close": False}
        with self.assertRaises(LiveSignalPreflightError):
            bridge_guard(spec)
        with self.assertRaises(HTTPException) as caught:
            adapter_guard(spec)
        self.assertEqual(caught.exception.status_code, 409)

    def test_missing_close_permission_fails_closed(self):
        spec = {"status": "UNKNOWN", "can_open": True}
        with self.assertRaises(LiveSignalPreflightError):
            bridge_guard(spec)
        with self.assertRaises(HTTPException):
            adapter_guard(spec)

    def test_open_forbidden_contract_is_rejected_by_both_live_gates(self):
        spec = {"status": "OPEN_FORBIDDEN", "can_open": False, "can_close": True}
        with self.assertRaises(LiveSignalPreflightError):
            bridge_guard(spec)
        with self.assertRaises(HTTPException):
            adapter_guard(spec)


if __name__ == "__main__":
    unittest.main()
