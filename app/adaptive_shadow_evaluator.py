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


def _shadow_result(log: list[dict[str, Any]]) -> dict[str, Any]:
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


def _decision_record(result: dict[str, Any]) -> dict[str, Any]:
    action = result.get("action", "HOLD")
    if action not in {"HOLD", "UPDATE_PROTECTION", "CLOSE_AND_REEVALUATE"}:
        action = "HOLD"
    return {
        "symbol": str(result.get("symbol", "")),
        "side": str(result.get("side", "")),
        "action": action,
        "reason": str(result.get("reason", "missing_decision_reason")),
        "trend": result.get("trend"),
        "trend_strength": result.get("trend_strength"),
        "mark_price": result.get("mark_price"),
        "unrealized_pnl": result.get("unrealized_pnl"),
        "proposed_stop_loss": result.get("proposed_stop_loss"),
        "proposed_take_profit": result.get("proposed_take_profit"),
        "reversal_signal_quality": result.get("reversal_signal_quality"),
        "allow_reverse_entry": False,
        "exchange_mutation_performed": False,
    }


def evaluate_adaptive_shadow_events(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Evaluate sequential snapshots and produce a read-only decision log."""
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
        decisions = [_decision_record(item) for item in audit["results"]]
        log.append({
            "sequence": index, "event_id": event_id, "observed_at": observed_at,
            "positions_evaluated": len(decisions), "decisions": decisions,
            "exchange_mutations": 0, "live_order_submission": False,
        })
    return _shadow_result(log)


def record_adaptive_shadow_audit_result(
    audit_result: dict[str, Any], *, event_id: str, observed_at: str
) -> dict[str, Any]:
    """Wrap one completed read-only live audit as a shadow decision event.

    The caller must supply the output of the authenticated read-only audit
    adapter. This function performs no exchange I/O and cannot mutate orders.
    """
    if (
        not isinstance(audit_result, dict)
        or audit_result.get("mode") != "READ_ONLY_ADAPTIVE_AUDIT"
        or audit_result.get("exchange_mutations") != 0
        or not isinstance(audit_result.get("results"), list)
    ):
        raise ValueError("invalid_shadow_audit_result")
    if not isinstance(event_id, str) or not event_id.strip():
        raise ValueError("invalid_shadow_event_id")
    if not isinstance(observed_at, str) or not observed_at.strip():
        raise ValueError("invalid_shadow_observed_at")
    rows = audit_result["results"]
    if len(rows) > MAX_SHADOW_EVENTS:
        raise ValueError("invalid_shadow_event_count")
    if any(not isinstance(item, dict) for item in rows):
        raise ValueError("invalid_shadow_audit_result")
    decisions = [_decision_record(item) for item in rows]
    log = [{
        "sequence": 0, "event_id": event_id, "observed_at": observed_at,
        "positions_evaluated": len(decisions), "decisions": decisions,
        "exchange_mutations": 0, "live_order_submission": False,
    }]
    result = _shadow_result(log)
    result["source_mode"] = audit_result.get("mode", "UNKNOWN")
    result["endpoint_mode"] = "READ_ONLY_SHADOW"
    return result
