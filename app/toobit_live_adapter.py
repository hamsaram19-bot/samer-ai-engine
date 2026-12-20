"""Toobit USDT-M order lifecycle: persist intent and verify attached TP/SL."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import hmac
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Body, Header, HTTPException, Response

from app.internal_auth import internal_token_is_configured, valid_internal_bearer
from app.live_execution import (
    ContractFilters, PreparedOrder, prepare_order_intent, live_release_gates_satisfied,
)
from app.live_signal_bridge import prepare_live_signal, LiveSignalPreflightError
from app.order_ledger import SQLiteOrderLedger
from app.position_sync import PositionSnapshotError, parse_futures_positions
from app.toobit_contracts_readonly import parse_contract_spec
from app.toobit_tpsl_lifecycle import (
    ProtectionVerificationError, verify_effective_stop_loss, verify_effective_take_profit,
)
from app.toobit_v2_order_client import ToobitV2OrderClient, ToobitV2OrderError
from app.live_kill_switch import DurableLiveKillSwitch, live_execution_must_be_blocked

router = APIRouter()
BASE_URL = "https://api.toobit.com"
_SUBMIT_LOCK = asyncio.Lock()


def _credentials() -> tuple[str, str]:
    key = "".join(ch for ch in os.getenv("TOOBIT_LIVE_API_KEY", "") if ch not in " \t\r\n\v\f")
    secret = "".join(ch for ch in os.getenv("TOOBIT_LIVE_API_SECRET", "") if ch not in " \t\r\n\v\f")
    if not key or not secret or not key.isascii() or not secret.isascii():
        raise HTTPException(status_code=503, detail="Toobit API credentials unavailable")
    if any(ord(ch) < 33 or ord(ch) > 126 for ch in key) or any(ord(ch) < 32 or ord(ch) == 127 for ch in secret):
        raise HTTPException(status_code=503, detail="Toobit API credentials invalid")
    return key, secret


def _authorize(authorization: str | None) -> None:
    token = os.getenv("SAMER_INTERNAL_API_TOKEN", "")
    if not internal_token_is_configured(token):
        raise HTTPException(status_code=503, detail="Private order API is not configured")
    if not valid_internal_bearer(token, authorization):
        raise HTTPException(status_code=401, detail="Unauthorized")


def _db_path() -> str:
    path = os.getenv("SAMER_SQLITE_PATH", "/data/samer.db")
    if path == ":memory:":
        raise HTTPException(status_code=503, detail="Persistent order storage is unavailable")
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    return path


def _meta_db(path: str) -> None:
    with closing(sqlite3.connect(path, timeout=10)) as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS samer_live_order_protection (
                client_order_id TEXT PRIMARY KEY,
                position_side TEXT NOT NULL,
                stop_price TEXT NOT NULL,
                trigger_by TEXT NOT NULL,
                close_side TEXT NOT NULL,
                take_profit_price TEXT,
                tp_trigger_by TEXT,
                created_at TEXT NOT NULL
            )
        """)
        columns = {row[1] for row in db.execute("PRAGMA table_info(samer_live_order_protection)")}
        if "take_profit_price" not in columns:
            db.execute("ALTER TABLE samer_live_order_protection ADD COLUMN take_profit_price TEXT")
        if "tp_trigger_by" not in columns:
            db.execute("ALTER TABLE samer_live_order_protection ADD COLUMN tp_trigger_by TEXT")
        db.commit()


