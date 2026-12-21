import unittest

from app.live_signal_bridge import (
    LiveSignalPreflightError,
    _fetch_open_tpsl_snapshot_for_positions,
)


class SymbolScopedLiveRiskTpslSnapshotTests(unittest.IsolatedAsyncioTestCase):
    class FakeAlgoClient:
        def __init__(self):
            self.symbols = []

        async def list_open_algo_orders_all(self, *, symbol, page_size, max_pages):
            self.symbols.append(symbol)
            return {
                "code": 200,
                "data": [{"symbol": symbol, "stopOrderType": "STOP_LOSS"}],
                "source": "FAKE_SYMBOL_SCOPED",
            }

    async def test_fetches_each_unique_open_position_symbol_independently(self):
        client = self.FakeAlgoClient()
        result = await _fetch_open_tpsl_snapshot_for_positions(
            client,
            {"code": 200, "data": [
                {"symbol": "BTC-SWAP-USDT", "position": "2"},
                {"symbol": "BTC-SWAP-USDT", "position": "1"},
                {"symbol": "ETH-SWAP-USDT", "position": "0.5"},
                {"symbol": "XRP-SWAP-USDT", "position": "0"},
            ]},
        )
        self.assertEqual(client.symbols, ["BTC-SWAP-USDT", "ETH-SWAP-USDT"])
        self.assertEqual(len(result["data"]), 2)
        self.assertEqual(
            result["source"], "V2_SYMBOL_SCOPED_OPEN_ALGO_ORDERS"
        )

    async def test_no_open_positions_returns_empty_verified_shape_without_requests(self):
        client = self.FakeAlgoClient()
        result = await _fetch_open_tpsl_snapshot_for_positions(
            client,
            {"code": 200, "data": [
                {"symbol": "BTC-SWAP-USDT", "position": "0"},
            ]},
        )
        self.assertEqual(client.symbols, [])
        self.assertEqual(result["data"], [])

    async def test_invalid_open_position_symbol_fails_closed(self):
        client = self.FakeAlgoClient()
        with self.assertRaisesRegex(
            LiveSignalPreflightError, "invalid_open_position_symbol"
        ):
            await _fetch_open_tpsl_snapshot_for_positions(
                client,
                {"code": 200, "data": [
                    {"symbol": "BTC/USDT", "position": "1"},
                ]},
            )

    async def test_symbol_mismatch_in_exchange_snapshot_fails_closed(self):
        class MismatchedClient:
            async def list_open_algo_orders_all(self, *, symbol, page_size, max_pages):
                return {
                    "code": 200,
                    "data": [{"symbol": "ETH-SWAP-USDT"}],
                }

        with self.assertRaisesRegex(
            LiveSignalPreflightError, "open_tpsl_symbol_mismatch"
        ):
            await _fetch_open_tpsl_snapshot_for_positions(
                MismatchedClient(),
                {"code": 200, "data": [
                    {"symbol": "BTC-SWAP-USDT", "position": "1"},
                ]},
            )


if __name__ == "__main__":
    unittest.main()
