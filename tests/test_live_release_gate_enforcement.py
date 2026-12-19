import unittest
from unittest.mock import patch

from fastapi import HTTPException, Response

from app import live_execution as gates
from app import toobit_live_adapter as adapter


class LiveReleaseGateTests(unittest.TestCase):
    def test_every_release_certification_is_required(self):
        names = (
            "LIVE_SUBMISSION_IMPLEMENTED",
            "TESTNET_CERTIFIED",
            "INDEPENDENT_KILL_SWITCH_CERTIFIED",
            "LIVE_RISK_GATE_CERTIFIED",
        )
        with patch.multiple(gates, **{name: True for name in names}):
            self.assertTrue(gates.live_release_gates_satisfied())
            for missing in names:
                with patch.object(gates, missing, False):
                    self.assertFalse(gates.live_release_gates_satisfied())

    def test_default_release_gate_is_closed(self):
        self.assertFalse(gates.live_release_gates_satisfied())


class LiveOrderRouteGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_order_route_rejects_before_credentials_or_exchange(self):
        with (
            patch.object(adapter, "_authorize"),
            patch.object(adapter, "live_execution_must_be_blocked", return_value=False),
            patch.object(adapter, "live_release_gates_satisfied", return_value=False),
            patch.object(adapter, "_credentials") as credentials,
        ):
            with self.assertRaises(HTTPException) as raised:
                await adapter.submit_toobit_live_order(
                    Response(), intent={}, authorization=None
                )
        self.assertEqual(raised.exception.status_code, 503)
        credentials.assert_not_called()


if __name__ == "__main__":
    unittest.main()
