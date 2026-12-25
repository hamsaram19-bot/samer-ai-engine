"""Read-only Toobit Spot evaluation worker.

It reads authenticated balances and public market data, values the complete Spot
portfolio in one quote asset, persists independent drawdown/concentration state,
and evaluates long-only candidates. It has no order transport.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from typing import Any, Awaitable, Callable

from fastapi import APIRouter, Header, HTTPException

from app.toobit_spot import (
    SpotAdapterError, _authorize, _request, normalize_spot_market_snapshot,
)
from app.toobit_spot_risk import SQLiteSpotRiskState, SpotRiskStateError
from app.toobit_spot_position_risk import SQLiteSpotPositionRisk, SpotPositionRiskError
from app.toobit_spot_strategy import evaluate_spot_candidate, SpotStrategyError

logger = logging.getLogger("samer.toobit.spot.worker")
router = APIRouter()
_STATUS: dict[str, Any] = {
    "worker": "TOOBIT_SPOT_READ_ONLY",
    "enabled": False,
    "state": "DISABLED",
    "running": False,
    "last_cycle_at": None,
    "last_success_at": None,
    "last_error": None,
    "symbols_evaluated": 0,
    "candidates": [],
    "exchange_order_submitted": False,
}
_STATUS_LOCK = asyncio.Lock()
_CYCLE_LOCK = asyncio.Lock()


class SpotWorkerError(RuntimeError):
    pass


def _d(value: Any, field: str, *, zero: bool = False) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise SpotWorkerError("invalid_" + field) from None
    if not result.is_finite() or (result < 0 if zero else result <= 0):
        raise SpotWorkerError("invalid_" + field)
    return result


def _env_decimal(name: str, default: str, *, zero: bool = False) -> Decimal:
    return _d(os.getenv(name, default), name.lower(), zero=zero)


def _symbols() -> list[str]:
    raw = os.getenv("SAMER_SPOT_SYMBOLS", "").strip()
    values = [item.strip().upper() for item in raw.split(",") if item.strip()]
    if not values or len(values) > 30 or len(set(values)) != len(values):
        raise SpotWorkerError("spot_symbols_not_configured_or_invalid")
    if any(not item.isalnum() or len(item) < 5 or len(item) > 24 for item in values):
        raise SpotWorkerError("invalid_spot_symbol_configuration")
    return values


def _balance_map(account: Any) -> dict[str, dict[str, Decimal]]:
    rows = account.get("balances") if isinstance(account, dict) else None
    if not isinstance(rows, list):
        raise SpotWorkerError("spot_account_balances_missing")
    result: dict[str, dict[str, Decimal]] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise SpotWorkerError("invalid_spot_balance_row")
        coin = str(row.get("coin", "")).upper().strip()
        if not coin or coin in result:
            raise SpotWorkerError("invalid_or_duplicate_spot_balance_coin")
        free = _d(row.get("free"), "free_balance", zero=True)
        locked = _d(row.get("locked"), "locked_balance", zero=True)
        total = _d(row.get("total", free + locked), "total_balance", zero=True)
        if abs(total - free - locked) > Decimal("0.00000001"):
            raise SpotWorkerError("spot_balance_total_mismatch")
        result[coin] = {"free": free, "locked": locked, "total": total}
    return result


def _symbols_by_pair(exchange_info: Any) -> dict[str, dict[str, Any]]:
    rows = exchange_info.get("symbols") if isinstance(exchange_info, dict) else None
    if not isinstance(rows, list):
        raise SpotWorkerError("spot_exchange_info_unavailable")
    result = {}
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("symbol"), str):
            result[row["symbol"].upper()] = row
    return result


def _book_ticker_row(data: Any, symbol: str) -> dict[str, Any]:
    rows = data if isinstance(data, list) else [data] if isinstance(data, dict) else []
    matches = [row for row in rows if isinstance(row, dict) and str(row.get("s", "")).upper() == symbol]
    if len(matches) != 1:
        raise SpotWorkerError("spot_conversion_book_ticker_missing")
    return matches[0]


async def _value_balances(
    balances: dict[str, dict[str, Decimal]], pairs: dict[str, dict[str, Any]],
    quote_asset: str, exchange_time_ms: int,
) -> tuple[Decimal, list[dict[str, Any]], Decimal]:
    equity = Decimal(0)
    exposures: list[dict[str, Any]] = []
    non_quote_exposure = Decimal(0)
    try:
        raw_clusters = json.loads(os.getenv("SAMER_SPOT_ASSET_CLUSTERS", "{}"))
    except (TypeError, ValueError):
        raise SpotWorkerError("invalid_spot_asset_cluster_configuration") from None
    if not isinstance(raw_clusters, dict):
        raise SpotWorkerError("invalid_spot_asset_cluster_configuration")

    for asset, amounts in balances.items():
        total = amounts["total"]
        if total == 0:
            continue
        if asset == quote_asset:
            value = total
        else:
            direct = asset + quote_asset
            inverse = quote_asset + asset
            if direct in pairs:
                pair, direction = direct, "DIRECT"
            elif inverse in pairs:
                pair, direction = inverse, "INVERSE"
            else:
                raise SpotWorkerError("spot_asset_has_no_quote_conversion:" + asset)
            ticker = await _request("GET", "/quote/v1/ticker/bookTicker", {"symbol": pair})
            row = _book_ticker_row(ticker, pair)
            try:
                ticker_ms = int(row.get("t"))
            except (TypeError, ValueError):
                raise SpotWorkerError("spot_asset_conversion_timestamp_missing") from None
            if ticker_ms <= 0 or exchange_time_ms - ticker_ms > 30_000 or ticker_ms > exchange_time_ms + 5_000:
                raise SpotWorkerError("stale_spot_asset_conversion:" + asset)
            bid = _d(row.get("b"), "conversion_bid")
            ask = _d(row.get("a"), "conversion_ask")
            value = total * bid if direction == "DIRECT" else total / ask
            cluster = str(raw_clusters.get(asset, "UNCLASSIFIED")).strip().upper()
            if not cluster or len(cluster) > 64:
                raise SpotWorkerError("invalid_spot_asset_cluster:" + asset)
            exposures.append({
                "symbol": asset + quote_asset, "cluster": cluster,
                "notional_quote": str(value),
            })
            non_quote_exposure += value
        equity += value
    if equity <= 0:
        raise SpotWorkerError("spot_portfolio_equity_is_zero")
    return equity, exposures, non_quote_exposure


def _filters(row: dict[str, Any]) -> tuple[Decimal, Decimal, Decimal]:
    filters = {str(item.get("filterType")): item for item in row.get("filters", [])
               if isinstance(item, dict)}
    lot = filters.get("LOT_SIZE", {})
    price = filters.get("PRICE_FILTER", {})
    notional = filters.get("MIN_NOTIONAL") or filters.get("NOTIONAL") or {}
    step = _d(lot.get("stepSize"), "spot_step_size")
    tick = _d(price.get("tickSize"), "spot_price_tick")
    minimum = _d(notional.get("minNotional", notional.get("minNotionalValue")),
                  "spot_min_notional")
    return step, tick, minimum


def _apply_risk_multiplier(candidate: dict[str, Any], multiplier: Decimal,
                           step: Decimal, minimum: Decimal) -> dict[str, Any]:
    if not candidate.get("eligible"):
        return candidate
    quantity = _d(candidate.get("quantity"), "candidate_quantity") * multiplier
    quantity = (quantity / step).to_integral_value(rounding=ROUND_DOWN) * step
    entry = _d(candidate.get("entry_reference"), "candidate_entry")
    notional = quantity * entry
    if quantity <= 0 or notional < minimum:
        return {**candidate, "eligible": False, "side": "NEUTRAL",
                "reason": "SPOT_RISK_MULTIPLIER_PUSHED_BELOW_MIN_NOTIONAL",
                "quantity": "0", "exchange_order_submitted": False}
    return {**candidate, "quantity": format(quantity, "f"),
            "quote_notional": str(notional), "portfolio_risk_multiplier": str(multiplier),
            "exchange_order_submitted": False}


def _allocate_candidate_risk(
    candidates: list[dict[str, Any]], *, equity: Decimal,
    existing_open_risk: Decimal, max_portfolio_risk_pct: Decimal,
    risk_multiplier: Decimal,
) -> list[dict[str, Any]]:
    """Allocate one shared portfolio risk budget across candidates deterministically."""
    remaining = max(
        Decimal(0),
        equity * max_portfolio_risk_pct / Decimal("100") - existing_open_risk,
    )
    allocated: list[dict[str, Any]] = []
    for source in candidates:
        candidate = dict(source)
        if not candidate.get("eligible"):
            candidate.pop("_quantity_step", None)
            candidate.pop("_minimum_notional", None)
            allocated.append(candidate)
            continue
        step = _d(candidate.pop("_quantity_step"), "spot_quantity_step")
        minimum = _d(candidate.pop("_minimum_notional"), "spot_minimum_notional")
        quantity = _d(candidate.get("quantity"), "candidate_quantity")
        unit_risk = _d(candidate.get("unit_risk_quote"), "candidate_unit_risk")
        requested_risk = quantity * unit_risk
        if requested_risk <= 0 or remaining <= 0:
            candidate.update({
                "eligible": False, "side": "NEUTRAL",
                "reason": "PORTFOLIO_RISK_CAP_REACHED", "quantity": "0",
                "exchange_order_submitted": False,
            })
            allocated.append(candidate)
            continue
        budget_multiplier = min(
            risk_multiplier, min(Decimal("1"), remaining / requested_risk)
        )
        final = _apply_risk_multiplier(candidate, budget_multiplier, step, minimum)
        if final.get("eligible"):
            used = _d(final.get("quantity"), "allocated_quantity") * unit_risk
            remaining = max(Decimal(0), remaining - used)
            final["allocated_portfolio_risk_quote"] = str(used)
        else:
            final["allocated_portfolio_risk_quote"] = "0"
        allocated.append(final)
    return allocated


async def run_spot_readonly_cycle() -> dict[str, Any]:
    """Run one read-only account/market/strategy/risk cycle."""
    async with _CYCLE_LOCK:
        started_ms = int(time.time() * 1000)
        symbols = _symbols()
        quote_asset = os.getenv("SAMER_SPOT_QUOTE_ASSET", "USDT").strip().upper()
        if not quote_asset.isalnum() or len(quote_asset) < 2:
            raise SpotWorkerError("invalid_spot_quote_asset")
        path = os.getenv("SAMER_SQLITE_PATH", "").strip()
        if not path:
            raise SpotWorkerError("spot_persistent_database_path_unconfigured")

        server_time, exchange_info, account = await asyncio.gather(
            _request("GET", "/api/v1/time"),
            _request("GET", "/api/v1/exchangeInfo"),
            _request("GET", "/api/v1/account", signed=True),
        )
        try:
            exchange_ms = int(server_time.get("serverTime"))
        except (AttributeError, TypeError, ValueError):
            raise SpotWorkerError("spot_exchange_time_unavailable") from None
        if exchange_ms <= 0 or abs(int(time.time() * 1000) - exchange_ms) > 30_000:
            raise SpotWorkerError("spot_exchange_clock_skew")
        pairs = _symbols_by_pair(exchange_info)
        balances = _balance_map(account)
        equity, exposures, portfolio_holdings_exposure = await _value_balances(
            balances, pairs, quote_asset, exchange_ms,
        )
        quote_balance = balances.get(quote_asset, {}).get("free", Decimal(0))
        position_risk_state = SQLiteSpotPositionRisk(path)
        existing_open_risk = position_risk_state.open_risk_quote()
        managed_positions = position_risk_state.list_open_positions()
        risk_state = SQLiteSpotRiskState(path)
        snapshot_id = f"spot-{exchange_ms}-{started_ms}"
        risk_state.record_snapshot(
            snapshot_id=snapshot_id,
            timestamp=datetime.fromtimestamp(
                exchange_ms / 1000, tz=timezone.utc
            ),
            equity=equity, exposures=exposures,
        )
        risk = risk_state.evaluate(
            now=__import__("datetime").datetime.fromtimestamp(
                exchange_ms / 1000, tz=__import__("datetime").timezone.utc
            ),
            max_snapshot_age_seconds=300,
        )
        if not risk.get("ready"):
            return {"state": "RISK_STATE_NOT_READY", "risk": risk,
                    "candidates": [], "exchange_order_submitted": False}
        if not risk.get("eligible"):
            return {"state": "RISK_LIMIT_BLOCKED", "risk": risk,
                    "managed_open_position_risk_quote": str(existing_open_risk),
                    "managed_open_position_count": len(managed_positions),
                    "candidates": [], "exchange_order_submitted": False}

        async def evaluate_symbol(symbol: str) -> dict[str, Any]:
            row = pairs.get(symbol)
            if not row or str(row.get("status", "TRADING")).upper() not in {"TRADING", "1"}:
                return {"symbol": symbol, "eligible": False, "reason": "SPOT_SYMBOL_NOT_TRADING"}
            if str(row.get("quoteAsset", "")).upper() != quote_asset:
                return {"symbol": symbol, "eligible": False, "reason": "SPOT_SYMBOL_QUOTE_ASSET_MISMATCH"}
            base_asset = str(row.get("baseAsset", "")).upper()
            if not base_asset:
                return {"symbol": symbol, "eligible": False, "reason": "SPOT_SYMBOL_BASE_ASSET_MISSING"}
            step, tick, minimum = _filters(row)
            market_time, klines, depth, trades = await asyncio.gather(
                _request("GET", "/api/v1/time"),
                _request("GET", "/quote/v1/klines",
                         {"symbol": symbol, "interval": "15m", "limit": 120}),
                _request("GET", "/quote/v1/depth", {"symbol": symbol, "limit": 20}),
                _request("GET", "/quote/v1/trades", {"symbol": symbol, "limit": 60}),
            )
            market = normalize_spot_market_snapshot(
                symbol=symbol, server_time=market_time, klines=klines,
                depth=depth, trades=trades,
            )
            candidate = evaluate_spot_candidate(
                candles=market["candles"], now_ms=market["exchange_time_ms"],
                quote_balance=quote_balance, equity=equity,
                existing_open_risk=existing_open_risk,
                orderbook_imbalance=market["orderbook_imbalance"],
                trade_flow_imbalance=market["trade_flow_imbalance"],
                spread_bps=market["spread_bps"],
                fee_bps_per_side=_env_decimal("SAMER_SPOT_FEE_BPS_PER_SIDE", "5", zero=True),
                slippage_bps_per_side=_env_decimal("SAMER_SPOT_SLIPPAGE_BPS_PER_SIDE", "2", zero=True),
                per_trade_risk_pct=_env_decimal("SAMER_SPOT_PER_TRADE_RISK_PCT", "0.5"),
                max_portfolio_risk_pct=_env_decimal("SAMER_SPOT_MAX_PORTFOLIO_RISK_PCT", "5"),
                max_quote_allocation_pct=_env_decimal("SAMER_SPOT_MAX_QUOTE_ALLOCATION_PCT", "10"),
                min_notional=minimum, quantity_step=step, price_tick=tick,
            )
            return {"symbol": symbol, **candidate, "_quantity_step": str(step),
                    "_minimum_notional": str(minimum),
                    "market_snapshot_time_ms": market["exchange_time_ms"],
                    "market_data_age_checked": True, "exchange_order_submitted": False}

        raw_candidates = await asyncio.gather(*(evaluate_symbol(symbol) for symbol in symbols))
        candidates = _allocate_candidate_risk(
            raw_candidates, equity=equity, existing_open_risk=existing_open_risk,
            max_portfolio_risk_pct=_env_decimal("SAMER_SPOT_MAX_PORTFOLIO_RISK_PCT", "5"),
            risk_multiplier=_d(risk["sizing_multiplier"], "spot_risk_multiplier", zero=True),
        )
        return {
            "state": "READ_ONLY_EVALUATED", "cycle_started_at_ms": started_ms,
            "exchange_time_ms": exchange_ms, "quote_asset": quote_asset,
            "equity_quote": str(equity), "free_quote_balance": str(quote_balance),
            "portfolio_holdings_exposure_quote": str(portfolio_holdings_exposure),
            "managed_open_position_risk_quote": str(existing_open_risk),
            "managed_open_position_count": len(managed_positions),
            "valued_asset_count": len(balances), "risk": risk,
            "symbols_evaluated": len(candidates), "candidates": candidates,
            "exchange_order_submitted": False,
        }


async def spot_readonly_background_worker() -> None:
    while True:
        enabled = os.getenv("SAMER_TOOBIT_SPOT_READ_ONLY_WORKER_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}
        async with _STATUS_LOCK:
            _STATUS["enabled"] = enabled
            _STATUS["running"] = True
        if not enabled:
            async with _STATUS_LOCK:
                _STATUS.update({"state": "DISABLED", "last_error": None, "candidates": [],
                                "symbols_evaluated": 0, "exchange_order_submitted": False})
            await asyncio.sleep(30)
            continue
        async with _STATUS_LOCK:
            _STATUS["state"] = "RUNNING"
            _STATUS["last_cycle_at"] = time.time()
        try:
            result = await run_spot_readonly_cycle()
            async with _STATUS_LOCK:
                _STATUS.update(result)
                _STATUS["state"] = result.get("state", "READ_ONLY_EVALUATED")
                _STATUS["last_success_at"] = time.time()
                _STATUS["last_error"] = None
                _STATUS["enabled"] = True
                _STATUS["running"] = True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Do not expose credentials, signed URLs, or exchange response bodies.
            reason = str(exc).split(":", 1)[0][:120] or exc.__class__.__name__
            logger.warning("Spot read-only worker cycle failed reason=%s", reason)
            async with _STATUS_LOCK:
                _STATUS.update({"state": "ERROR_FAIL_CLOSED", "last_error": reason,
                                "candidates": [], "symbols_evaluated": 0,
                                "exchange_order_submitted": False})
        try:
            interval_seconds = int(os.getenv("SAMER_SPOT_WORKER_INTERVAL_SECONDS", "60"))
        except (TypeError, ValueError):
            interval_seconds = 60
        await asyncio.sleep(max(15, min(300, interval_seconds)))


@router.get("/api/private/toobit/spot/worker-status")
async def spot_worker_status(authorization: str | None = Header(default=None)):
    _authorize(authorization)
    async with _STATUS_LOCK:
        return dict(_STATUS)
