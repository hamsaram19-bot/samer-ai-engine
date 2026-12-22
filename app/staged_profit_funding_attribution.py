"""Strict attribution of symbol-level Toobit funding flows to one side."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Mapping


class FundingAttributionError(ValueError):
    """Funding cash flow cannot be attributed to exactly one position side."""


def _amount(value: Any, field: str, *, allow_zero: bool = True) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise FundingAttributionError(f"invalid_{field}")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise FundingAttributionError(f"invalid_{field}") from None
    if not result.is_finite() or result < 0 or (not allow_zero and result == 0):
        raise FundingAttributionError(f"invalid_{field}")
    return result


def _signed(value: Any, field: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise FundingAttributionError(f"invalid_{field}")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise FundingAttributionError(f"invalid_{field}") from None
    if not result.is_finite():
        raise FundingAttributionError(f"invalid_{field}")
    return result


def attribute_symbol_funding_to_position(
    *,
    symbol: str,
    position_side: str,
    start_time_ms: int,
    end_time_ms: int,
    pre_entry_target_contracts: Any,
    pre_entry_opposite_contracts: Any,
    current_target_contracts: Any,
    current_opposite_contracts: Any,
    trades: Iterable[Mapping[str, Any]],
    funding_flows: Iterable[Mapping[str, Any]],
    trade_history_complete: bool,
    funding_history_complete: bool,
    trade_flow_ambiguity_window_ms: int = 60_000,
) -> dict[str, Any]:
    """Attribute FUNDING_SETTLEMENT changes only when one side was open.

    Toobit funding balance-flow rows are symbol-level and have no side field.
    We reconstruct both LONG and SHORT contract balances from complete trade
    history. If both or neither side is open at a funding event, or a trade
    occurs near the event timestamp, attribution fails closed.
    """
    normalized_symbol = str(symbol or "").strip().upper()
    target_side = str(position_side or "").strip().upper()
    if not normalized_symbol or target_side not in {"LONG", "SHORT"}:
        raise FundingAttributionError("invalid_funding_position_identity")
    if trade_history_complete is not True or funding_history_complete is not True:
        raise FundingAttributionError("funding_or_trade_history_incomplete")
    if (
        isinstance(start_time_ms, bool) or isinstance(end_time_ms, bool)
        or not isinstance(start_time_ms, int) or not isinstance(end_time_ms, int)
        or start_time_ms <= 0 or end_time_ms < start_time_ms
    ):
        raise FundingAttributionError("invalid_funding_history_window")
    if (
        isinstance(trade_flow_ambiguity_window_ms, bool)
        or not isinstance(trade_flow_ambiguity_window_ms, int)
        or trade_flow_ambiguity_window_ms < 0
    ):
        raise FundingAttributionError("invalid_trade_funding_ambiguity_window")

    opposite_side = "SHORT" if target_side == "LONG" else "LONG"
    balances = {
        target_side: _amount(pre_entry_target_contracts, "pre_entry_target_contracts"),
        opposite_side: _amount(pre_entry_opposite_contracts, "pre_entry_opposite_contracts"),
    }
    expected_current = {
        target_side: _amount(current_target_contracts, "current_target_contracts"),
        opposite_side: _amount(current_opposite_contracts, "current_opposite_contracts"),
    }
    if balances[target_side] != 0:
        raise FundingAttributionError("target_position_not_flat_at_entry_snapshot")

    normalized_trades: list[dict[str, Any]] = []
    seen_trade_ids: dict[str, dict[str, Any]] = {}
    for raw in trades:
        if not isinstance(raw, Mapping):
            raise FundingAttributionError("invalid_trade_record")
        if str(raw.get("symbol") or "").strip().upper() != normalized_symbol:
            raise FundingAttributionError("trade_symbol_mismatch")
        side = str(raw.get("side") or "").strip().upper()
        mapping = {
            "BUY_OPEN": ( "LONG", True),
            "SELL_CLOSE": ("LONG", False),
            "SELL_OPEN": ("SHORT", True),
            "BUY_CLOSE": ("SHORT", False),
        }
        if side not in mapping:
            raise FundingAttributionError("unsupported_trade_side")
        trade_side, is_open = mapping[side]
        trade_id = str(raw.get("id") or "").strip()
        if not trade_id.isdigit() or int(trade_id) <= 0:
            raise FundingAttributionError("trade_id_missing_or_invalid")
        try:
            timestamp = int(str(raw.get("time")))
        except (TypeError, ValueError):
            raise FundingAttributionError("invalid_trade_timestamp") from None
        if timestamp < start_time_ms or timestamp > end_time_ms:
            raise FundingAttributionError("trade_outside_funding_window")
        qty = _amount(raw.get("qty"), "trade_quantity", allow_zero=False)
        item = {"id": trade_id, "time": timestamp, "side": trade_side,
                "is_open": is_open, "qty": qty}
        previous = seen_trade_ids.get(trade_id)
        if previous is not None and previous != item:
            raise FundingAttributionError("conflicting_duplicate_trade")
        if previous is None:
            seen_trade_ids[trade_id] = item
            normalized_trades.append(item)
    # Toobit trade IDs are numeric; same-millisecond fills must be
    # replayed in exchange order rather than lexicographic string order.
    normalized_trades.sort(key=lambda item: (item["time"], int(item["id"])))

    funding_events: list[dict[str, Any]] = []
    seen_flow_ids: dict[str, dict[str, Any]] = {}
    for raw in funding_flows:
        if not isinstance(raw, Mapping):
            raise FundingAttributionError("invalid_funding_flow_record")
        if str(raw.get("flowType") or "").strip().upper() != "FUNDING_SETTLEMENT":
            continue
        flow_symbol = str(raw.get("symbol") or raw.get("symbolId") or "").strip().upper()
        if flow_symbol not in {normalized_symbol, normalized_symbol.replace("-SWAP-", "")}:
            raise FundingAttributionError("funding_flow_symbol_mismatch")
        if str(raw.get("coin") or "").strip().upper() != "USDT":
            raise FundingAttributionError("unsupported_funding_asset")
        flow_id = str(raw.get("id") or "").strip()
        if not flow_id.isdigit() or int(flow_id) <= 0:
            raise FundingAttributionError("funding_flow_id_missing_or_invalid")
        try:
            timestamp = int(str(raw.get("created")))
        except (TypeError, ValueError):
            raise FundingAttributionError("invalid_funding_flow_timestamp") from None
        if timestamp < start_time_ms or timestamp > end_time_ms:
            raise FundingAttributionError("funding_flow_outside_requested_window")
        change = _signed(raw.get("change"), "funding_flow_change")
        item = {"id": flow_id, "time": timestamp, "change": change}
        previous = seen_flow_ids.get(flow_id)
        if previous is not None and previous != item:
            raise FundingAttributionError("conflicting_duplicate_funding_flow")
        if previous is None:
            seen_flow_ids[flow_id] = item
            funding_events.append(item)
    funding_events.sort(key=lambda item: (item["time"], int(item["id"])))

    total = Decimal("0")
    trade_index = 0
    for event in funding_events:
        event_time = event["time"]
        if any(
            abs(trade["time"] - event_time) <= trade_flow_ambiguity_window_ms
            for trade in normalized_trades
        ):
            raise FundingAttributionError("trade_near_funding_settlement_time")
        while trade_index < len(normalized_trades) and normalized_trades[trade_index]["time"] < event_time:
            trade = normalized_trades[trade_index]
            side = trade["side"]
            if trade["is_open"]:
                balances[side] += trade["qty"]
            else:
                if balances[side] < trade["qty"]:
                    raise FundingAttributionError("close_fill_exceeds_reconstructed_position")
                balances[side] -= trade["qty"]
            trade_index += 1

        active_sides = [side for side, qty in balances.items() if qty > 0]
        if len(active_sides) != 1:
            raise FundingAttributionError("funding_flow_has_ambiguous_position_side")
        if active_sides[0] == target_side:
            total += event["change"]

    while trade_index < len(normalized_trades):
        trade = normalized_trades[trade_index]
        side = trade["side"]
        if trade["is_open"]:
            balances[side] += trade["qty"]
        else:
            if balances[side] < trade["qty"]:
                raise FundingAttributionError("close_fill_exceeds_reconstructed_position")
            balances[side] -= trade["qty"]
        trade_index += 1

    if balances != expected_current:
        raise FundingAttributionError("reconstructed_position_balances_do_not_match_exchange")

    return {
        "verified": True,
        "symbol": normalized_symbol,
        "position_side": target_side,
        "funding_cashflow_usdt": str(total),
        "funding_flow_count": len(funding_events),
        "current_target_contracts": str(balances[target_side]),
        "current_opposite_contracts": str(balances[opposite_side]),
    }
