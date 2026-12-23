import unittest
from datetime import datetime, timedelta, timezone

from app.toobit_live_adapter import _read_entry_order_with_history_fallback
from app.toobit_v2_order_client import ToobitV2OrderError


class _HistoryOrderClient:
    def __init__(self, rows, lookup_error):
        self.rows = rows
        self.lookup_error = lookup_error
        self.history_calls = []

    async def get_order(self, **kwargs):
        raise self.lookup_error

    async def list_history_orders(self, **kwargs):
        self.history_calls.append(kwargs)
        return {"code": 200, "data": self.rows}


class HistoryOrderFallbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        self.snapshot = (
            datetime.now(timezone.utc) - timedelta(minutes=10)
        ).isoformat()
        self.client_id = "samer-entry-client-0001"
        self.row = {
            "orderId": "123456",
            "clientOrderId": self.client_id,
            "symbol": "1000SATS-SWAP-USDT",
            "time": str(self.now_ms - 60_000),
            "status": "FILLED",
            "executedQty": "250",
            "side": "BUY_OPEN",
        }
        self.not_found = ToobitV2OrderError(
            "toobit_order_lookup_failed:v2=toobit_http_400:-1130:Data invalid;"
            "v1=toobit_http_400:-2013:Order not found"
        )

    async def test_exact_client_id_history_order_resolves_read_only_lookup(self):
        client = _HistoryOrderClient([self.row], self.not_found)
        result = await _read_entry_order_with_history_fallback(
            client, symbol="1000SATS-SWAP-USDT",
            client_order_id=self.client_id, exchange_order_id=None,
            pre_entry_snapshot_at=self.snapshot, end_time_ms=self.now_ms,
        )
        self.assertEqual(result["source"], "V1_HISTORY_ORDERS_CLIENT_ID_FALLBACK")
        self.assertEqual(result["data"]["orderId"], "123456")
        self.assertEqual(len(client.history_calls), 1)
        self.assertEqual(client.history_calls[0]["symbol"], "1000SATS-SWAP-USDT")

    async def test_wrong_client_id_does_not_match(self):
        row = dict(self.row, clientOrderId="some-other-client")
        client = _HistoryOrderClient([row], self.not_found)
        with self.assertRaisesRegex(ToobitV2OrderError, "history_order_client_id_not_found"):
            await _read_entry_order_with_history_fallback(
                client, symbol="1000SATS-SWAP-USDT",
                client_order_id=self.client_id, exchange_order_id=None,
                pre_entry_snapshot_at=self.snapshot, end_time_ms=self.now_ms,
            )

    async def test_multiple_exact_client_id_matches_fail_closed(self):
        second = dict(self.row, orderId="123457")
        client = _HistoryOrderClient([self.row, second], self.not_found)
        with self.assertRaisesRegex(ToobitV2OrderError, "history_order_client_id_ambiguous"):
            await _read_entry_order_with_history_fallback(
                client, symbol="1000SATS-SWAP-USDT",
                client_order_id=self.client_id, exchange_order_id=None,
                pre_entry_snapshot_at=self.snapshot, end_time_ms=self.now_ms,
            )

    async def test_non_lookup_failure_does_not_trigger_history_scan(self):
        client = _HistoryOrderClient(
            [self.row], ToobitV2OrderError("toobit_order_lookup_failed:transport")
        )
        with self.assertRaisesRegex(ToobitV2OrderError, "transport"):
            await _read_entry_order_with_history_fallback(
                client, symbol="1000SATS-SWAP-USDT",
                client_order_id=self.client_id, exchange_order_id=None,
                pre_entry_snapshot_at=self.snapshot, end_time_ms=self.now_ms,
            )
        self.assertEqual(client.history_calls, [])

    async def test_snapshot_outside_supported_window_fails_closed(self):
        old_snapshot = (
            datetime.now(timezone.utc) - timedelta(days=91)
        ).isoformat()
        client = _HistoryOrderClient([self.row], self.not_found)
        with self.assertRaisesRegex(ToobitV2OrderError, "outside_supported_window"):
            await _read_entry_order_with_history_fallback(
                client, symbol="1000SATS-SWAP-USDT",
                client_order_id=self.client_id, exchange_order_id=None,
                pre_entry_snapshot_at=old_snapshot, end_time_ms=self.now_ms,
            )
        self.assertEqual(client.history_calls, [])


if __name__ == "__main__":
    unittest.main()
