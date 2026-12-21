"""Verified account-wide live risk inputs derived from fresh Toobit snapshots.

This module is pure: it never performs network I/O or exchange mutations.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Sequence

from app.position_sync import FuturesPosition
from app.toobit_contracts_readonly import parse_contract_spec, ContractSpecError
from app.toobit_tpsl_lifecycle import (
    ProtectionVerificationError,
    verify_effective_stop_loss,
)


class LiveRiskSnapshotError(ValueError):
    """The exchange snapshots cannot prove the account's current risk."""


def _decimal(value: Any, field: str, *, signed: bool = False) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise LiveRiskSnapshotError(f"invalid_{field}")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise LiveRiskSnapshotError(f"invalid_{field}") from None
    if not result.is_finite() or (not signed and result < 0):
        raise LiveRiskSnapshotError(f"invalid_{field}")
    return result


def _rows(payload: Any, field: str) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, Mapping) and isinstance(payload.get("data"), list):
        rows = payload["data"]
    else:
        raise LiveRiskSnapshotError(f"invalid_{field}_response")
    if any(not isinstance(row, dict) for row in rows):
        raise LiveRiskSnapshotError(f"invalid_{field}_row")
    return rows


def calculate_verified_open_risk(
    *,
    positions: Sequence[FuturesPosition],
    open_tpsl_payload: Mapping[str, Any],
    exchange_info: Any,
) -> Decimal:
    """Sum stop-distance risk only when every open position has one verified full stop."""
    if not isinstance(open_tpsl_payload, Mapping) or open_tpsl_payload.get("code") not in (
        None, 0, "0", "SUCCESS", 200, "200"
    ):
        raise LiveRiskSnapshotError("open_tpsl_snapshot_unverified")
    order_rows = _rows(open_tpsl_payload, "open_tpsl")
    total = Decimal("0")
    seen: set[tuple[str, str]] = set()
    for position in positions:
        identity = (position.symbol, position.side)
        if identity in seen:
            raise LiveRiskSnapshotError("duplicate_open_position")
        seen.add(identity)
        if position.available_contracts != position.contracts:
            raise LiveRiskSnapshotError("open_position_not_fully_available")
        try:
            spec = parse_contract_spec(exchange_info, position.symbol)
            multiplier = _decimal(spec.get("contract_multiplier"), "contract_multiplier")
        except (ContractSpecError, ValueError, TypeError, KeyError):
            raise LiveRiskSnapshotError("open_position_contract_spec_unverified") from None
        if spec.get("can_close") is not True:
            raise LiveRiskSnapshotError("open_position_close_not_allowed")
        if multiplier <= 0:
            raise LiveRiskSnapshotError("invalid_open_position_contract_multiplier")
        close_side = "SELL" if position.side == "LONG" else "BUY"
        candidates = [
            row for row in order_rows
            if str(row.get("status", "")).upper() == "ORDER_NEW"
            and str(row.get("stopOrderType", "")).upper() == "STOP_LOSS"
            and str(row.get("symbol", "")).upper() == position.symbol
            and str(row.get("positionSide", "")).upper() == position.side
            and str(row.get("side", "")).upper() == close_side
        ]
        if len(candidates) != 1:
            raise LiveRiskSnapshotError("open_position_stop_missing_or_ambiguous")
        stop = candidates[0]
        try:
            verified = verify_effective_stop_loss(
                open_tpsl_payload,
                symbol=position.symbol,
                position_side=position.side,
                close_side=close_side,
                quantity=position.contracts,
                stop_price=stop.get("stopPrice"),
                trigger_by=str(stop.get("triggerBy") or "CONTRACT_PRICE"),
                available_quantity=position.available_contracts,
            )
        except ProtectionVerificationError as exc:
            raise LiveRiskSnapshotError(f"open_position_stop_unverified:{str(exc)[:80]}") from None
        if verified.get("verified") != "true":
            raise LiveRiskSnapshotError("open_position_stop_unverified")
        stop_price = _decimal(verified.get("stop_price"), "verified_stop_price")
        if position.side == "LONG" and stop_price >= position.mark_price:
            raise LiveRiskSnapshotError("long_position_stop_not_below_mark")
        if position.side == "SHORT" and stop_price <= position.mark_price:
            raise LiveRiskSnapshotError("short_position_stop_not_above_mark")
        total += position.contracts * multiplier * abs(position.mark_price - stop_price)
    return total


def require_no_open_regular_orders(open_orders_payload: Any) -> None:
    """Reject new entries while any account-wide regular order can still fill."""
    rows = _rows(open_orders_payload, "open_orders")
    if rows:
        raise LiveRiskSnapshotError("account_has_open_regular_orders")


def calculate_daily_realized_pnl(history_payload: Any, *, maximum_rows: int = 1000) -> Decimal:
    """Sum Toobit's closed-position realizedPnL for the requested UTC-day window."""
    rows = _rows(history_payload, "history_positions")
    if len(rows) >= maximum_rows:
        raise LiveRiskSnapshotError("daily_history_may_be_truncated")
    total = Decimal("0")
    for row in rows:
        if str(row.get("status", "")).upper() != "CLOSED":
            continue
        total += _decimal(row.get("realizedPnL", "0"), "daily_realized_pnl", signed=True)
    return total


def validate_existing_position_leverage(
    positions: Sequence[FuturesPosition], *, maximum_leverage: Decimal | None = None
) -> None:
    """Validate exchange-reported leverage; apply a cap only when explicitly supplied.

    A global application default is not an exchange contract limit. Live callers
    should use the current accountLeverage setting for the candidate symbol in
    RiskPolicy, while existing positions retain their owner-selected settings.
    """
    for position in positions:
        leverage = _decimal(position.leverage, "position_leverage")
        if leverage <= 0:
            raise LiveRiskSnapshotError("invalid_existing_position_leverage")
        if maximum_leverage is not None and leverage > maximum_leverage:
            raise LiveRiskSnapshotError("existing_position_leverage_limit_exceeded")