def _save_meta(path: str, cid: str, position_side: str, stop_price: str, trigger_by: str,
               close_side: str, take_profit_price: str, tp_trigger_by: str) -> None:
    _meta_db(path)
    with closing(sqlite3.connect(path, timeout=10)) as db:
        db.execute(
            """INSERT OR IGNORE INTO samer_live_order_protection
               (client_order_id, position_side, stop_price, trigger_by, close_side,
                take_profit_price, tp_trigger_by, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (cid, position_side, stop_price, trigger_by, close_side,
             take_profit_price, tp_trigger_by, datetime.now(timezone.utc).isoformat()),
        )
        existing = db.execute(
            """SELECT position_side, stop_price, trigger_by, close_side,
                      take_profit_price, tp_trigger_by
               FROM samer_live_order_protection WHERE client_order_id=?""",
            (cid,),
        ).fetchone()
        expected = (position_side, stop_price, trigger_by, close_side, take_profit_price, tp_trigger_by)
        if existing is None or tuple(map(str, existing)) != expected:
            raise HTTPException(status_code=409, detail="client_order_id_protection_conflict")
        db.commit()


def _get_meta(path: str, cid: str) -> dict[str, str]:
    _meta_db(path)
    with closing(sqlite3.connect(path, timeout=10)) as db:
        row = db.execute(
            """SELECT position_side, stop_price, trigger_by, close_side,
                      take_profit_price, tp_trigger_by
               FROM samer_live_order_protection WHERE client_order_id=?""",
            (cid,),
        ).fetchone()
    if row is None or row[4] is None or row[5] is None:
        raise HTTPException(status_code=404, detail="Complete TP/SL protection record not found")
    return dict(zip(("position_side", "stop_price", "trigger_by", "close_side",
                     "take_profit_price", "tp_trigger_by"), map(str, row)))


def _signed_v1_query(secret: str, params: dict[str, Any]) -> str:
    query = urlencode(params)
    signature = hmac.new(secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{query}&signature={signature}"


async def _positions(key: str, secret: str) -> tuple:
    params = {"timestamp": int(datetime.now(timezone.utc).timestamp() * 1000), "recvWindow": 5000}
    query = _signed_v1_query(secret, params)
    try:
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=httpx.Timeout(12.0, connect=5.0)) as http:
            response = await http.get(f"/api/v1/futures/positions?{query}", headers={"X-BB-APIKEY": key})
            response.raise_for_status()
            payload = response.json()
        return parse_futures_positions(payload)
    except (httpx.RequestError, httpx.HTTPStatusError, ValueError, PositionSnapshotError) as exc:
        raise HTTPException(status_code=502, detail="Unable to reconcile Toobit positions") from exc


def _require_openable_contract(spec: dict[str, Any]) -> None:
    if spec.get("can_open") is not True:
        status = str(spec.get("status") or "UNKNOWN").upper()
        raise HTTPException(status_code=409, detail=f"toobit_contract_not_openable:{status}")


async def _contract_filters(symbol: str) -> ContractFilters:
    try:
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=httpx.Timeout(12.0, connect=5.0)) as http:
            response = await http.get("/api/v1/exchangeInfo")
            response.raise_for_status()
            payload = response.json()
        spec = parse_contract_spec(payload, symbol)
        _require_openable_contract(spec)
        return ContractFilters.from_toobit_spec(spec)
    except (httpx.RequestError, httpx.HTTPStatusError, ValueError, InvalidOperation) as exc:
        raise HTTPException(status_code=502, detail="Unable to validate Toobit contract rules") from exc


def _positive(value: Any, field: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise HTTPException(status_code=422, detail=f"invalid_{field}")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise HTTPException(status_code=422, detail=f"invalid_{field}") from None
    if not number.is_finite() or number <= 0:
        raise HTTPException(status_code=422, detail=f"invalid_{field}")
    return number


def _order_data(payload: dict[str, Any]) -> dict[str, Any]:
    data = payload.get("data", payload)
    if isinstance(data, list):
        data = data[0] if data else {}
    if not isinstance(data, dict):
        raise HTTPException(status_code=502, detail="Unexpected Toobit order response")
    return data


async def _reconcile(client: ToobitV2OrderClient, ledger: SQLiteOrderLedger, path: str, cid: str, symbol: str) -> dict[str, Any]:
    try:
        payload = await client.get_order(symbol=symbol, orig_client_order_id=cid)
    except ToobitV2OrderError as exc:
        raise HTTPException(status_code=409, detail="Order state remains unknown; do not resubmit") from exc
    data = _order_data(payload)
    record = ledger.get(cid)
    status = str(data.get("status", "")).upper()
    executed = data.get("executedQty", data.get("executedQuantity", "0"))
    exchange_id = str(data.get("orderId") or record.exchange_order_id or "")
    if exchange_id and not record.exchange_order_id:
        ledger.acknowledge(cid, exchange_id)
    if status in {"NEW", "PARTIALLY_FILLED", "FILLED", "CANCELED", "REJECTED"}:
        record = ledger.apply_exchange_update(cid, status=status, executed_quantity=executed)
    meta = _get_meta(path, cid)
    if record.executed_quantity <= 0:
        return {"order_state": record.state.value, "executed_quantity": str(record.executed_quantity), "stop_loss": "PENDING_UNTIL_FILL", "protected": False}
    positions = await _positions(client._api_key, client._api_secret.decode("utf-8"))
    matching_positions = [p for p in positions if p.symbol == symbol and p.side == meta["position_side"]]
    if len(matching_positions) != 1 or matching_positions[0].contracts != record.executed_quantity:
        return {"order_state": record.state.value, "executed_quantity": str(record.executed_quantity), "stop_loss": "POSITION_QUANTITY_NOT_RECONCILED", "protected": False}
    try:
        algo_payload = await client.list_open_algo_orders(symbol=symbol)
        verified_sl = verify_effective_stop_loss(
            algo_payload, symbol=symbol, position_side=meta["position_side"],
            close_side=meta["close_side"], quantity=record.executed_quantity,
            stop_price=meta["stop_price"], trigger_by=meta["trigger_by"],
        )
        verified_tp = verify_effective_take_profit(
            algo_payload, symbol=symbol, position_side=meta["position_side"],
            close_side=meta["close_side"], quantity=record.executed_quantity,
            take_profit_price=meta["take_profit_price"], trigger_by=meta["tp_trigger_by"],
        )
    except (ToobitV2OrderError, ProtectionVerificationError):
        return {"order_state": record.state.value, "executed_quantity": str(record.executed_quantity),
                "stop_loss": "NOT_VERIFIED_EFFECTIVE", "take_profit": "NOT_VERIFIED_EFFECTIVE",
                "protected": False}
    return {"order_state": record.state.value, "executed_quantity": str(record.executed_quantity),
            "stop_loss": "ORDER_NEW", "take_profit": "ORDER_NEW", "protected": True,
            "protection": {"stop_loss": verified_sl, "take_profit": verified_tp}}


async def _ensure_symbol_leverage_at_most_3x(
    symbol: str, key: str, secret: str
) -> Decimal:
    """Lower an unused symbol's configured leverage to 3x, then verify by readback."""
    positions = await _positions(key, secret)
    same_symbol = [position for position in positions if position.symbol == symbol]
    if same_symbol:
        if any(position.leverage > Decimal("3") for position in same_symbol):
            raise HTTPException(status_code=409, detail="existing_symbol_position_leverage_above_3x")
        return min(position.leverage for position in same_symbol)

    client = ToobitV2OrderClient(key, secret, mutations_enabled=True)
    try:
        payload = await client.get_symbol_leverage(symbol=symbol)
        data = payload.get("data", payload) if isinstance(payload, dict) else payload
        rows = data if isinstance(data, list) else [data] if isinstance(data, dict) else []
        matching = [
            row for row in rows
            if isinstance(row, dict)
            and str(row.get("symbolId", row.get("symbol", ""))).strip().upper() == symbol
        ]
        if len(matching) > 1:
            raise HTTPException(status_code=502, detail="symbol_leverage_setting_ambiguous")
        if matching:
            try:
                current = Decimal(str(matching[0].get("leverage")))
            except (InvalidOperation, TypeError, ValueError):
                raise HTTPException(status_code=502, detail="invalid_configured_symbol_leverage") from None
            if not current.is_finite() or current <= 0:
                raise HTTPException(status_code=502, detail="invalid_configured_symbol_leverage")
            if current <= Decimal("3"):
                return current

        # A symbol with no saved leverage row receives the approved 3x cap.
        changed = await client.set_symbol_leverage(symbol=symbol, leverage="3")
        changed_data = changed.get("data", changed) if isinstance(changed, dict) else {}
        try:
            applied = Decimal(str(changed_data.get("leverage")))
        except (AttributeError, InvalidOperation, TypeError, ValueError):
            raise HTTPException(status_code=502, detail="toobit_leverage_change_unverified") from None
        if not applied.is_finite() or applied <= 0 or applied > Decimal("3"):
            raise HTTPException(status_code=409, detail="toobit_leverage_change_not_applied")

        verified = await client.get_symbol_leverage(symbol=symbol)
        verified_data = verified.get("data", verified) if isinstance(verified, dict) else verified
        verified_rows = verified_data if isinstance(verified_data, list) else [verified_data] if isinstance(verified_data, dict) else []
        verified_matching = [
            row for row in verified_rows
            if isinstance(row, dict)
            and str(row.get("symbolId", row.get("symbol", ""))).strip().upper() == symbol
        ]
        if len(verified_matching) != 1:
            raise HTTPException(status_code=502, detail="symbol_leverage_readback_missing_or_ambiguous")
        try:
            actual = Decimal(str(verified_matching[0].get("leverage")))
        except (InvalidOperation, TypeError, ValueError):
            raise HTTPException(status_code=502, detail="invalid_symbol_leverage_readback") from None
        if not actual.is_finite() or actual <= 0 or actual > Decimal("3"):
            raise HTTPException(status_code=409, detail="symbol_leverage_above_3x_after_update")
        return actual
    except ToobitV2OrderError as exc:
        # The client error contains only allowlisted exchange code/message or
        # transport class; surface it so production logs can identify the
        # actual rejection without exposing signed URLs, keys, or request data.
        safe_reason = str(exc)[:180]
        raise HTTPException(
            status_code=502,
            detail=f"toobit_leverage_operation_failed:{safe_reason}",
        ) from exc
    finally:
        await client.aclose()


@router.post("/api/private/toobit/order")
async def submit_toobit_live_order(
    response: Response,
    intent: dict[str, Any] = Body(...),
    authorization: str | None = Header(default=None),
):
    """Submit one explicit Toobit opening order and reconcile its native attached SL."""
    _authorize(authorization)
    if live_execution_must_be_blocked() or not live_release_gates_satisfied():
        raise HTTPException(status_code=503, detail="Live execution release gates are not fully certified")
    symbol = str(intent.get("symbol", "")).strip().upper()
    if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", symbol):
        raise HTTPException(status_code=422, detail="invalid_futures_symbol")
    side = str(intent.get("side", "")).strip().upper()
    position_side = str(intent.get("positionSide", "")).strip().upper()
    order_type = str(intent.get("type", "")).strip().upper()
    cid = str(intent.get("newClientOrderId", "")).strip()
    if position_side not in {"LONG", "SHORT"} or (side, position_side) not in {("BUY", "LONG"), ("SELL", "SHORT")}:
        raise HTTPException(status_code=422, detail="opening_side_position_mismatch")
    if intent.get("category", "USDT") != "USDT":
        raise HTTPException(status_code=422, detail="usdtm_category_required")
    # Never trust caller-supplied quantity or protection prices for a live
    # entry. Rebuild them from a fresh authenticated Toobit account snapshot
    # and the strategy signal at the final submission boundary.
    signal = intent.get("signal")
    if not isinstance(signal, dict):
        raise HTTPException(status_code=422, detail="strategy_signal_required_for_account_sizing")
    if (
        str(signal.get("symbol", "")).strip().upper() != symbol
        or str(signal.get("side", "")).strip().upper() != position_side
    ):
        raise HTTPException(status_code=422, detail="strategy_signal_order_identity_mismatch")
    _positive(signal.get("entry_price"), "entry_price")
    _positive(signal.get("atr"), "atr")
    key, secret = _credentials()
    # Check Toobit's current contract status before any account-setting write.
    # A non-openable/offline contract must never receive a leverage mutation.
    filters = await _contract_filters(symbol)
    await _ensure_symbol_leverage_at_most_3x(symbol, key, secret)
    try:
        sized = await prepare_live_signal(signal)
    except LiveSignalPreflightError as exc:
        raise HTTPException(status_code=409, detail=f"live_signal_preflight_blocked:{str(exc)[:120]}") from exc
    if sized["symbol"] != symbol or sized["position_side"] != position_side:
        raise HTTPException(status_code=422, detail="strategy_signal_order_identity_mismatch")
    stop_price = _positive(sized["stop_loss"], "stopLoss")
    take_profit_price = _positive(sized["take_profit"], "takeProfit")
    tp_trigger_by = str(intent.get("tpTriggerBy", "")).upper()
    if tp_trigger_by not in {"MARK_PRICE", "CONTRACT_PRICE"}:
        raise HTTPException(status_code=422, detail="invalid_tpTriggerBy")
    if position_side == "LONG" and not stop_price < take_profit_price:
        raise HTTPException(status_code=422, detail="long_tp_must_be_above_sl")
    if position_side == "SHORT" and not take_profit_price < stop_price:
        raise HTTPException(status_code=422, detail="short_tp_must_be_below_sl")
    trigger_by = str(intent.get("slTriggerBy", "")).upper()
    if trigger_by not in {"MARK_PRICE", "CONTRACT_PRICE"}:
        raise HTTPException(status_code=422, detail="invalid_slTriggerBy")
    close_side = "SELL" if position_side == "LONG" else "BUY"
    price = intent.get("price")
    prepared = prepare_order_intent(
        symbol=symbol, side=side, order_type=order_type,
        quantity=sized["quantity_contracts"], price=price,
        client_order_id=cid, filters=filters,
    )
    if Decimal(str(sized["quantity_contracts"])) != Decimal(prepared.quantity):
        raise HTTPException(status_code=422, detail="sized_quantity_not_aligned_to_exchange_precision")
    if price is not None and Decimal(str(price)) != Decimal(str(prepared.price)):
        raise HTTPException(status_code=422, detail="price_not_aligned_to_exchange_tick")
    tick = filters.tick_size
    if stop_price / tick != (stop_price / tick).to_integral_value():
        raise HTTPException(status_code=422, detail="stopLoss_not_aligned_to_exchange_tick")
    if take_profit_price / tick != (take_profit_price / tick).to_integral_value():
        raise HTTPException(status_code=422, detail="takeProfit_not_aligned_to_exchange_tick")
    if order_type == "LIMIT" and intent.get("timeInForce") not in {"GTC", "FOK", "IOC", "POST_ONLY"}:
        raise HTTPException(status_code=422, detail="invalid_timeInForce")
    path = _db_path()
    ledger = SQLiteOrderLedger(path)
    try:
        ledger.get(cid)
        raise HTTPException(status_code=409, detail="client_order_id_already_registered; reconcile instead of resubmitting")
    except Exception as exc:
        if isinstance(exc, HTTPException):
            raise
        if "unknown_client_order_id" not in str(exc):
            raise
    _save_meta(path, cid, position_side, str(stop_price), trigger_by, close_side, str(take_profit_price), tp_trigger_by)

    async with _SUBMIT_LOCK:
        positions = await _positions(key, secret)
        if any(p.symbol == symbol and p.side == position_side and p.contracts > 0 for p in positions):
            raise HTTPException(status_code=409, detail="existing_position_on_symbol_side; ambiguous_stop_link")
        client = ToobitV2OrderClient(key, secret, mutations_enabled=True)
        try:
            open_orders = await client.list_open_orders(symbol=symbol)
            open_rows = open_orders.get("data")
            if not isinstance(open_rows, list):
                raise HTTPException(status_code=502, detail="Unexpected Toobit open-orders response")
            if any(
                isinstance(row, dict) and row.get("positionSide") == position_side and row.get("side") == side
                for row in open_rows
            ):
                raise HTTPException(status_code=409, detail="existing_opening_order_on_symbol_side")
            algo = await client.list_open_algo_orders(symbol=symbol)
            algo_rows = algo.get("data")
            if not isinstance(algo_rows, list):
                raise HTTPException(status_code=502, detail="Unexpected Toobit open TP/SL response")
            if any(
                isinstance(row, dict) and row.get("positionSide") == position_side and row.get("stopOrderType") in {"STOP_LOSS", "TAKE_PROFIT"}
                for row in algo_rows
            ):
                raise HTTPException(status_code=409, detail="existing_tp_sl_on_symbol_side")
            record = ledger.register_submission(prepared)
            body = {
                "category": "USDT", "symbol": prepared.symbol, "side": prepared.side,
                "positionSide": position_side, "type": prepared.order_type,
                "newClientOrderId": cid, "quantity": prepared.quantity,
                "takeProfit": str(take_profit_price), "tpTriggerBy": tp_trigger_by,
                "tpOrderType": str(intent.get("tpOrderType", "MARKET")).upper(),
                "stopLoss": str(stop_price), "slTriggerBy": trigger_by,
                "slOrderType": str(intent.get("slOrderType", "MARKET")).upper(),
            }
            if prepared.price is not None:
                body["price"] = prepared.price
                body["timeInForce"] = intent["timeInForce"]
            if body["tpOrderType"] == "LIMIT":
                body["tpLimitPrice"] = str(_positive(intent.get("tpLimitPrice"), "tpLimitPrice"))
            if body["slOrderType"] == "LIMIT":
                body["slLimitPrice"] = str(_positive(intent.get("slLimitPrice"), "slLimitPrice"))
            try:
                submitted = await client.create_order(body)
                data = _order_data(submitted)
            except ToobitV2OrderError:
                ledger.mark_unknown(cid)
                try:
                    data = _order_data(await client.get_order(symbol=symbol, orig_client_order_id=cid))
                except ToobitV2OrderError:
                    raise HTTPException(status_code=409, detail="submission_state_unknown; do_not_resubmit")
            exchange_id = str(data.get("orderId") or "")
            if exchange_id:
                ledger.acknowledge(cid, exchange_id)
            status = str(data.get("status", "NEW")).upper()
            executed = data.get("executedQty", "0")
            if status in {"NEW", "PARTIALLY_FILLED", "FILLED", "CANCELED", "REJECTED"}:
                ledger.apply_exchange_update(cid, status=status, executed_quantity=executed)
            result = await _reconcile(client, ledger, path, cid, symbol)
            result.update({
                "status": "accepted",
                "client_order_id": cid,
                "exchange_order_id": exchange_id or None,
                "symbol": symbol,
                "position_side": position_side,
                "live_order_submitted": True,
            })
            response.headers["Cache-Control"] = "no-store"
            return result
        except HTTPException:
            raise
        except (ValueError, ToobitV2OrderError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)[:160]) from exc
        finally:
            await client.aclose()


