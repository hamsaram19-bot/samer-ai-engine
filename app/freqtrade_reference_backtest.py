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


def _rsi_value(avg_gain: float, avg_loss: float) -> float:
    if avg_loss == 0:
        return 100.0 if avg_gain else 50.0
    return 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)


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
    return _rsi_value(avg_gain, avg_loss)


def _rsi_wilder_series(values: list[float], period: int = 14) -> list[float | None]:
    """O(n) Wilder RSI series, avoiding repeated-prefix work on long histories."""
    output: list[float | None] = [None] * len(values)
    if len(values) <= period:
        return output
    changes = [right - left for left, right in zip(values[:-1], values[1:])]
    gains = [max(value, 0.0) for value in changes]
    losses = [max(-value, 0.0) for value in changes]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    output[period] = _rsi_value(avg_gain, avg_loss)
    for index in range(period + 1, len(values)):
        gain = gains[index - 1]
        loss = losses[index - 1]
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
        output[index] = _rsi_value(avg_gain, avg_loss)
    return output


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
    funding_coverage_verified: bool = False,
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

    rsi_values = _rsi_wilder_series(closes)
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
        "funding_coverage_verified": bool(funding_coverage_verified),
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
        "warning": (
            "Reference reproduction only. Not a native Freqtrade engine run; "
            + ("funding settlement coverage was verified for this candle window, but profitability is not established."
               if funding_coverage_verified else
               "funding coverage is unverified and profitability is not established.")
        ),
    }
    return result


def compare_samer_to_freqtrade_reference(
    candles: list[dict[str, Any]], *,
    fee_bps_per_side: float = 5.0,
    slippage_bps_per_side: float = 2.0,
    funding_events: list[dict[str, Any]] | None = None,
    minimum_oos_trades: int = 20,
    funding_coverage_verified: bool = False,
) -> dict[str, Any]:
    """Run SAMER and the Freqtrade RSI reference on exactly the same market/cost inputs."""
    samer = run_regime_adaptive_backtest(
        candles, fee_bps_per_side=fee_bps_per_side,
        slippage_bps_per_side=slippage_bps_per_side,
        funding_events=funding_events, funding_coverage_verified=funding_coverage_verified,
        minimum_oos_trades=minimum_oos_trades,
    )
    reference = run_freqtrade_rsi_reference_backtest(
        candles, fee_bps_per_side=fee_bps_per_side,
        slippage_bps_per_side=slippage_bps_per_side,
        funding_events=funding_events, minimum_oos_trades=minimum_oos_trades,
        funding_coverage_verified=funding_coverage_verified,
    )
    futures_reference = run_freqtrade_futures_sample_reference_backtest(
        candles, fee_bps_per_side=fee_bps_per_side,
        slippage_bps_per_side=slippage_bps_per_side,
        funding_events=funding_events, minimum_oos_trades=minimum_oos_trades,
        funding_coverage_verified=funding_coverage_verified,
    )
    return {
        "mode": "SAME_DATA_SAMER_VS_FREQTRADE_REFERENCE",
        "same_candles": True,
        "same_fee_and_slippage_inputs": True,
        "same_funding_events": True,
        "funding_coverage_verified": bool(funding_coverage_verified),
        "samer": {
            "strategy": samer["strategy_version"],
            "funding_coverage_verified": samer["funding_coverage_verified"],
            "validation": samer["validation"],
            "sample_status": samer["sample_status"],
        },
        "freqtrade_reference": {
            "strategy": reference["reference_strategy"],
            "execution_engine": reference["execution_engine"],
            "funding_coverage_verified": reference["funding_coverage_verified"],
            "validation": reference["validation"],
        },
        "freqtrade_futures_sample_reference": {
            "strategy": futures_reference["reference_strategy"],
            "source": futures_reference["source"],
            "execution_engine": futures_reference["execution_engine"],
            "funding_coverage_verified": futures_reference["funding_coverage_verified"],
            "validation": futures_reference["validation"],
            "timeframe": futures_reference["timeframe"],
        },
        "comparison_validity": (
            "SCREENING_ONLY_UNTIL_ADEQUATE_OOS_SAMPLE" if funding_coverage_verified
            else "SCREENING_ONLY_UNTIL_FULL_FUNDING_COVERAGE_AND_ADEQUATE_OOS_SAMPLE"
        ),
        "automatic_live_parameter_promotion": False,
        "live_execution_changed": False,
        "warning": "This compares SAMER with a transparent reproduction of Freqtrade's documented RSI example, not with the native Freqtrade engine. Neither result proves future profitability.",
    }


