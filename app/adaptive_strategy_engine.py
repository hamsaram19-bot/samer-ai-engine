"""Regime-aware, multi-model signal selection on validated closed candles.

No look-ahead: callers must provide chronological, closed and fresh OHLCV bars.
Scores are deterministic setup-strength diagnostics, never win probabilities.
"""
from __future__ import annotations

import math
from statistics import mean, pstdev
from typing import Any

STRATEGY_VERSION = "samer-multi-model-v1"


def _finite(value: Any, field: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"invalid_{field}") from None
    if not math.isfinite(result):
        raise ValueError(f"invalid_{field}")
    return result


def _ema(values: list[float], period: int) -> float:
    if len(values) < period:
        raise ValueError("insufficient_ema_history")
    alpha = 2.0 / (period + 1.0)
    value = mean(values[:period])
    for item in values[period:]:
        value = alpha * item + (1.0 - alpha) * value
    return value


def _rsi(values: list[float], period: int = 14) -> float:
    changes = [b - a for a, b in zip(values[-period-1:], values[-period:])]
    gains = sum(max(x, 0.0) for x in changes) / period
    losses = sum(max(-x, 0.0) for x in changes) / period
    if losses == 0:
        return 100.0 if gains else 50.0
    return 100.0 - 100.0 / (1.0 + gains / losses)


def _atr(candles: list[dict[str, Any]], period: int = 14) -> float:
    ranges = []
    for previous, current in zip(candles[-period-1:-1], candles[-period:]):
        ranges.append(max(
            current["high"] - current["low"],
            abs(current["high"] - previous["close"]),
            abs(current["low"] - previous["close"]),
        ))
    value = mean(ranges)
    if not math.isfinite(value) or value <= 0:
        raise ValueError("invalid_atr")
    return value


def _linear_slope(values: list[float]) -> float:
    sample = values[-12:]
    x_mean = (len(sample) - 1) / 2
    y_mean = mean(sample)
    denominator = sum((i - x_mean) ** 2 for i in range(len(sample)))
    return sum((i - x_mean) * (v - y_mean) for i, v in enumerate(sample)) / denominator


