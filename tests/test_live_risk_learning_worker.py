import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from app import main


class LiveRiskLearningWorkerTests(unittest.TestCase):
    def test_equity_timeout_does_not_skip_closed_trade_sync(self):
        async def stop_after_first_cycle(_seconds):
            raise asyncio.CancelledError()

        with patch.object(main, "_live_strategy_execution_enabled", return_value=True), patch.object(
            main, "internal_token_is_configured", return_value=True
        ), patch.object(
            main, "read_live_portfolio_analytics",
            new=AsyncMock(side_effect=asyncio.TimeoutError()),
        ), patch.object(
            main, "read_live_toobit_reports",
            new=AsyncMock(return_value={"returned_history_positions": 0, "returned_closed_positions": 0}),
        ) as reports, patch.object(main.asyncio, "sleep", new=stop_after_first_cycle):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(main.live_risk_learning_background_worker())

        reports.assert_awaited_once()

    def test_worker_reads_verified_equity_and_persists_live_toobit_outcomes(self):
        async def stop_after_first_cycle(_seconds):
            raise asyncio.CancelledError()

        with patch.object(main, "_live_strategy_execution_enabled", return_value=True), patch.object(
            main, "internal_token_is_configured", return_value=True
        ), patch.object(
            main, "read_live_portfolio_analytics",
            new=AsyncMock(return_value={"status": "complete", "wallet_balance_usdt": "10000"}),
        ) as portfolio, patch.object(
            main, "verified_equity_from_analytics", return_value=10000.0
        ), patch.object(
            main, "evaluate_and_record_adaptive_risk",
            return_value=type("RiskSnapshot", (), {
                "daily_drawdown_pct": 0.0, "peak_drawdown_pct": 0.0, "reason": "NORMAL"
            })(),
        ), patch.object(
            main, "read_live_toobit_reports",
            new=AsyncMock(return_value={
                "returned_history_positions": 2,
                "returned_closed_positions": 1,
                "returned_partial_close_positions": 1,
                "user_trade_fill_count": 3,
                "persistence_complete": True,
            }),
        ) as reports, patch.object(main.asyncio, "sleep", new=stop_after_first_cycle):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(main.live_risk_learning_background_worker())

        portfolio.assert_awaited_once()
        reports.assert_awaited_once()
        self.assertEqual(reports.await_args.kwargs["days"], 1)
        self.assertEqual(reports.await_args.kwargs["limit"], 500)


if __name__ == "__main__":
    unittest.main()
