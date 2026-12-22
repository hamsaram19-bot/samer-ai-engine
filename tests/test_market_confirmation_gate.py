import unittest

from app.main import (
    market_confirmation_decision,
    paper_select_market_and_oi_batches,
)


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

    def test_full_market_context_batch_is_32_and_oi_batch_is_independent(self):
        candidates = [(float(1000 - i), f"COIN{i:03d}-SWAP-USDT", 1.0) for i in range(60)]
        market_batch, oi_batch, _ = paper_select_market_and_oi_batches(
            candidates, "", market_limit=32, oi_limit=24
        )
        market_symbols = {item[1] for item in market_batch}
        oi_symbols = {item[1] for item in oi_batch}
        self.assertEqual(len(market_batch), 32)
        self.assertEqual(len(oi_batch), 24)
        self.assertEqual(len(market_symbols & oi_symbols), 0)

    def test_two_independent_context_confirmations_can_replace_neutral_orderbook(self):
        result = market_confirmation_decision(
            "SHORT", orderbook_imbalance=0.03,
            long_account=0.80, trade_flow_imbalance=-0.25,
        )
        self.assertTrue(result["eligible"])
        self.assertEqual(result["confirmation_basis"], "MULTI_FACTOR_CONTEXT")
        self.assertEqual(result["required_score"], 2)

    def test_opposed_orderbook_needs_stronger_context_and_news_still_blocks(self):
        weak = market_confirmation_decision(
            "SHORT", orderbook_imbalance=0.30,
            long_account=0.80, trade_flow_imbalance=-0.25,
        )
        self.assertFalse(weak["eligible"])
        strong = market_confirmation_decision(
            "SHORT", orderbook_imbalance=0.30,
            long_account=0.80, trade_flow_imbalance=-0.25,
            oi_15m_change_pct=1.5, price_15m_change_pct=-0.8,
        )
        self.assertTrue(strong["eligible"])
        blocked = market_confirmation_decision(
            "SHORT", orderbook_imbalance=0.03,
            long_account=0.80, trade_flow_imbalance=-0.25,
            news_risk={"blocked": True, "reason": "FRESH_HIGH_IMPACT_NEWS"},
        )
        self.assertFalse(blocked["eligible"])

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
