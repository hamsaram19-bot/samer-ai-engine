"""Rank strategy candidates by confirmation quality and Toobit executability.

This module never contacts the exchange and never changes risk policy. A candidate
is executable only when the authenticated live preflight has already produced a
PREPARED result that meets Toobit contract filters and available-margin requirements.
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
    """Accept Toobit minimum sizing when the exchange reports sufficient margin."""
    if not isinstance(preflight, Mapping):
        return False
    if preflight.get("status") != "PREPARED" or preflight.get("live_order_submitted") is not False:
        return False
    names = (
        "quantity_contracts", "equity_usdt", "available_margin_usdt",
        "configured_symbol_leverage", "notional_usdt",
        "required_margin_at_configured_leverage_usdt",
    )
    values = {name: _decimal(preflight.get(name)) for name in names}
    if any(value is None for value in values.values()):
        return False
    if any(values[name] <= 0 for name in names):
        return False
    return values["required_margin_at_configured_leverage_usdt"] <= values["available_margin_usdt"]

def candidate_quality_score(candidate: Mapping[str, Any]) -> Decimal:
    """Rank eligible candidates using independent, directional market evidence.

    This is ranking only: it never changes the confirmation gate, exchange
    minimums, net-RR floor, margin checks, or risk limits.
    """
    gate = candidate.get("gate")
    context = candidate.get("market_context")
    signal = candidate.get("signal")
    if not isinstance(gate, Mapping) or not isinstance(context, Mapping) or not isinstance(signal, Mapping):
        return Decimal("-Infinity")
    if gate.get("eligible") is not True or gate.get("news_blocked") is True:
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
    objective = signal.get("trade_objective")
    if isinstance(objective, Mapping):
        objective_score = _decimal(objective.get("directional_score"))
        objective_move = _decimal(objective.get("expected_move_atr"))
        if (
            objective.get("status") == "15M_EDGE_PRESENT"
            and objective.get("horizon_minutes") == 15
            and objective.get("side") == side
            and objective_score is not None
            and Decimal("0") <= objective_score <= Decimal("1")
            and objective_move is not None
            and Decimal("0.30") <= objective_move <= Decimal("0.75")
        ):
            # Make the actual 15m objective a first-class ranking dimension.
            # This is a relative ranking bonus, not a probability or hard gate.
            result += objective_score * Decimal("25")
            result += (objective_move - Decimal("0.30")) / Decimal("0.45") * Decimal("5")
    directional_book = book * direction
    # Reward stronger directional depth rather than treating every value above
    # the gate threshold as identical.
    result += max(Decimal("-20"), min(Decimal("25"), directional_book * Decimal("100")))
    if gate.get("trade_flow_signal") == "CONFIRMS":
        result += Decimal("18")
    elif gate.get("trade_flow_signal") == "OPPOSES":
        result -= Decimal("12")
    if gate.get("oi_signal") == "POSITION_BUILDUP_CONFIRMS":
        result += Decimal("12")
    elif gate.get("oi_signal") == "POSITION_BUILDUP_OPPOSES":
        result -= Decimal("8")
    # market_confirmation_decision emits the explicit 15M_* labels.
    # Keep these distinct from the latest-sample POSITION_BUILDUP_* labels.
    if gate.get("oi_15m_signal") == "15M_BUILDUP_CONFIRMS":
        result += Decimal("14")
    elif gate.get("oi_15m_signal") == "15M_BUILDUP_OPPOSES":
        result -= Decimal("9")

    flow = _decimal(context.get("trade_flow_imbalance"))
    if flow is not None:
        result += max(Decimal("-12"), min(Decimal("12"), flow * direction * Decimal("30")))
    funding = _decimal(context.get("funding_rate"))
    if funding is not None:
        # Positive funding is adverse to LONG; negative funding is adverse to SHORT.
        adverse_funding = funding * direction
        result -= min(Decimal("8"), max(Decimal("-4"), adverse_funding * Decimal("10000")))
    long_account = _decimal(context.get("long_account"))
    if long_account is not None and Decimal("0") <= long_account <= Decimal("1"):
        directional_crowding = long_account if side == "LONG" else Decimal("1") - long_account
        result -= max(Decimal("0"), directional_crowding - Decimal("0.65")) * Decimal("20")

    flow_age = _decimal(context.get("trade_flow_age_ms"))
    if flow_age is not None and flow_age > Decimal("5000"):
        result -= min(Decimal("8"), (flow_age - Decimal("5000")) / Decimal("5000") * Decimal("4"))

    # Prefer a tighter ATR stop relative to price when confirmation is equal.
    volatility_pct = atr / entry
    result -= min(volatility_pct * Decimal("100"), Decimal("10"))
    return result


def _normalize_position_symbol(value: Any) -> str:
    symbol = str(value or "").strip().upper()
    if symbol.startswith("TBV_"):
        symbol = symbol[4:]
    if symbol.endswith("USDT") and "-SWAP-" not in symbol:
        symbol = f"{symbol[:-4]}-SWAP-USDT"
    return symbol


def exclude_candidates_with_open_positions(
    candidates: list[Mapping[str, Any]], positions: list[Any]
) -> list[Mapping[str, Any]]:
    """Exclude only candidates whose exact symbol and position side are already open.

    This is a read-only pre-selection filter. The final exchange submission route
    still performs its own fresh duplicate-position check before any order write.
    """
    occupied: set[tuple[str, str]] = set()
    for position in positions:
        if isinstance(position, Mapping):
            symbol = position.get("symbol")
            side = position.get("side")
            contracts = position.get("contracts")
        else:
            symbol = getattr(position, "symbol", None)
            side = getattr(position, "side", None)
            contracts = getattr(position, "contracts", None)
        quantity = _decimal(contracts)
        normalized_symbol = _normalize_position_symbol(symbol)
        normalized_side = str(side or "").strip().upper()
        if normalized_symbol and normalized_side in {"LONG", "SHORT"} and quantity is not None and quantity > 0:
            occupied.add((normalized_symbol, normalized_side))

    return [
        candidate for candidate in candidates
        if isinstance(candidate, Mapping)
        and isinstance(candidate.get("signal"), Mapping)
        and (
            _normalize_position_symbol(candidate["signal"].get("symbol")),
            str(candidate["signal"].get("side") or "").strip().upper(),
        ) not in occupied
    ]


def candidate_symbol_is_selected(symbol: Any, selected_symbols: Any) -> bool:
    """Match normalized symbols approved by preflight (legacy single-symbol or set)."""
    if isinstance(selected_symbols, str):
        selected = {_normalize_position_symbol(selected_symbols)}
    elif isinstance(selected_symbols, (set, frozenset, list, tuple)):
        selected = {_normalize_position_symbol(item) for item in selected_symbols if isinstance(item, str)}
    else:
        return False
    normalized = _normalize_position_symbol(symbol)
    return bool(normalized) and normalized in selected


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
