import unittest
from decimal import Decimal
from types import SimpleNamespace

from app.live_portfolio_analytics import (
    PortfolioAnalyticsError,
    build_live_portfolio_analytics,
    verified_equity_from_analytics,
)


class LivePortfolioAnalyticsTests(unittest.TestCase):
    def _position(self, symbol="BTC-SWAP-USDT", side="LONG", contracts="2",
                  mark="100", leverage="5", pnl="3", margin_type="CROSS"):
        return SimpleNamespace(
            symbol=symbol, side=side, contracts=contracts, mark_price=mark,
            leverage=leverage, unrealized_pnl=pnl, margin_type=margin_type,
            unrealized_pnl_reported=True,
        )

    def test_computes_long_short_gross_net_and_margin(self):
        result = build_live_portfolio_analytics(
            usdt_balance={"balance": "1000", "availableBalance": "700", "positionMargin": "250", "orderMargin": "50", "crossUnRealizedPnl": "3"},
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
        self.assertIsNone(result["equity_usdt"])
        self.assertEqual(result["equity_status"], "NOT_EXPOSED_BY_TOOBIT_V1_FUTURES_BALANCE")
        self.assertEqual(result["total_committed_margin_usdt"], "300")
        self.assertIsNone(result["stop_loss_risk_usdt"])

    def test_verified_equity_includes_isolated_unrealized_pnl(self):
        report = build_live_portfolio_analytics(
            usdt_balance={"balance": "1000", "availableBalance": "700", "positionMargin": "200", "orderMargin": "0", "crossUnRealizedPnl": "10"},
            positions=[
                self._position(pnl="10", margin_type="CROSS"),
                self._position(symbol="ETH-SWAP-USDT", pnl="-25", margin_type="ISOLATED"),
            ],
            contract_multipliers={"BTC-SWAP-USDT": "0.01", "ETH-SWAP-USDT": "0.1"},
            checked_at="now",
        )
        self.assertEqual(verified_equity_from_analytics(report), Decimal("985"))

    def test_verified_equity_rejects_unknown_position_margin_mode(self):
        report = {
            "status": "complete", "wallet_balance_usdt": "1000",
            "exchange_cross_unrealized_pnl_usdt": "0",
            "positions": [{"unrealized_pnl_usdt": "-10", "margin_type": "UNKNOWN"}],
        }
        with self.assertRaisesRegex(PortfolioAnalyticsError, "position_margin_type_unverified"):
            verified_equity_from_analytics(report)

    def test_verified_equity_rejects_cross_pnl_mismatch_and_partial_report(self):
        report = {
            "status": "complete", "wallet_balance_usdt": "1000",
            "exchange_cross_unrealized_pnl_usdt": "10",
            "positions": [{"unrealized_pnl_usdt": "-10", "margin_type": "CROSS"}],
        }
        with self.assertRaisesRegex(PortfolioAnalyticsError, "cross_unrealized_pnl_mismatch"):
            verified_equity_from_analytics(report)
        report["status"] = "partial"
        with self.assertRaisesRegex(PortfolioAnalyticsError, "portfolio_snapshot_incomplete"):
            verified_equity_from_analytics(report)

    def test_missing_contract_multiplier_marks_partial_not_zero(self):
        result = build_live_portfolio_analytics(
            usdt_balance={"balance": "100", "availableBalance": "80", "positionMargin": "10", "orderMargin": "5", "crossUnRealizedPnl": "0"},
            positions=[self._position()],
            contract_multipliers={},
            checked_at="now",
        )
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["unpriced_or_unverified_symbols"], ["BTC-SWAP-USDT"])
        self.assertIsNone(result["gross_notional_usdt"])
        self.assertIsNone(result["equity_usdt"])
        self.assertIsNone(result["position_unrealized_pnl_usdt"])
        self.assertEqual(result["wallet_balance_usdt"], "100")
        self.assertEqual(result["position_margin_usdt"], "10")
        self.assertEqual(result["order_margin_usdt"], "5")
        self.assertEqual(result["priced_position_count"], 0)

    def test_negative_available_margin_is_valid_exchange_state(self):
        result = build_live_portfolio_analytics(
            usdt_balance={"balance": "100", "availableBalance": "-2.5", "positionMargin": "90", "orderMargin": "12.5", "crossUnRealizedPnl": "-4"},
            positions=[],
            contract_multipliers={},
            checked_at="now",
        )
        self.assertEqual(result["available_margin_usdt"], "-2.5")
        self.assertEqual(result["total_committed_margin_usdt"], "102.5")
        self.assertEqual(result["exchange_cross_unrealized_pnl_usdt"], "-4")

    def test_missing_exchange_balance_fields_fail_closed(self):
        with self.assertRaises(PortfolioAnalyticsError):
            build_live_portfolio_analytics(
                usdt_balance={"balance": "100", "availableBalance": "80"},
                positions=[],
                contract_multipliers={},
                checked_at="now",
            )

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
