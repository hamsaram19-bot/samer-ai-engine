"""Single source of truth for OOS-qualified Futures exit geometries.

The same objective horizon, ATR basis, stop distance and target projection are
used by forward Shadow and the live Toobit preflight. This module has no
exchange client, account access or order mutation capability.
"""
from __future__ import annotations

import math
from typing import Any

SUPPORTED_EXIT_HORIZONS = frozenset({15, 60, 240})
MAX_TARGET_MULTIPLIER = 6.0

# Empty until the no-time-exit OOS rerun qualifies a geometry against live behavior.
LIVE_EXIT_GEOMETRY_ELIGIBLE: frozenset[tuple[str, str]] = frozenset({\n    ("CATI-SWAP-USDT", "TREND_FOLLOWING"),\n    ("ETH-SWAP-USDT", "TREND_FOLLOWING"),\n    ("NEAR-SWAP-USDT", "TREND_FOLLOWING"),\n})

# Only current no-time-exit OOS geometries with verified funding, zero unresolved
# OOS positions, minimum net RR >= 2, and >=3/5 positive folds are promoted to live.
EXIT_GEOMETRY_CANDIDATES: dict[str, tuple[dict[str, Any], ...]] = {
    "BTC-SWAP-USDT": (),
    "ETH-SWAP-USDT": (
        {
            "strategy_id": "TREND_FOLLOWING",
            "stop_atr": 0.5,
            "target_multiplier": 3.5,
            "target_horizon_minutes": 60,
            "max_holding_candles": None,
        },
    ),
    "SOL-SWAP-USDT": (),
    "DOGE-SWAP-USDT": (),
    "CATI-SWAP-USDT": (
        {
            "strategy_id": "TREND_FOLLOWING",
            "stop_atr": 0.5,
            "target_multiplier": 4.0,
            "target_horizon_minutes": 15,
            "max_holding_candles": None,
        },
    ),
    "ADA-SWAP-USDT": (),
    "GWEI-SWAP-USDT": (),
    "NEAR-SWAP-USDT": (
        {
            "strategy_id": "TREND_FOLLOWING",
            "stop_atr": 1.0,
            "target_multiplier": 6.0,
            "target_horizon_minutes": 15,
            "max_holding_candles": None,
        },
    ),
}


def resolve_strategy_exit_geometry(
    symbol: str, strategy_id: str, *, require_live_eligible: bool = True,
) -> dict[str, Any] | None:
    """Return the exact geometry; live callers require explicit current OOS promotion."""
    canonical = str(symbol or "").strip().upper()
    strategy = str(strategy_id or "").strip().upper()
    if canonical not in EXIT_GEOMETRY_CANDIDATES:
        return None
    if require_live_eligible and (canonical, strategy) not in LIVE_EXIT_GEOMETRY_ELIGIBLE:
        return None
    matches = [
        item for item in EXIT_GEOMETRY_CANDIDATES[canonical]
        if str(item.get("strategy_id") or "").upper() == strategy
    ]
    if len(matches) > 1:
        raise ValueError("ambiguous_strategy_exit_geometry")
    if not matches:
        return None
    geometry = dict(matches[0])
    horizon = int(geometry.get("target_horizon_minutes", 0))
    stop_atr = float(geometry.get("stop_atr", 0))
    target_multiplier = float(geometry.get("target_multiplier", 0))
    raw_max_hold = geometry.get("max_holding_candles")
    max_hold = None if raw_max_hold is None else int(raw_max_hold)
    if (
        horizon not in SUPPORTED_EXIT_HORIZONS
        or not math.isfinite(stop_atr) or not 0.1 <= stop_atr <= 5.0
        or not math.isfinite(target_multiplier) or not 0.1 <= target_multiplier <= MAX_TARGET_MULTIPLIER
        or (max_hold is not None and not 1 <= max_hold <= 200)
    ):
        raise ValueError("invalid_strategy_exit_geometry")
    geometry["geometry_id"] = (
        f"{canonical}|{strategy}|{horizon}|{stop_atr:g}|"
        f"{target_multiplier:g}|{'NO_TIME_EXIT' if max_hold is None else max_hold}|OOS_V2"
    )
    return geometry


