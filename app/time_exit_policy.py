"""Fail-closed policy for SAMER-owned Toobit six-hour time exits.

This module only decides eligibility. It does not submit, cancel, or amend
exchange orders. A caller must separately re-read the exchange position,
verify ownership and protection, persist an idempotent close intent, and
reconcile the resulting order before claiming a close.
"""
from __future__ import annotations

from typing import Any

TIME_EXIT_AFTER_MS = 6 * 60 * 60 * 1000
POLICY_VERSION = "samer-toobit-owned-time-exit-6h-v1"


def evaluate_time_exit_eligibility(
    position: dict[str, Any], *, now_ms: int,
) -> dict[str, Any]:
    """Return a deterministic eligibility decision from verified lifecycle evidence."""
    if not isinstance(position, dict):
        return {"eligible": False, "reason": "position_record_invalid", "policy_version": POLICY_VERSION}
    if position.get("status") != "MAPPED" or position.get("trade_history_verified") is not True:
        return {"eligible": False, "reason": "position_ownership_unverified", "policy_version": POLICY_VERSION}
    if position.get("lifecycle_verified") is not True:
        return {"eligible": False, "reason": "lifecycle_ownership_unverified", "policy_version": POLICY_VERSION}
    if position.get("position_side") not in {"LONG", "SHORT"}:
        return {"eligible": False, "reason": "position_side_invalid", "policy_version": POLICY_VERSION}
    symbol = str(position.get("symbol") or "").strip().upper()
    entry_order_id = str(position.get("entry_exchange_order_id") or "").strip()
    position_key = str(position.get("position_key") or "").strip()
    if not symbol or not entry_order_id or not position_key:
        return {"eligible": False, "reason": "position_identity_incomplete", "policy_version": POLICY_VERSION}
    try:
        entry_ms = position.get("first_open_time_ms")
        if isinstance(entry_ms, bool) or not isinstance(entry_ms, int) or entry_ms <= 0:
            raise ValueError
        if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms <= 0:
            raise ValueError
    except (TypeError, ValueError):
        return {"eligible": False, "reason": "entry_or_current_timestamp_invalid", "policy_version": POLICY_VERSION}
    age_ms = now_ms - entry_ms
    if age_ms < 0:
        return {"eligible": False, "reason": "entry_timestamp_in_future", "policy_version": POLICY_VERSION}
    if age_ms < TIME_EXIT_AFTER_MS:
        return {
            "eligible": False, "reason": "six_hour_holding_period_not_reached",
            "age_ms": age_ms, "remaining_ms": TIME_EXIT_AFTER_MS - age_ms,
            "policy_version": POLICY_VERSION,
        }
    return {
        "eligible": True, "reason": "six_hour_holding_period_reached",
        "age_ms": age_ms, "symbol": symbol,
        "position_side": position["position_side"],
        "position_key": position_key,
        "entry_exchange_order_id": entry_order_id,
        "first_open_time_ms": entry_ms,
        "policy_version": POLICY_VERSION,
    }
