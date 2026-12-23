"""Deterministic, read-only multi-agent research layer for SAMER.

Agents consume one immutable, caller-validated Toobit snapshot. They never perform
network I/O, mutate positions, or submit/cancel orders. Missing/stale evidence
fails closed to NO_TRADE. Scores are heuristic evidence scores, never probabilities.
"""
from __future__ import annotations

import math
from typing import Any, Mapping

VERSION = "1.0"
_INTERVALS = {"5m": 300_000, "15m": 900_000, "1h": 3_600_000}


class ResearchInputError(ValueError):
    """Snapshot evidence is malformed, incomplete, or unsafe to interpret."""


def _number(value: Any, field: str, *, minimum: float | None = None,
            maximum: float | None = None) -> float:
    if isinstance(value, bool) or value is None:
        raise ResearchInputError(f"invalid_{field}")
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ResearchInputError(f"invalid_{field}") from None
    if not math.isfinite(result):
        raise ResearchInputError(f"invalid_{field}")
    if minimum is not None and result < minimum:
        raise ResearchInputError(f"invalid_{field}")
    if maximum is not None and result > maximum:
        raise ResearchInputError(f"invalid_{field}")
    return result


def _ema(values: list[float], period: int) -> float:
    if len(values) < period:
        raise ResearchInputError("insufficient_candles")
    alpha = 2.0 / (period + 1.0)
    value = sum(values[:period]) / period
    for item in values[period:]:
        value = alpha * item + (1.0 - alpha) * value
    return value


def _validated_candles(snapshot: Mapping[str, Any], timeframe: str,
                       now_ms: int, max_age_intervals: int) -> list[dict[str, float]]:
    market = snapshot.get("market")
    if not isinstance(market, Mapping):
        raise ResearchInputError("missing_market_snapshot")
    candles_by_tf = market.get("candles")
    if not isinstance(candles_by_tf, Mapping):
        raise ResearchInputError("missing_candles")
    rows = candles_by_tf.get(timeframe)
    interval = _INTERVALS[timeframe]
    if not isinstance(rows, list) or len(rows) < 30:
        raise ResearchInputError(f"insufficient_{timeframe}_candles")
    parsed: list[dict[str, float]] = []
    previous_time = -1
    for row in rows:
        if not isinstance(row, Mapping):
            raise ResearchInputError("invalid_candle")
        stamp = row.get("time")
        if isinstance(stamp, bool) or not isinstance(stamp, int) or stamp < 0:
            raise ResearchInputError("invalid_candle_timestamp")
        if stamp <= previous_time or stamp % interval:
            raise ResearchInputError("invalid_candle_sequence")
        previous_time = stamp
        candle = {"time": float(stamp)}
        for key in ("open", "high", "low", "close", "volume"):
            candle[key] = _number(row.get(key), f"candle_{key}", minimum=0.0)
        if min(candle["open"], candle["high"], candle["low"], candle["close"]) <= 0:
            raise ResearchInputError("invalid_candle_price")
        if (candle["high"] < candle["low"] or
                candle["high"] < max(candle["open"], candle["close"]) or
                candle["low"] > min(candle["open"], candle["close"])):
            raise ResearchInputError("invalid_candle_ohlc")
        parsed.append(candle)
    if any(int(b["time"] - a["time"]) != interval for a, b in zip(parsed, parsed[1:])):
        raise ResearchInputError("candle_sequence_has_gap")
    last_end = int(parsed[-1]["time"]) + interval
    if last_end > now_ms:
        raise ResearchInputError("forming_candle")
    if now_ms - last_end > interval * max_age_intervals:
        raise ResearchInputError("stale_candles")
    return parsed


def _agent(name: str, status: str, direction: str, score: float,
           evidence: list[dict[str, Any]], concerns: list[str] | None = None) -> dict[str, Any]:
    return {
        "agent": name, "status": status, "direction": direction,
        "evidence_score": round(max(0.0, min(1.0, score)), 4),
        "evidence": evidence, "concerns": concerns or [],
    }