@router.get("/api/private/toobit/order/{client_order_id}")
async def reconcile_toobit_live_order(
    client_order_id: str,
    response: Response,
    authorization: str | None = Header(default=None),
):
    _authorize(authorization)
    key, secret = _credentials()
    path = _db_path()
    ledger = SQLiteOrderLedger(path)
    record = ledger.get(client_order_id)
    client = ToobitV2OrderClient(key, secret)
    try:
        result = await _reconcile(client, ledger, path, client_order_id, record.intent.symbol)
    except HTTPException:
        raise
    finally:
        await client.aclose()
    response.headers["Cache-Control"] = "no-store"
    return {"client_order_id": client_order_id, "symbol": record.intent.symbol, **result}


@router.delete("/api/private/toobit/order/{client_order_id}")
async def cancel_toobit_live_order(
    client_order_id: str,
    response: Response,
    authorization: str | None = Header(default=None),
):
    """Cancel one known live order; ambiguous outcomes are reconciled, never retried."""
    _authorize(authorization)
    key, secret = _credentials()
    path = _db_path()
    ledger = SQLiteOrderLedger(path)
    record = ledger.get(client_order_id)
    if record.state.value in {"FILLED", "CANCELED", "REJECTED"}:
        response.headers["Cache-Control"] = "no-store"
        return {
            "client_order_id": client_order_id,
            "order_state": record.state.value,
            "cancel_requested": False,
            "terminal": True,
        }

    client = ToobitV2OrderClient(key, secret, mutations_enabled=True)
    try:
        # Resolve prior timeouts or in-flight cancellation before another mutation.
        if record.state.value in {"SUBMITTING", "UNKNOWN", "CANCEL_PENDING"}:
            try:
                await _reconcile(client, ledger, path, client_order_id, record.intent.symbol)
            except HTTPException as exc:
                raise HTTPException(
                    status_code=409,
                    detail="order_state_unresolved; do_not_repeat_cancel",
                ) from exc
            record = ledger.get(client_order_id)
            if record.state.value in {"SUBMITTING", "UNKNOWN", "CANCEL_PENDING"}:
                raise HTTPException(
                    status_code=409,
                    detail="order_state_unresolved; do_not_repeat_cancel",
                )

        if record.state.value not in {"ACKNOWLEDGED", "PARTIALLY_FILLED"}:
            raise HTTPException(status_code=409, detail="order_not_cancelable_in_current_state")

        ledger.request_cancel(client_order_id)
        try:
            await client.cancel_order(
                symbol=record.intent.symbol,
                orig_client_order_id=client_order_id,
            )
        except ToobitV2OrderError:
            # A timeout may mean the exchange accepted the cancellation.
            # Persist ambiguity and query the exchange; never resend DELETE.
            ledger.mark_unknown(client_order_id)

        try:
            result = await _reconcile(
                client, ledger, path, client_order_id, record.intent.symbol
            )
        except HTTPException as exc:
            raise HTTPException(
                status_code=409,
                detail="cancel_state_unknown; reconcile_before_any_further_action",
            ) from exc

        response.headers["Cache-Control"] = "no-store"
        return {
            "client_order_id": client_order_id,
            "symbol": record.intent.symbol,
            "cancel_requested": True,
            **result,
        }
    finally:
        await client.aclose()


