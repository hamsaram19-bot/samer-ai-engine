"""SAMER main-coordinator step for gate-approved opposite-direction signals.

This module adds no authority of its own. The main scan calls it with candidates
that already passed the market-confirmation gate. It can only narrow that
decision: by default it does nothing, with the coordinator flag it plans from
read-only data, and it calls ``execute_reverse_position`` only when the separate
execution flag, internal authorization and every existing safety gate allow it.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from decimal import Decimal
import hashlib
import json
import logging
import os
import time
from typing import Any

from app.internal_auth import valid_internal_bearer
from app.live_candidate_selector import live_preflight_is_executable
from app.live_execution import live_trading_environment_enabled
from app.reversal_signal_quality import assess_reversal_signal_quality
from app.reverse_execution_ledger import SQLiteReverseExecutionLedger
from app.reverse_lifecycle import (
    execute_reverse_position, plan_reverse_position, reverse_mutations_allowed,
)
from app.staged_profit_ledger import SQLiteStagedProfitLedger
from app.toobit_live_adapter import _credentials, _db_path, adaptive_profit_protection_enabled
from app.toobit_v2_order_client import ToobitV2OrderClient

logger = logging.getLogger("samer.toobit.reverse")

_READY = "READY_FOR_SEPARATE_EXECUTION_APPROVAL"


def _flag(name: str) -> bool:
    return os.getenv(name, "false").strip().lower() in {"1", "true", "yes", "on"}


def reverse_coordinator_enabled() -> bool:
    """Read-only planning on opposite signals."""
    return _flag("SAMER_TOOBIT_REVERSE_COORDINATOR_ENABLED")


def reverse_execution_enabled() -> bool:
    """Lets a READY plan reach the executor, which re-checks its own gates."""
    return _flag("SAMER_TOOBIT_REVERSE_EXECUTION_ENABLED")


def _execution_gates_open() -> bool:
    return (
        reverse_coordinator_enabled()
        and reverse_execution_enabled()
        and live_trading_environment_enabled()
        and adaptive_profit_protection_enabled()
        and reverse_mutations_allowed()
    )


def _client(mutations_enabled: bool) -> ToobitV2OrderClient:
    key, secret = _credentials()
    return ToobitV2OrderClient(key, secret, mutations_enabled=mutations_enabled)


def _open_sides(positions: list[Any]) -> dict[tuple[str, str], Decimal]:
    return {
        (str(item.symbol).upper(), str(item.side).upper()): Decimal(str(item.contracts))
        for item in positions
        if Decimal(str(item.contracts)) > 0
    }


async def coordinate_reverse_candidates(
    candidates: list[dict[str, Any]],
    positions: list[Any],
    *,
    authorization: str | None,
    evidence_reader: Callable[[str], Awaitable[dict[str, Any]]],
    funding_refresher: Callable[[dict[str, Any]], Awaitable[None]],
    preflight: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
    client_factory: Callable[[bool], Any] = _client,
    now_ms: int | None = None,
) -> list[dict[str, Any]]:
    """Plan (and, only if every gate is open, execute) reversals. Never raises."""
    if not reverse_coordinator_enabled():
        return []
    if not valid_internal_bearer(os.getenv("SAMER_INTERNAL_API_TOKEN", ""), authorization):
        logger.warning("REVERSE_COORDINATOR_BLOCKED reason=internal_authorization_required")
        return []
    results: list[dict[str, Any]] = []
    try:
        open_sides = _open_sides(positions)
    except Exception as exc:
        logger.warning("REVERSE_COORDINATOR_BLOCKED reason=invalid_positions error=%s", type(exc).__name__)
        return []
    for candidate in candidates:
        try:
            signal = candidate["signal"]
            symbol = str(signal["symbol"]).upper()
            new_side = str(signal["side"]).upper()
            old_side = {"LONG": "SHORT", "SHORT": "LONG"}[new_side]
            quantity = open_sides.get((symbol, old_side))
            gate = candidate.get("gate") or {}
            if quantity is None or gate.get("eligible") is not True or gate.get("news_blocked"):
                continue
            try:
                result = await _coordinate_one(
                    dict(signal), symbol, old_side, new_side, quantity,
                    authorization=authorization, evidence_reader=evidence_reader,
                    funding_refresher=funding_refresher, preflight=preflight,
                    client_factory=client_factory,
                    now_ms=int(time.time() * 1000) if now_ms is None else now_ms,
                )
            except Exception as exc:
                # A durable intent may already exist; it blocks the symbol and
                # the reconciler owns it from here.
                result = {"status": "BLOCKED", "reason": f"coordinator_error:{type(exc).__name__}",
                          "exchange_mutation_performed": False}
            result = {**result, "symbol": symbol, "position_side": old_side}
            results.append(result)
            logger.warning(
                "REVERSE_COORDINATOR symbol=%s position_side=%s status=%s reason=%s exchange_write=%s",
                symbol, old_side, result["status"], result.get("reason"),
                result["exchange_mutation_performed"],
            )
        except Exception as exc:
            logger.warning("REVERSE_COORDINATOR_SKIPPED error=%s", type(exc).__name__)
    return results


async def _coordinate_one(
    signal: dict[str, Any], symbol: str, old_side: str, new_side: str, quantity: Decimal, *,
    authorization: str | None,
    evidence_reader: Callable[[str], Awaitable[dict[str, Any]]],
    funding_refresher: Callable[[dict[str, Any]], Awaitable[None]],
    preflight: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
    client_factory: Callable[[bool], Any],
    now_ms: int,
) -> dict[str, Any]:
    def blocked(reason: str) -> dict[str, Any]:
        return {"status": "BLOCKED", "reason": reason, "exchange_mutation_performed": False}

    try:
        evidence = await evidence_reader(symbol)
        quality = assess_reversal_signal_quality(
            timeframes=evidence["reversal_timeframes"],
            spread_pct=evidence["spread_pct"],
            funding_rate_pct=evidence["funding_rate_pct"],
        )
    except Exception as exc:
        # The evidence builder rejects stale, gapped or unclosed candles.
        return blocked(f"reversal_evidence_unavailable:{str(exc)[:80] or type(exc).__name__}")
    if quality.get("status") != "CONFIRMED" or quality.get("direction") != new_side:
        return blocked(f"reversal_not_confirmed:{quality.get('reason')}")

    staged = SQLiteStagedProfitLedger(_db_path()).list_pending(limit=1000)
    staged_state = "PENDING" if any(
        str(row.get("symbol", "")).upper() == symbol for row in staged
    ) else "NONE"

    # The reversal opens the same number of contracts it closes, so the existing
    # account preflight must independently allow at least that size.
    sizing: dict[str, Any] = {}
    margin_passed = False
    try:
        await funding_refresher(signal)
        sizing = await preflight(signal)
        margin_passed = (
            live_preflight_is_executable(sizing)
            and sizing.get("symbol") == symbol
            and sizing.get("position_side") == new_side
            and quantity <= Decimal(str(sizing["quantity_contracts"]))
        )
    except Exception as exc:
        logger.warning("REVERSE_PREFLIGHT_BLOCKED symbol=%s reason=%s", symbol, str(exc)[:120])

    inputs = {
        "symbol": symbol, "position_side": old_side, "quantity": quantity,
        "stop_price": sizing.get("stop_loss"), "take_profit_price": sizing.get("take_profit"),
        "confirmed_trend": new_side,
        # CONFIRMED means the two latest closed candles moved this way on all timeframes.
        "closed_candle_confirmations": 2,
        "trend_strength": quality["confidence"],
        "market_data_fresh": True,
        "staged_profit_state": staged_state,
        "margin_preflight_passed": margin_passed,
    }
    reader = client_factory(False)
    try:
        plan = await plan_reverse_position(reader, **inputs)
    finally:
        await _close(reader)
    if plan["status"] != _READY:
        return blocked(plan["reason"])
    if not _execution_gates_open():
        return {"status": "PLANNED_ONLY", "reason": "execution_gates_closed",
                "plan": plan, "exchange_mutation_performed": False}
    if not valid_internal_bearer(os.getenv("SAMER_INTERNAL_API_TOKEN", ""), authorization):
        return blocked("internal_authorization_required")

    # Bind approval to this exact closed-candle evidence snapshot, not merely
    # to a symbol or a broad environment switch.
    fingerprint = hashlib.sha256(
        json.dumps(evidence["reversal_timeframes"], sort_keys=True, default=str).encode()
    ).hexdigest()
    intent_id = "rev-" + hashlib.sha256(
        f"{symbol}|{old_side}|{now_ms // 900_000}|{fingerprint}".encode()
    ).hexdigest()[:32]
    ledger = SQLiteReverseExecutionLedger(_db_path())
    ledger.cancel_stale_unsubmitted_for_symbol(symbol, keep_intent_id=intent_id)
    try:
        intent = ledger.create_intent(
            intent_id=intent_id, symbol=symbol, old_side=old_side, new_side=new_side,
            quantity=plan["quantity_contracts"], account_mode="ONE_WAY",
            evidence_fingerprint=fingerprint,
        )
        if intent["created"]:
            ledger.set_protection_plan(
                intent_id, stop_price=inputs["stop_price"],
                take_profit_price=inputs["take_profit_price"], trigger_by="MARK_PRICE",
            )
        intent = ledger.get(intent_id) or intent
    except Exception as exc:
        return blocked(f"reverse_intent_record_failed:{type(exc).__name__}")

    if intent.get("state") != "INTENT_RECORDED":
        return {
            "status": intent.get("state", "BLOCKED"),
            "reason": intent.get("last_reason") or "reverse_intent_already_submitted_or_terminal",
            "intent": intent,
            "exchange_mutation_performed": False,
        }
    if not intent.get("execution_authorized"):
        return {
            "status": "AWAITING_OPERATOR_APPROVAL",
            "reason": "per_intent_operator_approval_required",
            "intent": intent,
            "approval_phrase": ledger.approval_phrase(intent_id),
            "exchange_mutation_performed": False,
        }

    writer = client_factory(True)
    try:
        return await execute_reverse_position(
            ledger=ledger, client=writer,
            intent_id=intent_id, evidence_fingerprint=fingerprint,
            execution_approved=True, **inputs,
        )
    finally:
        await _close(writer)


async def _close(client: Any) -> None:
    close = getattr(client, "aclose", None)
    if close is not None:
        await close()
