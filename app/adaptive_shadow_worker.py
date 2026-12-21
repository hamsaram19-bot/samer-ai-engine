"""Opt-in periodic read-only adaptive shadow audit worker.

Only aggregate decision counts are persisted. This worker has no exchange
mutation dependency and defaults to disabled.
"""
from __future__ import annotations

import asyncio
import logging
import os
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

from app.adaptive_shadow_evaluator import record_adaptive_shadow_audit_result

logger = logging.getLogger("samer.toobit.adaptive.shadow")
AuditCallable = Callable[[str], Awaitable[dict[str, Any]]]
PersistCallable = Callable[[dict[str, int], str], bool]


def adaptive_shadow_worker_enabled() -> bool:
    return os.getenv("SAMER_TOOBIT_ADAPTIVE_SHADOW_ENABLED", "false").strip().lower() in {
        "1", "true", "yes", "on"
    }


def adaptive_shadow_interval_seconds() -> int:
    raw = os.getenv("SAMER_TOOBIT_ADAPTIVE_SHADOW_INTERVAL_SECONDS", "300")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 300
    return min(3600, max(60, value))


def adaptive_shadow_summary(result: dict[str, Any]) -> dict[str, int]:
    if (
        not isinstance(result, dict)
        or result.get("mode") != "ADAPTIVE_SHADOW_ONLY"
        or result.get("exchange_mutations") != 0
        or result.get("live_order_submission") is not False
        or result.get("reverse_entries_allowed") is not False
        or not isinstance(result.get("action_counts"), dict)
    ):
        raise ValueError("invalid_adaptive_shadow_result")
    counts = result["action_counts"]
    positions = result.get("positions_evaluated")
    actions = [counts.get(key) for key in ("HOLD", "UPDATE_PROTECTION", "CLOSE_AND_REEVALUATE")]
    if (
        not isinstance(positions, int) or isinstance(positions, bool) or positions < 0
        or any(not isinstance(value, int) or isinstance(value, bool) or value < 0 for value in actions)
        or sum(actions) > positions
    ):
        raise ValueError("invalid_adaptive_shadow_counts")
    return {
        "positions_evaluated": positions,
        "hold_count": actions[0],
        "update_protection_count": actions[1],
        "close_and_reevaluate_count": actions[2],
        "exchange_mutations": 0,
    }


async def adaptive_shadow_background_worker(
    audit_callable: AuditCallable, persist_callable: PersistCallable
) -> None:
    startup = (
        "TOOBIT_ADAPTIVE_SHADOW_WORKER_STARTED "
        f"enabled={adaptive_shadow_worker_enabled()} "
        f"internal_auth_configured={bool(os.getenv('SAMER_INTERNAL_API_TOKEN', '').strip())}"
    )
    print(startup, flush=True)
    logger.info("%s", startup)
    while True:
        if not adaptive_shadow_worker_enabled():
            await asyncio.sleep(60)
            continue
        token = os.getenv("SAMER_INTERNAL_API_TOKEN", "").strip()
        if len(token) < 32 or not token.isascii():
            logger.error("Adaptive shadow audit skipped: internal authorization unavailable")
            await asyncio.sleep(60)
            continue
        observed_at = datetime.now(timezone.utc).isoformat()
        try:
            audit = await audit_callable(f"Bearer {token}")
            shadow = record_adaptive_shadow_audit_result(
                audit, event_id=f"shadow-{uuid.uuid4().hex}", observed_at=observed_at
            )
            summary = adaptive_shadow_summary(shadow)
            stored = await asyncio.to_thread(persist_callable, summary, observed_at)
            line = "TOOBIT_ADAPTIVE_SHADOW_RESULT " + " ".join(
                f"{key}={value}" for key, value in summary.items()
            ) + f" persisted={bool(stored)}"
            print(line, flush=True)
            logger.info("%s", line)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Adaptive shadow audit failed error=%s", type(exc).__name__)
        await asyncio.sleep(adaptive_shadow_interval_seconds())
