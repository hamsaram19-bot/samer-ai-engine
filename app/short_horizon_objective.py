"""Cost-aware 15-minute trade objective from validated closed 15m candles.

This is a directional screening estimate, not a calibrated probability or a
promise that a target will be reached. Exact Toobit fees/funding/slippage are
rechecked by the live preflight before an order can be submitted.
"""
from __future__ import annotations

import math
from statistics import mean
from typing import Any

HORIZON_MINUTES = 15
HORIZON_CANDLES = 1
POLICY_VERSION = "samer-15m-net-objective-v1"


def evaluate_15m_trade_objective(
    candles: list[dict[str, Any]], *, side: str, entry_price: float,
    strategy_id: str = "UNKNOWN", setup_score: float = 0.0,
) -> dict[str, Any]:
    """Estimate a conservative next-15m directional target using closed bars only."""
    if side not in {"LONG", "SHORT"}:
        raise ValueError("invalid_objective_side")
    if not isinstance(candles, list) or len(candles) < 60:
        raise ValueError("insufficient_15m_objective_history")
    if isinstance(entry_price, bool) or not math.isfinite(float(entry_price)) or float(entry_price) <= 0:
        raise ValueError("invalid_objective_entry")
    bars = []
    previous_time = -1
    for row in candles:
        if not isinstance(row, dict):
            raise ValueError("invalid_objective_candle")
        stamp = row.get("time")
        if isinstance(stamp, bool) or not isinstance(stamp, int) or stamp <= previous_time or stamp % 900_000:
            raise ValueError("invalid_objective_candle_time")
        if previous_time >= 0 and stamp - previous_time != 900_000:
            raise ValueError("incomplete_15m_objective_history")
        values = {}
        for key in ("high", "low", "close"):
            try:
                values[key] = float(row[key])
            except (KeyError, TypeError, ValueError, OverflowError):
                raise ValueError("invalid_objective_candle_value") from None
            if not math.isfinite(values[key]) or values[key] <= 0:
                raise ValueError("invalid_objective_candle_value")
        if (
            values["high"] < values["low"]
            or values["close"] < values["low"]
            or values["close"] > values["high"]
        ):
            raise ValueError("invalid_objective_candle_geometry")
        bars.append({"time": stamp, **values})
        previous_time = stamp

    ranges = []
    for previous, current in zip(bars[-15:-1], bars[-14:]):
        ranges.append(max(
            current["high"] - current["low"],
            abs(current["high"] - previous["close"]),
            abs(current["low"] - previous["close"]),
        ))
    atr = mean(ranges)
    if not math.isfinite(atr) or atr <= 0:
        raise ValueError("invalid_objective_atr")

    closes = [bar["close"] for bar in bars]
    sample = closes[-8:]
    x_mean = 3.5
    y_mean = mean(sample)
    slope = sum((i - x_mean) * (value - y_mean) for i, value in enumerate(sample)) / 42.0
    direction = 1.0 if side == "LONG" else -1.0
    signed_slope_atr = direction * slope / atr
    signed_return_3_atr = direction * (closes[-1] / closes[-4] - 1.0) * closes[-1] / atr
    signed_return_1_atr = direction * (closes[-1] / closes[-2] - 1.0) * closes[-1] / atr
    score = max(0.0, min(1.0, 0.50 + signed_slope_atr * 0.8 + signed_return_3_atr * 0.35))
    strategy = str(strategy_id or "UNKNOWN").upper()
    setup = float(setup_score) if math.isfinite(float(setup_score)) else 0.0

    # A short-horizon candidate needs directional evidence from the 15m series.
    # Mean reversion may counter the prevailing slope, but must show a turn in
    # the latest closed candle and a strong model setup; other models need
    # positive short-horizon slope or 3-bar directional momentum.
    directional_evidence = signed_slope_atr > 0.015 or signed_return_3_atr > 0.025
    reversal_evidence = (
        strategy == "MEAN_REVERSION"
        and signed_return_1_atr > 0
        and setup >= 0.65
    )
    favorable = directional_evidence or reversal_evidence
    if not favorable:
        return {
            "policy_version": POLICY_VERSION,
            "status": "WEAK_15M_DIRECTIONAL_EDGE",
            "horizon_minutes": HORIZON_MINUTES,
            "horizon_candles": HORIZON_CANDLES,
            "side": side,
            "directional_score": round(score, 4),
            "directional_evidence": False,
            "expected_move_atr": 0.0,
            "target_price": None,
            "score_is_probability": False,
        }

    # Target is deliberately bounded to a fraction of one 15m ATR. This avoids
    # inheriting a multi-hour 2.5R target for a 15m thesis.
    # Only evidence aligned with the candidate side may enlarge its target.
    # An opposing slope must never inflate a target merely because abs(slope) is large.
    aligned_slope = max(0.0, signed_slope_atr)
    aligned_return_3 = max(0.0, signed_return_3_atr)
    move_atr = min(0.75, max(0.30, aligned_slope * 2.0, aligned_return_3 * 1.25))
    expected_move = atr * move_atr
    target = float(entry_price) + direction * expected_move
    if target <= 0 or not math.isfinite(target):
        raise ValueError("invalid_objective_target")
    return {
        "policy_version": POLICY_VERSION,
        "status": "15M_EDGE_PRESENT",
        "horizon_minutes": HORIZON_MINUTES,
        "horizon_candles": HORIZON_CANDLES,
        "side": side,
        "directional_score": round(score, 4),
        "directional_evidence": True,
        "expected_move_atr": round(move_atr, 5),
        "expected_move_price": round(expected_move, 10),
        "target_price": round(target, 10),
        "atr_15m": round(atr, 10),
        "signed_slope_atr": round(signed_slope_atr, 5),
        "signed_return_1bar_atr": round(signed_return_1_atr, 5),
        "signed_return_3bar_atr": round(signed_return_3_atr, 5),
        "score_is_probability": False,
        "cost_validation": "REQUIRED_IN_TOOBIT_PREFLIGHT",
    }