def validate_signal_exit_geometry(
    symbol: str, strategy_id: str, supplied: Any, *, require_live_eligible: bool = True,
) -> dict[str, Any]:
    """Fail closed unless the signal carries the exact registered geometry."""
    expected = resolve_strategy_exit_geometry(
        symbol, strategy_id, require_live_eligible=require_live_eligible,
    )
    if expected is None:
        raise ValueError("strategy_exit_geometry_not_oos_qualified")
    if not isinstance(supplied, dict):
        raise ValueError("strategy_exit_geometry_required")
    for key in (
        "strategy_id", "stop_atr", "target_multiplier",
        "target_horizon_minutes", "max_holding_candles", "geometry_id",
    ):
        if supplied.get(key) != expected.get(key):
            raise ValueError("strategy_exit_geometry_mismatch")
    return expected


def build_strategy_exit_prices(
    *, side: str, entry_price: Any, objective: dict[str, Any],
    geometry: dict[str, Any], fallback_atr: Any | None = None,
) -> dict[str, Any]:
    """Build stop/target using the exact same ATR and target projection as Shadow."""
    normalized_side = str(side or "").strip().upper()
    if normalized_side not in {"LONG", "SHORT"}:
        raise ValueError("invalid_exit_geometry_side")
    try:
        entry = float(entry_price)
        objective_target = float(objective["target_price"])
        objective_atr = float(
            objective.get("atr_horizon")
            or objective.get("atr_15m")
            or fallback_atr
        )
        stop_atr = float(geometry["stop_atr"])
        target_multiplier = float(geometry["target_multiplier"])
        horizon = int(geometry["target_horizon_minutes"])
    except (KeyError, TypeError, ValueError, OverflowError):
        raise ValueError("invalid_strategy_exit_geometry_inputs") from None
    if not all(math.isfinite(value) for value in (entry, objective_target, objective_atr, stop_atr, target_multiplier)):
        raise ValueError("non_finite_strategy_exit_geometry")
    if min(entry, objective_atr, stop_atr, target_multiplier) <= 0:
        raise ValueError("non_positive_strategy_exit_geometry")
    if horizon not in SUPPORTED_EXIT_HORIZONS:
        raise ValueError("unsupported_strategy_exit_horizon")
    expected_status = "15M_EDGE_PRESENT" if horizon == 15 else "MULTI_HORIZON_EDGE_PRESENT"
    if objective.get("status") != expected_status or int(objective.get("horizon_minutes", horizon)) != horizon:
        raise ValueError("strategy_exit_objective_horizon_mismatch")
    objective_side = str(objective.get("side") or normalized_side).upper()
    if objective_side != normalized_side:
        raise ValueError("strategy_exit_objective_side_mismatch")
    direction = 1.0 if normalized_side == "LONG" else -1.0
    base_move = objective_target - entry
    if direction * base_move <= 0:
        raise ValueError("strategy_exit_objective_target_wrong_side")
    stop_distance = max(objective_atr * stop_atr, entry * 0.001)
    stop = entry - direction * stop_distance
    target = entry + base_move * target_multiplier
    if not math.isfinite(stop) or not math.isfinite(target) or stop <= 0 or target <= 0:
        raise ValueError("invalid_strategy_exit_prices")
    if direction * (entry - stop) <= 0 or direction * (target - entry) <= 0:
        raise ValueError("invalid_strategy_exit_protective_geometry")
    return {
        "stop_loss": stop,
        "take_profit": target,
        "objective_atr": objective_atr,
        "stop_distance_atr": stop_distance / objective_atr,
        "target_distance_atr": abs(target - entry) / objective_atr,
        "target_horizon_minutes": horizon,
        "max_holding_candles": geometry.get("max_holding_candles"),
    }
