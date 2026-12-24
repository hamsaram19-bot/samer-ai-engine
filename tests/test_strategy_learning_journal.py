import tempfile
import unittest
from pathlib import Path

from app.strategy_learning_journal import (
    record_strategy_signal, record_strategy_outcome,
    record_exactly_attributed_strategy_outcome, strategy_performance_summary,
)


class StrategyLearningJournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.temp.name) / "journal.sqlite")

    def tearDown(self):
        self.temp.cleanup()

    def test_signal_is_persisted_and_closed_outcome_updates_group_metrics(self):
        created = record_strategy_signal(
            event_id="event-1", symbol="BTC-SWAP-USDT", side="LONG",
            strategy_id="TREND_FOLLOWING", strategy_version="v1",
            regime="TRENDING", setup_score=0.72, payload={"features": {"atr_pct": 1.2}},
            path=self.path,
        )
        self.assertTrue(created)
        self.assertFalse(record_strategy_signal(
            event_id="event-1", symbol="BTC-SWAP-USDT", side="LONG",
            strategy_id="TREND_FOLLOWING", strategy_version="v1",
            regime="TRENDING", setup_score=0.72, path=self.path,
        ))
        self.assertTrue(record_strategy_outcome(event_id="event-1", net_pnl=12.5, path=self.path))
        summary = strategy_performance_summary(path=self.path)
        self.assertEqual(summary["groups"][0]["closed_trades"], 1)
        self.assertEqual(summary["groups"][0]["realized_pnl_after_fees_ex_funding"], 12.5)
        self.assertEqual(summary["live_attribution"], "EXACT_TOOBIT_ENTRY_ORDER_ID_MATCH_ONLY")
        self.assertEqual(summary["pnl_scope"], "TOOBIT_REALIZED_PNL_AFTER_TRADING_FEES_FUNDING_UNATTRIBUTED")
        self.assertEqual(summary["funding_attribution"], "NOT_LINKED_TO_INDIVIDUAL_POSITIONS")
        self.assertEqual(summary["pending_signals"], 0)


    def test_exact_toobit_match_restores_quarantined_legacy_outcome(self):
        record_strategy_signal(
            event_id="legacy-event", symbol="ETH-SWAP-USDT", side="SHORT",
            strategy_id="MEAN_REVERSION", strategy_version="v2",
            regime="RANGE", setup_score=0.81, path=self.path,
        )
        import sqlite3
        with sqlite3.connect(self.path) as db:
            db.execute(
                """UPDATE samer_strategy_journal SET event_type='LEGACY_UNVERIFIED',
                   outcome_status='LEGACY_UNVERIFIED' WHERE event_id=?""",
                ("legacy-event",),
            )
            db.commit()
            self.assertEqual(strategy_performance_summary(path=self.path)["legacy_unverified_outcomes"], 1)
            self.assertFalse(record_strategy_outcome(event_id="legacy-event", net_pnl=4.25, path=self.path))
            with self.assertRaises(ValueError):
                record_exactly_attributed_strategy_outcome(
                    db, event_id="legacy-event", net_pnl=4.25,
                    outcome_status="CLOSED", verified_entry_order_id="",
                )
            self.assertTrue(record_exactly_attributed_strategy_outcome(
                db, event_id="legacy-event", net_pnl=4.25,
                outcome_status="CLOSED", verified_entry_order_id="toobit-entry-123",
            ))
            db.commit()
        summary = strategy_performance_summary(path=self.path)
        self.assertEqual(summary["legacy_unverified_outcomes"], 0)
        self.assertEqual(summary["groups"][0]["closed_trades"], 1)
        self.assertEqual(summary["groups"][0]["realized_pnl_after_fees_ex_funding"], 4.25)


    def test_orphan_outcome_is_not_inserted(self):
        self.assertFalse(record_strategy_outcome(event_id="missing", net_pnl=-1, path=self.path))


if __name__ == "__main__":
    unittest.main()