def evaluate_multi_horizon_trade_objective(
    candles: list[dict[str, Any]], *, side: str, entry_price: float,
    horizon_minutes: int, strategy_id: str = "UNKNOWN", setup_score: float = 0.0,
) -> dict[str, Any]:
    """Estimate a 15m/1h/4h objective using only fully closed, UTC-aligned bars."""
    if horizon_minutes == HORIZON_MINUTES:
        return evaluate_15m_trade_objective(
            candles, side=side, entry_price=entry_price,
            strategy_id=strategy_id, setup_score=setup_score,
        )
    if horizon_minutes not in {60, 240}:
        raise ValueError("invalid_objective_horizon")
    if side not in {"LONG", "SHORT"}:
        raise ValueError("invalid_objective_side")
    if not isinstance(candles, list):
        raise ValueError("invalid_multi_horizon_history")
    if len(candles) < 80:
        return {
            "policy_version": f"samer-{horizon_minutes}m-aggregate-objective-v1",
            "status": "INSUFFICIENT_CLOSED_HORIZON_BARS",
            "horizon_minutes": horizon_minutes,
            "horizon_candles": 1,
            "closed_horizon_bars": 0,
            "target_price": None,
            "expected_move_atr": 0.0,
            "score_is_probability": False,
        }
    try:
        entry = float(entry_price)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("invalid_objective_entry") from None
    if not math.isfinite(entry) or entry <= 0:
        raise ValueError("invalid_objective_entry")

    interval_ms = 900_000
    bucket_ms = horizon_minutes * 60_000
    bars_per_bucket = horizon_minutes // 15
    grouped: dict[int, list[dict[str, float | int]]] = {}
    previous_time = -1
    for row in candles:
        if not isinstance(row, dict):
            raise ValueError("invalid_objective_candle")
        stamp = row.get("time")
        if isinstance(stamp, bool) or not isinstance(stamp, int) or stamp <= previous_time or stamp % interval_ms:
            raise ValueError("invalid_objective_candle_time")
        if previous_time >= 0 and stamp - previous_time != interval_ms:
            raise ValueError("incomplete_15m_objective_history")
        values: dict[str, float] = {}
        for key in ("high", "low", "close"):
            try:
                values[key] = float(row[key])
            except (KeyError, TypeError, ValueError, OverflowError):
                raise ValueError("invalid_objective_candle_value") from None
            if not math.isfinite(values[key]) or values[key] <= 0:
                raise ValueError("invalid_objective_candle_value")
        if values["high"] < values["low"] or not values["low"] <= values["close"] <= values["high"]:
            raise ValueError("invalid_objective_candle_geometry")
        bucket = (stamp // bucket_ms) * bucket_ms
        grouped.setdefault(bucket, []).append({"time": stamp, **values})
        previous_time = stamp

    bars = []
    for bucket, rows in sorted(grouped.items()):
        if len(rows) != bars_per_bucket:
            continue
        expected = [bucket + index * interval_ms for index in range(bars_per_bucket)]
        if [int(row["time"]) for row in rows] != expected:
            continue
        bars.append({
            "time": bucket,
            "high": max(float(row["high"]) for row in rows),
            "low": min(float(row["low"]) for row in rows),
            "close": float(rows[-1]["close"]),
        })
    if len(bars) < 20:
        return {
            "policy_version": f"samer-{horizon_minutes}m-aggregate-objective-v1",
            "status": "INSUFFICIENT_CLOSED_HORIZON_BARS",
            "horizon_minutes": horizon_minutes,
            "horizon_candles": 1,
            "closed_horizon_bars": len(bars),
            "target_price": None,
            "expected_move_atr": 0.0,
            "score_is_probability": False,
        }

    ranges = []
    for previous, current in zip(bars[-15:-1], bars[-14:]):
        ranges.append(max(
            current["high"] - current["low"],
            abs(current["high"] - previous["close"]),
            abs(current["low"] - previous["close"]),
        ))
    atr = mean(ranges)
    if not math.isfinite(atr) or atr <= 0:
        raise ValueError("invalid_multi_horizon_atr")
    closes = [float(bar["close"]) for bar in bars]
    sample = closes[-8:]
    x_mean = 3.5
    y_mean = mean(sample)
    slope = sum((index - x_mean) * (value - y_mean) for index, value in enumerate(sample)) / 42.0
    direction = 1.0 if side == "LONG" else -1.0
    signed_slope_atr = direction * slope / atr
    signed_return_3_atr = direction * (closes[-1] / closes[-4] - 1.0) * closes[-1] / atr
    signed_return_1_atr = direction * (closes[-1] / closes[-2] - 1.0) * closes[-1] / atr
    score = max(0.0, min(1.0, 0.50 + signed_slope_atr * 0.8 + signed_return_3_atr * 0.35))
    strategy = str(strategy_id or "UNKNOWN").upper()
    try:
        setup = float(setup_score)
    except (TypeError, ValueError, OverflowError):
        setup = 0.0
    if not math.isfinite(setup):
        setup = 0.0
    directional_evidence = signed_slope_atr > 0.015 or signed_return_3_atr > 0.025
    reversal_evidence = strategy == "MEAN_REVERSION" and signed_return_1_atr > 0 and setup >= 0.65
    if not (directional_evidence or reversal_evidence):
        status = "WEAK_MULTI_HORIZON_DIRECTIONAL_EDGE"
        target = None
        move_atr = 0.0
    else:
        aligned_slope = max(0.0, signed_slope_atr)
        aligned_return_3 = max(0.0, signed_return_3_atr)
        move_atr = min(0.75, max(0.30, aligned_slope * 2.0, aligned_return_3 * 1.25))
        target = entry + direction * atr * move_atr
        if not math.isfinite(target) or target <= 0:
            raise ValueError("invalid_multi_horizon_target")
        status = "MULTI_HORIZON_EDGE_PRESENT"
    return {
        "policy_version": f"samer-{horizon_minutes}m-aggregate-objective-v1",
        "status": status,
        "horizon_minutes": horizon_minutes,
        "horizon_candles": 1,
        "closed_horizon_bars": len(bars),
        "side": side,
        "directional_score": round(score, 4),
        "directional_evidence": bool(target),
        "expected_move_atr": round(move_atr, 5),
        "expected_move_price": round(atr * move_atr, 10),
        "target_price": round(target, 10) if target is not None else None,
        "atr_horizon": round(atr, 10),
        "signed_slope_atr": round(signed_slope_atr, 5),
        "signed_return_1bar_atr": round(signed_return_1_atr, 5),
        "signed_return_3bar_atr": round(signed_return_3_atr, 5),
        "score_is_probability": False,
        "cost_validation": "REQUIRED_IN_TOOBIT_PREFLIGHT",
        "source_timeframe": "15m_aggregated_only_when_horizon_bar_fully_closed",
    }


def evaluate_open_position_15m_monitor(candles: list[dict[str, Any]], position: Any) -> dict[str, Any]:
    """Read-only 15m directional reassessment for an already-open exchange position."""
    symbol = str(getattr(position, "symbol", "") or "").upper()
    side = str(getattr(position, "side", "") or "").upper()
    if not symbol or side not in {"LONG", "SHORT"}:
        raise ValueError("invalid_open_position_identity")
    mark = float(getattr(position, "mark_price"))
    average = float(getattr(position, "average_price"))
    unrealized = float(getattr(position, "unrealized_pnl"))
    if not all(math.isfinite(value) for value in (mark, average, unrealized)) or mark <= 0 or average <= 0:
        raise ValueError("invalid_open_position_mark")
    objective = evaluate_15m_trade_objective(
        candles, side=side, entry_price=mark,
        strategy_id="OPEN_POSITION_MONITOR", setup_score=0.0,
    )
    return {
        "symbol": symbol,
        "side": side,
        "status": objective.get("status"),
        "horizon_minutes": HORIZON_MINUTES,
        "directional_score": objective.get("directional_score"),
        "score_is_probability": False,
        "mark_price": str(mark),
        "average_entry_price": str(average),
        "unrealized_pnl_usdt": str(unrealized),
        "projected_target_price_from_current_mark": objective.get("target_price"),
        "projection_is_new_target": True,
        "exchange_orders_mutated": False,
        "position_closed": False,
    }
