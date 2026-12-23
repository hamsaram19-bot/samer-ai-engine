"""Opt-in periodic read-only adaptive position audit worker."""
from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from typing import Any

logger = logging.getLogger("samer.toobit.adaptive")


def adaptive_audit_worker_enabled() -> bool:
    return os.getenv("SAMER_TOOBIT_ADAPTIVE_AUDIT_ENABLED", "false").strip().lower() in {
        "1", "true", "yes", "on"
    }


def adaptive_audit_interval_seconds() -> int:
    raw = os.getenv("SAMER_TOOBIT_ADAPTIVE_AUDIT_INTERVAL_SECONDS", "300")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 300
    return min(3600, max(60, value))


def adaptive_audit_summary(result: dict[str, Any]) -> dict[str, Any]:
    """Return counts only; never log account, price, or position-level details."""
    rows = result.get("results", [])
    if not isinstance(rows, list):
        rows = []
    actions = [str(row.get("action", "UNKNOWN")).upper()
               for row in rows if isinstance(row, dict)]
    summary: dict[str, Any] = {
        "positions": len(rows),
        "hold": actions.count("HOLD"),
        "update_protection_candidates": actions.count("UPDATE_PROTECTION"),
        "close_and_reevaluate_candidates": actions.count("CLOSE_AND_REEVALUATE"),
        "exchange_mutations": int(result.get("exchange_mutations", 0) or 0),
    }
    account_mode = result.get("account_mode")
    if isinstance(account_mode, dict):
        summary["position_mode"] = str(account_mode.get("mode", "UNKNOWN"))
        summary["position_mode_source"] = str(account_mode.get("source", "UNAVAILABLE"))
    return summary


AuditCallable = Callable[[str], Awaitable[dict[str, Any]]]


async def adaptive_readonly_audit_background_worker(audit_callable: AuditCallable) -> None:
    """Run an opt-in authenticated audit; callback must remain strictly read-only."""
    startup = (
        "TOOBIT_ADAPTIVE_AUDIT_WORKER_STARTED "
        f"enabled={adaptive_audit_worker_enabled()} "
        f"internal_auth_configured={bool(os.getenv('SAMER_INTERNAL_API_TOKEN', '').strip())}"
    )
    print(startup, flush=True)
    logger.info("%s", startup)
    while True:
        if not adaptive_audit_worker_enabled():
            await asyncio.sleep(60)
            continue
        token = os.getenv("SAMER_INTERNAL_API_TOKEN", "").strip()
        if len(token) < 32 or not token.isascii():
            logger.error("Adaptive read-only audit skipped: internal authorization unavailable")
            await asyncio.sleep(60)
            continue
        try:
            result = await audit_callable(f"Bearer {token}")
            if not isinstance(result, dict) or result.get("exchange_mutations") != 0:
                logger.error("Adaptive audit rejected: unexpected result contract")
            else:
                summary = adaptive_audit_summary(result)
                line = "TOOBIT_ADAPTIVE_AUDIT_RESULT " + " ".join(
                    f"{key}={value}" for key, value in summary.items()
                )
                print(line, flush=True)
                logger.info("%s", line)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Adaptive read-only audit failed error=%s", type(exc).__name__)
        await asyncio.sleep(adaptive_audit_interval_seconds())
