import unittest
from unittest.mock import AsyncMock, patch

from app import main


class _Response:
    def raise_for_status(self):
        return None

    def json(self):
        valid = "a" * 64
        return [42, None, {"txid": valid}, {"txid": 7}, "not-a-txid"]


class _Client:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def get(self, url):
        return _Response()


class MempoolFeedTests(unittest.IsolatedAsyncioTestCase):
    async def test_malformed_recent_entries_are_ignored(self):
        with (
            patch.object(main.httpx, "AsyncClient", return_value=_Client()),
            patch.object(main, "fetch_mempool_tx", new=AsyncMock(return_value={
                "output_value_btc": 125.0, "txid": "a" * 64
            })) as fetch_tx,
        ):
            result = await main.collect_intelligence_whales(100.0)

        self.assertEqual(result["status"], "connected")
        self.assertEqual(result["transactions_checked"], 1)
        self.assertEqual(result["count"], 1)
        fetch_tx.assert_awaited_once_with(unittest.mock.ANY, "a" * 64)

if __name__ == "__main__":
    unittest.main()
