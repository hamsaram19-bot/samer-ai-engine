"""Same-data Freqtrade RSI-example reference backtest.

This is a transparent Python reproduction of Freqtrade's documented minimal
RSI example, not an invocation of the Freqtrade engine. Execution, sizing and
cost assumptions are shared with SAMER's research backtest for comparability.
"""
from __future__ import annotations

import math
from statistics import mean
from typing import Any

from app.adaptive_strategy_backtest import _metrics, run_regime_adaptive_backtest


def _rsi_wilder(values: list[float], period: int = 14) -> float | None:
    if len(values) <= period:
        return None
    changes = [right - left for left, right in zip(values[:-1], values[1:])]
    gains = [max(value, 0.0) for value in changes]
    losses = [max(-value, 0.0) for value in changes]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for gain, loss in zip(gains[period:], losses[period:]):
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
    if avg_loss == 0:
        return 100.0 if avg_gain else 50.0
    return 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)


def run_freqtrade_rsi_reference_backtest(
    candles: list[dict[str, Any]], *,
    fee_bps_per_side: float = 5.0,
    slippage_bps_per_side: float = 2.0,
    funding_events: list[dict[str, Any]] | None = None,
    risk_fraction_pct: float = 0.5,
    leverage_cap: float = 3.0,
    oos_split_fraction: float = 0.7,
    minimum_oos_trades: int = 20,
    max_holding_candles: int = 20,
    roi_pct: float = 1.0,
    stoploss_pct: float = 10.0,
) -> dict[str, Any]:
    """Run Freqtrade's documented RSI<30 / RSI>70 example on the same OHLCV bars."""
    if not isinstance(candles, list) or len(candles) < 80:
        raise ValueError("insufficient_backtest_candles")
    for value, name, minimum, maximum in (
        (fee_bps_per_side, "fee_bps_per_side", 0.0, 100.0),
        (slippage_bps_per_side, "slippage_bps_per_side", 0.0, 100.0),
        (risk_fraction_pct, "risk_fraction_pct", 0.01, 2.0),
        (leverage_cap, "leverage_cap", 1.0, 20.0),
        (oos_split_fraction, "oos_split_fraction", 0.5, 0.9),
        (roi_pct, "roi_pct", 0.01, 20.0),
        (stoploss_pct, "stoploss_pct", 0.1, 50.0),
    ):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not minimum <= value <= maximum:
            raise ValueError(f"invalid_{name}")
    if isinstance(max_holding_candles, bool) or not isinstance(max_holding_candles, int) or not 1 <= max_holding_candles <= 200:
        raise ValueError("invalid_max_holding_candles")
    previous = None
    closes = []
    for row in candles:
        if not isinstance(row, dict):
            raise ValueError("invalid_candle")
        stamp = row.get("time")
        if isinstance(stamp, bool) or not isinstance(stamp, int) or stamp % 900_000:
            raise ValueError("backtest_requires_aligned_15m_candles")
        if previous is not None and stamp - previous != 900_000:
            raise ValueError("backtest_requires_contiguous_15m_candles")
        previous = stamp
        try:
            values = [float(row[key]) for key in ("open", "high", "low", "close", "volume")]
        except (KeyError, TypeError, ValueError, OverflowError):
            raise ValueError("invalid_candle_values") from None
        if not all(math.isfinite(value) for value in values) or min(values[:4]) <= 0 or values[4] < 0:
            raise ValueError("invalid_candle_values")
        if values[1] < max(values[0], values[2], values[3]) or values[2] > min(values[0], values[3]):
            raise ValueError("invalid_candle_geometry")
        closes.append(values[3])

    fee_rate = fee_bps_per_side / 10000.0
    slippage_rate = slippage_bps_per_side / 10000.0
    normalized_funding = []
    for event in funding_events or []:
        if not isinstance(event, dict):
            continue
        try:
            stamp, rate = int(event["time"]), float(event["rate"])
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if stamp > 0 and math.isfinite(rate):
            normalized_funding.append((stamp, rate))
    normalized_funding.sort()

    rsi_values = [_rsi_wilder(closes[:index + 1]) for index in range(len(closes))]
    trades = []
    index = 15
    while index < len(candles) - 1:
        rsi = rsi_values[index]
        if rsi is None or rsi >= 30:
            index += 1
            continue
        entry_index = index + 1
        entry_reference = float(candles[entry_index]["open"])
        entry_fill = entry_reference * (1 + slippage_rate)
        stop = entry_reference * (1 - stoploss_pct / 100.0)
        target = entry_reference * (1 + roi_pct / 100.0)
        final_index = min(entry_index + max_holding_candles, len(candles) - 1)
        exit_index = None
        exit_reference = None
        exit_reason = None
        for cursor in range(entry_index, final_index + 1):
            bar = candles[cursor]
            # Conservative intrabar ordering: stoploss before ROI.
            if float(bar["low"]) <= stop:
                exit_index, exit_reference, exit_reason = cursor, stop, "STOP_LOSS"
                break
            if float(bar["high"]) >= target:
                exit_index, exit_reference, exit_reason = cursor, target, "ROI"
                break
            current_rsi = rsi_values[cursor]
            if current_rsi is not None and current_rsi > 70 and cursor < len(candles) - 1:
                exit_index, exit_reference, exit_reason = cursor + 1, float(candles[cursor + 1]["open"]), "RSI_EXIT"
                break
        if exit_index is None or exit_reference is None:
            index = final_index + 1
            continue
        exit_fill = exit_reference * (1 - slippage_rate)
        gross_pct = (exit_fill / entry_fill - 1.0) * 100.0
        fees_pct = fee_rate * (entry_fill + exit_fill) / entry_fill * 100.0
        applicable = [
            rate for stamp, rate in normalized_funding
            if int(candles[entry_index]["time"]) < stamp <= int(candles[exit_index]["time"])
        ]
        funding_pnl_pct = -sum(applicable) * 100.0
        net_pct = gross_pct - fees_pct + funding_pnl_pct
        trades.append({
            "strategy_id": "FREQTRADE_RSI_REFERENCE",
            "regime": "REFERENCE",
            "side": "LONG",
            "signal_time": int(candles[index]["time"]),
            "entry_time": int(candles[entry_index]["time"]),
            "exit_time": int(candles[exit_index]["time"]),
            "entry_price": entry_reference,
            "exit_price": exit_reference,
            "stop_price": stop,
            "target_price": target,
            "exit_reason": exit_reason,
            "gross_return_pct": gross_pct,
            "fees_pct": fees_pct,
            "slippage_pct": 2 * slippage_rate * 100.0,
            "funding_pnl_pct": funding_pnl_pct,
            "net_return_pct": net_pct,
        })
        index = exit_index + 1

    split_index = max(1, min(len(candles) - 1, int(len(candles) * oos_split_fraction)))
    split_time = int(candles[split_index]["time"])
    in_sample = [trade for trade in trades if trade["exit_time"] < split_time]
    out_of_sample = [trade for trade in trades if trade["entry_time"] >= split_time]
    result = {
        "mode": "FREQTRADE_DOCUMENTED_RSI_REFERENCE_SAME_DATA_BACKTEST",
        "reference_strategy": "Freqtrade strategy-101 minimal RSI example: RSI<30 enter long; RSI>70 exit long",
        "execution_engine": "SAMER transparent next-bar/cost-aware simulator; not native Freqtrade engine",
        "timeframe": "15m",
        "candles_used": len(candles),
        "fees_slippage_funding_applied": True,
        "funding_coverage_verified": False,
        "roi_pct": roi_pct,
        "stoploss_pct": stoploss_pct,
        "max_holding_candles": max_holding_candles,
        "risk_sizing": {"risk_fraction_pct": risk_fraction_pct, "leverage_cap": leverage_cap},
        "validation": {
            "method": "chronological_holdout",
            "split_time_ms": split_time,
            "in_sample": _metrics(in_sample, risk_fraction_pct=risk_fraction_pct, leverage_cap=leverage_cap),
            "out_of_sample": _metrics(out_of_sample, risk_fraction_pct=risk_fraction_pct, leverage_cap=leverage_cap),
            "minimum_oos_trades": minimum_oos_trades,
            "sample_status": "SCREENING_ONLY" if len(out_of_sample) < minimum_oos_trades else "REQUIRES_WALK_FORWARD_AND_SHADOW_CONFIRMATION",
        },
        "trades": trades[-200:],
        "warning": "Reference reproduction only. Not a native Freqtrade engine run; funding coverage is unverified and profitability is not established.",
    }
    return result


