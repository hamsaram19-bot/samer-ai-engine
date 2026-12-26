"""Cost-aware, next-bar-fill backtest for the regime-adaptive strategy selector."""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from statistics import mean
from typing import Any

from app.adaptive_strategy_engine import select_regime_aware_strategy
from app.short_horizon_objective import evaluate_15m_trade_objective, evaluate_multi_horizon_trade_objective


MIN_SHADOW_NET_REWARD_RISK_RATIO = 2.0
MAX_RESEARCH_TARGET_MOVE_MULTIPLIER = 6.0


def _exit_reason_summary(trades: list[dict[str, Any]]) -> dict[str, Any]:
    """Expose exit-path composition so OOS results can be checked against live execution."""
    counts = Counter(
        str(trade.get("exit_reason") or "UNKNOWN").upper()
        for trade in trades
    )
    total = sum(counts.values())
    max_hold = counts.get("MAX_HOLD", 0)
    return {
        "exit_reason_counts": dict(sorted(counts.items())),
        "max_hold_trade_count": max_hold,
        "max_hold_trade_pct": round(max_hold * 100 / total, 2) if total else None,
    }


def _shadow_candidate_eligible(
    oos: dict[str, Any], *, funding_verified: bool, enough_sample: bool,
    active_folds: int, positive_folds: int,
) -> bool:
    """Require the same minimum net reward/risk floor as live preflight before Shadow eligibility."""
    net_rr = oos.get("minimum_net_reward_risk_ratio")
    return bool(
        funding_verified and enough_sample
        and isinstance(net_rr, (int, float)) and math.isfinite(net_rr)
        and net_rr >= MIN_SHADOW_NET_REWARD_RISK_RATIO
        and oos.get("pretrade_funding_observations_complete") is True
        and oos.get("open_at_data_end_count", 0) == 0
        and (oos.get("net_return_pct") or 0) > 0
        and (oos.get("profit_factor") or 0) > 1
        and active_folds >= 3 and positive_folds >= 3
    )


def _strategy_context_window(candles: list[dict[str, Any]], signal_index: int) -> list[dict[str, Any]]:
    """Return the exact rolling history required by the strategy selector (60 closed bars)."""
    return candles[max(0, signal_index - 59):signal_index + 1]


