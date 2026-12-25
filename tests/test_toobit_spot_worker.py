import os
import tempfile
import unittest
from decimal import Decimal
from unittest.mock import patch

from app import toobit_spot_worker as worker


class SpotWorkerUnitTests(unittest.TestCase):
    def test_balance_parser_uses_documented_coin_total_free_locked_fields(self):
        balances = worker._balance_map({"balances": [
            {"coin": "USDT", "total": "100", "free": "80", "locked": "20"},
            {"coin": "BTC", "total": "0", "free": "0", "locked": "0"},
        ]})
        self.assertEqual(balances["USDT"]["total"], Decimal("100"))
        self.assertEqual(balances["USDT"]["free"], Decimal("80"))

    def test_balance_total_mismatch_fails_closed(self):
        with self.assertRaisesRegex(worker.SpotWorkerError, "spot_balance_total_mismatch"):
            worker._balance_map({"balances": [
                {"coin": "USDT", "total": "101", "free": "80", "locked": "20"},
            ]})

    def test_unpriced_asset_fails_closed_instead_of_understating_equity(self):
        balances = {"DOGE": {"free": Decimal("10"), "locked": Decimal("0"), "total": Decimal("10")}}
        with self.assertRaisesRegex(worker.SpotWorkerError, "spot_asset_has_no_quote_conversion"):
            import asyncio
            asyncio.run(worker._value_balances(balances, {}, "USDT", 1_800_000_000_000))

    def test_risk_multiplier_rounds_down_and_rechecks_minimum(self):
        candidate = {"eligible": True, "quantity": "1.2345", "entry_reference": "100",
                     "quote_notional": "123.45"}
        result = worker._apply_risk_multiplier(candidate, Decimal("0.5"), Decimal("0.0001"), Decimal("5"))
        self.assertEqual(result["quantity"], "0.6172")
        self.assertEqual(result["quote_notional"], "61.7200")
        rejected = worker._apply_risk_multiplier(candidate, Decimal("0.01"), Decimal("0.0001"), Decimal("5"))
        self.assertFalse(rejected["eligible"])
        self.assertEqual(rejected["reason"], "SPOT_RISK_MULTIPLIER_PUSHED_BELOW_MIN_NOTIONAL")

    def test_cycle_is_read_only_and_uses_full_account_valuation(self):
        import asyncio
        now_ms = 1_800_000_000_000
        interval = 900_000
        candles = [
            [now_ms - (120 - i) * interval, "100", "102", "99", "101", "10"]
            for i in range(120)
        ]
        exchange_info = {"symbols": [{
            "symbol": "BTCUSDT", "status": "TRADING", "baseAsset": "BTC", "quoteAsset": "USDT",
            "filters": [
                {"filterType": "LOT_SIZE", "minQty": "0.0001", "maxQty": "100", "stepSize": "0.0001"},
                {"filterType": "PRICE_FILTER", "minPrice": "0.01", "maxPrice": "1000000", "tickSize": "0.01"},
                {"filterType": "MIN_NOTIONAL", "minNotional": "5"},
            ],
        }]}
        account = {"balances": [
            {"coin": "USDT", "total": "1000", "free": "1000", "locked": "0"},
            {"coin": "BTC", "total": "0", "free": "0", "locked": "0"},
        ]}
        depth = {"t": now_ms - 1000, "b": [["100", "10"]], "a": [["100.1", "10"]]}
        trades = [{"p": "100", "q": "1", "t": now_ms - 500, "ibm": False}]

        async def fake_request(method, path, params=None, *, signed=False):
            self.assertNotIn("/order", path)
            if path == "/api/v1/time":
                return {"serverTime": now_ms}
            if path == "/api/v1/exchangeInfo":
                return exchange_info
            if path == "/api/v1/account":
                self.assertTrue(signed)
                return account
            if path == "/quote/v1/klines":
                return candles
            if path == "/quote/v1/depth":
                return depth
            if path == "/quote/v1/trades":
                return trades
            raise AssertionError("unexpected endpoint " + path)

        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "SAMER_SPOT_SYMBOLS": "BTCUSDT",
                "SAMER_SPOT_QUOTE_ASSET": "USDT",
                "SAMER_SQLITE_PATH": os.path.join(tmp, "samer.sqlite"),
                "SAMER_SPOT_FEE_BPS_PER_SIDE": "5",
                "SAMER_SPOT_SLIPPAGE_BPS_PER_SIDE": "2",
            }
            with patch.dict(os.environ, env, clear=False), \
                 patch.object(worker, "_request", side_effect=fake_request), \
                 patch.object(worker.time, "time", return_value=now_ms / 1000):
                result = asyncio.run(worker.run_spot_readonly_cycle())
        self.assertEqual(result["state"], "READ_ONLY_EVALUATED")
        self.assertEqual(result["equity_quote"], "1000")
        self.assertEqual(result["symbols_evaluated"], 1)
        self.assertFalse(result["exchange_order_submitted"])
        self.assertEqual(len(result["candidates"]), 1)

    def test_complete_portfolio_valuation_uses_fresh_bid_for_non_quote_assets(self):
        import asyncio
        now_ms = 1_800_000_000_000
        balances = {
            "USDT": {"free": Decimal("1000"), "locked": Decimal("0"), "total": Decimal("1000")},
            "BTC": {"free": Decimal("0.1"), "locked": Decimal("0"), "total": Decimal("0.1")},
        }
        pairs = {"BTCUSDT": {"symbol": "BTCUSDT"}}

        async def fake_request(method, path, params=None, *, signed=False):
            self.assertEqual(path, "/quote/v1/ticker/bookTicker")
            self.assertEqual(params, {"symbol": "BTCUSDT"})
            return [{"s": "BTCUSDT", "t": now_ms - 1000, "b": "100", "a": "101"}]

        with patch.object(worker, "_request", side_effect=fake_request):
            equity, exposures, held = asyncio.run(
                worker._value_balances(balances, pairs, "USDT", now_ms)
            )
        self.assertEqual(equity, Decimal("1010.0"))
        self.assertEqual(held, Decimal("10.0"))
        self.assertEqual(exposures[0]["cluster"], "UNCLASSIFIED")

    def test_stale_portfolio_conversion_price_fails_closed(self):
        import asyncio
        now_ms = 1_800_000_000_000
        balances = {"BTC": {"free": Decimal("0.1"), "locked": Decimal("0"), "total": Decimal("0.1")}}
        async def fake_request(method, path, params=None, *, signed=False):
            return [{"s": "BTCUSDT", "t": now_ms - 31_000, "b": "100", "a": "101"}]
        with patch.object(worker, "_request", side_effect=fake_request):
            with self.assertRaisesRegex(worker.SpotWorkerError, "stale_spot_asset_conversion"):
                asyncio.run(worker._value_balances(balances, {"BTCUSDT": {}}, "USDT", now_ms))


if __name__ == "__main__":
    unittest.main()