def compare_samer_to_freqtrade_reference(
    candles: list[dict[str, Any]], *,
    fee_bps_per_side: float = 5.0,
    slippage_bps_per_side: float = 2.0,
    funding_events: list[dict[str, Any]] | None = None,
    minimum_oos_trades: int = 20,
) -> dict[str, Any]:
    """Run SAMER and the Freqtrade RSI reference on exactly the same market/cost inputs."""
    samer = run_regime_adaptive_backtest(
        candles, fee_bps_per_side=fee_bps_per_side,
        slippage_bps_per_side=slippage_bps_per_side,
        funding_events=funding_events, funding_coverage_verified=False,
        minimum_oos_trades=minimum_oos_trades,
    )
    reference = run_freqtrade_rsi_reference_backtest(
        candles, fee_bps_per_side=fee_bps_per_side,
        slippage_bps_per_side=slippage_bps_per_side,
        funding_events=funding_events, minimum_oos_trades=minimum_oos_trades,
    )
    return {
        "mode": "SAME_DATA_SAMER_VS_FREQTRADE_REFERENCE",
        "same_candles": True,
        "same_fee_and_slippage_inputs": True,
        "same_funding_events": True,
        "funding_coverage_verified": False,
        "samer": {
            "strategy": samer["strategy_version"],
            "validation": samer["validation"],
            "sample_status": samer["sample_status"],
        },
        "freqtrade_reference": {
            "strategy": reference["reference_strategy"],
            "execution_engine": reference["execution_engine"],
            "validation": reference["validation"],
        },
        "comparison_validity": "SCREENING_ONLY_UNTIL_FULL_FUNDING_COVERAGE_AND_ADEQUATE_OOS_SAMPLE",
        "automatic_live_parameter_promotion": False,
        "live_execution_changed": False,
        "warning": "This compares SAMER with a transparent reproduction of Freqtrade's documented RSI example, not with the native Freqtrade engine. Neither result proves future profitability.",
    }
