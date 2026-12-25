import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import app.main as main


class LiveFuturesMarketConfirmationTests(unittest.IsolatedAsyncioTestCase):
    async def test_depth_and_trades_use_canonical_futures_symbol(self):
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        requested = []

        async def fake_get(path):
            requested.append(path)
            if path.startswith("/quote/v1/depth?"):
                return {
                    "t": now_ms,
                    "b": [["100", "5"], ["99", "2"]],
                    "a": [["101", "1"], ["102", "1"]],
                }
            if path.startswith("/quote/v1/trades?"):
                return [{"p": "100", "q": "1", "t": now_ms, "ibm": False}]
            if path.startswith("/api/v1/futures/fundingRate?"):
                return [{"symbol": "BTC-SWAP-USDT", "rate": "0.001", "period": "8H"}]
            if path.startswith("/quote/v1/openInterest?"):
                return {"openInterestList": [{"symbol": "BTC-SWAP-USDT", "size": "100"}]}
            if path.startswith("/quote/v1/globalLongShortAccountRatio?"):
                return [{"symbol": "BTC-SWAP-USDT", "timeStamp": now_ms,
                         "longAccount": "0.55", "longShortRatio": "1.22"}]
            raise AssertionError(f"unexpected market request: {path}")

        with patch("app.main.optional_toobit_get", new=AsyncMock(side_effect=fake_get)):
            result = await main.fetch_paper_market_confirmation("BTC-SWAP-USDT")

        self.assertIn("/quote/v1/depth?symbol=BTC-SWAP-USDT&limit=20", requested)
        self.assertIn("/quote/v1/trades?symbol=BTC-SWAP-USDT&limit=60", requested)
        self.assertIsNotNone(result["orderbook_imbalance"])
        self.assertIsNotNone(result["trade_flow_imbalance"])

    async def test_stale_trade_flow_is_not_used_as_confirmation(self):
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        stale_trade_ms = now_ms - 45_000

        async def fake_get(path):
            if path.startswith("/quote/v1/depth?"):
                return {
                    "t": now_ms,
                    "b": [["100", "5"]],
                    "a": [["101", "1"]],
                }
            if path.startswith("/quote/v1/trades?"):
                return [{"p": "100", "q": "10", "t": stale_trade_ms, "ibm": False}]
            if path.startswith("/api/v1/futures/fundingRate?"):
                return []
            if path.startswith("/quote/v1/openInterest?"):
                return {"openInterestList": []}
            if path.startswith("/quote/v1/globalLongShortAccountRatio?"):
                return []
            raise AssertionError("unexpected market request: " + path)

        with patch("app.main.optional_toobit_get", new=AsyncMock(side_effect=fake_get)):
            result = await main.fetch_paper_market_confirmation("BTC-SWAP-USDT")

        self.assertIsNone(result["trade_flow_imbalance"])
        self.assertGreaterEqual(result["trade_flow_age_ms"], 45_000)


    async def test_old_matching_timestamp_does_not_make_fresh_depth_stale(self):
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        requested = []

        async def fake_get(path):
            requested.append(path)
            if path.startswith("/quote/v1/depth?"):
                return {
                    "t": now_ms - 60_000,
                    "b": [["100", "5"]],
                    "a": [["101", "1"]],
                }
            if path.startswith("/quote/v1/trades?"):
                return []
            if path.startswith("/api/v1/futures/fundingRate?"):
                return []
            if path.startswith("/quote/v1/openInterest?"):
                return {"openInterestList": []}
            if path.startswith("/quote/v1/globalLongShortAccountRatio?"):
                return []
            raise AssertionError("unexpected market request: " + path)

        with patch("app.main.optional_toobit_get", new=AsyncMock(side_effect=fake_get)):
            result = await main.fetch_paper_market_confirmation("BTC-SWAP-USDT")

        self.assertFalse(any(path.startswith("/quote/v1/contract/ticker/bookTicker?") for path in requested))
        self.assertEqual(result["orderbook_source"], "DEPTH")
        self.assertAlmostEqual(result["orderbook_imbalance"], (5 - 1) / 6, places=5)
        self.assertLessEqual(result["orderbook_age_ms"], 30_000)
        self.assertGreaterEqual(result["orderbook_matching_time_age_ms"], 60_000)

    async def test_old_exchange_time_on_fallback_remains_rejected(self):
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

        async def fake_get(path):
            if path.startswith("/quote/v1/depth?"):
                return {"t": now_ms - 60_000, "b": [], "a": []}
            if path.startswith("/quote/v1/contract/ticker/bookTicker?"):
                return [{
                    "s": "BTC-SWAP-USDT", "t": now_ms - 60_000,
                    "b": "100", "bq": "9", "a": "101", "aq": "1",
                }]
            if path.startswith("/quote/v1/trades?"):
                return []
            if path.startswith("/api/v1/futures/fundingRate?"):
                return []
            if path.startswith("/quote/v1/openInterest?"):
                return {"openInterestList": []}
            if path.startswith("/quote/v1/globalLongShortAccountRatio?"):
                return []
            raise AssertionError("unexpected market request: " + path)

        with patch("app.main.optional_toobit_get", new=AsyncMock(side_effect=fake_get)):
            result = await main.fetch_paper_market_confirmation("BTC-SWAP-USDT")

        self.assertIsNone(result["orderbook_imbalance"])
        self.assertEqual(result["orderbook_source"], "UNAVAILABLE")
        self.assertEqual(result["orderbook_fallback_status"], "STALE_OR_INVALID_EXCHANGE_TIME")



class AnalysisSignalOrderBookTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        base = int(datetime.now(timezone.utc).timestamp() * 1000)
        self.old_matching_time = base - 60_000
        self.candles = [
            {
                "open": 100 + i, "high": 102 + i, "low": 99 + i,
                "close": 101 + i, "volume": 100 + i,
                "time": base - (50 - i) * 900_000,
            }
            for i in range(50)
        ]

    async def test_analysis_signal_accepts_fresh_depth_with_old_matching_time(self):
        async def fake_get(path):
            if path.startswith("/quote/v1/depth?"):
                return {
                    "t": self.old_matching_time,
                    "b": [["150", "9"]],
                    "a": [["151", "1"]],
                }
            if path.startswith("/api/v1/futures/fundingRate?"):
                return []
            if path.startswith("/quote/v1/openInterest?"):
                return {"openInterestList": []}
            if path.startswith("/quote/v1/globalLongShortAccountRatio?"):
                return []
            raise AssertionError("unexpected market request: " + path)

        with (
            patch("app.main.fetch_closed_candles", new=AsyncMock(return_value=self.candles)),
            patch("app.main.optional_toobit_get", new=AsyncMock(side_effect=fake_get)),
        ):
            result = await main.analysis_signal("BTC-SWAP-USDT", "15m")

        self.assertEqual(result["orderbook_source"], "DEPTH")
        self.assertGreaterEqual(result["orderbook_matching_time_age_ms"], 60_000)
        self.assertLessEqual(result["orderbook_snapshot_age_ms"], 30_000)

    async def test_analysis_signal_uses_fallback_when_depth_unavailable(self):
        async def fake_get(path):
            if path.startswith("/quote/v1/depth?"):
                return None
            if path.startswith("/quote/v1/contract/ticker/bookTicker?"):
                return [{
                    "s": "BTC-SWAP-USDT", "t": int(datetime.now(timezone.utc).timestamp() * 1000),
                    "b": "150", "bq": "9", "a": "151", "aq": "1",
                }]
            if path.startswith("/api/v1/futures/fundingRate?"):
                return []
            if path.startswith("/quote/v1/openInterest?"):
                return {"openInterestList": []}
            if path.startswith("/quote/v1/globalLongShortAccountRatio?"):
                return []
            raise AssertionError("unexpected market request: " + path)

        with (
            patch("app.main.fetch_closed_candles", new=AsyncMock(return_value=self.candles)),
            patch("app.main.optional_toobit_get", new=AsyncMock(side_effect=fake_get)),
        ):
            result = await main.analysis_signal("BTC-SWAP-USDT", "15m")

        self.assertEqual(result["orderbook_source"], "FUTURES_BOOK_TICKER_FALLBACK")
        self.assertEqual(result["orderbook_fallback_status"], "ACCEPTED")
        self.assertLessEqual(result["orderbook_fallback_exchange_time_age_ms"], 30_000)

    async def test_analysis_signal_returns_502_when_both_book_sources_unavailable(self):
        async def fake_get(path):
            if path.startswith("/quote/v1/depth?"):
                return None
            if path.startswith("/quote/v1/contract/ticker/bookTicker?"):
                return None
            if path.startswith("/api/v1/futures/fundingRate?"):
                return []
            if path.startswith("/quote/v1/openInterest?"):
                return {"openInterestList": []}
            if path.startswith("/quote/v1/globalLongShortAccountRatio?"):
                return []
            raise AssertionError("unexpected market request: " + path)

        with (
            patch("app.main.fetch_closed_candles", new=AsyncMock(return_value=self.candles)),
            patch("app.main.optional_toobit_get", new=AsyncMock(side_effect=fake_get)),
        ):
            with self.assertRaises(main.HTTPException) as raised:
                await main.analysis_signal("BTC-SWAP-USDT", "15m")

        self.assertEqual(raised.exception.status_code, 502)

    async def test_analysis_signal_rejects_old_book_ticker_time(self):
        async def fake_get(path):
            if path.startswith("/quote/v1/depth?"):
                return None
            if path.startswith("/quote/v1/contract/ticker/bookTicker?"):
                return [{
                    "s": "BTC-SWAP-USDT", "t": self.old_matching_time,
                    "b": "150", "bq": "9", "a": "151", "aq": "1",
                }]
            if path.startswith("/api/v1/futures/fundingRate?"):
                return []
            if path.startswith("/quote/v1/openInterest?"):
                return {"openInterestList": []}
            if path.startswith("/quote/v1/globalLongShortAccountRatio?"):
                return []
            raise AssertionError("unexpected market request: " + path)

        with (
            patch("app.main.fetch_closed_candles", new=AsyncMock(return_value=self.candles)),
            patch("app.main.optional_toobit_get", new=AsyncMock(side_effect=fake_get)),
        ):
            with self.assertRaises(main.HTTPException) as raised:
                await main.analysis_signal("BTC-SWAP-USDT", "15m")

        self.assertEqual(raised.exception.status_code, 502)



