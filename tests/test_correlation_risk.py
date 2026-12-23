import unittest

from app.correlation_risk import assess_candidate_correlation, close_returns


class CorrelationRiskTests(unittest.TestCase):
    def test_strong_same_direction_correlation_reduces_size_without_veto(self):
        returns = [0.001 * (1 if i % 2 else -1) + i * 0.00001 for i in range(30)]
        result = assess_candidate_correlation(
            candidate_symbol="ETH-SWAP-USDT", candidate_side="LONG",
            candidate_returns=returns,
            open_positions=[{"symbol": "BTC-SWAP-USDT", "side": "LONG"}],
            returns_by_symbol={"BTC-SWAP-USDT": returns},
        )
        self.assertEqual(result["multiplier"], 0.35)
        self.assertEqual(result["status"], "COMPLETE")
        self.assertEqual(result["reason"], "HIGH_CORRELATED_DIRECTIONAL_EXPOSURE")

    def test_opposite_direction_correlation_is_not_penalized_as_same_risk(self):
        returns = [0.001 * (1 if i % 2 else -1) + i * 0.00001 for i in range(30)]
        inverse = [-x for x in returns]
        result = assess_candidate_correlation(
            candidate_symbol="ETH-SWAP-USDT", candidate_side="LONG",
            candidate_returns=returns,
            open_positions=[{"symbol": "BTC-SWAP-USDT", "side": "SHORT"}],
            returns_by_symbol={"BTC-SWAP-USDT": inverse},
        )
        self.assertEqual(result["multiplier"], 1.0)

    def test_missing_correlation_data_scales_conservatively_not_block(self):
        result = assess_candidate_correlation(
            candidate_symbol="ETH-SWAP-USDT", candidate_side="LONG",
            candidate_returns=[0.01] * 30,
            open_positions=[{"symbol": "BTC-SWAP-USDT", "side": "LONG"}],
            returns_by_symbol={},
        )
        self.assertEqual(result["multiplier"], 0.75)
        self.assertEqual(result["status"], "PARTIAL")

    def test_close_returns_uses_only_recent_closed_values(self):
        candles = [{"close": 100 + i, "time": i} for i in range(40)]
        values = close_returns(candles)
        self.assertEqual(len(values), 30)
        self.assertTrue(all(x > 0 for x in values))


if __name__ == "__main__":
    unittest.main()