@router.post("/api/private/toobit/kill-switch/stop")
async def stop_toobit_live_execution(
    response: Response,
    authorization: str | None = Header(default=None),
):
    """Durably stop future live mutations; stopping remains available when trading is disabled."""
    _authorize(authorization)
    try:
        state = DurableLiveKillSwitch(_db_path()).stop("OPERATOR_EMERGENCY_STOP")
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Emergency stop storage unavailable") from exc
    response.headers["Cache-Control"] = "no-store"
    return {"status": "stopped", "live_execution_blocked": True, **state}


@router.post("/api/private/toobit/position/{symbol}/{position_side}/flash-close")
async def flash_close_toobit_position(
    symbol: str,
    position_side: str,
    response: Response,
    authorization: str | None = Header(default=None),
):
    """Emergency-only Toobit flash close; stop new entries and verify the position afterward."""
    _authorize(authorization)
    normalized_symbol = str(symbol or "").strip().upper()
    normalized_side = str(position_side or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", normalized_symbol):
        raise HTTPException(status_code=422, detail="invalid_futures_symbol")
    if normalized_side not in {"LONG", "SHORT"}:
        raise HTTPException(status_code=422, detail="invalid_position_side")

    key, secret = _credentials()
    path = _db_path()
    try:
        # Persist the stop before sending the close request. This endpoint remains
        # available while ordinary live entries are disabled or the switch is stopped.
        DurableLiveKillSwitch(path).stop("OPERATOR_FLASH_CLOSE")
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Emergency stop storage unavailable") from exc

    async with _SUBMIT_LOCK:
        before = await _positions(key, secret)
        matching = [
            item for item in before
            if item.symbol == normalized_symbol and item.side == normalized_side
            and item.contracts > 0
        ]
        if len(matching) > 1:
            raise HTTPException(status_code=409, detail="position_snapshot_ambiguous")
        if not matching:
            response.headers["Cache-Control"] = "no-store"
            return {
                "status": "already_flat",
                "symbol": normalized_symbol,
                "position_side": normalized_side,
                "live_execution_blocked": True,
            }

        params = {
            "symbol": normalized_symbol,
            "side": normalized_side,
            "category": "USDT",
            "timestamp": int(datetime.now(timezone.utc).timestamp() * 1000),
            "recvWindow": 5000,
        }
        signed_query = _signed_v1_query(secret, params)
        try:
            async with httpx.AsyncClient(
                base_url=BASE_URL,
                timeout=httpx.Timeout(12.0, connect=5.0),
                follow_redirects=False,
            ) as http:
                upstream = await http.post(
                    f"/api/v1/futures/flashClose?{signed_query}",
                    headers={"X-BB-APIKEY": key},
                )
                upstream.raise_for_status()
                payload = upstream.json()
            if (
                not isinstance(payload, dict)
                or payload.get("code") not in (200, "200", 0, "0", "SUCCESS")
                or not payload.get("orderId")
            ):
                raise ValueError("unexpected_flash_close_response")
        except (httpx.RequestError, httpx.HTTPStatusError, ValueError) as exc:
            # Do not retry a flash close after an ambiguous response.
            raise HTTPException(
                status_code=409,
                detail="flash_close_state_unknown; refresh_positions_before_retry",
            ) from exc

        try:
            after = await _positions(key, secret)
        except HTTPException as exc:
            raise HTTPException(
                status_code=409,
                detail="flash_close_sent_but_position_recheck_failed",
            ) from exc
        remaining = [
            item for item in after
            if item.symbol == normalized_symbol and item.side == normalized_side
            and item.contracts > 0
        ]
        remaining_quantity = sum((item.contracts for item in remaining), Decimal("0"))
        response.headers["Cache-Control"] = "no-store"
        if remaining_quantity > 0:
            response.status_code = 202
            return {
                "status": "close_submitted_unconfirmed",
                "symbol": normalized_symbol,
                "position_side": normalized_side,
                "close_order_id": str(payload["orderId"]),
                "remaining_contracts": str(remaining_quantity),
                "live_execution_blocked": True,
                "note": "Do not repeat flash close blindly; refresh positions and order history.",
            }
        return {
            "status": "closed_and_position_reconciled",
            "symbol": normalized_symbol,
            "position_side": normalized_side,
            "close_order_id": str(payload["orderId"]),
            "remaining_contracts": "0",
            "live_execution_blocked": True,
        }
