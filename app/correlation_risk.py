"""Correlation-aware exposure scaling using only aligned closed-candle returns."""
from __future__ import annotations

import math
from statistics import mean
from typing import Any


def close_returns(candles: list[dict[str, Any]], window: int = 30) -> list[float]:
    if not isinstance(candles, list) or len(candles) < window + 1:
        return []
    closes = [float(row["close"]) for row in candles[-window-1:]]
    if any(not math.isfinite(x) or x <= 0 for x in closes):
        return []
    return [b / a - 1.0 for a, b in zip(closes, closes[1:])]


def _correlation(left: list[float], right: list[float]) -> float | None:
    size = min(len(left), len(right))
    if size < 20:
        return None
    a, b = left[-size:], right[-size:]
    ma, mb = mean(a), mean(b)
    da = [x - ma for x in a]
    db = [x - mb for x in b]
    va = sum(x * x for x in da)
    vb = sum(x * x for x in db)
    if va <= 1e-18 or vb <= 1e-18:
        return None
    return max(-1.0, min(1.0, sum(x * y for x, y in zip(da, db)) / math.sqrt(va * vb)))


def assess_candidate_correlation(
    *, candidate_symbol: str, candidate_side: str,
    candidate_returns: list[float],
    open_positions: list[Any],
    returns_by_symbol: dict[str, list[float]],
    candidate_candle_time: int | None = None,
    candle_time_by_symbol: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Reduce size for highly correlated directional exposure; never globally veto."""
    if candidate_side not in {"LONG", "SHORT"}:
        raise ValueError("invalid_candidate_side")
    if not candidate_symbol:
        raise ValueError("missing_candidate_symbol")
    candidate_sign = 1 if candidate_side == "LONG" else -1
    assessments = []
    missing = []
    for position in open_positions or []:
        symbol = str(getattr(position, "symbol", None) or (position.get("symbol") if isinstance(position, dict) else "")).upper()
        side = str(getattr(position, "side", None) or (position.get("side") if isinstance(position, dict) else "")).upper()
        if not symbol or side not in {"LONG", "SHORT"} or symbol == candidate_symbol.upper():
            continue
        other_returns = returns_by_symbol.get(symbol)
        other_time = (candle_time_by_symbol or {}).get(symbol)
        if candidate_candle_time is not None and other_time != candidate_candle_time:
            missing.append(symbol)
            continue
        if not other_returns:
            missing.append(symbol)
            continue
        corr = _correlation(candidate_returns, other_returns)
        if corr is None:
            missing.append(symbol)
            continue
        position_sign = 1 if side == "LONG" else -1
        directional_corr = corr * candidate_sign * position_sign
        assessments.append({
            "symbol": symbol, "side": side,
            "return_correlation": round(corr, 4),
            "directional_exposure_correlation": round(directional_corr, 4),
        })
    maximum = max((x["directional_exposure_correlation"] for x in assessments), default=0.0)
    if maximum >= 0.85:
        multiplier, reason = 0.35, "HIGH_CORRELATED_DIRECTIONAL_EXPOSURE"
    elif maximum >= 0.70:
        multiplier, reason = 0.50, "ELEVATED_CORRELATED_DIRECTIONAL_EXPOSURE"
    elif maximum >= 0.55:
        multiplier, reason = 0.75, "MODERATE_CORRELATED_DIRECTIONAL_EXPOSURE"
    elif missing:
        multiplier, reason = 0.75, "CORRELATION_DATA_PARTIAL_CONSERVATIVE_SCALE"
    else:
        multiplier, reason = 1.0, "NO_MATERIAL_CORRELATED_EXPOSURE"
    return {
        "multiplier": multiplier,
        "maximum_directional_correlation": round(maximum, 4),
        "status": "PARTIAL" if missing else "COMPLETE",
        "reason": reason,
        "assessed_positions": assessments,
        "missing_position_symbols": sorted(set(missing)),
        "window_returns": min(len(candidate_returns), 30),
    }
