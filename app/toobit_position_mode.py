"""Fail-closed inference of Toobit futures account position mode."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

_MODE_FIELDS = (
    "positionMode", "position_mode", "positionSideMode", "position_side_mode",
    "positionType", "position_type", "dualSidePosition", "dual_side_position",
    "hedgeMode", "hedge_mode", "isHedgeMode", "is_hedge_mode",
)
_BOOLEAN_HEDGE_FIELDS = {
    "dualSidePosition", "dual_side_position", "hedgeMode", "hedge_mode",
    "isHedgeMode", "is_hedge_mode",
}
_ONE_WAY_VALUES = {"ONEWAY", "ONE_WAY", "SINGLE", "SINGLE_SIDE", "SINGLE_POSITION"}
_HEDGE_VALUES = {"HEDGE", "HEDGE_MODE", "DUAL", "DUAL_SIDE", "DUAL_SIDE_POSITION", "BOTH_SIDES"}
# Toobit error codes -3152/-3153 distinguish SEPARATE and WHOLE position modes;
# these are not documented equivalents of One-Way and Hedge, so do not map them.


def _mode_from_field(key: str, value: Any) -> str | None:
    if key in _BOOLEAN_HEDGE_FIELDS and isinstance(value, bool):
        return "HEDGE" if value else "ONE_WAY"
    if not isinstance(value, str):
        return None
    normalized = value.strip().upper().replace("-", "_").replace(" ", "_")
    compact = normalized.replace("_", "")
    if normalized in _ONE_WAY_VALUES or compact in {"ONEWAY", "SINGLE", "SINGLEPOSITION"}:
        return "ONE_WAY"
    if normalized in _HEDGE_VALUES or compact in {"HEDGE", "DUAL", "DUALSIDE", "BOTH"}:
        return "HEDGE"
    return None


def assess_toobit_position_mode(
    account_leverage_payload: Any,
    position_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Use only explicit mode fields or simultaneous opposite-side live positions.

    CROSS/ISOLATED margin type, leverage, and a single LONG/SHORT position do
    not establish One-Way vs Hedge. Missing or conflicting evidence stays UNKNOWN.
    """
    if isinstance(account_leverage_payload, Mapping):
        rows = account_leverage_payload.get("data", account_leverage_payload.get("result"))
    else:
        rows = account_leverage_payload
    if not isinstance(rows, list):
        rows = []

    explicit_modes: set[str] = set()
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        for key in _MODE_FIELDS:
            if key in row:
                mode = _mode_from_field(key, row.get(key))
                if mode:
                    explicit_modes.add(mode)

    if len(explicit_modes) == 1:
        mode = next(iter(explicit_modes))
        return {
            "status": "CONFIRMED",
            "mode": mode,
            "source": "TOOBIT_ACCOUNT_LEVERAGE_EXPLICIT_MODE_FIELD",
            "reason": "explicit_position_mode_field",
        }
    if len(explicit_modes) > 1:
        return {
            "status": "UNKNOWN",
            "mode": "UNKNOWN",
            "source": "CONFLICTING_TOOBIT_MODE_FIELDS",
            "reason": "conflicting_explicit_position_mode_fields",
        }

    sides_by_symbol: dict[str, set[str]] = defaultdict(set)
    for row in position_rows or []:
        if not isinstance(row, Mapping):
            continue
        symbol = str(row.get("symbol") or "").strip().upper()
        side = str(row.get("side") or "").strip().upper()
        if symbol and side in {"LONG", "SHORT"}:
            sides_by_symbol[symbol].add(side)
    if any(sides == {"LONG", "SHORT"} for sides in sides_by_symbol.values()):
        return {
            "status": "CONFIRMED",
            "mode": "HEDGE",
            "source": "SIMULTANEOUS_LONG_SHORT_POSITIONS",
            "reason": "same_symbol_has_both_open_position_sides",
        }
    return {
        "status": "UNKNOWN",
        "mode": "UNKNOWN",
        "source": "TOOBIT_API_DOES_NOT_EXPOSE_EXPLICIT_MODE",
        "reason": "margin_type_and_single_side_positions_are_not_position_mode",
    }


async def verify_toobit_position_mode(client: Any, symbol: str) -> dict[str, Any]:
    """Authoritative per-symbol mode from fresh signed reads; else UNKNOWN.

    Requires exactly one accountLeverage row for the symbol carrying an explicit
    mode field. Toobit's published response has none today, so this stays
    UNKNOWN until the exchange exposes one.
    """
    def unknown(reason: str) -> dict[str, Any]:
        return {"status": "UNKNOWN", "mode": "UNKNOWN",
                "source": "TOOBIT_SIGNED_READ", "reason": reason}

    target = str(symbol or "").strip().upper()
    try:
        rows = await client.get_account_leverage()
        positions = []
        for side in ("LONG", "SHORT"):
            payload = await client.get_positions(symbol=target, side=side)
            for row in payload["data"]:
                if Decimal(str(row.get("position"))) > 0:
                    positions.append(row)
    except Exception as exc:
        return unknown(f"position_mode_read_failed:{type(exc).__name__}")
    matching = [
        row for row in rows
        if str(row.get("symbolId") or "").strip().upper() == target
    ]
    if len(matching) != 1:
        return unknown("symbol_position_mode_row_missing_or_ambiguous")
    result = assess_toobit_position_mode(matching, positions)
    if result["mode"] == "ONE_WAY" and {
        str(row.get("side", "")).upper() for row in positions
    } >= {"LONG", "SHORT"}:
        return unknown("one_way_field_conflicts_with_open_positions")
    return result
