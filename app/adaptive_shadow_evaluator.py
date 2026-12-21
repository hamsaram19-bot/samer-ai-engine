"""Deterministic shadow evaluator for adaptive position decisions.

This module consumes caller-supplied snapshots and returns an in-memory
decision log. It has no exchange client, persistence, scheduler, or order API.
It does not estimate realized PnL or claim that a proposed action would fill.
"""
from __future__ import annotations

from typing import Any

from app.adaptive_position_audit import audit_adaptive_positions

SHADOW_SCHEMA_VERSION = 1
MAX_SHADOW_EVENTS = 1000


def evaluate_adaptive_shadow_events(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Evaluate sequential snapshots and produce a read-only decision log.

    Each event requires a unique event_id, observed_at, positions, and
    market_by_symbol. Snapshots must already be normalized by the caller.
    Invalid event envelopes fail closed with ValueError; invalid position or
    market data is handled by the underlying audit as HOLD.
    """
    if not isinstance(events, list) or len(events) > MAX_SHADOW_EVENTS:
        raise ValueError("invalid_shadow_event_count")

    seen_ids: set[str] = set()
    log: list[dict[str, Any]] = []
    for index, event in enumerate(events):
        if not isinstance(event, dict):
            raise ValueError("invalid_shadow_event")
        event_id = event.get("event_id")
        observed_at = event.get("observed_at")
        positions = event.get("positions")
        market = event.get("market_by_symbol")
        if not isinstance(event_id, str) or not event_id.strip():
            raise ValueError("invalid_shadow_event_id")
        if event_id in seen_ids:
            raise ValueError("duplicate_shadow_event_id")
        if not isinstance(observed_at, str) or not observed_at.strip():
            raise ValueError("invalid_shadow_observed_at")
        if not isinstance(positions, list) or not isinstance(market, dict):
            raise ValueError("invalid_shadow_snapshot")
        seen_ids.add(event_id)

        audit = audit_adaptive_positions(positions, market)
        decisions = []
        for result in audit["results"]:
            decisions.append({
                "symbol": result.get("symbol", ""),
                "side": result.get("side", ""),
                "action": result.get("action", "HOLD"),
                "reason": result.get("reason", "missing_decision_reason"),
                "proposed_stop_loss": result.get("proposed_stop_loss"),
                "proposed_take_profit": result.get("proposed_take_profit"),
                "allow_reverse_entry": False,
                "exchange_mutation_performed": False,
            })
        log.append({
            "sequence": index,
            "event_id": event_id,
            "observed_at": observed_at,
            "positions_evaluated": len(decisions),
            "decisions": decisions,
            "exchange_mutations": 0,
            "live_order_submission": False,
        })

    all_decisions = [decision for entry in log for decision in entry["decisions"]]
    action_counts = {
        action: sum(item["action"] == action for item in all_decisions)
        for action in ("HOLD", "UPDATE_PROTECTION", "CLOSE_AND_REEVALUATE")
    }
    return {
        "mode": "ADAPTIVE_SHADOW_ONLY",
        "schema_version": SHADOW_SCHEMA_VERSION,
        "events_evaluated": len(log),
        "positions_evaluated": len(all_decisions),
        "action_counts": action_counts,
        "exchange_mutations": 0,
        "live_order_submission": False,
        "reverse_entries_allowed": False,
        "decision_log": log,
        "limitations": [
            "Decision replay only; no exchange order is submitted or amended.",
            "No fill, slippage, fee, funding, or realized-PnL outcome is inferred.",
            "Snapshots must be supplied by a separate read-only data source.",
            "This in-memory evaluator does not persist results between runs.",
        ],
    }