def trend_agent(snapshot: Mapping[str, Any], now_ms: int) -> dict[str, Any]:
    evidence: list[dict[str, Any]] = []
    votes: list[str] = []
    try:
        for tf in ("5m", "15m", "1h"):
            candles = _validated_candles(snapshot, tf, now_ms, 2)
            closes = [c["close"] for c in candles]
            fast, slow = _ema(closes[-60:], 9), _ema(closes[-60:], 21)
            last = closes[-1]
            direction = ("LONG" if fast > slow and last > fast else
                         "SHORT" if fast < slow and last < fast else "NEUTRAL")
            spread = abs(fast - slow) / last
            evidence.append({"timeframe": tf, "direction": direction,
                             "ema9": round(fast, 8), "ema21": round(slow, 8),
                             "normalized_spread": round(spread, 8),
                             "last_closed_candle_ms": int(candles[-1]["time"])})
            votes.append(direction)
        directional = [v for v in votes if v != "NEUTRAL"]
        if len(directional) < 2 or len(set(directional)) != 1:
            return _agent("trend", "CONFLICT", "NEUTRAL", 0.0, evidence,
                          ["timeframe_trend_not_aligned"])
        direction = directional[0]
        score = len(directional) / 3
        return _agent("trend", "OK", direction, score, evidence)
    except ResearchInputError as exc:
        return _agent("trend", "BLOCKED", "NEUTRAL", 0.0, evidence, [str(exc)])


def technical_agent(snapshot: Mapping[str, Any], now_ms: int) -> dict[str, Any]:
    evidence: list[dict[str, Any]] = []
    try:
        candles = _validated_candles(snapshot, "15m", now_ms, 2)
        closes = [c["close"] for c in candles]
        gains: list[float] = []
        losses: list[float] = []
        for left, right in zip(closes[-15:-1], closes[-14:]):
            change = right - left
            gains.append(max(change, 0.0))
            losses.append(max(-change, 0.0))
        avg_gain, avg_loss = sum(gains) / 14, sum(losses) / 14
        rsi = 100.0 if avg_loss == 0 and avg_gain > 0 else (
            50.0 if avg_loss == 0 else 100.0 - 100.0 / (1.0 + avg_gain / avg_loss))
        fast, slow = _ema(closes[-60:], 9), _ema(closes[-60:], 21)
        volumes = [c["volume"] for c in candles[-21:-1]]
        baseline = sum(volumes) / len(volumes)
        if baseline <= 0:
            raise ResearchInputError("invalid_volume_baseline")
        volume_ratio = candles[-1]["volume"] / baseline
        if fast > slow and closes[-1] > fast and 45 <= rsi <= 90:
            direction = "LONG"
        elif fast < slow and closes[-1] < fast and 10 <= rsi <= 55:
            direction = "SHORT"
        else:
            direction = "NEUTRAL"
        evidence.extend([
            {"metric": "rsi14", "value": round(rsi, 4)},
            {"metric": "ema9_vs_ema21", "value": "FAST_ABOVE" if fast > slow else "FAST_BELOW" if fast < slow else "EQUAL"},
            {"metric": "relative_volume", "value": round(volume_ratio, 4)},
            {"metric": "last_closed_candle_ms", "value": int(candles[-1]["time"])},
        ])
        score = min(1.0, abs(fast - slow) / closes[-1] * 100.0)
        if volume_ratio < 0.5:
            return _agent("technical", "CONFLICT", "NEUTRAL", 0.0, evidence,
                          ["relative_volume_too_low"])
        return _agent("technical", "OK" if direction != "NEUTRAL" else "CONFLICT",
                      direction, score if direction != "NEUTRAL" else 0.0, evidence,
                      [] if direction != "NEUTRAL" else ["technical_indicators_not_aligned"])
    except ResearchInputError as exc:
        return _agent("technical", "BLOCKED", "NEUTRAL", 0.0, evidence, [str(exc)])


