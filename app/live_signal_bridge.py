"""Read-only live-signal account sizing preflight for Toobit USDT-M Futures.

This module connects approved strategy signals to current authenticated account
and exchange contract data. It never submits, cancels, or amends exchange orders.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_DOWN
import hashlib
import hmac
import os
import time
from typing import Any
from urllib.parse import urlencode

import httpx

from app.live_execution import ContractFilters, InvalidOrderIntent, prepare_order_intent
from app.position_sync import parse_futures_positions
from app.toobit_contracts_readonly import ContractSpecError, parse_contract_spec
from app.toobit_tpsl_lifecycle import ProtectionVerificationError, verify_effective_stop_loss
from app.toobit_v2_order_client import ToobitV2OrderClient, ToobitV2OrderError


BASE_URL = "https://api.toobit.com"
RISK_PER_TRADE = Decimal("0.005")
MAX_PORTFOLIO_RISK = Decimal("0.015")
MAX_DAILY_LOSS = Decimal("0.02")
MAX_LEVERAGE = Decimal("3")
MAX_SINGLE_NOTIONAL = Decimal("0.10")
MAX_ACCOUNT_SNAPSHOT_FETCH_SECONDS = Decimal("15")


class LiveSignalPreflightError(RuntimeError):
    """A live signal cannot be sized from verified current exchange data."""


def _d(value: Any, field: str, *, allow_negative: bool = False) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise LiveSignalPreflightError(f"invalid_{field}")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise LiveSignalPreflightError(f"invalid_{field}") from None
    if not result.is_finite() or (not allow_negative and result < 0):
        raise LiveSignalPreflightError(f"invalid_{field}")
    return result


def _clean_credential(value: str) -> str:
    """Remove ASCII whitespace only; preserve every credential character."""
    return "".join(ch for ch in value if ch not in " \t\r\n\v\f")


def _credentials() -> tuple[str, str]:
    key = _clean_credential(os.getenv("TOOBIT_LIVE_API_KEY", ""))
    secret = _clean_credential(os.getenv("TOOBIT_LIVE_API_SECRET", ""))
    if not key or not secret or not key.isascii() or not secret.isascii():
        raise LiveSignalPreflightError("toobit_credentials_unavailable")
    if any(ord(ch) < 33 or ord(ch) > 126 for ch in key) or any(ord(ch) < 32 or ord(ch) == 127 for ch in secret):
        raise LiveSignalPreflightError("toobit_credentials_invalid")
    return key, secret


def _signed_path(path: str, secret: str, params: dict[str, Any] | None = None) -> str:
    values = dict(params or {})
    values["timestamp"] = int(datetime.now(timezone.utc).timestamp() * 1000)
    values["recvWindow"] = 5000
    query = urlencode(values)
    signature = hmac.new(secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{path}?{query}&signature={signature}"


def _rows(payload: Any, field: str) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict) and isinstance(payload.get("data"), list):
        rows = payload["data"]
    else:
        raise LiveSignalPreflightError(f"invalid_{field}_response")
    if any(not isinstance(row, dict) for row in rows):
        raise LiveSignalPreflightError(f"invalid_{field}_row")
    return rows


def _validate_symbol_leverage(payload: Any, symbol: str) -> Decimal:
    rows = _rows(payload, "futures_account_leverage")
    matching = [
        row for row in rows
        if str(row.get("symbolId", row.get("symbol", ""))).strip().upper() == symbol
    ]
    if len(matching) != 1:
        raise LiveSignalPreflightError("symbol_leverage_setting_missing_or_ambiguous")
    leverage = _d(matching[0].get("leverage"), "configured_symbol_leverage")
    if leverage <= 0:
        raise LiveSignalPreflightError("invalid_configured_symbol_leverage")
    if leverage > MAX_LEVERAGE:
        raise LiveSignalPreflightError("symbol_leverage_above_3x")
    return leverage


def _validated_snapshot_fetch_duration(started: float, completed: float) -> Decimal:
    """Reject slow fresh reads; this is fetch duration, not cached-data age."""
    try:
        duration = Decimal(str(completed - started))
    except (InvalidOperation, TypeError, ValueError):
        raise LiveSignalPreflightError("invalid_snapshot_fetch_duration") from None
    if not duration.is_finite() or duration < 0:
        raise LiveSignalPreflightError("invalid_snapshot_fetch_duration")
    if duration > MAX_ACCOUNT_SNAPSHOT_FETCH_SECONDS:
        raise LiveSignalPreflightError("account_snapshot_fetch_too_slow")
    return duration



def _prepare_order_intent_safely(**kwargs: Any):
    """Translate local exchange-filter failures into a preflight blocker.

    A malformed/minimum-size intent must reject this signal, not abort the
    enclosing paper scan worker.
    """
    try:
        return prepare_order_intent(**kwargs)
    except InvalidOrderIntent as exc:
        reason = str(exc).strip() or "unknown"
        raise LiveSignalPreflightError(
            f"exchange_order_intent_invalid:{reason[:100]}"
        ) from None


def _validate_exchange_minimum(quantity: Decimal, minimum: Decimal) -> None:
    """Reject undersized orders with the exchange-minimum reason, never upscale."""
    if quantity < minimum:
        raise LiveSignalPreflightError("quantity_below_exchange_minimum")


def _require_openable_contract(spec: dict[str, Any]) -> None:
    """Only permit new positions when Toobit explicitly allows opening."""
    if spec.get("can_open") is not True:
        status = str(spec.get("status") or "UNKNOWN").upper()
        raise LiveSignalPreflightError(f"toobit_contract_not_openable:{status}")


def _floor_step(value: Decimal, step: Decimal) -> Decimal:
    if not step.is_finite() or step <= 0:
        raise LiveSignalPreflightError("invalid_exchange_quantity_step")
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


def _ceil_step(value: Decimal, step: Decimal) -> Decimal:
    if not step.is_finite() or step <= 0:
        raise LiveSignalPreflightError("invalid_exchange_quantity_step")
    return (value / step).to_integral_value(rounding=ROUND_CEILING) * step


def _minimum_compliant_quantity(
    max_underlying: Decimal,
    minimum_underlying: Decimal,
    underlying_step: Decimal,
    contract_multiplier: Decimal,
    contract_precision: Decimal,
) -> tuple[Decimal, Decimal]:
    """Use Toobit's minimum only when it fits inside the independently sized cap."""
    if min(max_underlying, minimum_underlying, underlying_step, contract_multiplier, contract_precision) <= 0:
        raise LiveSignalPreflightError("invalid_exchange_quantity_step")
    min_step_quantity = _ceil_step(minimum_underlying, underlying_step)
    contracts = _ceil_step(min_step_quantity / contract_multiplier, contract_precision)
    underlying = contracts * contract_multiplier
    if underlying / underlying_step != (underlying / underlying_step).to_integral_value():
        raise LiveSignalPreflightError("minimum_quantity_not_representable")
    if underlying > max_underlying:
        raise LiveSignalPreflightError("quantity_below_exchange_minimum")
    return underlying, contracts


