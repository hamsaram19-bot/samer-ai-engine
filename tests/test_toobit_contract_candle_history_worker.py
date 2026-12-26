import unittest

from app.main import (
    market_history_archive_cycle_sleep_seconds,
    toobit_contract_history_select_batch,
    toobit_tradeable_contract_ticker_candidates,
)


class ToobitContractCandleHistoryWorkerTests(unittest.TestCase):
    def test_mark_history_cycle_interval_is_bounded_and_defaults_to_one_minute(self):
        self.assertEqual(market_history_archive_cycle_sleep_seconds(None), 60)
        self.assertEqual(market_history_archive_cycle_sleep_seconds("120"), 120)
        self.assertEqual(market_history_archive_cycle_sleep_seconds("1"), 30)
        self.assertEqual(market_history_archive_cycle_sleep_seconds("3600"), 900)
        self.assertEqual(market_history_archive_cycle_sleep_seconds("invalid"), 60)

    def test_archive_universe_matches_scanner_usdtm_eligibility_and_deduplicates_aliases(self):
        rows = [
            {"s": "TBV_BTC-SWAP-USDT", "qv": "120", "c": "50001"},
            {"s": "BTC-SWAP-USDT", "qv": "100", "c": "50000"},
            {"s": "CATI-SWAP-USDT", "qv": "50", "c": "0.2"},
            {"s": "ETH-USDC-SWAP-USDT", "qv": "900", "c": "2000"},
            {"s": "ADAUSDT", "qv": "800", "c": "0.4"},
            {"s": "DOGE-SWAP-USDT", "qv": "0", "c": "0.1"},
            {"s": "SOL-SWAP-USDT", "qv": "bad", "c": "100"},
            None,
        ]
        candidates = toobit_tradeable_contract_ticker_candidates(rows)
        self.assertEqual(
            {row[1] for row in candidates},
            {"BTC-SWAP-USDT", "CATI-SWAP-USDT", "ADAUSDT"},
        )
        self.assertEqual(
            next(row for row in candidates if row[1] == "BTC-SWAP-USDT"),
            (100.0, "BTC-SWAP-USDT", 50000.0),
        )

    def test_history_batch_prioritizes_missing_symbols_then_rotates_all(self):
        symbols = [
            "BTC-SWAP-USDT", "CATI-SWAP-USDT", "DOGE-SWAP-USDT",
            "NEAR-SWAP-USDT", "SOL-SWAP-USDT",
        ]
        counts = {
            "BTC-SWAP-USDT": 10,
            "CATI-SWAP-USDT": 10,
            "DOGE-SWAP-USDT": 0,
            "NEAR-SWAP-USDT": 0,
            "SOL-SWAP-USDT": 10,
        }
        batch, cursor = toobit_contract_history_select_batch(
            symbols, counts, 0, batch_size=1
        )
        self.assertEqual(batch, ["DOGE-SWAP-USDT"])
        self.assertEqual(cursor, 0)
        counts["DOGE-SWAP-USDT"] = 8640
        batch, cursor = toobit_contract_history_select_batch(
            symbols, counts, cursor, batch_size=1
        )
        self.assertEqual(batch, ["NEAR-SWAP-USDT"])
        self.assertEqual(cursor, 0)

    def test_history_batch_skips_temporarily_cooling_failed_symbols(self):
        symbols = [
            "BTC-SWAP-USDT", "CATI-SWAP-USDT", "DOGE-SWAP-USDT",
            "NEAR-SWAP-USDT",
        ]
        counts = {symbol: 0 for symbol in symbols}
        batch, cursor = toobit_contract_history_select_batch(
            symbols, counts, 0, batch_size=2,
            cooldown_symbols={"BTC-SWAP-USDT", "CATI-SWAP-USDT"},
        )
        self.assertEqual(batch, ["DOGE-SWAP-USDT", "NEAR-SWAP-USDT"])
        self.assertEqual(cursor, 0)
        batch, _ = toobit_contract_history_select_batch(
            symbols, counts, cursor, batch_size=2,
            cooldown_symbols=set(symbols),
        )
        self.assertEqual(batch, [])

    def test_history_refresh_rotates_and_empty_universe_is_safe(self):
        symbols = ["BTC-SWAP-USDT", "CATI-SWAP-USDT", "DOGE-SWAP-USDT"]
        counts = {symbol: 100 for symbol in symbols}
        first, cursor = toobit_contract_history_select_batch(
            symbols, counts, 0, batch_size=2
        )
        second, _ = toobit_contract_history_select_batch(
            symbols, counts, cursor, batch_size=2
        )
        self.assertEqual(first, ["BTC-SWAP-USDT", "CATI-SWAP-USDT"])
        self.assertEqual(second, ["DOGE-SWAP-USDT", "BTC-SWAP-USDT"])
        self.assertEqual(toobit_contract_history_select_batch([], {}, 0), ([], 0))

    def test_invalid_batch_size_is_rejected(self):
        with self.assertRaises(ValueError):
            toobit_contract_history_select_batch(
                ["BTC-SWAP-USDT"], {"BTC-SWAP-USDT": 1}, 0, batch_size=0
            )


if __name__ == "__main__":
    unittest.main()