def select_regime_aware_strategy(candles: list[dict[str, Any]]) -> dict[str, Any]:
    """Select one strategy suited to the current regime; return NEUTRAL otherwise."""
    if not isinstance(candles, list) or len(candles) < 60:
        raise ValueError("insufficient_closed_candles")
    bars = []
    previous_time = -1
    for row in candles:
        if not isinstance(row, dict):
            raise ValueError("invalid_candle")
        bar = {key: _finite(row.get(key), f"candle_{key}") for key in ("open", "high", "low", "close", "volume")}
        stamp = row.get("time")
        if (
            isinstance(stamp, bool) or not isinstance(stamp, int)
            or stamp <= previous_time or stamp % 900_000
        ):
            raise ValueError("invalid_or_non_15m_candle_time")
        if previous_time >= 0 and stamp - previous_time != 900_000:
            raise ValueError("incomplete_15m_candle_history")
        if min(bar["open"], bar["high"], bar["low"], bar["close"]) <= 0 or bar["volume"] < 0:
            raise ValueError("invalid_ohlcv_values")
        if bar["high"] < max(bar["open"], bar["close"], bar["low"]) or bar["low"] > min(bar["open"], bar["close"], bar["high"]):
            raise ValueError("invalid_ohlc_geometry")
        bar["time"] = stamp
        bars.append(bar)
        previous_time = stamp

    closes = [x["close"] for x in bars]
    volumes = [x["volume"] for x in bars]
    last = closes[-1]
    atr = _atr(bars)
    atr_pct = atr / last * 100.0
    fast, slow = _ema(closes[-60:], 9), _ema(closes[-60:], 21)
    spread_atr = abs(fast - slow) / atr
    slope_atr = _linear_slope(closes) / atr
    rsi = _rsi(closes)
    mid = mean(closes[-20:])
    band_std = pstdev(closes[-20:])
    zscore = (last - mid) / band_std if band_std > 0 else 0.0
    prior_high = max(x["high"] for x in bars[-21:-1])
    prior_low = min(x["low"] for x in bars[-21:-1])
    volume_base = mean(volumes[-21:-1])
    volume_ratio = volumes[-1] / volume_base if volume_base > 0 else 0.0
    ret_5 = (last / closes[-6] - 1.0) * 100.0
    ret_20 = (last / closes[-21] - 1.0) * 100.0

    if atr_pct >= 4.0:
        regime = "HIGH_VOLATILITY"
    elif spread_atr >= 0.75 and abs(slope_atr) >= 0.10:
        regime = "TRENDING"
    elif spread_atr <= 0.35 and abs(zscore) <= 2.5:
        regime = "RANGING"
    else:
        regime = "TRANSITIONAL"

    side = None
    strategy = "NONE"
    score = 0.0
    reasons: list[str] = []
    if regime == "TRENDING":
        if fast > slow and slope_atr > 0.08 and ret_5 > 0 and ret_20 > 0 and rsi >= 52:
            side, strategy, score = "LONG", "TREND_FOLLOWING", min(1.0, 0.45 + spread_atr / 4)
            reasons.append("trend_and_multi_horizon_momentum_aligned")
        elif fast < slow and slope_atr < -0.08 and ret_5 < 0 and ret_20 < 0 and rsi <= 48:
            side, strategy, score = "SHORT", "TREND_FOLLOWING", min(1.0, 0.45 + spread_atr / 4)
            reasons.append("trend_and_multi_horizon_momentum_aligned")
    elif regime == "RANGING":
        if zscore <= -1.6 and rsi <= 35:
            side, strategy, score = "LONG", "MEAN_REVERSION", min(1.0, 0.5 + abs(zscore) / 5)
            reasons.append("lower_band_extension_and_oversold_momentum")
        elif zscore >= 1.6 and rsi >= 65:
            side, strategy, score = "SHORT", "MEAN_REVERSION", min(1.0, 0.5 + abs(zscore) / 5)
            reasons.append("upper_band_extension_and_overbought_momentum")
    elif regime in {"TRANSITIONAL", "HIGH_VOLATILITY"}:
        volume_threshold = 1.5 if regime == "HIGH_VOLATILITY" else 1.25
        if last > prior_high and volume_ratio >= volume_threshold and ret_5 > 0:
            side, strategy, score = "LONG", "BREAKOUT", min(1.0, 0.5 + min(volume_ratio, 3.0) / 6)
            reasons.append("closed_candle_range_breakout_with_volume")
        elif last < prior_low and volume_ratio >= volume_threshold and ret_5 < 0:
            side, strategy, score = "SHORT", "BREAKOUT", min(1.0, 0.5 + min(volume_ratio, 3.0) / 6)
            reasons.append("closed_candle_range_breakdown_with_volume")

    if side is None and regime == "TRANSITIONAL":
        if ret_5 >= 1.2 and ret_20 > 0 and rsi >= 58:
            side, strategy, score = "LONG", "MOMENTUM", min(0.85, 0.4 + abs(ret_5) / 8)
            reasons.append("positive_short_and_medium_horizon_momentum")
        elif ret_5 <= -1.2 and ret_20 < 0 and rsi <= 42:
            side, strategy, score = "SHORT", "MOMENTUM", min(0.85, 0.4 + abs(ret_5) / 8)
            reasons.append("negative_short_and_medium_horizon_momentum")

    return {
        "strategy_version": STRATEGY_VERSION,
        "strategy_id": strategy,
        "regime": regime,
        "side": side or "NEUTRAL",
        "setup_score": round(score, 4),
        "score_is_probability": False,
        "atr": atr,
        "features": {
            "atr_pct": round(atr_pct, 5), "ema_spread_atr": round(spread_atr, 5),
            "normalized_slope": round(slope_atr, 5), "rsi14": round(rsi, 3),
            "zscore20": round(zscore, 4), "volume_ratio": round(volume_ratio, 4),
            "return_5_pct": round(ret_5, 5), "return_20_pct": round(ret_20, 5),
            "prior_range_high": prior_high, "prior_range_low": prior_low,
        },
        "reasons": reasons,
        "candle_basis": "validated_closed_candles_only",
    }