async def prepare_live_signal(signal: dict[str, Any]) -> dict[str, Any]:
    """Fetch live account/equity, daily PnL, positions and exchange filters, then size.

    A successful result is a preflight only. The caller must not interpret it as
    an exchange order acknowledgement or proof of effective TP/SL protection.
    """
    if not isinstance(signal, dict):
        raise LiveSignalPreflightError("invalid_signal")
    symbol = str(signal.get("symbol") or "").strip().upper()
    if symbol.startswith("TBV_"):
        symbol = symbol[4:]
    if symbol.endswith("USDT") and "-SWAP-" not in symbol:
        symbol = f"{symbol[:-4]}-SWAP-USDT"
    if not __import__("re").fullmatch(r"[A-Z0-9]+-SWAP-USDT", symbol):
        raise LiveSignalPreflightError("invalid_futures_symbol")
    side = str(signal.get("side") or "").strip().upper()
    if side not in {"LONG", "SHORT"}:
        raise LiveSignalPreflightError("invalid_signal_side")
    entry = _d(signal.get("entry_price"), "entry_price")
    atr = _d(signal.get("atr"), "atr")
    if entry <= 0 or atr <= 0:
        raise LiveSignalPreflightError("non_positive_signal_price_or_atr")
    distance = max(atr * Decimal("1.5"), entry * Decimal("0.001"))
    stop = entry - distance if side == "LONG" else entry + distance
    target = entry + distance * 2 if side == "LONG" else entry - distance * 2
    if stop <= 0 or target <= 0:
        raise LiveSignalPreflightError("invalid_signal_protection_prices")

    key, secret = _credentials()
    headers = {"X-BB-APIKEY": key}
    started = time.monotonic()
    timeout = httpx.Timeout(12.0, connect=5.0)
    try:
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=timeout, follow_redirects=False) as client:
            balance_response, pnl_response, positions_response, leverage_response, exchange_response = await __import__("asyncio").gather(
                client.get(_signed_path("/api/v1/futures/balance", secret), headers=headers),
                client.get(_signed_path("/api/v1/futures/todayPnl", secret), headers=headers),
                client.get(_signed_path("/api/v1/futures/positions", secret), headers=headers),
                client.get(_signed_path("/api/v1/futures/accountLeverage", secret, {"symbol": symbol}), headers=headers),
                client.get("/api/v1/exchangeInfo"),
            )
            named_responses = (
                ("futures_balance", balance_response),
                ("futures_today_pnl", pnl_response),
                ("futures_positions", positions_response),
                ("futures_account_leverage", leverage_response),
                ("futures_exchange_info", exchange_response),
            )
            for endpoint, response in named_responses:
                if response.is_error:
                    # Only allowlisted exchange error metadata is logged. Never include
                    # request URLs, signed query strings, API headers, or response bodies.
                    exchange_code = "unknown"
                    exchange_message = "unavailable"
                    try:
                        error_payload = response.json()
                        if isinstance(error_payload, dict):
                            raw_code = error_payload.get("code")
                            raw_message = error_payload.get("msg")
                            if raw_code is not None:
                                exchange_code = __import__("re").sub(
                                    r"[^A-Za-z0-9_.-]", "", str(raw_code)
                                )[:32] or "unknown"
                            if raw_message is not None:
                                exchange_message = __import__("re").sub(
                                    r"[^A-Za-z0-9 _.-]", "", str(raw_message)
                                )[:100] or "unavailable"
                    except ValueError:
                        pass
                    raise LiveSignalPreflightError(
                        f"toobit_account_snapshot_http_error:{endpoint}:"
                        f"status={response.status_code}:code={exchange_code}:"
                        f"message={exchange_message}"
                    )
            balance_payload = balance_response.json()
            pnl_payload = pnl_response.json()
            positions_payload = positions_response.json()
            leverage_payload = leverage_response.json()
            exchange_payload = exchange_response.json()
    except LiveSignalPreflightError:
        raise
    except (httpx.RequestError, httpx.HTTPStatusError, ValueError) as exc:
        raise LiveSignalPreflightError(f"toobit_account_snapshot_unavailable:{type(exc).__name__}") from None

    # This measures how long the five fresh exchange reads took, not the age of
    # a cached account record. All account endpoints are fetched on this request.
    fetch_duration = _validated_snapshot_fetch_duration(started, time.monotonic())
    balances = _rows(balance_payload, "futures_balance")
    usdt = [row for row in balances if str(row.get("coin", "")).upper() == "USDT"]
    if len(usdt) != 1:
        raise LiveSignalPreflightError("usdt_futures_balance_missing_or_ambiguous")
    balance = usdt[0]
    wallet_balance = _d(balance.get("balance"), "wallet_balance")
    available_margin = _d(balance.get("availableBalance"), "available_balance")
    unrealized = _d(balance.get("crossUnRealizedPnl", "0"), "cross_unrealized_pnl", allow_negative=True)
    equity = wallet_balance + unrealized
    if equity <= 0:
        raise LiveSignalPreflightError("non_positive_futures_equity")
    if available_margin <= 0:
        raise LiveSignalPreflightError("no_available_futures_margin")

    if not isinstance(pnl_payload, dict):
        raise LiveSignalPreflightError("invalid_today_pnl_response")
    pnl_data = pnl_payload.get("data", pnl_payload)
    if not isinstance(pnl_data, dict) or pnl_data.get("dayProfit") is None:
        raise LiveSignalPreflightError("today_realized_pnl_unavailable")
    daily_pnl = _d(pnl_data["dayProfit"], "today_realized_pnl", allow_negative=True)
    if daily_pnl <= -(equity * MAX_DAILY_LOSS):
        raise LiveSignalPreflightError("daily_loss_limit_reached")

    configured_leverage = _validate_symbol_leverage(leverage_payload, symbol)
    try:
        positions = parse_futures_positions(positions_payload)
    except ValueError:
        raise LiveSignalPreflightError("existing_positions_snapshot_unverified") from None
    if any(position.leverage > MAX_LEVERAGE for position in positions):
        raise LiveSignalPreflightError("existing_position_leverage_above_3x")
    existing_open_risk = Decimal("0")
    if positions:
        # Count existing exposure only when Toobit reports one unique active
        # native stop-loss with the exact current position quantity and side.
        # Missing or ambiguous protection blocks additional exposure.
        protection_client = ToobitV2OrderClient(key, secret)
        try:
            for position in positions:
                try:
                    position_spec = parse_contract_spec(exchange_payload, position.symbol)
                    position_multiplier = _d(position_spec.get("contract_multiplier"), "position_contract_multiplier")
                except (ContractSpecError, LiveSignalPreflightError):
                    raise LiveSignalPreflightError("existing_position_contract_spec_unverified") from None
                algo_payload = await protection_client.list_open_algo_orders(symbol=position.symbol)
                close_side = "SELL" if position.side == "LONG" else "BUY"
                try:
                    algo_rows = algo_payload.get("data") if isinstance(algo_payload, dict) else None
                    if not isinstance(algo_rows, list):
                        raise ProtectionVerificationError("unexpected_tpsl_data")
                    candidates = [
                        row for row in algo_rows
                        if isinstance(row, dict)
                        and str(row.get("stopOrderType", "")).upper() == "STOP_LOSS"
                        and str(row.get("stopType", "FIXED_STOP")).upper() == "FIXED_STOP"
                        and str(row.get("triggerBy", "")).upper() in {"MARK_PRICE", "CONTRACT_PRICE"}
                        and str(row.get("status", "")).upper() == "ORDER_NEW"
                        and str(row.get("symbol", "")).upper() == position.symbol
                        and str(row.get("positionSide", "")).upper() == position.side
                        and str(row.get("side", "")).upper() == close_side
                        and (
                            _d(row.get("origQty"), "existing_stop_quantity") == position.contracts
                            or (
                                _d(row.get("origQty"), "existing_stop_quantity") == 0
                                and position.available_contracts == position.contracts
                            )
                        )
                    ]
                    if len(candidates) != 1:
                        raise ProtectionVerificationError("effective_stop_loss_missing_or_ambiguous")
                    candidate = candidates[0]
                    effective_stop = verify_effective_stop_loss(
                        algo_payload,
                        symbol=position.symbol,
                        position_side=position.side,
                        close_side=close_side,
                        quantity=position.contracts,
                        stop_price=candidate.get("stopPrice"),
                        trigger_by=str(candidate.get("triggerBy", "")).upper(),
                        available_quantity=position.available_contracts,
                    )
                except (ProtectionVerificationError, AttributeError, TypeError, LiveSignalPreflightError):
                    raise LiveSignalPreflightError("existing_position_stop_loss_unverified") from None
                stop = _d(effective_stop.get("stop_price"), "existing_stop_price")
                if position.side == "LONG":
                    if stop >= position.mark_price:
                        raise LiveSignalPreflightError("existing_position_stop_not_below_mark")
                    distance_to_stop = position.mark_price - stop
                else:
                    if stop <= position.mark_price:
                        raise LiveSignalPreflightError("existing_position_stop_not_above_mark")
                    distance_to_stop = stop - position.mark_price
                existing_open_risk += distance_to_stop * position.contracts * position_multiplier
        except ToobitV2OrderError:
            raise LiveSignalPreflightError("existing_position_protection_unavailable") from None
        finally:
            await protection_client.aclose()

    try:
        spec = parse_contract_spec(exchange_payload, symbol)
        _require_openable_contract(spec)
        filters = ContractFilters.from_toobit_spec(spec)
    except (ContractSpecError, InvalidOrderIntent, ValueError):
        raise LiveSignalPreflightError("signal_contract_spec_unverified") from None
    multiplier = _d(spec.get("contract_multiplier"), "contract_multiplier")
    tick_size = _d(spec.get("tick_size_price"), "tick_size_price")
    # Align protective triggers to Toobit's exact price tick without widening
    # the stop beyond the strategy's risk distance. Stops round toward entry;
    # take-profit triggers round away from entry.
    if side == "LONG":
        stop = _ceil_step(stop, tick_size)
        target = _ceil_step(target, tick_size)
        if stop >= entry or target <= entry:
            raise LiveSignalPreflightError("protective_prices_invalid_after_tick_alignment")
    else:
        stop = _floor_step(stop, tick_size)
        target = _floor_step(target, tick_size)
        if stop <= entry or target >= entry:
            raise LiveSignalPreflightError("protective_prices_invalid_after_tick_alignment")
    distance = abs(entry - stop)
    risk_budget = equity * RISK_PER_TRADE
    portfolio_risk_remaining = equity * MAX_PORTFOLIO_RISK - existing_open_risk
    if portfolio_risk_remaining <= 0:
        raise LiveSignalPreflightError("portfolio_open_risk_limit_reached")
    risk_budget = min(risk_budget, portfolio_risk_remaining)
    notional_budget = equity * MAX_SINGLE_NOTIONAL
    leverage_budget = min(available_margin, equity) * MAX_LEVERAGE
    max_underlying_quantity = min(
        risk_budget / distance,
        notional_budget / entry,
        leverage_budget / entry,
        _d(spec.get("max_qty_underlying"), "max_qty_underlying"),
    )
    precision = _d(spec.get("quantity_precision_step"), "quantity_precision_step")
    underlying_step = _d(spec.get("step_size_underlying"), "step_size_underlying")
    exchange_minimum = _d(spec.get("min_qty_underlying"), "min_qty_underlying")
    exchange_min_notional = _d(spec.get("min_notional_usdt", "0"), "min_notional_usdt")
    # Convert both Toobit minimum filters into one underlying-quantity floor.
    # Round upward to the LOT_SIZE step, then to contract precision; never
    # increase beyond the already-computed risk/notional/margin ceiling.
    minimum_for_filters = max(
        exchange_minimum,
        _ceil_step(exchange_min_notional / entry, underlying_step)
        if exchange_min_notional > 0 else exchange_minimum,
    )
    contract_quantity = _floor_step(max_underlying_quantity / multiplier, precision)
    underlying_quantity = _floor_step(contract_quantity * multiplier, underlying_step)
    contract_quantity = underlying_quantity / multiplier
    if underlying_quantity < minimum_for_filters:
        underlying_quantity, contract_quantity = _minimum_compliant_quantity(
            max_underlying_quantity, minimum_for_filters, underlying_step, multiplier, precision
        )
    if contract_quantity <= 0:
        raise LiveSignalPreflightError("sized_quantity_below_exchange_precision")

    side_order = "BUY" if side == "LONG" else "SELL"
    intent = _prepare_order_intent_safely(
        symbol=symbol,
        side=side_order,
        order_type="MARKET",
        quantity=format(contract_quantity, "f"),
        client_order_id="SAMER-PREFLIGHT",
        filters=filters,
        market_reference_price=entry,
    )
    if Decimal(intent.quantity) != contract_quantity:
        raise LiveSignalPreflightError("sized_quantity_not_aligned_to_exchange_precision")
    notional = underlying_quantity * entry
    risk_amount = underlying_quantity * distance
    required_margin = notional / MAX_LEVERAGE
    if underlying_quantity < _d(spec.get("min_qty_underlying"), "min_qty_underlying"):
        raise LiveSignalPreflightError("quantity_below_exchange_minimum")
    if underlying_quantity > _d(spec.get("max_qty_underlying"), "max_qty_underlying"):
        raise LiveSignalPreflightError("quantity_above_exchange_maximum")
    if notional < exchange_min_notional:
        raise LiveSignalPreflightError("notional_below_exchange_minimum")
    if notional > notional_budget or risk_amount > risk_budget or required_margin > available_margin:
        raise LiveSignalPreflightError("sized_order_exceeds_approved_risk_limits")

    return {
        "status": "PREPARED",
        "mode": "READ_ONLY_LIVE_SIGNAL_PREFLIGHT",
        "exchange": "TOOBIT",
        "symbol": symbol,
        "side": side,
        "order_side": side_order,
        "position_side": side,
        "entry_reference": format(entry, "f"),
        "stop_loss": format(stop, "f"),
        "take_profit": format(target, "f"),
        "quantity_contracts": intent.quantity,
        "contract_multiplier": format(multiplier, "f"),
        "equity_usdt": format(equity, "f"),
        "available_margin_usdt": format(available_margin, "f"),
        "configured_symbol_leverage": format(configured_leverage, "f"),
        "daily_pnl_usdt": format(daily_pnl, "f"),
        "risk_amount_usdt": format(risk_amount, "f"),
        "existing_open_risk_usdt": format(existing_open_risk, "f"),
        "notional_usdt": format(notional, "f"),
        "required_margin_at_3x_usdt": format(required_margin, "f"),
        "risk_limits": {
            "per_trade_pct": "0.5",
            "daily_loss_pct": "2",
            "portfolio_open_risk_pct": "1.5",
            "max_leverage": "3",
            "max_single_notional_pct": "10",
        },
        "snapshot_age_seconds": format(fetch_duration, "f"),
        "snapshot_fetch_duration_seconds": format(fetch_duration, "f"),
        "snapshot_freshness_basis": "fresh_exchange_reads_completed_on_this_request",
        "live_order_submitted": False,
        "note": "Sizing and account preflight only; no exchange order was submitted.",
    }
