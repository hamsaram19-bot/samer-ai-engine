import json
import unittest

from app.main import build_groq_market_prompt, classify_headline


class MarketIntelligencePromptTests(unittest.TestCase):
    def test_prompt_includes_only_supplied_market_context(self):
        signal = {
            "symbol": "BTC-SWAP-USDT",
            "interval": "15m",
            "signal": "NEUTRAL",
            "score": 50,
            "indicators": {"rsi": 51.2},
            "reasons": ["trend_mixed"],
            "candles_used": 200,
            "generated_at": "2026-12-20T12:00:00+00:00",
        }
        context = {
            "news": {"status": "connected", "headlines": [{"title": "BTC market update"}]},
            "aggregate_account_positioning": {
                "status": "connected",
                "latest": [{"longShortRatio": "1.2"}],
                "limitation": "Aggregate accounts only",
            },
            "btc_mempool_observations": {"status": "unavailable", "events": []},
        }
        messages = build_groq_market_prompt(signal, context)
        payload = json.loads(messages[1]["content"])
        self.assertEqual(payload["market_intelligence"], context)
        self.assertIn("Aggregate long/short account ratio", messages[0]["content"])
        self.assertIn("mempool outputs do not prove whale identity", messages[0]["content"])

    def test_crypto_news_tagging(self):
        tags = classify_headline("Bitcoin and Ethereum digital asset market update")
        self.assertIn("crypto", tags)

    def test_intelligence_refresh_uses_rate_limit_aware_interval(self):
        from app.main import INTELLIGENCE_REFRESH_SECONDS
        self.assertEqual(INTELLIGENCE_REFRESH_SECONDS, 300)


if __name__ == "__main__":
    unittest.main()
