import tempfile
import unittest
from pathlib import Path

from app.traded_candle_history import (
    TradedCandleHistoryError,
    load_traded_contract_candles,
    merge_traded_contract_candles,
    persist_traded_contract_candles,
)


class TradedCandleHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.temp.name) / "traded-history.sqlite")
        self.interval = 900_000
        self.now = 1_800_000_000_000
        self.last_closed = (self.now // self.interval) * self.interval - self.interval

    def tearDown(self):
        self.temp.cleanup()

    def candle(self, stamp, close=100.0):
        return {
            "time": stamp, "open": 100.0, "high": 102.0,
            "low": 98.0, "close": close, "volume": 12.5,
        }

    def test_persists_and_loads_closed_contract_ohlcv_chronologically(self):
        stamps = [self.last_closed - n * self.interval for n in range(3, -1, -1)]
        result = persist_traded_contract_candles(
            "BTC-SWAP-USDT", "15m", [self.candle(stamp) for stamp in stamps],
            db_path=self.path, now_ms=self.now,
        )
        self.assertEqual(result["upserted"], 4)
        self.assertEqual(result["stored_candles"], 4)
        loaded = load_traded_contract_candles(
            "BTC-SWAP-USDT", "15m", limit=10, db_path=self.path,
        )
        self.assertEqual([row["time"] for row in loaded], stamps)
        self.assertEqual(loaded[0]["volume"], 12.5)
        self.assertEqual(result["source"], "TOOBIT_USDT_M_CONTRACT_KLINES")

    def test_rejects_open_misaligned_old_and_invalid_rows(self):
        valid = self.last_closed
        rows = [
            self.candle(valid),
            self.candle(valid + self.interval),  # open
            self.candle(valid - 1),  # misaligned
            self.candle(valid - 91 * 86_400_000),  # outside retention
            {**self.candle(valid - self.interval), "high": 90.0},
        ]
        result = persist_traded_contract_candles(
            "BTC-SWAP-USDT", "15m", rows, db_path=self.path, now_ms=self.now,
        )
        self.assertEqual(result["upserted"], 1)
        self.assertEqual(result["skipped"], 4)

    def test_exchange_rows_override_archive_and_merge_is_bounded(self):
        stamp = self.last_closed
        stored = [self.candle(stamp - self.interval), self.candle(stamp)]
        exchange = [self.candle(stamp, close=101.0), self.candle(stamp + self.interval)]
        merged = merge_traded_contract_candles(stored, exchange, limit=2)
        self.assertEqual([row["time"] for row in merged], [stamp, stamp + self.interval])
        self.assertEqual(merged[0]["close"], 101.0)

    def test_requires_durable_storage_and_valid_limits(self):
        with self.assertRaises(TradedCandleHistoryError):
            load_traded_contract_candles("BTC-SWAP-USDT", db_path=":memory:")
        with self.assertRaises(TradedCandleHistoryError):
            merge_traded_contract_candles([], [], limit=0)


if __name__ == "__main__":
    unittest.main()
