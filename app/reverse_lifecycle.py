"""Recovery, reconciliation and replacement protection for Toobit reversals.

Exchange writes are limited to two single-shot operations, each preceded by a
durable claim: the reversal itself (``execute_reverse_position``, called only
by ``app.reverse_coordinator`` with explicit approval; no HTTP route exposes it) and
one replacement TP/SL install. Everything else is a signed read. Any missing or
contradictory evidence leaves the intent unresolved, which blocks new entries
and further reversals on that symbol.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import logging
import os
from typing import Any

from app.live_execution import live_release_gates_satisfied, live_trading_environment_enabled
from app.live_kill_switch import live_execution_must_be_blocked
from app.reverse_execution_ledger import (
    ReverseExecutionLifecycleError, SQLiteReverseExecutionLedger,
)
from app.toobit_live_adapter import _SUBMIT_LOCK, _credentials, _db_path
from app.toobit_position_mode import verify_toobit_position_mode
from app.toobit_reverse_position import build_toobit_reverse_position_plan
from app.toobit_tpsl_lifecycle import (
    ProtectionVerificationError, verify_effective_stop_loss, verify_effective_take_profit,
)
from app.toobit_v2_order_client import ToobitV2OrderClient, ToobitV2OrderError

logger = logging.getLogger("samer.toobit.reverse")

STALE_INTENT_SECONDS = 120
WORKER_INTERVAL_SECONDS = 10
_PENDING_ORDER = {"NEW", "PARTIALLY_FILLED"}
_TERMINAL_ORDER = {"FILLED", "CANCELED", "PARTIALLY_CANCELED", "REJECTED", "EXPIRED"}
_TERMINAL_INTENT = {"PROTECTION_VERIFIED", "FAILED_CLOSED", "CANCELLED"}


def reverse_mutations_allowed() -> bool:
    """Every independent production gate must be open before any exchange write."""
    enabled = os.getenv("SAMER_TOOBIT_REVERSE_LIFECYCLE_ENABLED", "false").strip().lower()
    return (
        enabled in {"1", "true", "yes", "on"}
        and live_trading_environment_enabled()
        and live_release_gates_satisfied()
        and not live_execution_must_be_blocked()
    )


async def _position(client: Any, symbol: str, side: str) -> tuple[Decimal, Decimal, Any]:
    """Return (quantity, available, mark price) for one side; flat is zero."""
    payload = await client.get_positions(symbol=symbol, side=side)
    rows = [
        row for row in payload["data"]
        if str(row.get("symbol", "")).upper() == symbol
        and str(row.get("side", "")).upper() == side
    ]
    if not rows:
        return Decimal(0), Decimal(0), None
    if len(rows) != 1:
        raise ValueError("ambiguous_position_rows")
    quantity = Decimal(str(rows[0].get("position")))
    available = Decimal(str(rows[0].get("available")))
    if not (quantity.is_finite() and available.is_finite()) or min(quantity, available) < 0:
        raise ValueError("invalid_position_quantity")
    return quantity, available, rows[0].get("markPrice")


def _prices_bracket_mark(side: str, stop: Any, target: Any, mark: Any) -> bool:
    try:
        stop_d, target_d, mark_d = (Decimal(str(value)) for value in (stop, target, mark))
        if not all(value.is_finite() and value > 0 for value in (stop_d, target_d, mark_d)):
            return False
    except (ArithmeticError, ValueError):
        return False
    return stop_d < mark_d < target_d if side == "LONG" else target_d < mark_d < stop_d


async def _algo_rows(client: Any, symbol: str, position_side: str) -> list[dict[str, Any]]:
    payload = await client.list_open_algo_orders_all(symbol=symbol)
    return [
        row for row in payload["data"]
        if str(row.get("symbol", "")).upper() == symbol
        and str(row.get("positionSide", "")).upper() == position_side
    ]


def _read_protection(
    rows: list[dict[str, Any]], record: dict[str, Any], quantity: Decimal,
    available: Decimal, *, require_full_position: bool,
) -> tuple[dict[str, dict[str, str]], list[str]]:
    """Return (verified legs, missing legs); raise on conflicting evidence."""
    verified: dict[str, dict[str, str]] = {}
    missing: list[str] = []
    legs = (
        ("STOP_LOSS", verify_effective_stop_loss, "stop_price", record["stop_price"]),
        ("TAKE_PROFIT", verify_effective_take_profit, "take_profit_price", record["take_profit_price"]),
    )
    for leg, verify, argument, price in legs:
        leg_rows = [r for r in rows if str(r.get("stopOrderType", "")).upper() == leg]
        if not leg_rows:
            missing.append(leg)
            continue
        if len(leg_rows) != 1:
            raise ProtectionVerificationError(f"conflicting_{leg.lower()}_orders")
        result = verify(
            {"code": 200, "data": leg_rows}, symbol=record["symbol"],
            position_side=record["new_side"],
            close_side="SELL" if record["new_side"] == "LONG" else "BUY",
            quantity=quantity, trigger_by=record["trigger_by"],
            available_quantity=available, **{argument: price},
        )
        if require_full_position and result["full_position_close"] != "true":
            raise ProtectionVerificationError("sized_protection_cannot_cover_pending_fills")
        verified[leg] = result
    return verified, missing


async def _protect(
    ledger: SQLiteReverseExecutionLedger, client: Any, record: dict[str, Any], *,
    quantity: Decimal, available: Decimal, mark: Any, order_pending: bool,
    mutations_allowed: bool,
) -> str:
    intent_id, symbol, side = record["intent_id"], record["symbol"], record["new_side"]
    if not (record["stop_price"] and record["take_profit_price"] and record["trigger_by"]):
        return "replacement_protection_plan_missing"
    rows = await _algo_rows(client, symbol, side)
    verified, missing = _read_protection(
        rows, record, quantity, available, require_full_position=order_pending,
    )
    if missing:
        if record["protection_attempted_at"]:
            return "protection_missing_after_single_install_attempt"
        if not mutations_allowed:
            return "protection_install_blocked_by_safety_gates"
        if not _prices_bracket_mark(side, record["stop_price"], record["take_profit_price"], mark):
            return "replacement_protection_price_invalid_for_mark"
        if not ledger.claim_protection_install(intent_id):
            return "protection_install_already_claimed"
        arguments: dict[str, Any] = {}
        if "STOP_LOSS" in missing:
            arguments.update(stop_loss=record["stop_price"], sl_trigger_by=record["trigger_by"])
        if "TAKE_PROFIT" in missing:
            arguments.update(take_profit=record["take_profit_price"], tp_trigger_by=record["trigger_by"])
        try:
            # No tpSize/slSize: full-position protection also covers later fills.
            await client.set_trading_stop(symbol=symbol, side=side, **arguments)
        except ToobitV2OrderError as exc:
            # The outcome is decided by the readback below, never by a resend.
            logger.warning("Reverse TP/SL install uncertain symbol=%s error=%s", symbol, type(exc).__name__)
        rows = await _algo_rows(client, symbol, side)
        verified, missing = _read_protection(
            rows, record, quantity, available, require_full_position=order_pending,
        )
        if missing:
            return "protection_readback_incomplete"
    if order_pending:
        return "partial_open_protected_waiting_for_terminal_order"
    ledger.transition(
        intent_id, "PROTECTION_VERIFIED",
        new_position_quantity=quantity, protected_quantity=quantity,
        protection_stop_id=verified["STOP_LOSS"]["order_id"],
        protection_take_profit_id=verified["TAKE_PROFIT"]["order_id"],
    )
    return "protection_verified"


async def reconcile_intent(
    ledger: SQLiteReverseExecutionLedger, client: Any, intent_id: str, *,
    mutations_allowed: bool,
) -> dict[str, Any]:
    """Advance one intent from fresh exchange reads. Safe to repeat.

    The caller must hold the live submission lock.
    """
    record = ledger.get(intent_id)
    if record is None:
        raise ReverseExecutionLifecycleError("unknown_reverse_intent")
    state = record["state"]
    if state in _TERMINAL_INTENT:
        return record

    def stop_with(reason: str) -> dict[str, Any]:
        ledger.note(intent_id, reason)
        if reason not in {"protection_verified", "partial_open_protected_waiting_for_terminal_order"}:
            logger.warning("Reverse intent unresolved symbol=%s reason=%s", record["symbol"], reason)
        return ledger.get(intent_id)

    if state == "INTENT_RECORDED":
        age = datetime.now(timezone.utc) - datetime.fromisoformat(record["created_at"])
        # A fresh, explicit operator approval extends this unsubmitted intent
        # only for its own five-minute approval window.
        if age.total_seconds() > STALE_INTENT_SECONDS and not record.get("execution_authorized"):
            ledger.transition(intent_id, "CANCELLED", detail={"cancel_reason": "never_submitted_or_approval_expired"})
        return ledger.get(intent_id)

    order_id = record["exchange_order_id"]
    if not order_id:
        # Without an order ID no read can prove what happened: never resubmit.
        if state == "SUBMITTING":
            ledger.mark_ambiguous(intent_id, reason="interrupted_without_order_id")
        return stop_with("missing_order_id_manual_review")

    if state != "RECONCILING":
        ledger.transition(intent_id, "RECONCILING")
    symbol, new_side = record["symbol"], record["new_side"]
    try:
        payload = await client.get_order_by_exchange_id(exchange_order_id=order_id)
        order = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        if (
            str(order.get("orderId", "")) != order_id
            or str(order.get("symbol", "")).upper() != symbol
            or str(order.get("side", "")).upper()
            != ("BUY_OPEN" if new_side == "LONG" else "SELL_OPEN")
        ):
            return stop_with("reverse_order_identity_mismatch")
        status = str(order.get("status", "")).upper()
        if status not in _PENDING_ORDER | _TERMINAL_ORDER:
            return stop_with("unknown_order_status")
        executed = Decimal(str(order.get("executedQty")))
        if not executed.is_finite() or executed < 0:
            return stop_with("invalid_executed_quantity")
        old_qty, _, _ = await _position(client, symbol, record["old_side"])
        new_qty, available, mark = await _position(client, symbol, new_side)

        if old_qty != 0:
            return stop_with("old_position_still_open")
        if new_qty == 0:
            if status in _PENDING_ORDER:
                return stop_with("waiting_for_new_position")
            # Both sides are flat and the order can no longer fill.
            ledger.transition(intent_id, "OLD_POSITION_CLOSED", old_position_quantity=0)
            ledger.mark_failed_closed(
                intent_id,
                reason="reversal_closed_old_position_without_opening_new"
                if executed == 0 else "reversed_position_no_longer_open",
            )
            ledger.release_flat_failure(intent_id)
            return ledger.get(intent_id)
        if new_qty != executed or new_qty > Decimal(record["quantity"]):
            return stop_with("fill_and_position_quantity_mismatch")
        if available != new_qty:
            return stop_with("new_position_not_fully_available")

        ledger.transition(
            intent_id, "REVERSED_POSITION_FOUND",
            old_position_quantity=0, new_position_quantity=new_qty,
            detail={"order_status": status, "partial_open": new_qty < Decimal(record["quantity"])},
        )
        ledger.transition(intent_id, "PROTECTION_PENDING")
        reason = await _protect(
            ledger, client, ledger.get(intent_id), quantity=new_qty, available=available,
            mark=mark, order_pending=status in _PENDING_ORDER,
            mutations_allowed=mutations_allowed,
        )
    except ProtectionVerificationError as exc:
        return stop_with(f"protection_unverified:{exc}")
    except (ToobitV2OrderError, ArithmeticError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return stop_with(f"exchange_read_failed:{type(exc).__name__}")
    return stop_with(reason)


async def plan_reverse_position(
    client: Any, *, symbol: str, position_side: str, quantity: Any,
    stop_price: Any, take_profit_price: Any, confirmed_trend: str,
    closed_candle_confirmations: int, trend_strength: Any, market_data_fresh: bool,
    staged_profit_state: str, margin_preflight_passed: bool,
) -> dict[str, Any]:
    """Run the planner on fresh signed reads. Read-only; authorizes nothing."""
    def blocked(reason: str) -> dict[str, Any]:
        return {"status": "BLOCKED", "reason": reason, "symbol": symbol,
                "position_side": position_side, "exchange_mutation_performed": False,
                "execution_authorized": False}

    side = position_side
    new_side = "SHORT" if side == "LONG" else "LONG"
    try:
        mode = await verify_toobit_position_mode(client, symbol)
        contracts, available, mark = await _position(client, symbol, side)
        opposite, _, _ = await _position(client, symbol, new_side)
        if opposite != 0 or contracts <= 0 or contracts != Decimal(str(quantity)):
            return blocked("position_snapshot_mismatch")
        orders = (await client.list_open_orders(symbol=symbol))["data"]
        if not isinstance(orders, list):
            return blocked("open_orders_unverified")
        # Each existing leg must be active and cover the whole position.
        old_legs = {
            str(row.get("stopOrderType", "")).upper()
            for row in await _algo_rows(client, symbol, side)
            if str(row.get("status", "")).upper() == "ORDER_NEW"
            and Decimal(str(row.get("origQty"))) in (Decimal(0), contracts)
        }
    except (ToobitV2OrderError, ArithmeticError, ValueError, KeyError, TypeError) as exc:
        return blocked(f"exchange_read_failed:{type(exc).__name__}")

    plan = build_toobit_reverse_position_plan(
        symbol=symbol, position_side=side, contracts=contracts,
        available_contracts=available, account_position_mode=mode["mode"],
        confirmed_trend=confirmed_trend,
        closed_candle_confirmations=closed_candle_confirmations,
        trend_strength=trend_strength, market_data_fresh=market_data_fresh,
        position_snapshot_fresh=True,
        protection_verified={"STOP_LOSS", "TAKE_PROFIT"} <= old_legs,
        open_orders_count=len(orders), staged_profit_state=staged_profit_state,
        margin_preflight_passed=margin_preflight_passed,
        replacement_protection_plan_verified=_prices_bracket_mark(
            new_side, stop_price, take_profit_price, mark
        ),
        endpoint_supported_for_account_mode=True,
    )
    if mode["mode"] != "ONE_WAY":
        return blocked(f"position_mode_not_verified:{mode['reason']}")
    return plan


async def execute_reverse_position(
    *,
    ledger: SQLiteReverseExecutionLedger,
    client: Any,
    intent_id: str,
    evidence_fingerprint: str,
    symbol: str,
    position_side: str,
    quantity: Any,
    stop_price: Any,
    take_profit_price: Any,
    confirmed_trend: str,
    closed_candle_confirmations: int,
    trend_strength: Any,
    market_data_fresh: bool,
    staged_profit_state: str,
    margin_preflight_passed: bool,
    execution_approved: bool = False,
) -> dict[str, Any]:
    """Coordinator-only entry point; risk-advisor output never authorizes it.

    Position mode, quantities, open orders and existing protection are read
    fresh from Toobit here rather than accepted from the caller.
    """
    def blocked(reason: str) -> dict[str, Any]:
        return {"status": "BLOCKED", "reason": reason, "exchange_mutation_performed": False}

    if execution_approved is not True:
        return blocked("explicit_execution_approval_required")
    if not reverse_mutations_allowed():
        return blocked("reverse_safety_gates_closed")
    symbol, side = str(symbol).upper(), str(position_side).upper()
    if side not in {"LONG", "SHORT"}:
        return blocked("invalid_position_side")
    new_side = "SHORT" if side == "LONG" else "LONG"

    async with _SUBMIT_LOCK:
        existing = ledger.get(intent_id)
        if existing and existing["state"] != "INTENT_RECORDED":
            return {"status": existing["state"], "intent": existing,
                    "exchange_mutation_performed": False}
        plan = await plan_reverse_position(
            client, symbol=symbol, position_side=side, quantity=quantity,
            stop_price=stop_price, take_profit_price=take_profit_price,
            confirmed_trend=confirmed_trend,
            closed_candle_confirmations=closed_candle_confirmations,
            trend_strength=trend_strength, market_data_fresh=market_data_fresh,
            staged_profit_state=staged_profit_state,
            margin_preflight_passed=margin_preflight_passed,
        )
        if plan["status"] != "READY_FOR_SEPARATE_EXECUTION_APPROVAL":
            return blocked(plan["reason"])
        # The kill switch may have been pressed while the reads were in flight.
        if not reverse_mutations_allowed():
            return blocked("reverse_safety_gates_closed")
        contracts = Decimal(plan["quantity_contracts"])
        try:
            record = ledger.create_intent(
                intent_id=intent_id, symbol=symbol, old_side=side, new_side=new_side,
                quantity=contracts, account_mode="ONE_WAY",
                evidence_fingerprint=evidence_fingerprint,
            )
            if record["created"]:
                ledger.set_protection_plan(
                    intent_id, stop_price=stop_price, take_profit_price=take_profit_price,
                )
        except ReverseExecutionLifecycleError as exc:
            return blocked(str(exc))
        try:
            await client.reverse_position_v1(
                symbol=symbol, position_side=side,
                # Exactly the text stored on the intent.
                quantity=record["quantity"], account_position_mode="ONE_WAY",
                endpoint_supported_for_account_mode=True, planner_status=plan["status"],
                execution_approved=True, ledger=ledger, intent_id=intent_id,
            )
        except ToobitV2OrderError as exc:
            logger.critical("Reverse outcome unknown symbol=%s error=%s", symbol, type(exc).__name__)
        record = await reconcile_intent(
            ledger, client, intent_id, mutations_allowed=reverse_mutations_allowed(),
        )
    return {"status": record["state"], "intent": record, "exchange_mutation_performed": True}


async def run_reverse_recovery_cycle() -> int:
    """Reconcile every unresolved intent; no credentials are read when there are none."""
    ledger = SQLiteReverseExecutionLedger(_db_path())
    if not ledger.list_recovery_candidates(limit=1):
        return 0
    key, secret = _credentials()
    async with _SUBMIT_LOCK:
        allowed = reverse_mutations_allowed()
        client = ToobitV2OrderClient(key, secret, mutations_enabled=allowed)
        try:
            candidates = ledger.list_recovery_candidates()
            for record in candidates:
                try:
                    await reconcile_intent(
                        ledger, client, record["intent_id"], mutations_allowed=allowed,
                    )
                except Exception as exc:
                    logger.error("Reverse recovery failed symbol=%s error=%s",
                                 record["symbol"], type(exc).__name__)
        finally:
            await client.aclose()
    return len(candidates)


async def reverse_recovery_background_worker() -> None:
    """Runs immediately at startup (restart recovery), then as the reconciler."""
    while True:
        try:
            await run_reverse_recovery_cycle()
        except Exception as exc:
            logger.warning("Reverse recovery cycle unavailable error=%s", type(exc).__name__)
        await asyncio.sleep(WORKER_INTERVAL_SECONDS)
