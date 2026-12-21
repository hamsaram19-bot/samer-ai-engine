import unittest

from app.main import market_confirmation_decision


class MarketConfirmationGateTests(unittest.TestCase):
    def test_overlapping_short_and_15m_oi_are_not_double_counted(self):
        # The 15m signal confirms the LONG while the overlapping latest sample
        # briefly opposes it. The same OI move must not be scored twice.
        result = market_confirmation_decision(
            "LONG",
            orderbook_imbalance=0.15,
            oi_change_pct=-0.8,
            price_change_pct=-0.4,
            oi_15m_change_pct=1.4,
            price_15m_change_pct=0.8,
        )
        self.assertTrue(result["eligible"])
        self.assertEqual(result["oi_15m_signal"], "15M_BUILDUP_CONFIRMS")
        self.assertEqual(result["oi_signal"], "DELEVERAGING")

    def test_latest_oi_is_used_when_15m_history_is_unavailable(self):
        result = market_confirmation_decision(
            "LONG",
            orderbook_imbalance=0.15,
            oi_change_pct=0.8,
            price_change_pct=0.4,
        )
        self.assertTrue(result["eligible"])
        self.assertEqual(result["oi_signal"], "POSITION_BUILDUP_CONFIRMS")

    def test_news_and_orderbook_requirements_remain_enforced(self):
        news = market_confirmation_decision(
            "LONG", orderbook_imbalance=0.20,
            news_risk={"blocked": True, "reason": "FRESH_HIGH_IMPACT_NEWS"},
        )
        no_book = market_confirmation_decision(
            "LONG", orderbook_imbalance=None,
        )
        self.assertFalse(news["eligible"])
        self.assertEqual(news["reason"], "FRESH_HIGH_IMPACT_NEWS")
        self.assertFalse(no_book["eligible"])
        self.assertEqual(no_book["reason"], "ORDERBOOK_UNAVAILABLE")


if __name__ == "__main__":
    unittest.main()
