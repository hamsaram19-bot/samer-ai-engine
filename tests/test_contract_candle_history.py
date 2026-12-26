import tempfile
import unittest
from pathlib import Path

from app.contract_candle_history import (
    ContractCandleHistoryError,
    contract_candle_history_count,
    contract_candle_history_counts,
    load_contract_candle_history,
    merge_contract_candle_history,
    persist_contract_candles,
)


class ContractCandleHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.temp.name) / "contract-history.sqlite")
        self.interval = 900_000
        self.now = 1_800_000_000_000
        self.last_closed = (self.now // self.interval) * self.interval - self.interval

    def tearDown(self):
        self.temp.cleanup()

    def candle(self, stamp, close="100", volume="12.5"):
        return {
            "time": stamp, "open": "100", "high": "102",
            "low": "98", "close": close, "volume": volume,
        }

    def test_persists_real_contract_ohlcv_and_upserts_duplicates(self):
        stamps = [self.last_closed - index * self.interval for index in range(3, -1, -1)]
        initial = [self.candle(stamp) for stamp in stamps]
        first = persist_contract_candles(
            "BTC-SWAP-USDT", "15m", initial, db_path=self.path, now_ms=self.now
        )
        self.assertEqual(first["upserted"], 4)
        self.assertEqual(first["source"], "TOOBIT_USDT_M_CONTRACT_KLINE_BASE_VOLUME")
        self.assertEqual(contract_candle_history_count(
            "BTC-SWAP-USDT", "15m", db_path=self.path
        ), 4)

        persist_contract_candles(
            "BTC-SWAP-USDT", "15m",
            [self.candle(stamps[-1], close="100.75", volume="15.25")],
            db_path=self.path, now_ms=self.now,
        )
        loaded = load_contract_candle_history(
            "BTC-SWAP-USDT", "15m", limit=10, db_path=self.path
        )
        self.assertEqual([row["time"] for row in loaded], stamps)
        self.assertEqual(loaded[-1]["close"], 100.75)
        self.assertEqual(loaded[-1]["volume"], 15.25)

    def test_skips_open_misaligned_old_and_invalid_candles(self):
        stamp = self.last_closed
        candles = [
            self.candle(stamp),
            self.candle(stamp + self.interval),  # open candle
            self.candle(stamp - 1),  # misaligned
            self.candle(stamp - 91 * 86_400_000),  # outside retention
            {**self.candle(stamp - self.interval), "high": "90"},
        ]
        result = persist_contract_candles(
            "BTC-SWAP-USDT", "15m", candles, db_path=self.path,
            now_ms=self.now, retention_days=90,
        )
        self.assertEqual(result["upserted"], 1)
        self.assertEqual(result["skipped"], 4)

    def test_batched_counts_cover_empty_and_persisted_symbols(self):
        stamp = self.last_closed
        persist_contract_candles(
            "BTC-SWAP-USDT", "15m", [self.candle(stamp)],
            db_path=self.path, now_ms=self.now,
        )
        self.assertEqual(
            contract_candle_history_counts(
                ["BTC-SWAP-USDT", "DOGE-SWAP-USDT", "BTC-SWAP-USDT"],
                "15m", db_path=self.path,
            ),
            {"BTC-SWAP-USDT": 1, "DOGE-SWAP-USDT": 0},
        )
        self.assertEqual(
            contract_candle_history_counts([], "15m", db_path=self.path),
            {},
        )

    def test_merge_prefers_exchange_and_discards_gapped_older_prefix(self):
        old = self.last_closed - 4 * self.interval
        stored = [self.candle(old), self.candle(old + self.interval)]
        exchange = [
            self.candle(self.last_closed - self.interval, close="101"),
            self.candle(self.last_closed, close="102"),
            self.candle(self.last_closed, close="103", volume="20"),
        ]
        merged = merge_contract_candle_history(
            stored, exchange, interval="15m", limit=10
        )
        self.assertEqual(
            [row["time"] for row in merged],
            [self.last_closed - self.interval, self.last_closed],
        )
        self.assertEqual(merged[-1]["close"], "103")
        self.assertEqual(merged[-1]["volume"], "20")

    def test_requires_durable_storage_and_valid_limits(self):
        with self.assertRaises(ContractCandleHistoryError):
            contract_candle_history_count("BTC-SWAP-USDT", db_path=":memory:")
        with self.assertRaises(ContractCandleHistoryError):
            load_contract_candle_history("BTC-SWAP-USDT", limit=True, db_path=self.path)
        with self.assertRaises(ContractCandleHistoryError):
            merge_contract_candle_history([], [], interval="15m", limit=0)


if __name__ == "__main__":
    unittest.main()