class CryptoNewsRelevanceTests(unittest.TestCase):
    def setUp(self):
        self.original_cache = main.INTELLIGENCE_CACHE.get("news")
        main.INTELLIGENCE_CACHE["news"] = {
            "status": "connected",
            "feeds_connected": 1,
            "items": [],
        }

    def tearDown(self):
        main.INTELLIGENCE_CACHE["news"] = self.original_cache

    def test_geopolitical_crypto_article_does_not_veto_all_crypto_contracts(self):
        main.INTELLIGENCE_CACHE["news"]["items"] = [{
            "title": "Kyrgyzstan's crypto ambitions collide with Europe's war on Russian sanctions evasion",
            "summary": "",
            "source": "CryptoSlate",
            "published_ts": datetime.now(timezone.utc).isoformat(),
            "tags": ["crypto"],
        }]
        result = main.news_risk_for_symbol("BTC-SWAP-USDT")
        self.assertFalse(result["blocked"])
        self.assertEqual(result["reason"], "NO_MATCHING_FRESH_HIGH_IMPACT_NEWS")

    def test_crypto_exchange_hack_remains_a_high_impact_veto(self):
        main.INTELLIGENCE_CACHE["news"]["items"] = [{
            "title": "Major crypto exchange hack triggers emergency withdrawals",
            "summary": "",
            "source": "CryptoSlate",
            "published_ts": datetime.now(timezone.utc).isoformat(),
            "tags": ["crypto"],
        }]
        result = main.news_risk_for_symbol("BTC-SWAP-USDT")
        self.assertTrue(result["blocked"])
        self.assertEqual(result["reason"], "FRESH_HIGH_IMPACT_NEWS")


    def test_incidental_rates_in_crypto_article_summary_do_not_veto_contracts(self):
        main.INTELLIGENCE_CACHE["news"]["items"] = [{
            "title": "Bitcoin slips below $46k after $900M in weekly ETF outflows",
            "summary": "Analysts also discussed interest rates and monetary policy as background context.",
            "source": "Cointelegraph",
            "published_ts": datetime.now(timezone.utc).isoformat(),
            "tags": ["crypto", "rates"],
        }]
        result = main.news_risk_for_symbol("BTC-SWAP-USDT")
        self.assertFalse(result["blocked"])
        self.assertEqual(result["reason"], "NO_MATCHING_FRESH_HIGH_IMPACT_NEWS")

    def test_explicit_macro_event_in_headline_still_vetoes_crypto_contracts(self):
        main.INTELLIGENCE_CACHE["news"]["items"] = [{
            "title": "Federal Reserve announces emergency interest rate decision",
            "summary": "Markets are watching the policy statement.",
            "source": "Financial News",
            "published_ts": datetime.now(timezone.utc).isoformat(),
            "tags": ["rates", "central_banks"],
        }]
        result = main.news_risk_for_symbol("BTC-SWAP-USDT")
        self.assertTrue(result["blocked"])
        self.assertEqual(result["reason"], "FRESH_HIGH_IMPACT_NEWS")

    def test_explicit_crypto_exchange_hack_in_headline_still_vetoes(self):
        main.INTELLIGENCE_CACHE["news"]["items"] = [{
            "title": "Major crypto exchange hack triggers emergency withdrawals",
            "summary": "The incident comes amid discussion of interest rates.",
            "source": "CryptoSlate",
            "published_ts": datetime.now(timezone.utc).isoformat(),
            "tags": ["crypto", "rates"],
        }]
        result = main.news_risk_for_symbol("BTC-SWAP-USDT")
        self.assertTrue(result["blocked"])
        self.assertEqual(result["reason"], "FRESH_HIGH_IMPACT_NEWS")


