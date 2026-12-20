"""Rank strategy candidates by confirmation quality and Toobit executability.

This module never contacts the exchange and never changes risk policy. A candidate
is executable only when the authenticated live preflight has already produced a
PREPARED result within the configured account and contract limits.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Mapping


def _decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return result if result.is_finite() else None


def live_preflight_is_executable(preflight: Mapping[str, Any]) -> bool:
    """Require a complete, risk-compliant read-only sizing result."""
    if not isinstance(preflight, Mapping):
        return False
    if preflight.get("status") != "PREPARED" or preflight.get("live_order_submitted") is not False:
        return False
    numeric_fields = (
        "quantity_contracts", "equity_usdt", "available_margin_usdt",
        "configured_symbol_leverage", "daily_pnl_usdt", "risk_amount_usdt",
        "existing_open_risk_usdt", "notional_usdt", "required_margin_at_3x_usdt",
    )
    values = {name: _decimal(preflight.get(name)) for name in numeric_fields}
    if any(value is None for value in values.values()):
        return False
    if any(values[name] <= 0 for name in ("quantity_contracts", "equity_usdt", "available_margin_usdt")):
        return False
    limits = preflight.get("risk_limits")
    if not isinstance(limits, Mapping):
        return False
    per_trade_pct = _decimal(limits.get("per_trade_pct"))
    portfolio_pct = _decimal(limits.get("portfolio_open_risk_pct"))
    daily_loss_pct = _decimal(limits.get("daily_loss_pct"))
    max_leverage = _decimal(limits.get("max_leverage"))
    max_notional_pct = _decimal(limits.get("max_single_notional_pct"))
    if any(x is None or x <= 0 for x in (per_trade_pct, portfolio_pct, daily_loss_pct, max_leverage, max_notional_pct)):
        return False
    equity = values["equity_usdt"]
    risk = values["risk_amount_usdt"]
    existing_risk = values["existing_open_risk_usdt"]
    notional = values["notional_usdt"]
    margin = values["required_margin_at_3x_usdt"]
    available = values["available_margin_usdt"]
    leverage = values["configured_symbol_leverage"]
    daily_pnl = values["daily_pnl_usdt"]
    return (
        risk <= equity * per_trade_pct / Decimal("100")
        and existing_risk + risk <= equity * portfolio_pct / Decimal("100")
        and daily_pnl > -(equity * daily_loss_pct / Decimal("100"))
        and notional <= equity * max_notional_pct / Decimal("100")
        and margin <= available
        and leverage <= max_leverage
    )


def candidate_quality_score(candidate: Mapping[str, Any]) -> Decimal:
    """Deterministic score from independent strategy confirmations, not leverage."""
    gate = candidate.get("gate")
    context = candidate.get("market_context")
    signal = candidate.get("signal")
    if not isinstance(gate, Mapping) or not isinstance(context, Mapping) or not isinstance(signal, Mapping):
        return Decimal("-Infinity")
    if gate.get("eligible") is not True:
        return Decimal("-Infinity")
    side = str(signal.get("side") or "").upper()
    if side not in {"LONG", "SHORT"}:
        return Decimal("-Infinity")
    direction = Decimal("1") if side == "LONG" else Decimal("-1")
    score = _decimal(gate.get("score"))
    book = _decimal(context.get("orderbook_imbalance"))
    entry = _decimal(signal.get("entry_price"))
    atr = _decimal(signal.get("atr"))
    if score is None or book is None or entry is None or atr is None or entry <= 0 or atr <= 0:
        return Decimal("-Infinity")

    result = score * Decimal("100")
    directional_book = book * direction
    if directional_book >= Decimal("0.12"):
        result += Decimal("20")
    if gate.get("trade_flow_signal") == "CONFIRMS":
        result += Decimal("15")
    if gate.get("oi_signal") == "POSITION_BUILDUP_CONFIRMS":
        result += Decimal("10")
    if gate.get("news_blocked") is True:
        return Decimal("-Infinity")

    # Prefer a tighter ATR stop relative to price when confirmation is equal.
    volatility_pct = atr / entry
    result -= min(volatility_pct * Decimal("100"), Decimal("10"))
    return result


def rank_live_candidates(candidates: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Sort eligible candidates by quality, with symbol as a stable tie-breaker."""
    valid = [
        candidate for candidate in candidates
        if isinstance(candidate, Mapping)
        and candidate_quality_score(candidate).is_finite()
    ]
    return sorted(
        valid,
        key=lambda candidate: (
            -candidate_quality_score(candidate),
            str((candidate.get("signal") or {}).get("symbol") or ""),
        ),
    )
