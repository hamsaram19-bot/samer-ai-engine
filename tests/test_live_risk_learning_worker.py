import asyncio
from contextlib import redirect_stdout
from io import StringIO
import unittest
from unittest.mock import AsyncMock, patch

from app import main


class LiveOutcomeSyncWindowTests(unittest.TestCase):
    def test_full_history_sync_runs_at_startup_and_hourly(self):
        self.assertEqual(main._live_outcome_sync_days(0), 89)
        self.assertEqual(main._live_outcome_sync_days(1), 1)
        self.assertEqual(main._live_outcome_sync_days(11), 1)
        self.assertEqual(main._live_outcome_sync_days(12), 89)
        self.assertEqual(main._live_outcome_sync_days(13), 1)

    def test_full_history_sync_timeout_is_bounded(self):
        self.assertEqual(main.LIVE_OUTCOME_SYNC_TIMEOUT_SECONDS, 180.0)

    def test_funding_symbol_conflict_pairs_are_public_and_sanitized(self):
        self.assertEqual(
            main._safe_toobit_symbol_conflict_pairs([
                "BTC-SWAP-USDT:balance_flow_page_symbol_conflict:"
                "symbol=BTC-SWAP-USDT:symbolId=ETH-SWAP-USDT",
                "invalid raw payload with key=secret",
            ]),
            "BTC-SWAP-USDT!=ETH-SWAP-USDT",
        )
        self.assertEqual(main._safe_toobit_symbol_conflict_pairs(["no-conflict"]), "none")

    def test_history_http_failures_are_classified_without_raw_details(self):
        self.assertEqual(
            main._safe_toobit_history_http_detail("Unable to fetch complete Toobit position history"),
            "history_fetch_failed",
        )
        self.assertEqual(
            main._safe_toobit_history_http_detail("Conflicting duplicate Toobit history position"),
            "conflicting_duplicate_history_position",
        )
        self.assertEqual(
            main._safe_toobit_history_http_detail("Toobit history row is missing symbol"),
            "missing_history_field",
        )
        self.assertEqual(
            main._safe_toobit_history_http_detail("arbitrary sensitive payload"),
            "unclassified_http_exception",
        )





class LiveRiskLearningWorkerTests(unittest.TestCase):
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
            main, "strategy_performance_summary",
            return_value={"groups": [], "legacy_unverified_outcomes": 0},
        ), patch.object(
            main, "read_live_toobit_reports",
            new=AsyncMock(return_value={
                "returned_history_positions": 2,
                "returned_closed_positions": 1,
                "returned_partial_close_positions": 1,
                "user_trade_fill_count": 3,
                "persistence_complete": True,
                "funding_fetch_complete": True,
                "funding_flow_count": 5,
                "funding_covers_full_lifecycle": False,
                                "funding_fetch_errors": [
                    "BTC-SWAP-USDT:toobit_balance_flow_transport:ConnectTimeout:attempts_exhausted",
                    "funding_fetch_deadline_reached",
                ],
                "user_trade_fill_fetch_complete": True,
                "user_trade_fill_data_complete": True,
                "user_trade_fill_fee_data_complete": True,
                "user_trade_fills_cover_full_lifecycle": True,
                "user_trade_fill_fetch_errors": [],
                "fee_data_complete": False,
                "fee_missing_rows": 2,
                "gross_pnl_complete": False,
            }),
        ) as reports, patch.dict(main.LIVE_RISK_LEARNING_STATUS, {"cycles_completed": 0}, clear=True), patch.object(main.asyncio, "sleep", new=stop_after_first_cycle):
            output = StringIO()
            with redirect_stdout(output):
                with self.assertRaises(asyncio.CancelledError):
                    asyncio.run(main.live_risk_learning_background_worker())

        self.assertIn("LIVE_TOOBIT_HISTORY_QUALITY", output.getvalue())
        self.assertIn("history_days=89", output.getvalue())
        self.assertIn("funding_complete=True", output.getvalue())
        self.assertIn("funding_flows=5", output.getvalue())
        self.assertIn("funding_full_lifecycle=False", output.getvalue())
        self.assertIn(
            "funding_error_categories=funding_fetch_deadline_reached:1,toobit_balance_flow_transport_ConnectTimeout:1",
            output.getvalue(),
        )
        self.assertIn("fee_missing_rows=2", output.getvalue())
        self.assertIn("gross_pnl_complete=False", output.getvalue())
        portfolio.assert_awaited_once()
        reports.assert_awaited_once()
        self.assertEqual(reports.await_args.kwargs["days"], 89)
        self.assertEqual(reports.await_args.kwargs["limit"], 500)


if __name__ == "__main__":
    unittest.main()