def market_agent(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    evidence: list[dict[str, Any]] = []
    try:
        market = snapshot.get("market")
        if not isinstance(market, Mapping):
            raise ResearchInputError("missing_market_snapshot")
        funding = _number(market.get("funding_rate"), "funding_rate", minimum=-0.05, maximum=0.05)
        spread = _number(market.get("spread_bps"), "spread_bps", minimum=0.0, maximum=1000.0)
        imbalance = _number(market.get("orderbook_imbalance"), "orderbook_imbalance",
                            minimum=-1.0, maximum=1.0)
        oi_change = _number(market.get("open_interest_change_pct"), "open_interest_change_pct",
                            minimum=-100.0, maximum=1000.0)
        evidence = [
            {"metric": "funding_rate", "value": funding},
            {"metric": "spread_bps", "value": spread},
            {"metric": "orderbook_imbalance", "value": imbalance},
            {"metric": "open_interest_change_pct", "value": oi_change},
        ]
        if spread > 12.0:
            return _agent("market", "BLOCKED", "NEUTRAL", 0.0, evidence, ["spread_exceeds_limit"])
        if abs(funding) > 0.003:
            return _agent("market", "CONFLICT", "NEUTRAL", 0.0, evidence, ["extreme_funding"])
        direction = "LONG" if imbalance >= 0.15 else "SHORT" if imbalance <= -0.15 else "NEUTRAL"
        score = min(1.0, abs(imbalance) + min(abs(oi_change) / 20.0, 0.25))
        concerns = ["open_interest_contracting"] if oi_change < -2.0 else []
        return _agent("market", "OK", direction, score, evidence, concerns)
    except ResearchInputError as exc:
        return _agent("market", "BLOCKED", "NEUTRAL", 0.0, evidence, [str(exc)])


def risk_agent(snapshot: Mapping[str, Any], now_ms: int) -> dict[str, Any]:
    """Produce advisory risk levels and a conservative notional estimate, never authority."""
    evidence: list[dict[str, Any]] = []
    try:
        market = snapshot.get("market")
        candles = _validated_candles(snapshot, "15m", now_ms, 2)
        if not isinstance(market, Mapping):
            raise ResearchInputError("missing_market_snapshot")
        account = snapshot.get("account")
        if not isinstance(account, Mapping):
            raise ResearchInputError("missing_account_risk_snapshot")
        equity = _number(account.get("equity_usdt"), "equity_usdt", minimum=0.00000001)
        available = _number(account.get("available_margin_usdt"), "available_margin_usdt", minimum=0.0)
        open_risk = _number(account.get("open_risk_usdt"), "open_risk_usdt", minimum=0.0)
        max_open_pct = _number(account.get("max_open_risk_pct"), "max_open_risk_pct",
                               minimum=0.000001, maximum=1.0)
        per_trade_pct = _number(account.get("per_trade_risk_pct"), "per_trade_risk_pct",
                                minimum=0.000001, maximum=1.0)
        risk_limit = equity * max_open_pct
        configured_budget = equity * per_trade_pct
        headroom = max(0.0, risk_limit - open_risk)
        trade_budget = min(configured_budget, headroom)
        ranges = []
        for previous, current in zip(candles[-15:-1], candles[-14:]):
            ranges.append(max(current["high"] - current["low"],
                              abs(current["high"] - previous["close"]),
                              abs(current["low"] - previous["close"])))
        atr14 = sum(ranges) / len(ranges)
        entry = candles[-1]["close"]
        if atr14 <= 0 or entry <= 0:
            raise ResearchInputError("invalid_atr_or_entry_price")
        stop_distance = atr14 * 1.5
        target_distance = stop_distance * 2.0
        stop_pct = stop_distance / entry
        # Notional is an estimate from loss budget / stop-distance fraction.
        # It excludes fees, funding, slippage, leverage and contract filters.
        suggested_notional = min(trade_budget / stop_pct, available) if stop_pct > 0 else 0.0
        evidence = [
            {"metric": "equity_usdt", "value": equity},
            {"metric": "available_margin_usdt", "value": available},
            {"metric": "open_risk_usdt", "value": open_risk},
            {"metric": "portfolio_risk_limit_usdt", "value": round(risk_limit, 8)},
            {"metric": "portfolio_risk_headroom_usdt", "value": round(headroom, 8)},
            {"metric": "per_trade_risk_budget_usdt", "value": round(trade_budget, 8)},
            {"metric": "atr14_15m", "value": round(atr14, 8)},
            {"metric": "entry_reference_price", "value": round(entry, 8)},
            {"metric": "suggested_stop_distance", "value": round(stop_distance, 8)},
            {"metric": "suggested_take_profit_distance", "value": round(target_distance, 8)},
            {"metric": "suggested_notional_usdt_before_costs", "value": round(suggested_notional, 8)},
        ]
        concerns = []
        if headroom <= 0:
            concerns.append("portfolio_risk_limit_exhausted")
        if available <= 0:
            concerns.append("no_available_margin")
        if trade_budget <= 0:
            concerns.append("no_risk_budget_available")
        if configured_budget > headroom:
            concerns.append("per_trade_budget_capped_by_portfolio_headroom")
        if concerns:
            return _agent("risk", "WARNING", "NEUTRAL", 0.0, evidence, concerns)
        return _agent("risk", "OK", "NEUTRAL", min(1.0, headroom / risk_limit), evidence,
                      ["notional_estimate_excludes_fees_funding_slippage_and_contract_filters"])
    except (ResearchInputError, KeyError) as exc:
        reason = str(exc) if isinstance(exc, ResearchInputError) else "missing_snapshot_timestamp"
        return _agent("risk", "BLOCKED", "NEUTRAL", 0.0, evidence, [reason])


def evaluate_multi_agent_research(snapshot: Mapping[str, Any], *, now_ms: int) -> dict[str, Any]:
    """Coordinate independent deterministic agents; always advisory and non-executable."""
    if not isinstance(snapshot, Mapping):
        raise ResearchInputError("invalid_snapshot")
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise ResearchInputError("invalid_now_ms")
    generated = snapshot.get("generated_at_ms")
    if isinstance(generated, bool) or not isinstance(generated, int) or generated < 0:
        raise ResearchInputError("invalid_snapshot_timestamp")
    if generated > now_ms or now_ms - generated > 60_000:
        raise ResearchInputError("stale_or_future_snapshot")
    agents = [
        trend_agent(snapshot, now_ms),
        technical_agent(snapshot, now_ms),
        market_agent(snapshot),
        risk_agent(snapshot, now_ms),
    ]
    by_name = {item["agent"]: item for item in agents}
    # Risk is advisory; it does not veto directional research. Independent execution
    # safety gates remain authoritative and are not changed by this research layer.
    blockers = [f'{item["agent"]}:{reason}' for item in agents
                if item["agent"] != "risk" and item["status"] == "BLOCKED"
                for reason in item["concerns"]]
    risk_advisories = [f'risk:{reason}' for reason in by_name["risk"]["concerns"]]
    directional = [by_name[name]["direction"] for name in ("trend", "technical", "market")
                   if by_name[name]["status"] == "OK" and by_name[name]["direction"] != "NEUTRAL"]
    if blockers:
        decision, reason = "NO_TRADE", "required_market_agent_blocked"
    elif (by_name["trend"]["status"] == "OK" and
          by_name["technical"]["status"] == "OK" and
          by_name["market"]["status"] == "OK" and
          by_name["trend"]["direction"] in ("LONG", "SHORT") and
          by_name["technical"]["direction"] == by_name["trend"]["direction"] and
          by_name["market"]["direction"] in (by_name["trend"]["direction"], "NEUTRAL")):
        decision, reason = by_name["trend"]["direction"], "independent_evidence_aligned"
    else:
        decision, reason = "NO_TRADE", "agent_disagreement_or_insufficient_confirmation"
    score = (sum(by_name[name]["evidence_score"] for name in ("trend", "technical", "market")) / 3.0
             if decision in ("LONG", "SHORT") else 0.0)
    countercase = []
    conflicts = []
    for item in agents:
        countercase.extend([f'{item["agent"]}:{c}' for c in item["concerns"]])
        if item["status"] == "CONFLICT":
            conflicts.extend([f'{item["agent"]}:{c}' for c in item["concerns"]])
        if item["direction"] not in ("NEUTRAL", decision):
            countercase.append(f'{item["agent"]}:direction_disagrees')
    risk_metrics = {item["metric"]: item["value"] for item in by_name["risk"]["evidence"]}
    entry_reference = risk_metrics.get("entry_reference_price")
    stop_distance = risk_metrics.get("suggested_stop_distance")
    target_distance = risk_metrics.get("suggested_take_profit_distance")
    stop_loss_price = None
    take_profit_price = None
    if (decision in ("LONG", "SHORT") and isinstance(entry_reference, (int, float))
            and isinstance(stop_distance, (int, float))
            and isinstance(target_distance, (int, float))
            and entry_reference > 0 and stop_distance > 0 and target_distance > 0):
        if decision == "LONG":
            stop_loss_price = round(entry_reference - stop_distance, 8)
            take_profit_price = round(entry_reference + target_distance, 8)
        else:
            stop_loss_price = round(entry_reference + stop_distance, 8)
            take_profit_price = round(entry_reference - target_distance, 8)
        if stop_loss_price <= 0 or take_profit_price <= 0:
            stop_loss_price = None
            take_profit_price = None
    return {
        "engine": "SAMER_MULTI_AGENT_RESEARCH",
        "version": VERSION,
        "symbol": str(snapshot.get("symbol", "")).upper(),
        "decision": decision,
        "decision_reason": reason,
        "evidence_score": round(score, 4),
        "score_is_win_probability": False,
        "agents": agents,
        "countercase": sorted(set(countercase)),
        "conflicts": sorted(set(conflicts)),
        "blockers": blockers,
        "risk_advisories": risk_advisories,
        "risk_recommendation": {
            "status": by_name["risk"]["status"],
            "evidence": by_name["risk"]["evidence"],
            "concerns": by_name["risk"]["concerns"],
            "role": "ADVISORY_ONLY",
            "position_size_authority": "NONE",
            "recommendation_authority": "ADVISORY_ONLY",
            "costs_included": False,
            "reference_entry_price": entry_reference,
            "suggested_stop_distance": stop_distance,
            "suggested_take_profit_distance": target_distance,
            "suggested_stop_loss_price": stop_loss_price,
            "suggested_take_profit_price": take_profit_price,
            "price_levels_status": "ADVISORY_ONLY" if stop_loss_price is not None else "UNAVAILABLE_WITHOUT_DIRECTION_OR_VALID_RISK_INPUTS",
            "estimated_fees_usdt": None,
            "estimated_funding_usdt": None,
            "estimated_slippage_usdt": None,
            "cost_estimates_status": "NOT_AVAILABLE_NO_VERIFIED_FEE_FUNDING_SLIPPAGE_INPUTS",
            "suggested_risk_budget_usdt": risk_metrics.get("per_trade_risk_budget_usdt"),
            "suggested_notional_usdt_before_costs": risk_metrics.get("suggested_notional_usdt_before_costs"),
            "notional_estimate_assumption": "1x margin cap; excludes fees, funding, slippage, leverage and contract filters",
        },
        "advisory_only": True,
        "execution_authority": "NONE",
        "live_order_submitted": False,
        "limitations": [
            "Evidence scores are heuristic and are not calibrated probabilities.",
            "Market inputs must be fetched and timestamped by the caller.",
            "This layer cannot authorize, submit, cancel, close, or reverse any order.",
            "Existing exchange, position, margin, protection, and kill-switch gates remain authoritative.",
        ],
    }
