"""Periodic orchestration for the SAMER-owned six-hour exit policy.

The cycle accepts only a completed, read-only lifecycle audit. Scheduling is
kept separate from exchange mutations so deployment can remain feature-gated.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Mapping

logger = logging.getLogger("samer.toobit.time_exit")


class TimeExitWorkerError(RuntimeError):
    pass


async def run_owned_time_exit_cycle(
    *,
    audit_provider: Callable[[], Awaitable[Mapping[str, Any]]],
    executor: Any,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Run one audited cycle; never infer ownership from account positions."""
    audit = await audit_provider()
    if not isinstance(audit, Mapping) or audit.get("status") != "completed":
        raise TimeExitWorkerError("lifecycle_audit_not_completed")
    results = audit.get("results")
    if not isinstance(results, list) or any(not isinstance(item, Mapping) for item in results):
        raise TimeExitWorkerError("lifecycle_audit_results_invalid")
    checked_at_ms = now_ms
    if checked_at_ms is None:
        checked_at_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    outcomes: list[dict[str, Any]] = []
    for item in results:
        if item.get("status") != "MAPPED":
            continue
        if (
            item.get("trade_history_verified") is not True
            or item.get("lifecycle_verified") is not True
            or item.get("available_quantity_matches") is not True
        ):
            outcomes.append({
                "position_key": item.get("position_key"),
                "state": "BLOCKED",
                "reason": "lifecycle_or_available_quantity_not_verified",
            })
            continue
        outcome = await executor.execute(dict(item), now_ms=checked_at_ms)
        outcomes.append({
            "position_key": item.get("position_key"),
            **(dict(outcome) if isinstance(outcome, Mapping) else {"state": "ERROR"}),
        })
    return {
        "status": "completed",
        "mode": "SAMER_OWNED_SIX_HOUR_TIME_EXIT_CYCLE",
        "audit_positions_seen": len(results),
        "mapped_candidates": sum(item.get("status") == "MAPPED" for item in results),
        "outcomes": outcomes,
        "live_order_submission": any(
            item.get("state") in {"VERIFIED", "PARTIAL_RECOVERY_REQUIRED", "AMBIGUOUS"}
            for item in outcomes
        ),
        "checked_at_ms": checked_at_ms,
    }


async def owned_time_exit_background_worker(
    *,
    cycle: Callable[[], Awaitable[Mapping[str, Any]]],
    enabled: Callable[[], bool],
    interval_seconds: int = 60,
) -> None:
    """Run a fail-closed worker; disabled by default at the caller's flag."""
    if isinstance(interval_seconds, bool) or not 10 <= interval_seconds <= 3600:
        raise ValueError("invalid_time_exit_worker_interval")
    while True:
        try:
            if enabled():
                result = await cycle()
                logger.info(
                    "OWNED_TIME_EXIT_CYCLE status=%s mapped=%s outcomes=%s",
                    result.get("status"), result.get("mapped_candidates"),
                    len(result.get("outcomes", [])),
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("OWNED_TIME_EXIT_CYCLE_FAILED error=%s", type(exc).__name__)
        await asyncio.sleep(interval_seconds)
