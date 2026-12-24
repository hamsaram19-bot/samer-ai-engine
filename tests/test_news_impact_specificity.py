import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from app.main import INTELLIGENCE_CACHE, classify_headline, news_risk_for_symbol


class NewsImpactSpecificityTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 25, 0, 0, tzinfo=timezone.utc)

    def evaluate(self, title, symbol="1000000MOG-SWAP-USDT"):
        item = {
            "title": title,
            "source": "test-feed",
            "url": "https://example.test/news",
            "published_ts": self.now.isoformat(),
            "tags": classify_headline(title),
        }
        cache = {"feeds_connected": 1, "status": "READY", "items": [item]}
        with patch.dict(INTELLIGENCE_CACHE, {"news": cache}):
            return news_risk_for_symbol(symbol, now=self.now)

    def test_ethereum_staking_yield_inflation_story_is_not_a_global_high_impact_veto(self):
        title = (
            "Grayscale's Ethereum ETF needs nearly twice its staking yield "
            "to keep up with ETH inflation"
        )
        self.assertEqual(classify_headline(title), ["crypto"])
        result = self.evaluate(title)
        self.assertFalse(result["blocked"])
        self.assertEqual(result["matched_count"], 0)

    def test_genuine_cpi_inflation_report_remains_a_macro_veto(self):
        result = self.evaluate("US CPI inflation report surprises markets")
        self.assertTrue(result["blocked"])
        self.assertEqual(result["reason"], "FRESH_HIGH_IMPACT_NEWS")

    def test_explicit_spot_ethereum_etf_approval_remains_a_crypto_event_veto(self):
        result = self.evaluate("SEC approves spot Ethereum ETF")
        self.assertTrue(result["blocked"])
        self.assertEqual(result["reason"], "FRESH_HIGH_IMPACT_NEWS")

    def test_major_exchange_hack_remains_a_crypto_event_veto(self):
        result = self.evaluate("Major crypto exchange hacked, withdrawals suspended")
        self.assertTrue(result["blocked"])
        self.assertEqual(result["reason"], "FRESH_HIGH_IMPACT_NEWS")


if __name__ == "__main__":
    unittest.main()
