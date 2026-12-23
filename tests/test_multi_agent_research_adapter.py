import unittest

from app.multi_agent_research_adapter import (
    configured_risk_fraction,
    funding_rate_value,
    open_interest_delta,
    orderbook_metrics,
)


class LiveResearchAdapterTests(unittest.TestCase):
    def test_orderbook_metrics_from_fresh_valid_book(self):
        spread, imbalance = orderbook_metrics({
            "t": 1_000_000,
            "b": [["99", "4"], ["98", "2"]],
            "a": [["101", "2"], ["102", "2"]],
        }, now_ms=1_001_000)
        self.assertAlmostEqual(spread, 200.0)
        self.assertAlmostEqual(imbalance, 1 / 3)

    def test_orderbook_rejects_stale_or_malformed_book(self):
        self.assertEqual(orderbook_metrics({
            "t": 1, "b": [["99", "1"]], "a": [["101", "1"]]
        }, now_ms=100_000), (None, None))
        self.assertEqual(orderbook_metrics({
            "t": 100_000, "b": [["99", "NaN"]], "a": [["101", "1"]]
        }, now_ms=100_000), (None, None))

    def test_funding_requires_one_exact_symbol(self):
        payload = [{"symbol": "BTC-SWAP-USDT", "rate": "0.0001"}]
        self.assertEqual(funding_rate_value(payload, "BTC-SWAP-USDT"), 0.0001)
        self.assertIsNone(funding_rate_value(payload * 2, "BTC-SWAP-USDT"))
        self.assertIsNone(funding_rate_value(payload, "ETH-SWAP-USDT"))

    def test_oi_requires_recent_two_sample_delta(self):
        self.assertEqual(open_interest_delta({
            "oi_change_pct": -1.5, "sample_gap_ms": 600_000
        }), -1.5)
        self.assertIsNone(open_interest_delta({
            "oi_change_pct": -1.5, "sample_gap_ms": 30_000
        }))
        self.assertIsNone(open_interest_delta(None))

    def test_risk_config_never_invents_defaults(self):
        self.assertIsNone(configured_risk_fraction(None))
        self.assertIsNone(configured_risk_fraction(""))
        self.assertIsNone(configured_risk_fraction("nan"))
        self.assertIsNone(configured_risk_fraction("2"))
        self.assertEqual(configured_risk_fraction("0.005"), 0.005)


if __name__ == "__main__":
    unittest.main()
