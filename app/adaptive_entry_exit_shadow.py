"""Persistent, order-isolated entry/exit shadow simulation.

This module has no exchange client, live order router, or order mutation imports.
It accepts validated closed OHLCV candles and records hypothetical outcomes only.
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.adaptive_strategy_engine import select_regime_aware_strategy
from app.short_horizon_objective import evaluate_15m_trade_objective, evaluate_multi_horizon_trade_objective
from app.adaptive_strategy_backtest import _pretrade_net_reward_risk, _projected_funding_at_entry, MIN_SHADOW_NET_REWARD_RISK_RATIO

SHADOW_MODE = "ADAPTIVE_ENTRY_EXIT_SHADOW_ONLY"
INTERVAL_MS = 900_000
MAX_SHADOW_TARGET_MULTIPLIER = 6.0
# Symbols remain supported for read-only history and open-row maintenance.
# New entry geometries stay disabled until a strategy/horizon clears strict OOS
# sample, funding, per-trade net-RR and walk-forward eligibility requirements.
SUPPORTED_ENTRY_SHADOW_SYMBOLS = frozenset({
    "BTC-SWAP-USDT", "ETH-SWAP-USDT", "SOL-SWAP-USDT",
    "DOGE-SWAP-USDT", "CATI-SWAP-USDT", "ADA-SWAP-USDT", "GWEI-SWAP-USDT",
})


DEFAULT_CANDIDATES: dict[str, tuple[dict[str, Any], ...]] = {
    "BTC-SWAP-USDT": (),
    "ETH-SWAP-USDT": (
        {
            "strategy_id": "TREND_FOLLOWING",
            "stop_atr": 0.75,
            "target_multiplier": 3.5,
            "target_horizon_minutes": 15,
            "max_holding_candles": 20,
        },
        {
            "strategy_id": "TREND_FOLLOWING",
            "stop_atr": 0.75,
            "target_multiplier": 3.0,
            "target_horizon_minutes": 60,
            "max_holding_candles": 24,
        },
    ),
    # Retired after the refreshed 3,500-candle OOS screen failed the
    # minimum sample / walk-forward eligibility gates. Keep symbol support
    # for read-only history and maintenance of any pre-existing open rows.
    "SOL-SWAP-USDT": (),
    "DOGE-SWAP-USDT": (
        {
            "strategy_id": "TREND_FOLLOWING",
            "stop_atr": 1.0,
            "target_multiplier": 5.0,
            "target_horizon_minutes": 15,
            "max_holding_candles": 20,
        },
    ),
    "CATI-SWAP-USDT": (
        {
            "strategy_id": "TREND_FOLLOWING",
            "stop_atr": 0.5,
            "target_multiplier": 4.0,
            "target_horizon_minutes": 60,
            "max_holding_candles": 24,
        },
    ),
    "ADA-SWAP-USDT": (
        {
            "strategy_id": "TREND_FOLLOWING",
            "stop_atr": 0.75,
            "target_multiplier": 3.5,
            "target_horizon_minutes": 60,
            "max_holding_candles": 24,
        },
        {
            "strategy_id": "BREAKOUT",
            "stop_atr": 0.5,
            "target_multiplier": 6.0,
            "target_horizon_minutes": 60,
            "max_holding_candles": 24,
        },
    ),
    "GWEI-SWAP-USDT": (
        {
            "strategy_id": "TREND_FOLLOWING",
            "stop_atr": 0.5,
            "target_multiplier": 2.5,
            "target_horizon_minutes": 15,
            "max_holding_candles": 20,
        },
    ),
}
ACTIVE_ENTRY_SHADOW_SYMBOLS = frozenset(
    symbol for symbol, geometries in DEFAULT_CANDIDATES.items() if geometries
)


def _db_path(db_path: str | None = None) -> str:
    raw = db_path or os.getenv("SAMER_SQLITE_PATH", "")
    if not raw:
        raise RuntimeError("persistent_sqlite_storage_not_configured")
    if raw == ":memory:":
        raise RuntimeError("durable_shadow_storage_required")
    path = Path(raw)
    path.parent.mkdir(parents=True, exist_ok=True)
    return str(path)


def _connect(db_path: str | None = None) -> sqlite3.Connection:
    db = sqlite3.connect(_db_path(db_path), timeout=10)
    db.execute("PRAGMA busy_timeout=10000")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute(
        """CREATE TABLE IF NOT EXISTS adaptive_entry_exit_shadow (
            trade_key TEXT PRIMARY KEY,
            symbol TEXT NOT NULL,
            timeframe TEXT NOT NULL CHECK(timeframe = '15m'),
            signal_time_ms INTEGER NOT NULL,
            strategy_id TEXT NOT NULL,
            side TEXT NOT NULL CHECK(side IN ('LONG','SHORT')),
            geometry_json TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('OPEN','CLOSED','REJECTED')),
            entry_time_ms INTEGER,
            entry_price REAL,
            stop_price REAL,
            target_price REAL,
            exit_time_ms INTEGER,
            exit_price REAL,
            exit_reason TEXT,
            gross_return_pct REAL,
            fees_pct REAL,
            slippage_pct REAL,
            funding_return_pct REAL,
            net_return_pct REAL,
            max_favorable_excursion_pct REAL,
            max_adverse_excursion_pct REAL,
            candles_held INTEGER,
            simulation_version INTEGER NOT NULL DEFAULT 1,
            metadata_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )"""
    )
    existing_columns = {
        row[1] for row in db.execute("PRAGMA table_info(adaptive_entry_exit_shadow)").fetchall()
    }
    if "simulation_version" not in existing_columns:
        db.execute(
            "ALTER TABLE adaptive_entry_exit_shadow "
            "ADD COLUMN simulation_version INTEGER NOT NULL DEFAULT 1"
        )
    db.execute(
        """CREATE INDEX IF NOT EXISTS idx_entry_exit_shadow_symbol_status
           ON adaptive_entry_exit_shadow(symbol, status, signal_time_ms)"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS adaptive_entry_exit_shadow_cursor (
            symbol TEXT PRIMARY KEY,
            timeframe TEXT NOT NULL CHECK(timeframe = '15m'),
            last_signal_time_ms INTEGER NOT NULL,
            updated_at TEXT NOT NULL
        )"""
    )
    return db


def _validate_candles(candles: list[dict[str, Any]]) -> None:
    if not isinstance(candles, list) or len(candles) < 80:
        raise ValueError("insufficient_shadow_candles")
    previous = None
    for candle in candles:
        if not isinstance(candle, dict):
            raise ValueError("invalid_shadow_candle")
        stamp = candle.get("time")
        if isinstance(stamp, bool) or not isinstance(stamp, int) or stamp % INTERVAL_MS:
            raise ValueError("invalid_shadow_candle_time")
        if previous is not None and stamp - previous != INTERVAL_MS:
            raise ValueError("non_contiguous_shadow_candles")
        previous = stamp
        values = [float(candle.get(key)) for key in ("open", "high", "low", "close", "volume")]
        if not all(math.isfinite(x) for x in values):
            raise ValueError("invalid_shadow_ohlcv")
        opened, high, low, close, volume = values
        if min(opened, high, low, close) <= 0 or volume < 0:
            raise ValueError("invalid_shadow_ohlcv")
        if high < max(opened, close, low) or low > min(opened, close, high):
            raise ValueError("invalid_shadow_ohlc_geometry")


def _simulate(
    candles: list[dict[str, Any]], signal_index: int, *,
    stop_atr: float, target_multiplier: float,
    fee_bps_per_side: float, slippage_bps_per_side: float,
    funding_events: list[dict[str, Any]], max_holding_candles: int,
    target_horizon_minutes: int = 15, enforce_pretrade_net_rr: bool = False,
) -> dict[str, Any]:
    decision = select_regime_aware_strategy(candles[:signal_index + 1])
    side = decision.get("side")
    strategy = decision.get("strategy_id")
    if side not in {"LONG", "SHORT"} or strategy not in {"TREND_FOLLOWING", "MOMENTUM", "MEAN_REVERSION", "BREAKOUT"}:
        return {"status": "REJECTED", "reason": "NO_DIRECTIONAL_SIGNAL", "strategy_id": strategy or "NONE"}
    entry_index = signal_index + 1
    entry_reference = float(candles[entry_index]["open"])
    if target_horizon_minutes == 15:
        objective = evaluate_15m_trade_objective(
            candles[:signal_index + 1], side=side, entry_price=entry_reference,
            strategy_id=strategy, setup_score=float(decision["setup_score"]),
        )
        accepted_objective_statuses = {"15M_EDGE_PRESENT"}
    else:
        objective = evaluate_multi_horizon_trade_objective(
            candles[:signal_index + 1], side=side, entry_price=entry_reference,
            horizon_minutes=target_horizon_minutes,
            strategy_id=strategy, setup_score=float(decision["setup_score"]),
        )
        accepted_objective_statuses = {"MULTI_HORIZON_EDGE_PRESENT"}
    if objective.get("status") not in accepted_objective_statuses:
        return {"status": "REJECTED", "reason": str(objective.get("status", "OBJECTIVE_UNAVAILABLE")), "strategy_id": strategy}
    objective_atr = float(objective.get("atr_horizon") or objective.get("atr_15m") or decision["atr"])
    distance = max(objective_atr * stop_atr, entry_reference * 0.001)
    stop = entry_reference - distance if side == "LONG" else entry_reference + distance
    target = entry_reference + (float(objective["target_price"]) - entry_reference) * target_multiplier
    if not math.isfinite(target) or target <= 0:
        return {"status": "REJECTED", "reason": "INVALID_TARGET", "strategy_id": strategy}
    direction = 1.0 if side == "LONG" else -1.0
    # Protective geometry must point in the profitable/adverse direction for this side.
    if direction * (target - entry_reference) <= 0 or direction * (entry_reference - stop) <= 0:
        return {"status": "REJECTED", "reason": "INVALID_PROTECTIVE_GEOMETRY", "strategy_id": strategy}
    pretrade_economics = None
    if enforce_pretrade_net_rr:
        normalized_funding = []
        for event in funding_events:
            try:
                stamp, rate = int(event["time"]), float(event["rate"])
                raw_period = str(event.get("period") or "").strip().upper()
                period_hours = float(raw_period[:-1].strip() if raw_period.endswith("H") else raw_period) if raw_period else None
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if stamp > 0 and math.isfinite(rate):
                normalized_funding.append((stamp, rate, period_hours if period_hours and math.isfinite(period_hours) and 0 < period_hours <= 168 else None))
        normalized_funding.sort(key=lambda item: item[0])
        funding_rate, funding_periods, funding_available = _projected_funding_at_entry(
            normalized_funding, signal_time_ms=int(candles[signal_index]["time"]), side=side,
        )
        if not funding_available:
            return {"status": "REJECTED", "reason": "FUNDING_OBSERVATION_UNAVAILABLE", "strategy_id": strategy}
        net_rr, net_reward_pct, net_loss_pct = _pretrade_net_reward_risk(
            side=side, entry=entry_reference, stop=stop, target=target,
            fee_rate=fee_bps_per_side / 10000.0,
            slippage_rate=slippage_bps_per_side / 10000.0,
            funding_rate=funding_rate, funding_periods=funding_periods,
        )
        pretrade_economics = {
            "net_reward_risk_ratio": round(net_rr, 5),
            "net_target_reward_pct": round(net_reward_pct, 5),
            "net_stop_loss_pct": round(net_loss_pct, 5),
            "funding_rate": round(funding_rate, 8),
            "funding_periods_assumed": funding_periods,
            "funding_rate_source": "LAST_SETTLED_TOOBIT_RATE_PROXY",
        }
        if net_reward_pct <= 0 or net_rr < MIN_SHADOW_NET_REWARD_RISK_RATIO:
            return {
                "status": "REJECTED", "reason": "NET_RR_BELOW_MINIMUM",
                "strategy_id": strategy, "pretrade_economics": pretrade_economics,
            }
    slip = slippage_bps_per_side / 10000.0
    fee = fee_bps_per_side / 10000.0
    entry_fill = entry_reference * (1 + slip if side == "LONG" else 1 - slip)
    max_fav = max_adv = 0.0
    last_index = min(len(candles) - 1, entry_index + max_holding_candles)
    exit_index = None
    exit_reference = None
    reason = "MAX_HOLD"
    for j in range(entry_index, last_index + 1):
        bar = candles[j]
        favorable_price = float(bar["high"] if side == "LONG" else bar["low"])
        adverse_price = float(bar["low"] if side == "LONG" else bar["high"])
        favorable = (favorable_price / entry_reference - 1) * direction * 100
        adverse = (adverse_price / entry_reference - 1) * direction * 100
        max_fav = max(max_fav, favorable)
        max_adv = min(max_adv, adverse)
        hit_stop = float(bar["low"]) <= stop if side == "LONG" else float(bar["high"]) >= stop
        hit_target = float(bar["high"]) >= target if side == "LONG" else float(bar["low"]) <= target
        # Conservative ambiguity rule: stop wins when both levels trade in one candle.
        if hit_stop:
            exit_index, exit_reference, reason = j, stop, "STOP_LOSS"
            break
        if hit_target:
            exit_index, exit_reference, reason = j, target, "TAKE_PROFIT"
            break
    if exit_index is None:
        if last_index < entry_index + max_holding_candles:
            return {
                "status": "OPEN", "strategy_id": strategy, "side": side,
                "entry_time_ms": int(candles[entry_index]["time"]), "entry_price": entry_reference,
                "stop_price": stop, "target_price": target,
                "max_favorable_excursion_pct": max_fav, "max_adverse_excursion_pct": max_adv,
                "candles_held": len(candles) - entry_index,
                "target_horizon_minutes": target_horizon_minutes,
                "pretrade_economics": pretrade_economics,
            }
        exit_index, exit_reference = last_index, float(candles[last_index]["close"])
    exit_fill = exit_reference * (1 - slip if side == "LONG" else 1 + slip)
    gross = (exit_fill / entry_fill - 1.0) * direction * 100
    fees = fee * (entry_fill + exit_fill) / entry_fill * 100
    slippage_cost = (abs(entry_fill - entry_reference) + abs(exit_fill - exit_reference)) / entry_reference * 100
    applicable_funding = []
    for event in funding_events:
        try:
            stamp, rate = int(event["time"]), float(event["rate"])
            if math.isfinite(rate) and int(candles[entry_index]["time"]) < stamp <= int(candles[exit_index]["time"]):
                applicable_funding.append((-rate if side == "LONG" else rate) * 100)
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    funding = sum(applicable_funding)
    net = gross - fees + funding
    return {
        "status": "CLOSED", "strategy_id": strategy, "side": side,
        "entry_time_ms": int(candles[entry_index]["time"]), "entry_price": entry_reference,
        "stop_price": stop, "target_price": target,
        "exit_time_ms": int(candles[exit_index]["time"]), "exit_price": exit_reference,
        "exit_reason": reason, "gross_return_pct": gross, "fees_pct": fees,
        "slippage_pct": slippage_cost, "funding_return_pct": funding,
        "net_return_pct": net, "max_favorable_excursion_pct": max_fav,
        "max_adverse_excursion_pct": max_adv, "candles_held": exit_index - entry_index + 1,
        "target_horizon_minutes": target_horizon_minutes,
        "pretrade_economics": pretrade_economics,
    }


def process_closed_candles(
    symbol: str, candles: list[dict[str, Any]], *,
    candidates: tuple[dict[str, float], ...] | None = None,
    funding_events: list[dict[str, Any]] | None = None,
    fee_bps_per_side: float = 5.0, slippage_bps_per_side: float = 2.0,
    max_holding_candles: int = 20, funding_coverage_verified: bool = False,
    db_path: str | None = None,
) -> dict[str, Any]:
    """Idempotently evaluate every new closed signal candle; never submits orders."""
    canonical = str(symbol or "").strip().upper()
    if canonical not in DEFAULT_CANDIDATES:
        raise ValueError("symbol_has_no_oos_shadow_candidate")
    _validate_candles(candles)
    selected = candidates if candidates is not None else DEFAULT_CANDIDATES[canonical]
    if not selected or len(selected) > 10:
        raise ValueError("invalid_shadow_candidate_set")
    if not 0 <= fee_bps_per_side <= 100 or not 0 <= slippage_bps_per_side <= 100:
        raise ValueError("invalid_shadow_cost_assumption")
    if not 1 <= max_holding_candles <= 200:
        raise ValueError("invalid_shadow_holding_limit")
    events = funding_events or []
    created = updated = 0
    blocked_until_by_geometry: dict[str, int] = {}
    db = _connect(db_path)
    try:
        with db:
            for index in range(59, len(candles) - 1):
                signal_time = int(candles[index]["time"])
                decision = select_regime_aware_strategy(candles[:index + 1])
                strategy = str(decision.get("strategy_id") or "NONE")
                side = decision.get("side")
                if side not in {"LONG", "SHORT"}:
                    continue
                for geometry in selected:
                    selected_strategy = geometry.get("strategy_id")
                    if selected_strategy is not None and selected_strategy != strategy:
                        continue
                    if selected_strategy is not None and selected_strategy not in {
                        "TREND_FOLLOWING", "MOMENTUM", "MEAN_REVERSION", "BREAKOUT"
                    }:
                        raise ValueError("invalid_shadow_strategy_filter")
                    stop_atr = float(geometry["stop_atr"])
                    target_multiplier = float(geometry["target_multiplier"])
                    target_horizon = int(geometry.get("target_horizon_minutes", 15))
                    geometry_max_hold = int(geometry.get("max_holding_candles", max_holding_candles))
                    if not (0.1 <= stop_atr <= 5 and 0.1 <= target_multiplier <= MAX_SHADOW_TARGET_MULTIPLIER):
                        raise ValueError("invalid_shadow_geometry")
                    if target_horizon not in {15, 60, 240} or not 1 <= geometry_max_hold <= 200:
                        raise ValueError("invalid_shadow_horizon_or_holding_limit")
                    geometry_key = f"{selected_strategy or '*'}|{target_horizon}|{geometry_max_hold}|{stop_atr:g}|{target_multiplier:g}"
                    if signal_time <= blocked_until_by_geometry.get(geometry_key, -1):
                        continue
                    key = f"{canonical}|15m|{signal_time}|{strategy}|{side}|{stop_atr:g}|{target_multiplier:g}|{target_horizon}|{geometry_max_hold}|v2"
                    exists = db.execute(
                        "SELECT status, exit_time_ms FROM adaptive_entry_exit_shadow "
                        "WHERE trade_key=?",
                        (key,),
                    ).fetchone()
                    if exists and exists[0] == "CLOSED":
                        blocked_until_by_geometry[geometry_key] = int(exists[1] or signal_time)
                        continue
                    result = _simulate(
                        candles, index, stop_atr=stop_atr, target_multiplier=target_multiplier,
                        fee_bps_per_side=fee_bps_per_side, slippage_bps_per_side=slippage_bps_per_side,
                        funding_events=events, max_holding_candles=geometry_max_hold,
                        target_horizon_minutes=target_horizon,
                    )
                    if result.get("status") == "REJECTED":
                        continue
                    blocked_until_by_geometry[geometry_key] = int(
                        result.get("exit_time_ms") or candles[-1]["time"]
                    )
                    metadata = {
                        "mode": SHADOW_MODE,
                        "simulation_policy": "NON_OVERLAPPING_PER_SYMBOL_GEOMETRY_V2",
                        "exchange_mutations": 0,
                        "live_order_submission": False, "funding_events_observed": len(events),
                        "funding_coverage_verified": bool(funding_coverage_verified),
                        "target_horizon_minutes": target_horizon,
                        "max_holding_candles": geometry_max_hold,
                        "pretrade_economics": result.get("pretrade_economics"),
                        "cost_assumptions": {"fee_bps_per_side": fee_bps_per_side, "slippage_bps_per_side": slippage_bps_per_side},
                        "limitations": ["Hypothetical next-bar-open fills; no live fill claim.", "Funding is included only for supplied timestamped events.", "Intrabar stop/target ambiguity resolves to stop first."],
                    }
                    values = {
                        "trade_key": key, "symbol": canonical, "timeframe": "15m",
                        "signal_time_ms": signal_time, "strategy_id": result.get("strategy_id", strategy),
                        "side": result.get("side", side), "geometry_json": json.dumps(geometry, sort_keys=True),
                        "status": result["status"], "entry_time_ms": result.get("entry_time_ms"),
                        "entry_price": result.get("entry_price"), "stop_price": result.get("stop_price"),
                        "target_price": result.get("target_price"), "exit_time_ms": result.get("exit_time_ms"),
                        "exit_price": result.get("exit_price"), "exit_reason": result.get("exit_reason"),
                        "gross_return_pct": result.get("gross_return_pct"), "fees_pct": result.get("fees_pct"),
                        "slippage_pct": result.get("slippage_pct"), "funding_return_pct": result.get("funding_return_pct"),
                        "net_return_pct": result.get("net_return_pct"),
                        "max_favorable_excursion_pct": result.get("max_favorable_excursion_pct"),
                        "max_adverse_excursion_pct": result.get("max_adverse_excursion_pct"),
                        "candles_held": result.get("candles_held"),
                        "simulation_version": 2,
                        "metadata_json": json.dumps(metadata, sort_keys=True),
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                    columns = list(values)
                    placeholders = ",".join("?" for _ in columns)
                    assignments = ",".join(f"{name}=excluded.{name}" for name in columns if name != "trade_key")
                    db.execute(
                        f"INSERT INTO adaptive_entry_exit_shadow ({','.join(columns)}) VALUES ({placeholders}) "
                        f"ON CONFLICT(trade_key) DO UPDATE SET {assignments}",
                        [values[name] for name in columns],
                    )
                    if exists:
                        updated += 1
                    else:
                        created += 1
        return {
            "mode": SHADOW_MODE, "symbol": canonical, "timeframe": "15m",
            "signals_created": created, "open_or_updated": updated,
            "exchange_mutations": 0, "live_order_submission": False,
        }
    finally:
        db.close()


def process_forward_closed_candles(
    symbol: str, candles: list[dict[str, Any]], *,
    candidates: tuple[dict[str, Any], ...] | None = None,
    funding_events: list[dict[str, Any]] | None = None,
    fee_bps_per_side: float = 5.0, slippage_bps_per_side: float = 10.0,
    max_holding_candles: int = 20, funding_coverage_verified: bool = False,
    db_path: str | None = None,
) -> dict[str, Any]:
    """Process only candles newer than the durable activation cursor; never backfill history."""
    canonical = str(symbol or "").strip().upper()
    if canonical not in DEFAULT_CANDIDATES:
        raise ValueError("symbol_has_no_oos_shadow_candidate")
    _validate_candles(candles)
    selected = candidates if candidates is not None else DEFAULT_CANDIDATES[canonical]
    if len(selected) > 10 or (candidates is not None and not selected):
        raise ValueError("invalid_shadow_candidate_set")
    if not 0 <= fee_bps_per_side <= 100 or not 0 <= slippage_bps_per_side <= 100:
        raise ValueError("invalid_shadow_cost_assumption")
    if not 1 <= max_holding_candles <= 200:
        raise ValueError("invalid_shadow_holding_limit")

    events = funding_events or []
    latest_time = int(candles[-1]["time"])
    db = _connect(db_path)
    try:
        with db:
            cursor = db.execute(
                "SELECT last_signal_time_ms FROM adaptive_entry_exit_shadow_cursor "
                "WHERE symbol=? AND timeframe='15m'",
                (canonical,),
            ).fetchone()
            if cursor is None:
                # Activation baseline: skip all candles already closed before this worker first ran.
                db.execute(
                    "INSERT INTO adaptive_entry_exit_shadow_cursor "
                    "(symbol,timeframe,last_signal_time_ms,updated_at) VALUES (?,?,?,?)",
                    (canonical, "15m", latest_time, datetime.now(timezone.utc).isoformat()),
                )
                return {
                    "mode": "FORWARD_ONLY_AFTER_ACTIVATION",
                    "symbol": canonical, "initialized": True,
                    "baseline_candle_time_ms": latest_time,
                    "signals_created": 0, "open_or_updated": 0,
                    "exchange_mutations": 0, "live_order_submission": False,
                }
            last_processed = int(cursor[0])
            index_by_time = {int(item["time"]): index for index, item in enumerate(candles)}
            blocked_until: dict[str, int] = {}
            updated = created = 0

            # Advance already-open forward Shadow positions using only candles after their entry.
            open_rows = db.execute(
                "SELECT trade_key,signal_time_ms,strategy_id,side,geometry_json,metadata_json "
                "FROM adaptive_entry_exit_shadow WHERE symbol=? AND simulation_version=3 AND status='OPEN'",
                (canonical,),
            ).fetchall()
            for trade_key, signal_time, strategy, side, geometry_json, previous_metadata_json in open_rows:
                geometry = json.loads(geometry_json)
                try:
                    previous_metadata = json.loads(previous_metadata_json or "{}")
                except (TypeError, ValueError):
                    previous_metadata = {}
                selected_strategy = geometry.get("strategy_id")
                target_horizon = int(geometry.get("target_horizon_minutes", 15))
                geometry_max_hold = int(geometry.get("max_holding_candles", max_holding_candles))
                geometry_key = f"{selected_strategy or '*'}|{target_horizon}|{geometry_max_hold}|{float(geometry['stop_atr']):g}|{float(geometry['target_multiplier']):g}"
                signal_index = index_by_time.get(int(signal_time))
                if signal_index is None or signal_index >= len(candles) - 1:
                    blocked_until[geometry_key] = latest_time
                    continue
                result = _simulate(
                    candles, signal_index,
                    stop_atr=float(geometry["stop_atr"]),
                    target_multiplier=float(geometry["target_multiplier"]),
                    fee_bps_per_side=fee_bps_per_side,
                    slippage_bps_per_side=slippage_bps_per_side,
                    funding_events=events,
                    max_holding_candles=geometry_max_hold,
                    target_horizon_minutes=target_horizon,
                )
                db.execute(
                    """UPDATE adaptive_entry_exit_shadow SET
                       status=?,entry_time_ms=?,entry_price=?,stop_price=?,target_price=?,
                       exit_time_ms=?,exit_price=?,exit_reason=?,gross_return_pct=?,fees_pct=?,
                       slippage_pct=?,funding_return_pct=?,net_return_pct=?,
                       max_favorable_excursion_pct=?,max_adverse_excursion_pct=?,candles_held=?,
                       metadata_json=?,updated_at=? WHERE trade_key=?""",
                    (
                        result["status"], result.get("entry_time_ms"), result.get("entry_price"),
                        result.get("stop_price"), result.get("target_price"), result.get("exit_time_ms"),
                        result.get("exit_price"), result.get("exit_reason"), result.get("gross_return_pct"),
                        result.get("fees_pct"), result.get("slippage_pct"), result.get("funding_return_pct"),
                        result.get("net_return_pct"), result.get("max_favorable_excursion_pct"),
                        result.get("max_adverse_excursion_pct"), result.get("candles_held"),
                        json.dumps({
                            **previous_metadata,
                            "mode": SHADOW_MODE,
                            "simulation_policy": "FORWARD_ONLY_AFTER_ACTIVATION_V3",
                            "exchange_mutations": 0, "live_order_submission": False,
                            "funding_coverage_verified": bool(previous_metadata.get("funding_coverage_verified", funding_coverage_verified)),
                            "target_horizon_minutes": target_horizon,
                            "max_holding_candles": geometry_max_hold,
                            "pretrade_economics": result.get("pretrade_economics") or previous_metadata.get("pretrade_economics"),
                            "cost_assumptions": {"fee_bps_per_side": fee_bps_per_side, "slippage_bps_per_side": slippage_bps_per_side},
                        }, sort_keys=True),
                        datetime.now(timezone.utc).isoformat(), trade_key,
                    ),
                )
                blocked_until[geometry_key] = int(result.get("exit_time_ms") or latest_time)
                updated += 1

            new_indexes = [
                index for index in range(59, len(candles) - 1)
                if int(candles[index]["time"]) > last_processed
            ]
            max_processed = last_processed
            for index in new_indexes:
                # New entries require verified current funding coverage. Keep the
                # cursor in place so the same forward-only candles can be retried
                # when the funding feed becomes complete; open rows are still managed.
                if funding_coverage_verified is not True:
                    continue
                signal_time = int(candles[index]["time"])
                max_processed = max(max_processed, signal_time)
                decision = select_regime_aware_strategy(candles[:index + 1])
                strategy = str(decision.get("strategy_id") or "NONE")
                side = decision.get("side")
                if side not in {"LONG", "SHORT"}:
                    continue
                for geometry in selected:
                    selected_strategy = geometry.get("strategy_id")
                    if selected_strategy is not None and selected_strategy != strategy:
                        continue
                    if selected_strategy is not None and selected_strategy not in {
                        "TREND_FOLLOWING", "MOMENTUM", "MEAN_REVERSION", "BREAKOUT"
                    }:
                        raise ValueError("invalid_shadow_strategy_filter")
                    stop_atr = float(geometry["stop_atr"])
                    target_multiplier = float(geometry["target_multiplier"])
                    target_horizon = int(geometry.get("target_horizon_minutes", 15))
                    geometry_max_hold = int(geometry.get("max_holding_candles", max_holding_candles))
                    if not (0.1 <= stop_atr <= 5 and 0.1 <= target_multiplier <= MAX_SHADOW_TARGET_MULTIPLIER):
                        raise ValueError("invalid_shadow_geometry")
                    if target_horizon not in {15, 60, 240} or not 1 <= geometry_max_hold <= 200:
                        raise ValueError("invalid_shadow_horizon_or_holding_limit")
                    geometry_key = f"{selected_strategy or '*'}|{target_horizon}|{geometry_max_hold}|{stop_atr:g}|{target_multiplier:g}"
                    if signal_time <= blocked_until.get(geometry_key, -1):
                        continue
                    result = _simulate(
                        candles, index, stop_atr=stop_atr, target_multiplier=target_multiplier,
                        fee_bps_per_side=fee_bps_per_side, slippage_bps_per_side=slippage_bps_per_side,
                        funding_events=events, max_holding_candles=geometry_max_hold,
                        target_horizon_minutes=target_horizon, enforce_pretrade_net_rr=True,
                    )
                    if result.get("status") == "REJECTED":
                        continue
                    trade_key = (
                        f"{canonical}|15m|{signal_time}|{strategy}|{side}|"
                        f"{stop_atr:g}|{target_multiplier:g}|{target_horizon}|{geometry_max_hold}|v3"
                    )
                    metadata = {
                        "mode": SHADOW_MODE,
                        "simulation_policy": "FORWARD_ONLY_AFTER_ACTIVATION_V3",
                        "exchange_mutations": 0, "live_order_submission": False,
                        "funding_events_observed": len(events),
                        "funding_coverage_verified": bool(funding_coverage_verified),
                        "target_horizon_minutes": target_horizon,
                        "max_holding_candles": geometry_max_hold,
                        "pretrade_economics": result.get("pretrade_economics"),
                        "cost_assumptions": {"fee_bps_per_side": fee_bps_per_side, "slippage_bps_per_side": slippage_bps_per_side},
                        "limitations": [
                            "Only candles newer than the durable activation cursor are eligible.",
                            "Hypothetical next-bar-open fills; no live fill claim.",
                            "Intrabar stop/target ambiguity resolves to stop first.",
                        ],
                    }
                    values = {
                        "trade_key": trade_key, "symbol": canonical, "timeframe": "15m",
                        "signal_time_ms": signal_time, "strategy_id": strategy, "side": side,
                        "geometry_json": json.dumps(geometry, sort_keys=True), "status": result["status"],
                        "entry_time_ms": result.get("entry_time_ms"), "entry_price": result.get("entry_price"),
                        "stop_price": result.get("stop_price"), "target_price": result.get("target_price"),
                        "exit_time_ms": result.get("exit_time_ms"), "exit_price": result.get("exit_price"),
                        "exit_reason": result.get("exit_reason"), "gross_return_pct": result.get("gross_return_pct"),
                        "fees_pct": result.get("fees_pct"), "slippage_pct": result.get("slippage_pct"),
                        "funding_return_pct": result.get("funding_return_pct"), "net_return_pct": result.get("net_return_pct"),
                        "max_favorable_excursion_pct": result.get("max_favorable_excursion_pct"),
                        "max_adverse_excursion_pct": result.get("max_adverse_excursion_pct"),
                        "candles_held": result.get("candles_held"), "simulation_version": 3,
                        "metadata_json": json.dumps(metadata, sort_keys=True),
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                    columns = list(values)
                    placeholders = ",".join("?" for _ in columns)
                    assignments = ",".join(f"{name}=excluded.{name}" for name in columns if name != "trade_key")
                    db.execute(
                        f"INSERT INTO adaptive_entry_exit_shadow ({','.join(columns)}) VALUES ({placeholders}) "
                        f"ON CONFLICT(trade_key) DO UPDATE SET {assignments}",
                        [values[name] for name in columns],
                    )
                    blocked_until[geometry_key] = int(result.get("exit_time_ms") or latest_time)
                    created += 1

            if max_processed > last_processed:
                db.execute(
                    "UPDATE adaptive_entry_exit_shadow_cursor SET last_signal_time_ms=?,updated_at=? "
                    "WHERE symbol=? AND timeframe='15m'",
                    (max_processed, datetime.now(timezone.utc).isoformat(), canonical),
                )
        return {
            "mode": "FORWARD_ONLY_AFTER_ACTIVATION",
            "symbol": canonical, "initialized": False,
            "signals_created": created, "open_or_updated": updated,
            "exchange_mutations": 0, "live_order_submission": False,
        }
    finally:
        db.close()



def list_shadow_trades(
    symbol: str | None = None, limit: int = 100, *,
    simulation_version: int = 3, db_path: str | None = None,
) -> list[dict[str, Any]]:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
        raise ValueError("invalid_shadow_history_limit")
    if simulation_version not in {2, 3}:
        raise ValueError("invalid_shadow_simulation_version")
    db = _connect(db_path)
    try:
        query = "SELECT trade_key,symbol,timeframe,signal_time_ms,strategy_id,side,status,entry_time_ms,entry_price,stop_price,target_price,exit_time_ms,exit_price,exit_reason,gross_return_pct,fees_pct,slippage_pct,funding_return_pct,net_return_pct,max_favorable_excursion_pct,max_adverse_excursion_pct,candles_held,simulation_version,metadata_json FROM adaptive_entry_exit_shadow WHERE simulation_version=?"
        args: list[Any] = [simulation_version]
        if symbol:
            query += " AND symbol=?"
            args.append(symbol.strip().upper())
        query += " ORDER BY signal_time_ms DESC LIMIT ?"
        args.append(limit)
        cursor = db.execute(query, args)
        names = [item[0] for item in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]
    finally:
        db.close()


def summarize_shadow_trades(
    symbol: str | None = None, *, simulation_version: int = 3,
    db_path: str | None = None,
) -> dict[str, Any]:
    """Return aggregate hypothetical outcomes without reading or mutating exchange state."""
    if simulation_version not in {2, 3}:
        raise ValueError("invalid_shadow_simulation_version")
    db = _connect(db_path)
    try:
        where = " WHERE simulation_version=?"
        args = [simulation_version]
        if symbol:
            where += " AND symbol=?"
            args.append(symbol.strip().upper())
        row = db.execute(
            "SELECT COUNT(*), "
            "SUM(CASE WHEN status='OPEN' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN status='CLOSED' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN status='CLOSED' AND net_return_pct>0 THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN status='CLOSED' AND net_return_pct<=0 THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN status='CLOSED' THEN COALESCE(net_return_pct,0) ELSE 0 END), "
            "SUM(CASE WHEN status='CLOSED' THEN COALESCE(fees_pct,0) ELSE 0 END), "
            "SUM(CASE WHEN status='CLOSED' THEN COALESCE(funding_return_pct,0) ELSE 0 END), "
            "SUM(CASE WHEN status='CLOSED' AND net_return_pct>0 THEN net_return_pct ELSE 0 END), "
            "SUM(CASE WHEN status='CLOSED' AND net_return_pct<=0 THEN ABS(net_return_pct) ELSE 0 END), "
            "AVG(CASE WHEN status='CLOSED' AND net_return_pct>0 THEN net_return_pct END), "
            "AVG(CASE WHEN status='CLOSED' AND net_return_pct<=0 THEN net_return_pct END) "
            "FROM adaptive_entry_exit_shadow" + where,
            args,
        ).fetchone()
        total, opened, closed, wins, losses, net, fees, funding, gross_wins, gross_losses, avg_win, avg_loss = row
        strategy_rows = db.execute(
            "SELECT strategy_id, COUNT(*), "
            "SUM(CASE WHEN net_return_pct>0 THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN net_return_pct<=0 THEN 1 ELSE 0 END), "
            "SUM(COALESCE(net_return_pct,0)) "
            "FROM adaptive_entry_exit_shadow" + where + " AND status='CLOSED' GROUP BY strategy_id",
            args,
        ).fetchall()
        exit_rows = db.execute(
            "SELECT COALESCE(exit_reason,'UNKNOWN'), COUNT(*), "
            "SUM(COALESCE(net_return_pct,0)) "
            "FROM adaptive_entry_exit_shadow" + where + " AND status='CLOSED' GROUP BY exit_reason",
            args,
        ).fetchall()
        strategy_breakdown = [
            {"strategy_id": item[0], "closed": int(item[1]), "wins": int(item[2] or 0),
             "losses": int(item[3] or 0), "sum_net_return_pct": round(float(item[4] or 0), 5)}
            for item in strategy_rows
        ]
        exit_reason_breakdown = [
            {"exit_reason": item[0], "closed": int(item[1]),
             "sum_net_return_pct": round(float(item[2] or 0), 5)}
            for item in exit_rows
        ]
        return {
            "total_records": int(total or 0),
            "open_hypothetical_positions": int(opened or 0),
            "closed_hypothetical_trades": int(closed or 0),
            "winning_hypothetical_trades": int(wins or 0),
            "losing_hypothetical_trades": int(losses or 0),
            "win_rate_pct": round((wins or 0) / closed * 100, 2) if closed else None,
            "sum_trade_net_return_pct": round(float(net or 0), 5),
            "sum_trade_fees_pct": round(float(fees or 0), 5),
            "sum_trade_funding_return_pct": round(float(funding or 0), 5),
            "average_winning_trade_net_pct": round(float(avg_win), 5) if avg_win is not None else None,
            "average_losing_trade_net_pct": round(float(avg_loss), 5) if avg_loss is not None else None,
            "profit_factor": round(float(gross_wins) / float(gross_losses), 4) if gross_losses else None,
            "expectancy_per_trade_net_pct": round(float(net) / int(closed), 5) if closed else None,
            "sum_trade_net_return_pct_note": "Arithmetic sum of non-overlapping, non-leveraged trade returns; not compounded account PnL.",
            "strategy_breakdown": strategy_breakdown,
            "exit_reason_breakdown": exit_reason_breakdown,
            "funding_coverage_note": "Per-trade funding coverage is marked in each record; aggregate funding sum may include partial observations.",
            "mode": SHADOW_MODE,
            "exchange_mutations": 0,
            "live_order_submission": False,
        }
    finally:
        db.close()
