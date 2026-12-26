import tempfile
import unittest
from pathlib import Path

from app.market_candle_history import (
    MarketCandleHistoryError,
    load_market_candle_history,
    market_candle_history_count,
    market_candle_history_counts,
    market_candle_history_coverage,
    market_history_coverage_symbols,
    merge_market_candle_history,
    persist_market_candles,
    mark_market_history_backfill_attempted,
)


class MarketCandleHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.temp.name) / "market-history.sqlite")
        self.interval = 900_000
        self.now = 1_800_000_000_000
        self.last_closed = (self.now // self.interval) * self.interval - self.interval

    def tearDown(self):
        self.temp.cleanup()

    def candle(self, stamp, close="100"):
        return {
            "time": stamp,
            "open": "100",
            "high": "102",
            "low": "98",
            "close": close,
            "volume": "12.5",
        }

    def test_coverage_symbol_filter_keeps_long_scanner_contract_bases(self):
        long_symbol = "LONGBASE12345678901234567890-SWAP-USDT"
        self.assertEqual(
            market_history_coverage_symbols([
                "BTC-SWAP-USDT", long_symbol, "bad symbol", "BTC-SWAP-USDT",
            ]),
            ["BTC-SWAP-USDT", long_symbol],
        )

    def test_persists_closed_candles_and_upserts_by_symbol_interval_time(self):
        stamps = [self.last_closed - index * self.interval for index in range(3, -1, -1)]
        initial = [self.candle(stamp) for stamp in stamps]
        first = persist_market_candles(
            "BTC-SWAP-USDT", "15m", initial, db_path=self.path, now_ms=self.now
        )
        self.assertEqual(first["upserted"], 4)
        self.assertEqual(first["stored_candles"], 4)
        self.assertEqual(market_candle_history_count(
            "BTC-SWAP-USDT", "15m", db_path=self.path
        ), 4)

        updated = [self.candle(stamps[-1], close="100.75")]
        persist_market_candles(
            "BTC-SWAP-USDT", "15m", updated, db_path=self.path, now_ms=self.now
        )
        loaded = load_market_candle_history(
            "BTC-SWAP-USDT", "15m", limit=10, db_path=self.path
        )
        self.assertEqual([row["time"] for row in loaded], stamps)
        self.assertEqual(loaded[-1]["close"], 100.75)

    def test_skips_open_misaligned_old_and_malformed_candles(self):
        valid_stamp = self.last_closed
        candles = [
            self.candle(valid_stamp),
            self.candle(self.last_closed + self.interval),  # still open
            self.candle(valid_stamp - 1),  # misaligned
            self.candle(valid_stamp - 91 * 86_400_000),  # outside retention
            {**self.candle(valid_stamp - self.interval), "high": "90"},  # invalid OHLC
        ]
        result = persist_market_candles(
            "BTC-SWAP-USDT", "15m", candles, db_path=self.path,
            now_ms=self.now, retention_days=90,
        )
        self.assertEqual(result["upserted"], 1)
        self.assertEqual(result["skipped"], 4)
        self.assertEqual(result["stored_candles"], 1)

    def test_batched_counts_cover_archived_and_unseen_symbols(self):
        persist_market_candles(
            "BTC-SWAP-USDT", "15m", [self.candle(self.last_closed)],
            db_path=self.path, now_ms=self.now,
        )
        self.assertEqual(
            market_candle_history_counts(
                ["BTC-SWAP-USDT", "DOGE-SWAP-USDT", "BTC-SWAP-USDT"],
                "15m", db_path=self.path,
            ),
            {"BTC-SWAP-USDT": 1, "DOGE-SWAP-USDT": 0},
        )
        self.assertEqual(
            market_candle_history_counts([], "15m", db_path=self.path),
            {},
        )

    def test_per_symbol_coverage_includes_count_and_time_boundaries(self):
        stamps = [self.last_closed - self.interval, self.last_closed]
        persist_market_candles(
            "BTC-SWAP-USDT", "15m",
            [self.candle(stamp) for stamp in stamps],
            db_path=self.path, now_ms=self.now,
        )
        coverage = market_candle_history_coverage(
            ["BTC-SWAP-USDT", "DOGE-SWAP-USDT"], "15m", db_path=self.path
        )
        self.assertEqual(coverage["BTC-SWAP-USDT"]["stored_candles"], 2)
        self.assertEqual(
            coverage["BTC-SWAP-USDT"]["oldest_open_time_ms"], stamps[0]
        )
        self.assertEqual(
            coverage["BTC-SWAP-USDT"]["latest_open_time_ms"], stamps[1]
        )
        self.assertEqual(
            coverage["BTC-SWAP-USDT"]["source"], "TOOBIT_MARK_PRICE"
        )
        self.assertEqual(coverage["DOGE-SWAP-USDT"]["stored_candles"], 0)
        self.assertIsNone(
            coverage["DOGE-SWAP-USDT"]["oldest_open_time_ms"]
        )

    def test_merges_persisted_and_exchange_data_with_exchange_winning_duplicates(self):
        stamp = self.last_closed
        stored = [self.candle(stamp), self.candle(stamp - self.interval)]
        exchange = [self.candle(stamp, close="101"), self.candle(stamp + self.interval, close="102")]
        merged = merge_market_candle_history(stored, exchange, limit=10)
        self.assertEqual([row["time"] for row in merged], [stamp - self.interval, stamp, stamp + self.interval])
        self.assertEqual(merged[1]["close"], "101")
        self.assertEqual(merged[-1]["close"], "102")

    def test_only_exact_90_day_window_marks_backfill_attempted(self):
        attempted = set()
        self.assertTrue(mark_market_history_backfill_attempted(
            "BTC-SWAP-USDT", 8640, attempted
        ))
        self.assertEqual(attempted, {"BTC-SWAP-USDT"})
        self.assertFalse(mark_market_history_backfill_attempted(
            "ETH-SWAP-USDT", 8500, attempted
        ))
        self.assertFalse(mark_market_history_backfill_attempted(
            "SOL-SWAP-USDT", 80, attempted
        ))
        self.assertEqual(attempted, {"BTC-SWAP-USDT"})

    def test_requires_durable_storage_and_rejects_invalid_limits(self):
        with self.assertRaises(MarketCandleHistoryError):
            market_candle_history_count("BTC-SWAP-USDT", db_path=":memory:")
        with self.assertRaises(MarketCandleHistoryError):
            load_market_candle_history("BTC-SWAP-USDT", limit=True, db_path=self.path)
        with self.assertRaises(MarketCandleHistoryError):
            merge_market_candle_history([], [], limit=0)


if __name__ == "__main__":
    unittest.main()