def _objective_context_window(
    candles: list[dict[str, Any]], signal_index: int, horizon_minutes: int,
) -> list[dict[str, Any]]:
    """Keep the objective's full trailing horizon buckets without rescanning older history."""
    if horizon_minutes == 15:
        start_index = max(0, signal_index - 59)
    else:
        bucket_ms = horizon_minutes * 60_000
        first_time = int(candles[0]["time"])
        signal_time = int(candles[signal_index]["time"])
        first_required_bucket = (signal_time // bucket_ms) * bucket_ms - 20 * bucket_ms
        start_index = max(0, (first_required_bucket - first_time) // 900_000)
    return candles[start_index:signal_index + 1]


def _projected_funding_at_entry(
    normalized_events: list[tuple[int, float, float | None]], *, signal_time_ms: int,
    side: str, minimum_periods: int = 3, horizon_hours: float = 24.0,
) -> tuple[float, int, bool]:
    """Mirror live preflight: use only the latest funding observation known at entry."""
    observed = next(
        (event for event in reversed(normalized_events) if event[0] <= signal_time_ms),
        None,
    )
    if observed is None or observed[2] is None or not 0 < observed[2] <= 168:
        return 0.0, minimum_periods, False
    stamp, rate, period_hours = observed
    period_ms = int(period_hours * 3_600_000)
    if period_ms <= 0:
        return 0.0, minimum_periods, False
    next_settlement = stamp + period_ms
    if next_settlement <= signal_time_ms:
        next_settlement += ((signal_time_ms - next_settlement) // period_ms + 1) * period_ms
    horizon_end = signal_time_ms + int(horizon_hours * 3_600_000)
    scheduled = (
        int((horizon_end - next_settlement) // period_ms) + 1
        if next_settlement <= horizon_end else 0
    )
    periods = max(minimum_periods, scheduled)
    return rate, periods, True


def _pretrade_net_reward_risk(
    *, side: str, entry: float, stop: float, target: float,
    fee_rate: float, slippage_rate: float, funding_rate: float,
    funding_periods: int,
) -> tuple[float, float, float]:
    """Use the same adverse two-sided fee/slippage/funding model as live preflight."""
    direction = 1.0 if side == "LONG" else -1.0
    effective_entry = entry * (1.0 + direction * slippage_rate)
    effective_stop = stop * (1.0 - direction * slippage_rate)
    effective_target = target * (1.0 - direction * slippage_rate)
    entry_fee = effective_entry * fee_rate
    stop_fee = effective_stop * fee_rate
    target_fee = effective_target * fee_rate
    funding_cost = max(effective_entry * funding_rate * funding_periods * direction, 0.0)
    # Reward and risk must be measured in the requested trade direction.
    # abs() here incorrectly treated a target on the losing side as positive reward.
    directional_loss = (effective_entry - effective_stop) * direction
    directional_reward = (effective_target - effective_entry) * direction
    if directional_loss <= 0 or directional_reward <= 0:
        return 0.0, directional_reward / entry * 100.0, max(directional_loss, 0.0) / entry * 100.0
    net_loss = directional_loss + entry_fee + stop_fee + funding_cost
    net_reward = directional_reward - entry_fee - target_fee - funding_cost
    ratio = net_reward / net_loss if net_loss > 0 else 0.0
    return ratio, net_reward / entry * 100.0, net_loss / entry * 100.0


def _metrics(trades: list[dict[str, Any]], *, risk_fraction_pct: float, leverage_cap: float) -> dict[str, Any]:
    equity = peak = 1.0
    max_drawdown = 0.0
    returns = []
    wins = losses = 0
    gross_profit = gross_loss = 0.0
    for trade in trades:
        stop_distance_pct = abs(trade["entry_price"] - trade["stop_price"]) / trade["entry_price"] * 100
        cost_risk_pct = trade["fees_pct"] + trade["slippage_pct"] + max(0.0, -trade["funding_pnl_pct"])
        effective_risk_pct = max(1e-9, stop_distance_pct + cost_risk_pct)
        notional_multiple = min(leverage_cap, risk_fraction_pct / effective_risk_pct)
        account_return_pct = trade["net_return_pct"] * notional_multiple
        equity *= max(0.0, 1.0 + account_return_pct / 100)
        peak = max(peak, equity)
        if peak > 0:
            max_drawdown = max(max_drawdown, (peak - equity) / peak * 100)
        returns.append(account_return_pct)
        if account_return_pct > 0:
            wins += 1
            gross_profit += account_return_pct
        else:
            losses += 1
            gross_loss += abs(account_return_pct)
    return {
        "trades": len(trades),
        "wins": wins,
        "losses": losses,
        "win_rate_pct": round(wins / len(trades) * 100, 2) if trades else None,
        "net_return_pct": round((equity - 1) * 100, 4),
        "expectancy_per_trade_pct_equity": round(mean(returns), 5) if returns else None,
        "profit_factor": round(gross_profit / gross_loss, 4) if gross_loss else None,
        "max_drawdown_pct": round(max_drawdown, 4),
        "mean_net_reward_risk_ratio": round(
            mean([trade["net_reward_risk_ratio"] for trade in trades if trade.get("net_reward_risk_ratio") is not None]), 5
        ) if any(trade.get("net_reward_risk_ratio") is not None for trade in trades) else None,
        "mean_pretrade_net_reward_risk_ratio": round(
            mean([trade.get("pretrade_net_reward_risk_ratio") for trade in trades if trade.get("pretrade_net_reward_risk_ratio") is not None]), 5
        ) if any(trade.get("pretrade_net_reward_risk_ratio") is not None for trade in trades) else None,
        "minimum_net_reward_risk_ratio": round(
            min(
                trade.get("pretrade_net_reward_risk_ratio", trade.get("net_reward_risk_ratio"))
                for trade in trades
                if trade.get("pretrade_net_reward_risk_ratio", trade.get("net_reward_risk_ratio")) is not None
            ), 5
        ) if any(
            trade.get("pretrade_net_reward_risk_ratio", trade.get("net_reward_risk_ratio")) is not None
            for trade in trades
        ) else None,
        "pretrade_funding_observations_complete": bool(trades) and all(
            trade.get("pretrade_funding_observation_available") is True for trade in trades
        ),
        "position_sizing": {
            "risk_budget_pct_equity": risk_fraction_pct,
            "leverage_cap": leverage_cap,
            "method": "risk_budget_divided_by_stop_distance_plus_costs",
        },
    }


def run_regime_adaptive_backtest(
    candles: list[dict[str, Any]], *,
    fee_bps_per_side: float = 5.0,
    slippage_bps_per_side: float = 2.0,
    funding_events: list[dict[str, Any]] | None = None,
    max_holding_candles: int | None = None,
    risk_fraction_pct: float = 0.5,
    leverage_cap: float = 3.0,
    oos_split_fraction: float = 0.7,
    minimum_oos_trades: int = 20,
    funding_coverage_verified: bool = False,
    stop_atr_multiplier: float = 1.5,
    target_move_multiplier: float = 1.0,
    target_horizon_minutes: int = 15,
    enforce_pretrade_net_rr: bool = False,
    strategy_id_filter: str | None = None,
    _signal_cache: dict[int, tuple[dict[str, Any], dict[str, Any] | None]] | None = None,
) -> dict[str, Any]:
    """Use only closed signal bars; fill at next open and conservatively resolve intrabar ties."""
    if not isinstance(candles, list) or len(candles) < 80:
        raise ValueError("insufficient_backtest_candles")
    for value, name, minimum, maximum in (
        (fee_bps_per_side, "fee_bps_per_side", 0.0, 100.0),
        (slippage_bps_per_side, "slippage_bps_per_side", 0.0, 100.0),
        (risk_fraction_pct, "risk_fraction_pct", 0.01, 2.0),
        (leverage_cap, "leverage_cap", 1.0, 20.0),
        (stop_atr_multiplier, "stop_atr_multiplier", 0.1, 3.0),
        (target_move_multiplier, "target_move_multiplier", 0.5, MAX_RESEARCH_TARGET_MOVE_MULTIPLIER),
        (oos_split_fraction, "oos_split_fraction", 0.5, 0.9),
    ):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not minimum <= value <= maximum:
            raise ValueError(f"invalid_{name}")
    if target_horizon_minutes not in {15, 60, 240}:
        raise ValueError("invalid_target_horizon_minutes")
    if strategy_id_filter is not None and strategy_id_filter not in {'TREND_FOLLOWING', 'MOMENTUM', 'MEAN_REVERSION', 'BREAKOUT'}:
        raise ValueError('invalid_strategy_id_filter')
    if max_holding_candles is not None and (isinstance(max_holding_candles, bool) or not isinstance(max_holding_candles, int) or not 1 <= max_holding_candles <= 200):
        raise ValueError("invalid_max_holding_candles")
    if isinstance(minimum_oos_trades, bool) or not isinstance(minimum_oos_trades, int) or minimum_oos_trades < 1:
        raise ValueError("invalid_minimum_oos_trades")

    # The live objective is defined on contiguous, closed 15-minute candles only.
    previous_time = None
    for candle in candles:
        stamp = candle.get("time") if isinstance(candle, dict) else None
        if isinstance(stamp, bool) or not isinstance(stamp, int) or stamp % 900_000:
            raise ValueError("backtest_requires_aligned_15m_candles")
        if previous_time is not None and stamp - previous_time != 900_000:
            raise ValueError("backtest_requires_contiguous_15m_candles")
        previous_time = stamp

    events = funding_events or []
    normalized_events = []
    for event in events:
        if not isinstance(event, dict):
            continue
        try:
            stamp, rate = int(event["time"]), float(event["rate"])
            raw_period = str(event.get("period") or "").strip().upper()
            period_hours = float(raw_period[:-1].strip() if raw_period.endswith("H") else raw_period) if raw_period else None
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if stamp > 0 and math.isfinite(rate):
            normalized_events.append((stamp, rate, period_hours if period_hours and math.isfinite(period_hours) and period_hours > 0 else None))
    normalized_events.sort(key=lambda event: event[0])

    fee_rate = fee_bps_per_side / 10000.0
    slippage_rate = slippage_bps_per_side / 10000.0
    trades = []
    strategy_signal_diagnostics: dict[str, dict[str, int]] = {}
    if strategy_id_filter is not None:
        strategy_signal_diagnostics[strategy_id_filter] = {
            "directional_signals": 0, "edge_present": 0, "weak_edge": 0,
            "objective_unavailable": 0, "accepted_entries": 0,
            "net_economics_rejected": 0, "net_rr_below_minimum": 0,
            "funding_observation_unavailable": 0,
            "bars_evaluated": 0, "transitional_regime_bars": 0,
            "high_volatility_regime_bars": 0, "range_break_up_bars": 0,
            "range_break_down_bars": 0, "volume_confirmed_bars": 0,
            "breakout_condition_bars": 0,
            "range_break_directional_bars": 0,
            "volume_ratio_ge_1_0": 0, "volume_ratio_ge_1_1": 0,
            "volume_ratio_ge_1_25": 0, "volume_ratio_ge_1_5": 0,
            "volume_ratio_max": 0.0,
        }
    i = 59
    while i < len(candles) - 1:
        cached = _signal_cache.get(i) if _signal_cache is not None else None
        if cached is None:
            decision = select_regime_aware_strategy(_strategy_context_window(candles, i))
            side = decision["side"]
            objective = None
            if side in {"LONG", "SHORT"}:
                entry_index = i + 1
                entry_reference = float(candles[entry_index]["open"])
                if math.isfinite(entry_reference) and entry_reference > 0:
                    try:
                        objective = evaluate_multi_horizon_trade_objective(
                            _objective_context_window(candles, i, target_horizon_minutes),
                            side=side, entry_price=entry_reference,
                            horizon_minutes=target_horizon_minutes,
                            strategy_id=decision["strategy_id"], setup_score=decision["setup_score"],
                        )
                    except ValueError as exc:
                        raise ValueError(f"invalid_15m_objective_history:{exc}") from None
            if _signal_cache is not None:
                _signal_cache[i] = (decision, objective)
        else:
            decision, objective = cached
            side = decision["side"]
        if strategy_id_filter == "BREAKOUT":
            diagnostics = strategy_signal_diagnostics["BREAKOUT"]
            diagnostics["bars_evaluated"] += 1
            regime = decision.get("regime")
            features = decision.get("features") or {}
            if regime == "TRANSITIONAL":
                diagnostics["transitional_regime_bars"] += 1
            elif regime == "HIGH_VOLATILITY":
                diagnostics["high_volatility_regime_bars"] += 1
            try:
                close = float(candles[i]["close"])
                prior_high = float(features["prior_range_high"])
                prior_low = float(features["prior_range_low"])
                ret_5 = float(features["return_5_pct"])
                volume_ratio = float(features["volume_ratio"])
            except (KeyError, TypeError, ValueError, OverflowError):
                close = prior_high = prior_low = ret_5 = volume_ratio = float("nan")
            range_up = math.isfinite(close) and math.isfinite(prior_high) and close > prior_high
            range_down = math.isfinite(close) and math.isfinite(prior_low) and close < prior_low
            if range_up:
                diagnostics["range_break_up_bars"] += 1
            if range_down:
                diagnostics["range_break_down_bars"] += 1
            if range_up and math.isfinite(ret_5) and ret_5 > 0 or range_down and math.isfinite(ret_5) and ret_5 < 0:
                diagnostics["range_break_directional_bars"] += 1
            if regime in {"TRANSITIONAL", "HIGH_VOLATILITY"} and math.isfinite(volume_ratio):
                diagnostics["volume_ratio_max"] = max(diagnostics["volume_ratio_max"], volume_ratio)
                for threshold, key in (
                    (1.0, "volume_ratio_ge_1_0"),
                    (1.1, "volume_ratio_ge_1_1"),
                    (1.25, "volume_ratio_ge_1_25"),
                    (1.5, "volume_ratio_ge_1_5"),
                ):
                    if volume_ratio >= threshold:
                        diagnostics[key] += 1
            volume_threshold = 1.5 if regime == "HIGH_VOLATILITY" else 1.25
            volume_confirmed = (
                regime in {"TRANSITIONAL", "HIGH_VOLATILITY"}
                and math.isfinite(volume_ratio) and volume_ratio >= volume_threshold
            )
            if volume_confirmed:
                diagnostics["volume_confirmed_bars"] += 1
            breakout_condition = volume_confirmed and (
                (range_up and math.isfinite(ret_5) and ret_5 > 0)
                or (range_down and math.isfinite(ret_5) and ret_5 < 0)
            )
            if breakout_condition:
                diagnostics["breakout_condition_bars"] += 1
        if side in {"LONG", "SHORT"} and (
            strategy_id_filter is None or decision.get("strategy_id") == strategy_id_filter
        ):
            strategy_key = str(decision.get("strategy_id") or "UNKNOWN")
            diagnostics = strategy_signal_diagnostics.setdefault(
                strategy_key,
                {"directional_signals": 0, "edge_present": 0, "weak_edge": 0, "objective_unavailable": 0, "accepted_entries": 0, "net_economics_rejected": 0, "net_rr_below_minimum": 0, "funding_observation_unavailable": 0},
            )
            diagnostics["directional_signals"] += 1
            objective_status = objective.get("status") if isinstance(objective, dict) else None
            if objective_status in {"15M_EDGE_PRESENT", "MULTI_HORIZON_EDGE_PRESENT"}:
                diagnostics["edge_present"] += 1
            elif objective_status == "WEAK_15M_DIRECTIONAL_EDGE":
                diagnostics["weak_edge"] += 1
            else:
                diagnostics["objective_unavailable"] += 1
        if side not in {"LONG", "SHORT"}:
            i += 1
            continue
        if strategy_id_filter is not None and decision.get("strategy_id") != strategy_id_filter:
            i += 1
            continue
        entry_index = i + 1
        entry_reference = float(candles[entry_index]["open"])
        if not math.isfinite(entry_reference) or entry_reference <= 0:
            i += 1
            continue
        if objective is None or objective.get("status") not in {"15M_EDGE_PRESENT", "MULTI_HORIZON_EDGE_PRESENT"}:
            i += 1
            continue
        objective_atr = float(objective.get("atr_horizon") or objective.get("atr_15m") or decision["atr"])
        distance = max(objective_atr * stop_atr_multiplier, entry_reference * 0.001)
        stop = entry_reference - distance if side == "LONG" else entry_reference + distance
        # Research-only scaling of the model's directional target. The
        # default 1.0 preserves the production objective; comparison grids
        # evaluate alternative distances without changing live parameters.
        target = entry_reference + (
            float(objective["target_price"]) - entry_reference
        ) * target_move_multiplier
        if not math.isfinite(target) or target <= 0:
            raise ValueError("invalid_scaled_15m_target")
        target_distance = abs(target - entry_reference)
        gross_reward_risk = target_distance / distance if distance > 0 else 0.0
        funding_rate_at_entry, funding_periods_at_entry, funding_observation_available = _projected_funding_at_entry(
            normalized_events, signal_time_ms=int(candles[i]["time"]), side=side,
        )
        pretrade_net_rr, pretrade_net_reward_pct, pretrade_net_loss_pct = _pretrade_net_reward_risk(
            side=side, entry=entry_reference, stop=stop, target=target,
            fee_rate=fee_rate, slippage_rate=slippage_rate,
            funding_rate=funding_rate_at_entry, funding_periods=funding_periods_at_entry,
        )
        signal_diagnostics = strategy_signal_diagnostics[str(decision.get("strategy_id") or "UNKNOWN")]
        if enforce_pretrade_net_rr and not funding_observation_available:
            signal_diagnostics["net_economics_rejected"] = signal_diagnostics.get("net_economics_rejected", 0) + 1
            signal_diagnostics["funding_observation_unavailable"] = signal_diagnostics.get("funding_observation_unavailable", 0) + 1
            i += 1
            continue
        if enforce_pretrade_net_rr and (pretrade_net_reward_pct <= 0 or pretrade_net_rr < MIN_SHADOW_NET_REWARD_RISK_RATIO):
            signal_diagnostics["net_economics_rejected"] = signal_diagnostics.get("net_economics_rejected", 0) + 1
            signal_diagnostics["net_rr_below_minimum"] = signal_diagnostics.get("net_rr_below_minimum", 0) + 1
            i += 1
            continue
        signal_diagnostics["accepted_entries"] += 1
        exit_index = (
            len(candles) - 1 if max_holding_candles is None
            else min(entry_index + max_holding_candles, len(candles) - 1)
        )
        exit_reference = float(candles[exit_index]["close"])
        exit_reason = "OPEN_AT_DATA_END" if max_holding_candles is None else "MAX_HOLD"
        for j in range(entry_index, exit_index + 1):
            bar = candles[j]
            hit_stop = bar["low"] <= stop if side == "LONG" else bar["high"] >= stop
            hit_target = bar["high"] >= target if side == "LONG" else bar["low"] <= target
            if hit_stop:
                exit_index, exit_reference, exit_reason = j, stop, "STOP_LOSS"
                break
            if hit_target:
                exit_index, exit_reference, exit_reason = j, target, "TAKE_PROFIT"
                break

        entry_fill = entry_reference * (1 + slippage_rate if side == "LONG" else 1 - slippage_rate)
        exit_fill = exit_reference * (1 - slippage_rate if side == "LONG" else 1 + slippage_rate)
        direction = 1.0 if side == "LONG" else -1.0
        gross_pct = (exit_fill / entry_fill - 1.0) * direction * 100
        fees_pct = fee_rate * (entry_fill + exit_fill) / entry_fill * 100
        applicable = [rate for stamp, rate, _period_hours in normalized_events if candles[entry_index]["time"] < stamp <= candles[exit_index]["time"]]
        funding_pnl_pct = sum((-rate if side == "LONG" else rate) * 100 for rate in applicable)
        net_pct = gross_pct - fees_pct + funding_pnl_pct

        # Evaluate target and stop economics symmetrically with adverse fills and fees.
        target_fill = target * (1 - slippage_rate if side == "LONG" else 1 + slippage_rate)
        stop_fill = stop * (1 - slippage_rate if side == "LONG" else 1 + slippage_rate)
        target_gross_pct = (target_fill / entry_fill - 1.0) * direction * 100
        stop_gross_pct = (stop_fill / entry_fill - 1.0) * direction * 100
        target_fees_pct = fee_rate * (entry_fill + target_fill) / entry_fill * 100
        stop_fees_pct = fee_rate * (entry_fill + stop_fill) / entry_fill * 100
        adverse_funding_pct = max(0.0, -funding_pnl_pct)
        net_target_reward_pct = target_gross_pct - target_fees_pct - adverse_funding_pct
        net_stop_loss_pct = abs(stop_gross_pct) + stop_fees_pct + adverse_funding_pct
        net_reward_risk_ratio = (
            net_target_reward_pct / net_stop_loss_pct if net_stop_loss_pct > 0 else None
        )
        trades.append({
            "funding_coverage_verified": bool(funding_coverage_verified),
            "net_return_is_fully_cost_adjusted": bool(funding_coverage_verified),
            "strategy_id": decision["strategy_id"],
            "strategy_version": decision["strategy_version"],
            "regime": decision["regime"],
            "side": side,
            "signal_time": candles[i]["time"],
            "entry_time": candles[entry_index]["time"],
            "exit_time": candles[exit_index]["time"],
            "entry_price": round(entry_fill, 10),
            "entry_reference_price": round(entry_reference, 10),
            "exit_price": round(exit_fill, 10),
            "stop_price": round(stop, 10),
            "target_price": round(target, 10),
            "target_move_multiplier": target_move_multiplier,
            "target_horizon_minutes": target_horizon_minutes,
            "target_move_atr": objective["expected_move_atr"],
            "stop_atr_basis": "TARGET_HORIZON_ATR",
            "gross_reward_risk_ratio": round(gross_reward_risk, 5),
            "net_target_reward_pct": round(net_target_reward_pct, 5),
            "net_stop_loss_pct": round(net_stop_loss_pct, 5),
            "net_reward_risk_ratio": round(net_reward_risk_ratio, 5) if net_reward_risk_ratio is not None else None,
            "pretrade_net_reward_risk_ratio": round(pretrade_net_rr, 5),
            "pretrade_net_target_reward_pct": round(pretrade_net_reward_pct, 5),
            "pretrade_net_stop_loss_pct": round(pretrade_net_loss_pct, 5),
            "pretrade_funding_rate": round(funding_rate_at_entry, 8),
            "pretrade_funding_rate_source": "LAST_SETTLED_TOOBIT_RATE_PROXY" if funding_observation_available else "UNAVAILABLE",
            "pretrade_funding_periods_assumed": funding_periods_at_entry,
            "pretrade_funding_observation_available": funding_observation_available,
            "target_hit": bool(exit_reason == "TAKE_PROFIT"),
            "target_hit_within_15m": bool(target_horizon_minutes == 15 and exit_reason == "TAKE_PROFIT" and exit_index == entry_index),
            "holding_candles": exit_index - entry_index + 1,
            "exit_reason": exit_reason,
            "is_closed": exit_reason in {"STOP_LOSS", "TAKE_PROFIT", "MAX_HOLD"},
            "gross_return_pct": round(gross_pct, 5),
            "fees_pct": round(fees_pct, 5),
            "slippage_pct": round(2 * slippage_rate * 100, 5),
            "funding_pnl_pct": round(funding_pnl_pct, 5),
            "net_return_pct": round(net_pct, 5),
            "funding_events": len(applicable),
        })
        i = exit_index + 1

    split_index = max(1, min(len(candles) - 1, int(len(candles) * oos_split_fraction)))
    split_time = int(candles[split_index]["time"])
    closed_trades = [trade for trade in trades if trade.get("is_closed") is True]
    open_at_data_end = [trade for trade in trades if trade.get("exit_reason") == "OPEN_AT_DATA_END"]
    in_sample = [t for t in closed_trades if t["exit_time"] < split_time]
    out_of_sample = [t for t in closed_trades if t["entry_time"] >= split_time]
    oos_open_at_data_end = [t for t in open_at_data_end if t["entry_time"] >= split_time]
    crossing = [t for t in closed_trades if t not in in_sample and t not in out_of_sample]

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for trade in closed_trades:
        grouped[(trade["strategy_id"], trade["regime"])].append(trade)
    strategy_groups = []
    for (strategy_id, regime), items in sorted(grouped.items()):
        stats = _metrics(items, risk_fraction_pct=risk_fraction_pct, leverage_cap=leverage_cap)
        strategy_groups.append({"strategy_id": strategy_id, "regime": regime, **stats})

    oos_metrics = _metrics(out_of_sample, risk_fraction_pct=risk_fraction_pct, leverage_cap=leverage_cap)
    oos_metrics.update(_exit_reason_summary(out_of_sample))
    oos_attempts = len(out_of_sample) + len(open_at_data_end)
    oos_metrics["open_at_data_end_count"] = len(open_at_data_end)
    oos_metrics["open_at_data_end_oos_entry_count"] = len(oos_open_at_data_end)
    oos_metrics["open_at_data_end_pct"] = round(len(open_at_data_end) * 100 / oos_attempts, 2) if oos_attempts else None

    # Attribute only chronological holdout trades to strategy/regime groups.
    # Full-history strategy aggregates remain available separately above.
    oos_grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for trade in out_of_sample:
        oos_grouped[(trade["strategy_id"], trade["regime"])].append(trade)
    oos_strategy_groups = []
    oos_by_strategy: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for (strategy_id, regime), items in sorted(oos_grouped.items()):
        stats = _metrics(items, risk_fraction_pct=risk_fraction_pct, leverage_cap=leverage_cap)
        oos_strategy_groups.append({"strategy_id": strategy_id, "regime": regime, **stats})
        oos_by_strategy[strategy_id].extend(items)
    oos_strategy_metrics = [
        {"strategy_id": strategy_id, **_metrics(items, risk_fraction_pct=risk_fraction_pct, leverage_cap=leverage_cap)}
        for strategy_id, items in sorted(oos_by_strategy.items())
    ]

    # Five disjoint test windows entirely inside the chronological holdout.
    # The signal engine is causal/rule-based; this is rolling OOS evaluation,
    # not parameter fitting or evidence of an expanding trained model.
    walk_forward_folds = []
    walk_start_index = split_index
    walk_end_index = len(candles)
    fold_width = max(1, math.ceil((walk_end_index - walk_start_index) / 5))
    for fold_index in range(5):
        start_index = walk_start_index + fold_index * fold_width
        end_index = walk_end_index if fold_index == 4 else min(walk_end_index, start_index + fold_width)
        if start_index >= walk_end_index:
            continue
        start_time = int(candles[start_index]["time"])
        end_time = (
            int(candles[end_index]["time"]) if end_index < walk_end_index
            else int(candles[-1]["time"]) + 1
        )
        fold_trades = [
            trade for trade in closed_trades
            if trade["entry_time"] >= start_time and trade["exit_time"] < end_time
        ]
        fold_by_strategy: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for trade in fold_trades:
            fold_by_strategy[str(trade["strategy_id"])].append(trade)
        fold_strategy_metrics = [
            {"strategy_id": strategy_id, **_metrics(items, risk_fraction_pct=risk_fraction_pct, leverage_cap=leverage_cap)}
            for strategy_id, items in sorted(fold_by_strategy.items())
        ]
        walk_forward_folds.append({
            "fold": fold_index + 1,
            "test_start_time_ms": start_time,
            "test_end_time_ms": end_time,
            **_metrics(fold_trades, risk_fraction_pct=risk_fraction_pct, leverage_cap=leverage_cap),
            **_exit_reason_summary(fold_trades),
            "strategy_performance": fold_strategy_metrics,
        })
    sample_status = "ok" if oos_metrics["trades"] >= minimum_oos_trades else "insufficient_oos_sample"
    result_status = sample_status if funding_coverage_verified else "funding_coverage_unverified"
    return {
        "status": result_status,
        "sample_status": sample_status,
        "net_metrics_status": (
            "COMPLETE_FUNDING_COVERAGE_VERIFIED"
            if funding_coverage_verified
            else "OBSERVED_FUNDING_ONLY_NOT_VALID_FOR_PROFITABILITY_CLAIMS"
        ),
        "funding_coverage_verified": bool(funding_coverage_verified),
        "mode": "REGIME_ADAPTIVE_NEXT_BAR_BACKTEST",
        "strategy_version": "samer-multi-model-v1",
        "strategy_id_filter": strategy_id_filter,
        "trade_objective_policy": f"samer-{target_horizon_minutes}m-objective",
        "target_horizon_minutes": target_horizon_minutes,
        "stop_distance_policy": "fixed_atr_multiple_parameterized_for_out_of_sample_geometry_comparison",
        "stop_atr_multiplier": stop_atr_multiplier,
        "target_move_multiplier": target_move_multiplier,
        "pretrade_net_rr_gate_enforced": enforce_pretrade_net_rr,
        "candles_used": len(candles),
        "split_time_ms": split_time,
        "validation": {
            "method": "chronological_holdout",
            "in_sample": _metrics(in_sample, risk_fraction_pct=risk_fraction_pct, leverage_cap=leverage_cap),
            "out_of_sample": oos_metrics,
            "minimum_oos_trades": minimum_oos_trades,
            "sample_status": "SCREENING_ONLY" if oos_metrics["trades"] < minimum_oos_trades else "REQUIRES_WALK_FORWARD_AND_SHADOW_CONFIRMATION",
            "excluded_boundary_trades": len(crossing),
            "open_at_data_end_trades": len(open_at_data_end),
            "walk_forward": {
                "method": "five_non_overlapping_chronological_oos_windows_no_parameter_fitting",
                "folds": walk_forward_folds,
                "folds_with_trades": sum(1 for fold in walk_forward_folds if fold["trades"] > 0),
                "automatic_parameter_tuning": False,
            },
        },
        "strategy_performance": strategy_groups,
        "out_of_sample_strategy_performance": oos_strategy_groups,
        "out_of_sample_strategy_metrics": oos_strategy_metrics,
        "strategy_signal_diagnostics": strategy_signal_diagnostics,
        "trades_detail": trades[-200:],
        "assumptions": {
            "signal_bar": "validated_closed_candle_only",
            "entry": "next_candle_open",
            "intrabar_ambiguity": "stop_loss_first",
            "fees": "adverse_taker_fee_both_sides",
            "slippage": "adverse_entry_and_exit",
            "funding": ("complete_history_verified" if funding_coverage_verified else "observed_settlement_events_only; coverage unverified; net metrics are screening-only"),
            "position_sizing": "0.5_percent_equity_risk_budget; 3x leverage cap",
            "target_horizon_minutes": target_horizon_minutes,
            "max_holding_candles": max_holding_candles,
            "automatic_live_parameter_promotion": False,
            "stop_geometry_validation": "research_only; compare identical candles and costs; never auto-promote",
            "target_hit_rate_pct": round(
                sum(1 for trade in closed_trades if trade["target_hit"]) / len(closed_trades) * 100, 2
            ) if closed_trades else None,
            "mean_gross_reward_risk_ratio": round(
                sum(trade["gross_reward_risk_ratio"] for trade in closed_trades) / len(closed_trades), 5
            ) if closed_trades else None,
            "mean_net_reward_risk_ratio": round(
                sum(trade["net_reward_risk_ratio"] for trade in closed_trades if trade["net_reward_risk_ratio"] is not None)
                / max(1, sum(1 for trade in closed_trades if trade["net_reward_risk_ratio"] is not None)), 5
            ) if closed_trades else None,
            "trades_with_non_positive_net_target_reward": sum(1 for trade in closed_trades if trade["net_target_reward_pct"] <= 0),
            "mean_holding_candles": round(
                sum(trade["holding_candles"] for trade in closed_trades) / len(closed_trades), 3
            ) if closed_trades else None,
        },
        "warning": "Historical simulation is not proof of future profitability. Validate with walk-forward, out-of-sample, and shadow results before promoting strategy changes.",
    }


def compare_stop_geometry_out_of_sample(
    candles: list[dict[str, Any]], *,
    stop_atr_multipliers: tuple[float, ...] = (0.25, 0.35, 0.5, 0.75, 1.0, 1.5),
    fee_bps_per_side: float = 5.0,
    slippage_bps_per_side: float = 2.0,
    funding_events: list[dict[str, Any]] | None = None,
    funding_coverage_verified: bool = False,
    minimum_oos_trades: int = 20,
) -> dict[str, Any]:
    """Compare stop geometry on identical data/costs; research only, never promote automatically."""
    if not isinstance(stop_atr_multipliers, tuple) or not stop_atr_multipliers:
        raise ValueError("invalid_stop_geometry_grid")
    normalized: list[float] = []
    for value in stop_atr_multipliers:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("invalid_stop_geometry_grid")
        candidate = float(value)
        if not math.isfinite(candidate) or not 0.1 <= candidate <= 3.0:
            raise ValueError("invalid_stop_geometry_grid")
        if candidate in normalized:
            raise ValueError("duplicate_stop_geometry_value")
        normalized.append(candidate)
    if 1.5 not in normalized:
        normalized.append(1.5)
    comparisons = []
    signal_cache: dict[int, tuple[dict[str, Any], dict[str, Any] | None]] = {}
    for multiplier in sorted(normalized):
        result = run_regime_adaptive_backtest(
            candles,
            fee_bps_per_side=fee_bps_per_side,
            slippage_bps_per_side=slippage_bps_per_side,
            funding_events=funding_events,
            funding_coverage_verified=funding_coverage_verified,
            minimum_oos_trades=minimum_oos_trades,
            stop_atr_multiplier=multiplier,
            enforce_pretrade_net_rr=True,
            _signal_cache=signal_cache,
        )
        oos = result["validation"]["out_of_sample"]
        folds = result["validation"]["walk_forward"]["folds"]
        folds_with_trades = [fold for fold in folds if fold["trades"] > 0]
        positive_folds = sum(1 for fold in folds_with_trades if (fold["net_return_pct"] or 0) > 0)
        enough_sample = oos["trades"] >= minimum_oos_trades
        funding_verified = result["funding_coverage_verified"] is True
        comparisons.append({
            "stop_atr_multiplier": multiplier,
            "status": result["status"],
            "funding_coverage_verified": funding_verified,
            "out_of_sample": oos,
            "walk_forward": {
                "folds_with_trades": len(folds_with_trades),
                "positive_net_return_folds": positive_folds,
                "folds": folds,
            },
            "sample_adequate": enough_sample,
            "candidate_for_shadow_only": _shadow_candidate_eligible(
                oos, funding_verified=funding_verified, enough_sample=enough_sample,
                active_folds=len(folds_with_trades), positive_folds=positive_folds,
            ),
        })
    return {
        "mode": "STOP_GEOMETRY_OUT_OF_SAMPLE_COMPARISON",
        "candles_used": len(candles),
        "same_data_and_costs_for_all_candidates": True,
        "automatic_parameter_promotion": False,
        "shadow_minimum_net_reward_risk_ratio": MIN_SHADOW_NET_REWARD_RISK_RATIO,
        "live_execution_changed": False,
        "live_stop_policy_changed": False,
        "funding_coverage_verified": bool(funding_coverage_verified),
        "comparisons": comparisons,
        "warning": (
            "A candidate is only eligible for shadow testing after adequate OOS and walk-forward results "
            "with verified full funding coverage. No result authorizes live promotion by itself."
        ),
    }


def compare_exit_geometry_out_of_sample(
    candles: list[dict[str, Any]], *,
    stop_atr_multipliers: tuple[float, ...] = (0.5, 0.75, 1.0, 1.5, 2.0, 2.5, 3.0),
    target_move_multipliers: tuple[float, ...] = (0.75, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 5.0, 6.0),
    fee_bps_per_side: float = 5.0,
    slippage_bps_per_side: float = 2.0,
    funding_events: list[dict[str, Any]] | None = None,
    funding_coverage_verified: bool = False,
    minimum_oos_trades: int = 20,
    strategy_id_filter: str | None = None,
    target_horizon_minutes: int = 15,
    max_holding_candles: int | None = None,
) -> dict[str, Any]:
    """Research a joint stop/target grid on identical data and costs; never promote automatically."""
    if target_horizon_minutes not in {15, 60, 240}:
        raise ValueError("invalid_target_horizon_minutes")
    if strategy_id_filter is not None and strategy_id_filter not in {"TREND_FOLLOWING", "MOMENTUM", "MEAN_REVERSION", "BREAKOUT"}:
        raise ValueError("invalid_strategy_id_filter")
    if not isinstance(stop_atr_multipliers, tuple) or not stop_atr_multipliers:
        raise ValueError("invalid_exit_geometry_stop_grid")
    if not isinstance(target_move_multipliers, tuple) or not target_move_multipliers:
        raise ValueError("invalid_exit_geometry_target_grid")
    stops: list[float] = []
    targets: list[float] = []
    for value, destination, lower, upper, error in (
        *((value, stops, 0.1, 3.0, "invalid_exit_geometry_stop_grid") for value in stop_atr_multipliers),
        *((value, targets, 0.5, MAX_RESEARCH_TARGET_MOVE_MULTIPLIER, "invalid_exit_geometry_target_grid") for value in target_move_multipliers),
    ):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(error)
        number = float(value)
        if not math.isfinite(number) or not lower <= number <= upper or number in destination:
            raise ValueError(error)
        destination.append(number)
    if 1.5 not in stops:
        stops.append(1.5)
    if 1.0 not in targets:
        targets.append(1.0)

    comparisons = []
    strategy_signal_diagnostics: dict[str, dict[str, int]] = {}
    signal_cache: dict[int, tuple[dict[str, Any], dict[str, Any] | None]] = {}
    for stop_multiplier in sorted(stops):
        for target_multiplier in sorted(targets):
            result = run_regime_adaptive_backtest(
                candles,
                fee_bps_per_side=fee_bps_per_side,
                slippage_bps_per_side=slippage_bps_per_side,
                funding_events=funding_events,
                funding_coverage_verified=funding_coverage_verified,
                minimum_oos_trades=minimum_oos_trades,
                stop_atr_multiplier=stop_multiplier,
                target_move_multiplier=target_multiplier,
                target_horizon_minutes=target_horizon_minutes,
                max_holding_candles=max_holding_candles,
                enforce_pretrade_net_rr=True,
                strategy_id_filter=strategy_id_filter,
                _signal_cache=signal_cache,
            )
            if not strategy_signal_diagnostics:
                strategy_signal_diagnostics = result.get("strategy_signal_diagnostics", {})
            oos = result["validation"]["out_of_sample"]
            folds = result["validation"]["walk_forward"]["folds"]
            active_folds = [fold for fold in folds if fold["trades"] > 0]
            positive_folds = sum(
                1 for fold in active_folds if (fold["net_return_pct"] or 0) > 0
            )
            enough_sample = oos["trades"] >= minimum_oos_trades
            funding_verified = result["funding_coverage_verified"] is True
            strategy_candidates = []
            for strategy_oos in result.get("out_of_sample_strategy_metrics", []):
                strategy_id = strategy_oos["strategy_id"]
                strategy_active_folds = []
                for fold in folds:
                    fold_strategy = next(
                        (item for item in fold.get("strategy_performance", []) if item.get("strategy_id") == strategy_id),
                        None,
                    )
                    if fold_strategy and fold_strategy.get("trades", 0) > 0:
                        strategy_active_folds.append(fold_strategy)
                strategy_positive_folds = sum(
                    1 for fold in strategy_active_folds if (fold.get("net_return_pct") or 0) > 0
                )
                strategy_enough_sample = strategy_oos.get("trades", 0) >= minimum_oos_trades
                strategy_candidates.append({
                    **strategy_oos,
                    "walk_forward": {
                        "folds_with_trades": len(strategy_active_folds),
                        "positive_net_return_folds": strategy_positive_folds,
                    },
                    "sample_adequate": strategy_enough_sample,
                    "candidate_for_shadow_only": _shadow_candidate_eligible(
                        strategy_oos, funding_verified=funding_verified,
                        enough_sample=strategy_enough_sample,
                        active_folds=len(strategy_active_folds),
                        positive_folds=strategy_positive_folds,
                    ),
                })
            comparisons.append({
                "strategy_id_filter": strategy_id_filter,
                "stop_atr_multiplier": stop_multiplier,
                "target_move_multiplier": target_multiplier,
                "target_horizon_minutes": target_horizon_minutes,
                "status": result["status"],
                "funding_coverage_verified": funding_verified,
                "out_of_sample": oos,
                "out_of_sample_strategy_metrics": strategy_candidates,
                "walk_forward": {
                    "folds_with_trades": len(active_folds),
                    "positive_net_return_folds": positive_folds,
                    "folds": folds,
                },
                "sample_adequate": enough_sample,
                "candidate_for_shadow_only": _shadow_candidate_eligible(
                    oos, funding_verified=funding_verified, enough_sample=enough_sample,
                    active_folds=len(active_folds), positive_folds=positive_folds,
                ),
            })
    return {
        "mode": "STRATEGY_FILTERED_JOINT_STOP_TARGET_GEOMETRY" if strategy_id_filter else "JOINT_STOP_TARGET_GEOMETRY_OUT_OF_SAMPLE_COMPARISON",
        "target_horizon_minutes": target_horizon_minutes,
        "max_holding_candles": max_holding_candles,
        "pretrade_net_rr_gate_enforced": True,
        "strategy_id_filter": strategy_id_filter,
        "candles_used": len(candles),
        "same_data_and_costs_for_all_candidates": True,
        "automatic_parameter_promotion": False,
        "shadow_minimum_net_reward_risk_ratio": MIN_SHADOW_NET_REWARD_RISK_RATIO,
        "live_execution_changed": False,
        "live_stop_policy_changed": False,
        "live_target_policy_changed": False,
        "funding_coverage_verified": bool(funding_coverage_verified),
        "stop_multipliers_tested": sorted(stops),
        "target_move_multipliers_tested": sorted(targets),
        "comparisons": comparisons,
        "strategy_signal_diagnostics": strategy_signal_diagnostics,
        "warning": (
            "A candidate is only eligible for shadow testing after adequate OOS and walk-forward results "
            "with verified full funding coverage. No result authorizes live promotion by itself."
        ),
    }


 
def compare_strategy_exit_geometry_out_of_sample(
    candles: list[dict[str, Any]], *,
    stop_atr_multipliers: tuple[float, ...] = (0.5, 0.75, 1.0, 1.5, 2.0, 2.5, 3.0),
    target_move_multipliers: tuple[float, ...] = (0.75, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 5.0, 6.0),
    fee_bps_per_side: float = 5.0,
    slippage_bps_per_side: float = 2.0,
    funding_events: list[dict[str, Any]] | None = None,
    funding_coverage_verified: bool = False,
    minimum_oos_trades: int = 20,
) -> dict[str, Any]:
    """Compare exit grids independently for each strategy; research only."""
    strategy_ids = ("TREND_FOLLOWING", "MOMENTUM", "MEAN_REVERSION", "BREAKOUT")
    results = {}
    for strategy_id in strategy_ids:
        results[strategy_id] = compare_exit_geometry_out_of_sample(
            candles,
            stop_atr_multipliers=stop_atr_multipliers,
            target_move_multipliers=target_move_multipliers,
            fee_bps_per_side=fee_bps_per_side,
            slippage_bps_per_side=slippage_bps_per_side,
            funding_events=funding_events,
            funding_coverage_verified=funding_coverage_verified,
            minimum_oos_trades=minimum_oos_trades,
            strategy_id_filter=strategy_id,
        )
    return {
        "mode": "PER_STRATEGY_JOINT_STOP_TARGET_GEOMETRY_OUT_OF_SAMPLE",
        "candles_used": len(candles),
        "same_data_and_costs_for_all_strategies": True,
        "automatic_parameter_promotion": False,
        "live_execution_changed": False,
        "live_stop_policy_changed": False,
        "live_target_policy_changed": False,
        "funding_coverage_verified": bool(funding_coverage_verified),
        "strategy_results": results,
        "warning": "Strategy-isolated historical screening only; require adequate OOS sample, positive net economics, verified funding, walk-forward consistency and shadow validation.",
    }



def compare_multi_horizon_exit_geometry_out_of_sample(
    candles: list[dict[str, Any]], *,
    stop_atr_multipliers: tuple[float, ...] = (0.5, 0.75, 1.0, 1.5, 2.0, 2.5, 3.0),
    target_move_multipliers: tuple[float, ...] = (0.75, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 5.0, 6.0),
    fee_bps_per_side: float = 5.0,
    slippage_bps_per_side: float = 2.0,
    funding_events: list[dict[str, Any]] | None = None,
    funding_coverage_verified: bool = False,
    minimum_oos_trades: int = 20,
    strategy_id_filter: str | None = None,
) -> dict[str, Any]:
    """Compare 15m/1h/4h objectives with horizon-matched ATR stops and no synthetic time exit."""
    horizons = {15: None, 60: None, 240: None}
    results = {}
    for horizon, max_hold in horizons.items():
        results[str(horizon)] = compare_exit_geometry_out_of_sample(
            candles,
            stop_atr_multipliers=stop_atr_multipliers,
            target_move_multipliers=target_move_multipliers,
            fee_bps_per_side=fee_bps_per_side,
            slippage_bps_per_side=slippage_bps_per_side,
            funding_events=funding_events,
            funding_coverage_verified=funding_coverage_verified,
            minimum_oos_trades=minimum_oos_trades,
            strategy_id_filter=strategy_id_filter,
            target_horizon_minutes=horizon,
            max_holding_candles=max_hold,
        )
    return {
        "mode": "MULTI_HORIZON_15M_1H_4H_EXIT_GEOMETRY_OUT_OF_SAMPLE",
        "candles_used": len(candles),
        "horizons_minutes": [15, 60, 240],
        "same_data_and_costs_for_all_horizons": True,
        "strategy_id_filter": strategy_id_filter,
        "automatic_parameter_promotion": False,
        "live_execution_changed": False,
        "live_stop_policy_changed": False,
        "live_target_policy_changed": False,
        "funding_coverage_verified": bool(funding_coverage_verified),
        "horizon_results": results,
        "warning": "Research only. Higher-timeframe bars are formed only from fully closed 15m candles; entry remains next 15m open; stop and target use the same horizon ATR; no automatic live promotion.",
    }
