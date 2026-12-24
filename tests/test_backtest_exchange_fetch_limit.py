import unittest

from app.main import backtest_exchange_fetch_limit


class BacktestExchangeFetchLimitTests(unittest.TestCase):
    def test_allows_full_paginated_research_window(self):
        self.assertEqual(backtest_exchange_fetch_limit(2000), 2000)
        self.assertEqual(backtest_exchange_fetch_limit(3500), 3500)
        self.assertEqual(backtest_exchange_fetch_limit(8500), 8500)

    def test_rejects_invalid_research_window_sizes(self):
        for value in (True, False, 0, 79, 8501, -1, 2000.0, "8500"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    backtest_exchange_fetch_limit(value)


if __name__ == "__main__":
    unittest.main()
