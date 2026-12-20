import unittest
from types import SimpleNamespace

from app.live_portfolio_analytics import (
    PortfolioAnalyticsError,
    build_live_portfolio_analytics,
)


class LivePortfolioAnalyticsTests(unittest.TestCase):
    def _position(self, symbol="BTC-SWAP-USDT", side="LONG", contracts="2",
                  mark="100", leverage="5", pnl="3", margin_type="CROSS"):
        return SimpleNamespace(
            symbol=symbol, side=side, contracts=contracts, mark_price=mark,
            leverage=leverage, unrealized_pnl=pnl, margin_type=margin_type,
        )

    def test_computes_long_short_gross_net_and_margin(self):
        result = build_live_portfolio_analytics(
            usdt_balance={"balance": "1000", "availableBalance": "700", "crossUnRealizedPnl": "3"},
            positions=[
                self._position(contracts="2", mark="100", pnl="3"),
                self._position(symbol="ETH-SWAP-USDT", side="SHORT", contracts="1",
                               mark="200", leverage="4", pnl="-2"),
            ],
            contract_multipliers={"BTC-SWAP-USDT": "0.01", "ETH-SWAP-USDT": "0.1"},
            checked_at="2026-12-20T12:00:00+00:00",
        )
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["long_notional_usdt"], "2.00")
        self.assertEqual(result["short_notional_usdt"], "20.0")
        self.assertEqual(result["gross_notional_usdt"], "22.00")
        self.assertEqual(result["net_directional_notional_usdt"], "-18.00")
        self.assertEqual(result["position_unrealized_pnl_usdt"], "1")
        self.assertEqual(result["estimated_equity_usdt"], "1001")
        self.assertIsNone(result["stop_loss_risk_usdt"])

    def test_missing_contract_multiplier_marks_partial_not_zero(self):
        result = build_live_portfolio_analytics(
            usdt_balance={"balance": "100", "availableBalance": "80"},
            positions=[self._position()],
            contract_multipliers={},
            checked_at="now",
        )
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["unpriced_or_unverified_symbols"], ["BTC-SWAP-USDT"])
        self.assertIsNone(result["gross_notional_usdt"])
        self.assertIsNone(result["estimated_equity_usdt"])
        self.assertIsNone(result["position_unrealized_pnl_usdt"])
        self.assertEqual(result["wallet_balance_usdt"], "100")
        self.assertEqual(result["priced_position_count"], 0)

    def test_invalid_balance_fails_closed(self):
        with self.assertRaises(PortfolioAnalyticsError):
            build_live_portfolio_analytics(
                usdt_balance={"balance": "NaN", "availableBalance": "10"},
                positions=[],
                contract_multipliers={},
                checked_at="now",
            )


if __name__ == "__main__":
    unittest.main()
