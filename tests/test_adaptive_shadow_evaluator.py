import unittest

from app.adaptive_shadow_evaluator import (
    evaluate_adaptive_shadow_events,
    record_adaptive_shadow_audit_result,
)


def rising_candles():
    return [{"time": i * 900000, "close": 100 + i * 1.5} for i in range(40)]


def falling_candles():
    return [{"time": i * 900000, "close": 160 - i * 1.5} for i in range(40)]


def protected_position(**overrides):
    position = {
        "contracts": "1", "available_contracts": "1",
        "protection_verified": True,
    }
    position.update(overrides)
    return position


class AdaptiveShadowEvaluatorTests(unittest.TestCase):
    def event(self, event_id, positions, market):
        return {
            "event_id": event_id,
            "observed_at": "2026-12-21T00:00:00Z",
            "positions": positions,
            "market_by_symbol": market,
        }

    def test_records_candidates_without_any_exchange_mutation(self):
        positions = [protected_position(
            symbol="BTCUSDT", side="LONG", average_price="100",
            mark_price="104", stop_loss="99", take_profit="110",
        )]
        market = {"BTCUSDT": {
            "candles": rising_candles(), "atr": "1",
            "interval_ms": 900000, "now_ms": 40 * 900000 + 1000,
        }}
        result = evaluate_adaptive_shadow_events([
            self.event("snapshot-1", positions, market)
        ])
        self.assertEqual(result["mode"], "ADAPTIVE_SHADOW_ONLY")
        self.assertEqual(result["action_counts"]["UPDATE_PROTECTION"], 1)
        self.assertEqual(result["exchange_mutations"], 0)
        self.assertFalse(result["live_order_submission"])
        self.assertFalse(result["decision_log"][0]["decisions"][0]["exchange_mutation_performed"])

    def test_opposite_trend_is_logged_but_reverse_entry_never_allowed(self):
        positions = [protected_position(
            symbol="BTCUSDT", side="LONG", average_price="150",
            mark_price="100", stop_loss="95", take_profit="170",
        )]
        market = {"BTCUSDT": {
            "candles": falling_candles(), "atr": "1",
            "interval_ms": 900000, "now_ms": 40 * 900000 + 1000,
        }}
        result = evaluate_adaptive_shadow_events([
            self.event("snapshot-2", positions, market)
        ])
        decision = result["decision_log"][0]["decisions"][0]
        self.assertEqual(decision["action"], "HOLD")
        self.assertEqual(decision["reason"], "multi_timeframe_reversal_evidence_unavailable")
        self.assertFalse(decision["allow_reverse_entry"])
        self.assertFalse(result["reverse_entries_allowed"])
        self.assertEqual(result["exchange_mutations"], 0)

    def test_missing_market_data_is_logged_as_hold(self):
        positions = [protected_position(
            symbol="ETHUSDT", side="LONG", average_price="100", mark_price="101",
        )]
        result = evaluate_adaptive_shadow_events([
            self.event("snapshot-3", positions, {})
        ])
        self.assertEqual(result["action_counts"]["HOLD"], 1)
        self.assertEqual(result["exchange_mutations"], 0)

    def test_duplicate_event_ids_are_rejected(self):
        event = self.event("duplicate", [], {})
        with self.assertRaisesRegex(ValueError, "duplicate_shadow_event_id"):
            evaluate_adaptive_shadow_events([event, event])

    def test_invalid_envelopes_and_oversized_batches_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "invalid_shadow_event"):
            evaluate_adaptive_shadow_events(["not-an-event"])
        with self.assertRaisesRegex(ValueError, "invalid_shadow_event_count"):
            evaluate_adaptive_shadow_events([{}] * 1001)

    def test_empty_batch_is_valid_and_explicitly_read_only(self):
        result = evaluate_adaptive_shadow_events([])
        self.assertEqual(result["events_evaluated"], 0)
        self.assertEqual(result["positions_evaluated"], 0)
        self.assertEqual(result["exchange_mutations"], 0)
        self.assertEqual(result["action_counts"]["HOLD"], 0)

    def test_wraps_live_readonly_audit_without_mutation(self):
        audit = {
            "mode": "READ_ONLY_ADAPTIVE_AUDIT",
            "results": [{
                "symbol": "BTCUSDT", "side": "LONG",
                "action": "UPDATE_PROTECTION", "reason": "trend_confirmed",
                "proposed_stop_loss": "101", "proposed_take_profit": "110",
            }],
            "exchange_mutations": 0,
        }
        result = record_adaptive_shadow_audit_result(
            audit, event_id="live-1", observed_at="2026-12-21T00:00:00Z"
        )
        self.assertEqual(result["source_mode"], "READ_ONLY_ADAPTIVE_AUDIT")
        self.assertEqual(result["action_counts"]["UPDATE_PROTECTION"], 1)
        self.assertEqual(result["exchange_mutations"], 0)
        self.assertFalse(result["live_order_submission"])
        self.assertFalse(result["reverse_entries_allowed"])
        decision = result["decision_log"][0]["decisions"][0]
        self.assertFalse(decision["allow_reverse_entry"])
        self.assertFalse(decision["exchange_mutation_performed"])

    def test_shadow_audit_rejects_invalid_envelope(self):
        with self.assertRaisesRegex(ValueError, "invalid_shadow_audit_result"):
            record_adaptive_shadow_audit_result(
                {}, event_id="live-2", observed_at="2026-12-21T00:00:00Z"
            )

    def test_shadow_audit_rejects_untrusted_mode_or_mutation_claim(self):
        for audit in (
            {"mode": "UNKNOWN", "exchange_mutations": 0, "results": []},
            {"mode": "READ_ONLY_ADAPTIVE_AUDIT", "exchange_mutations": 1, "results": []},
        ):
            with self.subTest(audit=audit):
                with self.assertRaisesRegex(ValueError, "invalid_shadow_audit_result"):
                    record_adaptive_shadow_audit_result(
                        audit, event_id="live-3", observed_at="2026-12-21T00:00:00Z"
                    )

    def test_shadow_audit_rejects_non_object_rows_instead_of_dropping_them(self):
        audit = {
            "mode": "READ_ONLY_ADAPTIVE_AUDIT",
            "exchange_mutations": 0,
            "results": [{"symbol": "BTCUSDT"}, None],
        }
        with self.assertRaisesRegex(ValueError, "invalid_shadow_audit_result"):
            record_adaptive_shadow_audit_result(
                audit, event_id="live-4", observed_at="2026-12-21T00:00:00Z"
            )


if __name__ == "__main__":
    unittest.main()