def _ema_series(values: list[float], period: int) -> list[float | None]:
    output: list[float | None] = [None] * len(values)
    if len(values) < period:
        return output
    seed = sum(values[:period]) / period
    output[period - 1] = seed
    alpha = 2.0 / (period + 1.0)
    current = seed
    for index in range(period, len(values)):
        current = alpha * values[index] + (1.0 - alpha) * current
        output[index] = current
    return output


def run_freqtrade_futures_sample_reference_backtest(
    candles: list[dict[str, Any]], *,
    fee_bps_per_side: float = 5.0,
    slippage_bps_per_side: float = 2.0,
    funding_events: list[dict[str, Any]] | None = None,
    risk_fraction_pct: float = 0.5,
    leverage_cap: float = 3.0,
    oos_split_fraction: float = 0.7,
    minimum_oos_trades: int = 20,
    max_holding_candles: int = 20,
    stoploss_pct: float = 5.0,
    funding_coverage_verified: bool = False,
) -> dict[str, Any]:
    """Reproduce official Freqtrade FSampleStrategy long/short signals on 15m candles."""
    # Reuse the documented reference's strict OHLCV/time validation.
    run_freqtrade_rsi_reference_backtest(
        candles, fee_bps_per_side=fee_bps_per_side,
        slippage_bps_per_side=slippage_bps_per_side,
        funding_events=funding_events, risk_fraction_pct=risk_fraction_pct,
        leverage_cap=leverage_cap, oos_split_fraction=oos_split_fraction,
        minimum_oos_trades=minimum_oos_trades,
        max_holding_candles=max_holding_candles,
        funding_coverage_verified=funding_coverage_verified,
    )
    if isinstance(stoploss_pct, bool) or not isinstance(stoploss_pct, (int, float)) or not math.isfinite(stoploss_pct) or not 0.1 <= stoploss_pct <= 50:
        raise ValueError("invalid_stoploss_pct")
    if len(candles) < 80:
        raise ValueError("insufficient_backtest_candles")

    closes = [float(row["close"]) for row in candles]
    highs = [float(row["high"]) for row in candles]
    lows = [float(row["low"]) for row in candles]
    volumes = [float(row["volume"]) for row in candles]
    rsi = _rsi_wilder_series(closes)
    ema9 = _ema_series(closes, 9)
    ema9_start = 8
    ema_ema9_tail = _ema_series([value for value in ema9[ema9_start:] if value is not None], 9)
    ema_ema9 = [None] * ema9_start + ema_ema9_tail
    ema_ema9_start = ema9_start + 8
    ema_ema_ema9_tail = _ema_series([value for value in ema_ema9[ema_ema9_start:] if value is not None], 9)
    ema_ema_ema9 = [None] * ema_ema9_start + ema_ema_ema9_tail
    tema = [
        (3 * ema9[index] - 3 * ema_ema9[index] + ema_ema_ema9[index])
        if ema9[index] is not None and ema_ema9[index] is not None and ema_ema_ema9[index] is not None
        else None
        for index in range(len(closes))
    ]
    typical_prices = [
        (float(row["high"]) + float(row["low"]) + float(row["close"])) / 3.0
        for row in candles
    ]
    bb_middle: list[float | None] = [None] * len(closes)
    for index in range(19, len(closes)):
        bb_middle[index] = sum(typical_prices[index - 19:index + 1]) / 20.0

    long_entry = [False] * len(closes)
    short_entry = [False] * len(closes)
    long_exit = [False] * len(closes)
    short_exit = [False] * len(closes)
    for index in range(1, len(closes)):
        if rsi[index] is None or rsi[index - 1] is None or tema[index] is None or tema[index - 1] is None or bb_middle[index] is None:
            continue
        cross_30 = rsi[index] > 30 and rsi[index - 1] <= 30
        cross_70 = rsi[index] > 70 and rsi[index - 1] <= 70
        tema_rising = tema[index] > tema[index - 1]
        tema_falling = tema[index] < tema[index - 1]
        volume_ok = volumes[index] > 0
        long_entry[index] = cross_30 and tema[index] <= bb_middle[index] and tema_rising and volume_ok
        short_entry[index] = cross_70 and tema[index] > bb_middle[index] and tema_falling and volume_ok
        long_exit[index] = cross_70 and tema[index] > bb_middle[index] and tema_falling and volume_ok
        short_exit[index] = cross_30 and tema[index] <= bb_middle[index] and tema_rising and volume_ok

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

    trades = []
    index = 30
    while index < len(candles) - 1:
        side = "LONG" if long_entry[index] else ("SHORT" if short_entry[index] else None)
        if side is None:
            index += 1
            continue
        entry_index = index + 1
        entry_reference = float(candles[entry_index]["open"])
        entry_fill = entry_reference * (1 + slippage_rate if side == "LONG" else 1 - slippage_rate)
        stop = entry_reference * (1 - stoploss_pct / 100.0 if side == "LONG" else 1 + stoploss_pct / 100.0)
        final_index = min(entry_index + max_holding_candles, len(candles) - 1)
        exit_index = None
        exit_reference = None
        exit_reason = None
        for cursor in range(entry_index, final_index + 1):
            if side == "LONG" and lows[cursor] <= stop:
                exit_index, exit_reference, exit_reason = cursor, stop, "STOP_LOSS"
                break
            if side == "SHORT" and highs[cursor] >= stop:
                exit_index, exit_reference, exit_reason = cursor, stop, "STOP_LOSS"
                break
            should_exit = long_exit[cursor] if side == "LONG" else short_exit[cursor]
            if should_exit and cursor < len(candles) - 1:
                exit_index, exit_reference, exit_reason = cursor + 1, float(candles[cursor + 1]["open"]), "SIGNAL_EXIT"
                break
        if exit_index is None and final_index < len(candles) - 1:
            exit_index, exit_reference, exit_reason = final_index + 1, float(candles[final_index + 1]["open"]), "COMMON_MAX_HOLD_CAP"
        if exit_index is None or exit_reference is None:
            index = final_index + 1
            continue
        exit_fill = exit_reference * (1 - slippage_rate if side == "LONG" else 1 + slippage_rate)
        gross_pct = ((exit_fill / entry_fill - 1.0) if side == "LONG" else (entry_fill / exit_fill - 1.0)) * 100.0
        fees_pct = fee_rate * (entry_fill + exit_fill) / entry_fill * 100.0
        applicable = [
            rate for stamp, rate in normalized_funding
            if int(candles[entry_index]["time"]) < stamp <= int(candles[exit_index]["time"])
        ]
        funding_pnl_pct = (-sum(applicable) if side == "LONG" else sum(applicable)) * 100.0
        net_pct = gross_pct - fees_pct + funding_pnl_pct
        trades.append({
            "strategy_id": "FREQTRADE_FUTURES_FSAMPLE_REFERENCE",
            "regime": "REFERENCE",
            "side": side,
            "signal_time": int(candles[index]["time"]),
            "entry_time": int(candles[entry_index]["time"]),
            "exit_time": int(candles[exit_index]["time"]),
            "entry_price": entry_reference,
            "exit_price": exit_reference,
            "stop_price": stop,
            "target_price": None,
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
    return {
        "mode": "FREQTRADE_FSAMPLE_FUTURES_REFERENCE_SAME_DATA_BACKTEST",
        "reference_strategy": "Official Freqtrade FSampleStrategy: RSI cross + TEMA/Bollinger guards; long and short",
        "source": "freqtrade/freqtrade-strategies:user_data/strategies/futures/FSampleStrategy.py",
        "timeframe": "15m adaptation of the upstream 1h sample",
        "execution_engine": "SAMER transparent next-bar/cost-aware simulator; not native Freqtrade engine",
        "candles_used": len(candles),
        "fees_slippage_funding_applied": True,
        "funding_coverage_verified": bool(funding_coverage_verified),
        "stoploss_pct": stoploss_pct,
        "max_holding_candles": max_holding_candles,
        "common_max_holding_cap_applied": True,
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
        "warning": (
            "15m adaptation of upstream 1h FSampleStrategy, reproduced in a transparent simulator rather than native Freqtrade. "
            + ("Funding settlement coverage was verified for this candle window."
               if funding_coverage_verified else "Funding coverage is unverified.")
        ),
    }