class NewsUnavailableReasonTests(unittest.TestCase):
    def test_news_unavailable_is_not_reported_as_fresh_high_impact_news(self):
        result = main.market_confirmation_decision(
            "LONG", 0.3, news_risk={
                "blocked": True, "reason": "NEWS_DATA_UNAVAILABLE",
                "source_status": "INITIALIZING", "matched_count": 0,
            },
        )
        self.assertFalse(result["eligible"])
        self.assertEqual(result["reason"], "NEWS_DATA_UNAVAILABLE")


class OpenInterestMultiHorizonTests(unittest.TestCase):
    def setUp(self):
        self.original_paper = main.PAPER
        main.PAPER = {"oi_history": {}}

    def tearDown(self):
        main.PAPER = self.original_paper

    def test_oi_history_retains_samples_and_emits_15m_context(self):
        base = 1_800_000_000_000
        for index in range(4):
            result = main.update_oi_history(
                "BTC-SWAP-USDT", 100 + index * 2, 1000 + index * 10,
                base + index * 5 * 60 * 1000,
            )
        self.assertAlmostEqual(result["oi_15m_change_pct"], 6.0)
        self.assertAlmostEqual(result["price_15m_change_pct"], 3.0)
        self.assertEqual(len(main.PAPER["oi_history"]["BTC-SWAP-USDT"]), 4)

    def test_15m_open_interest_confirmation_adds_context_score(self):
        result = main.market_confirmation_decision(
            "LONG", 0.25, oi_15m_change_pct=2.0, price_15m_change_pct=1.0,
        )
        self.assertTrue(result["eligible"])
        self.assertEqual(result["oi_15m_signal"], "15M_BUILDUP_CONFIRMS")
        self.assertGreaterEqual(result["score"], 2)

    def test_missing_15m_history_does_not_change_existing_decision(self):
        result = main.market_confirmation_decision("LONG", 0.25)
        self.assertTrue(result["eligible"])
        self.assertEqual(result["oi_15m_signal"], "NO_HISTORY")
