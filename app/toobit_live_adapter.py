"""Toobit USDT-M order lifecycle: persist intent and verify attached TP/SL."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING
import hashlib
import logging
from math import gcd
import hmac
import os
import re
import sqlite3
import json
import time
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Body, Header, HTTPException, Query, Response

from app.internal_auth import internal_token_is_configured, valid_internal_bearer
from app.live_execution import (
    ContractFilters, PreparedOrder,
    prepare_order_intent, live_release_gates_satisfied,
)
from app.live_signal_bridge import prepare_live_signal, LiveSignalPreflightError, MIN_NET_REWARD_RISK_RATIO
from app.order_ledger import SQLiteOrderLedger
from app.staged_profit_ledger import SQLiteStagedProfitLedger
from app.staged_profit_position_lifecycle import (
    StagedPositionLifecycleError, resolve_staged_position_lifecycle,
)
from app.staged_profit_trade_reconciliation import (
    TradeLifecycleReconciliationError, reconcile_current_position_trade_lifecycle,
)
from app.staged_profit_funding_attribution import (
    FundingAttributionError, attribute_symbol_funding_to_position,
)
from app.staged_profit_net_pnl import (
    NetProfitAccountingError, calculate_verified_net_profit_after_costs,
)
from app.staged_profit_taking import plan_staged_profit_take
from app.position_sync import PositionSnapshotError, parse_futures_positions
from app.live_portfolio_analytics import build_live_portfolio_analytics, PortfolioAnalyticsError
from app.toobit_contracts_readonly import parse_contract_spec
from app.toobit_tpsl_lifecycle import (
    ProtectionVerificationError, verify_effective_stop_loss, verify_effective_take_profit,
    verify_position_available_for_full_protection,
)
from app.toobit_v2_order_client import ToobitV2OrderClient, ToobitV2OrderError
from app.live_kill_switch import DurableLiveKillSwitch, live_execution_must_be_blocked
from app.live_execution import live_trading_environment_enabled
from app.strategy_learning_journal import record_exactly_attributed_strategy_outcome

router = APIRouter()
logger = logging.getLogger("samer.toobit.live")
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


def adaptive_profit_protection_enabled() -> bool:
    """Live entries require the independent adaptive profit-lock worker."""
    return os.getenv(
        "SAMER_TOOBIT_ADAPTIVE_PROFIT_PROTECTION_ENABLED", "false"
    ).strip().lower() in {"1", "true", "yes", "on"}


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


def _meta_db(path: str, *, busy_timeout_seconds: float = 10) -> None:
    with closing(sqlite3.connect(path, timeout=busy_timeout_seconds)) as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS samer_live_order_protection (
                client_order_id TEXT PRIMARY KEY,
                position_side TEXT NOT NULL,
                stop_price TEXT NOT NULL,
                trigger_by TEXT NOT NULL,
                close_side TEXT NOT NULL,
                take_profit_price TEXT,
                tp_trigger_by TEXT,
                created_at TEXT NOT NULL,
                pre_entry_position_contracts TEXT,
                pre_entry_opposite_position_contracts TEXT,
                pre_entry_snapshot_at TEXT,
                initial_net_risk_estimate_usdt TEXT,
                initial_order_quantity TEXT,
                symbol TEXT, strategy_event_id TEXT, strategy_id TEXT,
                strategy_version TEXT, market_regime TEXT, setup_score TEXT
            )
        """)
        columns = {row[1] for row in db.execute("PRAGMA table_info(samer_live_order_protection)")}
        for column in (
            "take_profit_price", "tp_trigger_by",
            "stop_loss_order_id", "stop_loss_client_order_id",
            "take_profit_order_id", "take_profit_client_order_id",
            "protected_quantity", "amendment_state", "amendment_status",
            "amendment_started_at", "amendment_order_id", "amendment_client_order_id",
            "amendment_symbol", "amendment_side", "amendment_position_side",
            "amendment_leg", "amendment_quantity", "amendment_stop_price",
            "amendment_trigger_by", "amendment_replacement_order_id",
            "amendment_replacement_client_order_id",
            "pre_entry_position_contracts", "pre_entry_opposite_position_contracts",
            "pre_entry_snapshot_at", "initial_net_risk_estimate_usdt",
            "initial_order_quantity", "symbol", "strategy_event_id", "strategy_id",
            "strategy_version", "market_regime", "setup_score",
        ):
            if column not in columns:
                db.execute(
                    f"ALTER TABLE samer_live_order_protection ADD COLUMN {column} TEXT"
                )
        columns = {row[1] for row in db.execute("PRAGMA table_info(samer_live_order_protection)")}
        if "strategy_entry_submitted" not in columns:
            db.execute("ALTER TABLE samer_live_order_protection ADD COLUMN strategy_entry_submitted INTEGER NOT NULL DEFAULT 0")
        db.execute("""
            CREATE TABLE IF NOT EXISTS samer_strategy_live_attribution (
                exchange_position_id TEXT PRIMARY KEY, client_order_id TEXT NOT NULL,
                strategy_event_id TEXT NOT NULL, attribution_status TEXT NOT NULL,
                realized_pnl_usdt TEXT, matched_at TEXT NOT NULL, updated_at TEXT NOT NULL
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS samer_closed_trade_history (
                exchange_position_id TEXT PRIMARY KEY,
                symbol TEXT NOT NULL, side TEXT NOT NULL, status TEXT NOT NULL,
                open_time TEXT, close_time INTEGER NOT NULL,
                open_avg_price TEXT, close_avg_price TEXT,
                position_quantity TEXT, closed_quantity TEXT, leverage TEXT,
                realized_pnl_usdt TEXT NOT NULL,
                realized_pnl_without_fee_usdt TEXT,
                open_fee_usdt TEXT, close_fee_usdt TEXT,
                funding_cost_usdt TEXT, close_reason TEXT,
                source_payload_json TEXT NOT NULL,
                first_recorded_at TEXT NOT NULL, last_seen_at TEXT NOT NULL
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS samer_closed_trade_history_close_time_idx ON samer_closed_trade_history(close_time)")
        db.execute("""
            CREATE TABLE IF NOT EXISTS samer_funding_flow_ledger (
                exchange_flow_id TEXT PRIMARY KEY,
                symbol TEXT NOT NULL, asset TEXT NOT NULL,
                flow_type TEXT NOT NULL, created_ms INTEGER NOT NULL,
                change_usdt TEXT NOT NULL,
                attribution_status TEXT NOT NULL,
                source_payload_json TEXT NOT NULL,
                first_recorded_at TEXT NOT NULL, last_seen_at TEXT NOT NULL
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS samer_funding_flow_symbol_time_idx ON samer_funding_flow_ledger(symbol, created_ms)")
        db.execute("""
            CREATE TABLE IF NOT EXISTS samer_user_trade_fill_history (
                trade_id TEXT PRIMARY KEY,
                order_id TEXT,
                symbol TEXT NOT NULL,
                time_ms INTEGER NOT NULL,
                price TEXT,
                qty TEXT,
                commission_asset TEXT,
                commission TEXT,
                maker_rebate TEXT,
                order_type TEXT,
                is_maker INTEGER,
                side TEXT NOT NULL,
                realized_pnl TEXT,
                ticket_id TEXT,
                source_payload_json TEXT NOT NULL,
                first_recorded_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS samer_user_trade_fill_symbol_time_idx ON samer_user_trade_fill_history(symbol, time_ms)")
        db.commit()


def _actual_fill_net_economics(
    *,
    position_side: str,
    fill_price: Decimal,
    stop_price: Decimal,
    target_price: Decimal,
    underlying_quantity: Decimal,
    open_fee_rate: Decimal,
    close_fee_rate: Decimal,
    slippage_rate_each_side: Decimal,
    funding_rate: Decimal,
    funding_periods: int,
) -> dict[str, Decimal]:
    """Revalue stop/target economics at the confirmed fill using the same cost model as preflight."""
    if (
        position_side not in {"LONG", "SHORT"}
        or min(fill_price, stop_price, target_price, underlying_quantity) <= 0
        or min(open_fee_rate, close_fee_rate, slippage_rate_each_side) < 0
        or slippage_rate_each_side >= 1
        or not funding_rate.is_finite()
        or isinstance(funding_periods, bool)
        or funding_periods < 0
    ):
        raise ValueError("invalid_actual_fill_economics_inputs")
    direction = Decimal("1") if position_side == "LONG" else Decimal("-1")
    effective_stop = stop_price * (Decimal("1") - direction * slippage_rate_each_side)
    effective_target = target_price * (Decimal("1") - direction * slippage_rate_each_side)
    if (
        effective_stop <= 0 or effective_target <= 0
        or direction * (fill_price - effective_stop) <= 0
        or direction * (effective_target - fill_price) <= 0
    ):
        raise ValueError("actual_fill_exit_geometry_degraded")
    entry_fee = underlying_quantity * fill_price * open_fee_rate
    stop_fee = underlying_quantity * effective_stop * close_fee_rate
    target_fee = underlying_quantity * effective_target * close_fee_rate
    adverse_funding_rate = max(funding_rate * direction, Decimal("0"))
    funding_cost = (
        underlying_quantity * fill_price * adverse_funding_rate
        * Decimal(funding_periods)
    )
    net_loss = (
        underlying_quantity * abs(fill_price - effective_stop)
        + entry_fee + stop_fee + funding_cost
    )
    net_reward = (
        underlying_quantity * abs(effective_target - fill_price)
        - entry_fee - target_fee - funding_cost
    )
    net_rr = net_reward / net_loss if net_loss > 0 else Decimal("0")
    return {
        "effective_stop_price": effective_stop,
        "effective_target_price": effective_target,
        "entry_fee_usdt": entry_fee,
        "stop_exit_fee_usdt": stop_fee,
        "target_exit_fee_usdt": target_fee,
        "funding_cost_usdt": funding_cost,
        "net_loss_usdt": net_loss,
        "net_reward_usdt": net_reward,
        "net_reward_risk_ratio": net_rr,
    }


def _save_meta(path: str, cid: str, position_side: str, stop_price: str, trigger_by: str,
               close_side: str, take_profit_price: str, tp_trigger_by: str, *,
               pre_entry_position_contracts: str | None = None,
               pre_entry_opposite_position_contracts: str | None = None,
               pre_entry_snapshot_at: str | None = None,
               initial_net_risk_estimate_usdt: str | None = None,
               initial_order_quantity: str | None = None,
               symbol: str | None = None, strategy_event_id: str | None = None,
               strategy_id: str | None = None, strategy_version: str | None = None,
               market_regime: str | None = None, setup_score: str | None = None) -> None:
    _meta_db(path)
    with closing(sqlite3.connect(path, timeout=10)) as db:
        db.execute(
            """INSERT OR IGNORE INTO samer_live_order_protection
               (client_order_id, position_side, stop_price, trigger_by, close_side,
                take_profit_price, tp_trigger_by, created_at,
                pre_entry_position_contracts, pre_entry_opposite_position_contracts,
                pre_entry_snapshot_at, initial_net_risk_estimate_usdt,
                initial_order_quantity, symbol, strategy_event_id, strategy_id,
                strategy_version, market_regime, setup_score)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cid, position_side, stop_price, trigger_by, close_side,
             take_profit_price, tp_trigger_by, datetime.now(timezone.utc).isoformat(),
             pre_entry_position_contracts, pre_entry_opposite_position_contracts,
             pre_entry_snapshot_at, initial_net_risk_estimate_usdt,
             initial_order_quantity, symbol, strategy_event_id, strategy_id,
             strategy_version, market_regime, setup_score),
        )
        existing = db.execute(
            """SELECT position_side, stop_price, trigger_by, close_side,
                      take_profit_price, tp_trigger_by,
                      pre_entry_position_contracts, pre_entry_opposite_position_contracts,
                      pre_entry_snapshot_at, initial_net_risk_estimate_usdt,
                      initial_order_quantity, symbol, strategy_event_id, strategy_id,
                      strategy_version, market_regime, setup_score
               FROM samer_live_order_protection WHERE client_order_id=?""",
            (cid,),
        ).fetchone()
        expected = (
            position_side, stop_price, trigger_by, close_side,
            take_profit_price, tp_trigger_by,
            pre_entry_position_contracts, pre_entry_opposite_position_contracts,
            pre_entry_snapshot_at, initial_net_risk_estimate_usdt,
            initial_order_quantity, symbol, strategy_event_id, strategy_id,
            strategy_version, market_regime, setup_score,
        )
        if existing is None or tuple(existing) != expected:
            raise HTTPException(status_code=409, detail="client_order_id_protection_conflict")
        db.commit()


def _mark_strategy_entry_submitted(path: str, cid: str) -> None:
    """Allow outcome attribution only after Toobit acknowledged the entry submission."""
    _meta_db(path)
    with closing(sqlite3.connect(path, timeout=10)) as db:
        db.execute(
            "UPDATE samer_live_order_protection SET strategy_entry_submitted=1 WHERE client_order_id=? AND strategy_event_id IS NOT NULL",
            (cid,),
        )
        db.commit()


def _save_verified_protection_ids(
    path: str, cid: str, *, stop: dict[str, Any],
    take_profit: dict[str, Any], protected_quantity: Decimal,
) -> None:
    """Persist only exchange-verified identities; reject identity drift."""
    values = (
        str(stop.get("order_id") or "").strip(),
        str(stop.get("stop_client_order_id") or "").strip(),
        str(take_profit.get("order_id") or "").strip(),
        str(take_profit.get("take_profit_client_order_id") or "").strip(),
        str(protected_quantity),
    )
    if not all(values[:4]) or protected_quantity <= 0:
        raise ProtectionVerificationError("verified_protection_identity_incomplete")
    if values[0] == values[2] or values[1] == values[3]:
        raise ProtectionVerificationError("verified_protection_identity_collision")
    _meta_db(path)
    with closing(sqlite3.connect(path, timeout=10)) as db:
        row = db.execute(
            """SELECT stop_loss_order_id, stop_loss_client_order_id,
                      take_profit_order_id, take_profit_client_order_id
               FROM samer_live_order_protection WHERE client_order_id=?""",
            (cid,),
        ).fetchone()
        if row is None:
            raise ProtectionVerificationError("protection_metadata_missing")
        existing = tuple(row)
        for old_value, new_value in zip(existing, values[:4]):
            if old_value not in (None, "") and str(old_value) != new_value:
                raise ProtectionVerificationError("verified_protection_identity_changed")
        db.execute(
            """UPDATE samer_live_order_protection
               SET stop_loss_order_id=?, stop_loss_client_order_id=?,
                   take_profit_order_id=?, take_profit_client_order_id=?,
                   protected_quantity=?
               WHERE client_order_id=?""",
            (*values, cid),
        )
        db.commit()


def persist_staged_protection_metadata(
    record: dict[str, Any] | Any,
    stop: dict[str, Any],
    take_profit: dict[str, Any],
    protected_quantity: Decimal,
    *,
    path: str | None = None,
) -> None:
    """Atomically CAS-update both saved TP/SL identities and stage-intent identity."""
    position_key = str(record.get("position_key") or "")
    parts = position_key.split(":")
    stage = str(record.get("stage") or "").upper()
    if len(parts) != 3 or parts[0] != "toobit-entry" or stage not in {"P1", "P2", "P3"}:
        raise ProtectionVerificationError("staged_position_key_entry_identity_invalid")
    cid = parts[1]
    expected = tuple(
        str(record.get(field) or "").strip()
        for field in (
            "pre_close_stop_order_id", "pre_close_stop_client_order_id",
            "pre_close_take_profit_order_id", "pre_close_take_profit_client_order_id",
        )
    )
    replacement = (
        str(stop.get("orderId") or "").strip(),
        str(stop.get("clientOrderId") or "").strip(),
        str(take_profit.get("orderId") or "").strip(),
        str(take_profit.get("clientOrderId") or "").strip(),
    )
    try:
        quantity = Decimal(str(protected_quantity))
    except (InvalidOperation, TypeError, ValueError):
        raise ProtectionVerificationError("staged_protection_quantity_invalid") from None
    if (
        not all(expected) or len(set(expected)) != 4
        or not all(replacement) or len(set(replacement)) != 4
        or not quantity.is_finite() or quantity <= 0
    ):
        raise ProtectionVerificationError("staged_protection_readback_invalid")

    database_path = path or _db_path()
    _meta_db(database_path)
    SQLiteStagedProfitLedger(database_path)
    with closing(sqlite3.connect(database_path, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        try:
            meta = db.execute(
                """SELECT stop_loss_order_id, stop_loss_client_order_id,
                          take_profit_order_id, take_profit_client_order_id
                   FROM samer_live_order_protection WHERE client_order_id=?""",
                (cid,),
            ).fetchone()
            intent = db.execute(
                """SELECT pre_close_stop_order_id, pre_close_stop_client_order_id,
                          pre_close_take_profit_order_id, pre_close_take_profit_client_order_id
                   FROM samer_staged_profit_intents
                   WHERE position_key=? AND stage=?""",
                (position_key, stage),
            ).fetchone()
            if meta is None or intent is None:
                raise ProtectionVerificationError("staged_protection_metadata_or_intent_missing")
            current_meta = tuple(str(value or "") for value in meta)
            current_intent = tuple(str(value or "") for value in intent)
            if current_meta != expected or current_intent != expected:
                raise ProtectionVerificationError("staged_protection_metadata_compare_and_swap_failed")
            meta_update = db.execute(
                """UPDATE samer_live_order_protection
                   SET stop_loss_order_id=?, stop_loss_client_order_id=?,
                       take_profit_order_id=?, take_profit_client_order_id=?,
                       protected_quantity=?
                   WHERE client_order_id=? AND stop_loss_order_id=?
                     AND stop_loss_client_order_id=? AND take_profit_order_id=?
                     AND take_profit_client_order_id=?""",
                (*replacement, format(quantity, "f"), cid, *expected),
            )
            intent_update = db.execute(
                """UPDATE samer_staged_profit_intents
                   SET pre_close_stop_order_id=?, pre_close_stop_client_order_id=?,
                       pre_close_take_profit_order_id=?, pre_close_take_profit_client_order_id=?,
                       updated_at=?
                   WHERE position_key=? AND stage=?
                     AND pre_close_stop_order_id=? AND pre_close_stop_client_order_id=?
                     AND pre_close_take_profit_order_id=? AND pre_close_take_profit_client_order_id=?""",
                (*replacement, datetime.now(timezone.utc).isoformat(), position_key, stage, *expected),
            )
            if meta_update.rowcount != 1 or intent_update.rowcount != 1:
                raise ProtectionVerificationError("staged_protection_metadata_compare_and_swap_failed")
            db.commit()
        except Exception:
            db.rollback()
            raise


def _set_protection_amendment_state(
    path: str, cid: str, *, state: str, order_id: str,
    client_order_id: str, symbol: str, side: str, position_side: str,
    leg: str, quantity: str, stop_price: str, trigger_by: str,
) -> None:
    """Persist exact amendment intent before making a non-idempotent exchange write."""
    allowed = {"STOP_LOSS_AMENDMENT_IN_FLIGHT", "TAKE_PROFIT_AMENDMENT_IN_FLIGHT"}
    normalized_leg = str(leg).upper()
    if state not in allowed or normalized_leg not in {"STOP_LOSS", "TAKE_PROFIT"}:
        raise ProtectionVerificationError("invalid_protection_amendment_state")
    try:
        qty = Decimal(str(quantity))
        price = Decimal(str(stop_price))
    except (InvalidOperation, TypeError, ValueError):
        raise ProtectionVerificationError("invalid_protection_amendment_intent") from None
    if not qty.is_finite() or qty <= 0 or not price.is_finite() or price <= 0:
        raise ProtectionVerificationError("invalid_protection_amendment_intent")
    intent = (
        str(order_id).strip(), str(client_order_id).strip(), str(symbol).upper(),
        str(side).upper(), str(position_side).upper(), normalized_leg,
        format(qty, "f"), format(price, "f"), str(trigger_by).upper(),
    )
    if not all(intent):
        raise ProtectionVerificationError("incomplete_protection_amendment_intent")
    _meta_db(path)
    with closing(sqlite3.connect(path, timeout=10)) as db:
        cursor = db.execute(
            """UPDATE samer_live_order_protection
               SET amendment_state=?, amendment_status='SUBMISSION_UNKNOWN',
                   amendment_started_at=?, amendment_order_id=?,
                   amendment_client_order_id=?, amendment_symbol=?,
                   amendment_side=?, amendment_position_side=?, amendment_leg=?,
                   amendment_quantity=?, amendment_stop_price=?, amendment_trigger_by=?,
                   amendment_replacement_order_id=NULL,
                   amendment_replacement_client_order_id=NULL
               WHERE client_order_id=? AND COALESCE(amendment_state, '')=''
                 AND COALESCE(amendment_status, '') IN ('', 'VERIFIED')
            """
            , (state, datetime.now(timezone.utc).isoformat(), *intent, cid),
        )
        if cursor.rowcount != 1:
            raise ProtectionVerificationError("protection_amendment_state_conflict")
        db.commit()

def _clear_protection_amendment_state(path: str, cid: str, *, expected_state: str) -> None:
    _meta_db(path)
    with closing(sqlite3.connect(path, timeout=10)) as db:
        cursor = db.execute(
            """UPDATE samer_live_order_protection SET amendment_state=NULL, amendment_status='VERIFIED'
               WHERE client_order_id=? AND amendment_state=?""",
            (cid, expected_state),
        )
        if cursor.rowcount != 1:
            raise ProtectionVerificationError("protection_amendment_state_stale")
        db.commit()

def _replace_one_verified_protection_id(
    path: str, cid: str, *, leg: str,
    expected_order_id: str, expected_client_order_id: str,
    replacement: dict[str, Any],
) -> None:
    """Persist one amended leg immediately; keep common protected qty unchanged."""
    normalized_leg = str(leg).upper()
    if normalized_leg == "STOP_LOSS":
        order_column, client_column = "stop_loss_order_id", "stop_loss_client_order_id"
        new_order = str(replacement.get("order_id") or "").strip()
        new_client = str(replacement.get("stop_client_order_id") or "").strip()
    elif normalized_leg == "TAKE_PROFIT":
        order_column, client_column = "take_profit_order_id", "take_profit_client_order_id"
        new_order = str(replacement.get("order_id") or "").strip()
        new_client = str(replacement.get("take_profit_client_order_id") or "").strip()
    else:
        raise ProtectionVerificationError("invalid_protection_amendment_leg")
    if not all((expected_order_id, expected_client_order_id, new_order, new_client)):
        raise ProtectionVerificationError("protection_amendment_identity_incomplete")
    if new_order == expected_order_id or new_client == expected_client_order_id:
        raise ProtectionVerificationError("protection_amendment_identity_not_replaced")
    _meta_db(path)
    with closing(sqlite3.connect(path, timeout=10)) as db:
        row = db.execute(
            f"SELECT {order_column}, {client_column} "
            "FROM samer_live_order_protection WHERE client_order_id=?",
            (cid,),
        ).fetchone()
        if row is None or tuple(map(str, row)) != (expected_order_id, expected_client_order_id):
            raise ProtectionVerificationError("protection_amendment_identity_stale")
        other_order_column = (
            "take_profit_order_id" if normalized_leg == "STOP_LOSS"
            else "stop_loss_order_id"
        )
        other_client_column = (
            "take_profit_client_order_id" if normalized_leg == "STOP_LOSS"
            else "stop_loss_client_order_id"
        )
        other = db.execute(
            f"SELECT {other_order_column}, {other_client_column} "
            "FROM samer_live_order_protection WHERE client_order_id=?",
            (cid,),
        ).fetchone()
        if other is None or new_order == str(other[0] or "") or new_client == str(other[1] or ""):
            raise ProtectionVerificationError("protection_amendment_identity_collision")
        db.execute(
            f"UPDATE samer_live_order_protection SET {order_column}=?, {client_column}=?, "
            "amendment_state=?, amendment_status='RESPONSE_RECEIVED', "
            "amendment_replacement_order_id=?, amendment_replacement_client_order_id=? "
            "WHERE client_order_id=?",
            (new_order, new_client, "STOP_LOSS_VERIFY_PENDING" if normalized_leg == "STOP_LOSS" else "TAKE_PROFIT_VERIFY_PENDING", new_order, new_client, cid),
        )
        db.commit()


async def _sync_one_fixed_protection_leg(
    client: ToobitV2OrderClient, *, path: str, client_order_id: str,
    symbol: str, meta: dict[str, str], quantity: Decimal,
    available_quantity: Decimal, algo_payload: dict[str, Any], leg: str,
) -> tuple[dict[str, str], dict[str, Any]]:
    """Verify or amend exactly one previously recorded fixed TP/SL leg."""
    normalized_leg = str(leg).upper()
    if normalized_leg == "STOP_LOSS":
        order_key, client_key = "stop_loss_order_id", "stop_loss_client_order_id"
        expected_price, trigger = meta["stop_price"], meta["trigger_by"]
        verifier = verify_effective_stop_loss
    elif normalized_leg == "TAKE_PROFIT":
        order_key, client_key = "take_profit_order_id", "take_profit_client_order_id"
        expected_price, trigger = meta["take_profit_price"], meta["tp_trigger_by"]
        verifier = verify_effective_take_profit
    else:
        raise ProtectionVerificationError("invalid_protection_amendment_leg")

    saved_order_id = str(meta.get(order_key, "")).strip()
    saved_client_id = str(meta.get(client_key, "")).strip()
    if not saved_order_id or not saved_client_id:
        raise ProtectionVerificationError("saved_protection_identity_missing")
    rows = algo_payload.get("data") if isinstance(algo_payload, dict) else None
    if not isinstance(rows, list):
        raise ProtectionVerificationError("unexpected_tpsl_data")
    matches = [
        row for row in rows
        if isinstance(row, dict) and str(row.get("orderId", "")).strip() == saved_order_id
    ]
    if len(matches) != 1:
        raise ProtectionVerificationError("saved_protection_order_missing_or_ambiguous")
    row = matches[0]
    expected_row = {
        "clientOrderId": saved_client_id,
        "symbol": symbol.upper(),
        "side": meta["close_side"].upper(),
        "positionSide": meta["position_side"].upper(),
        "stopOrderType": normalized_leg,
        "status": "ORDER_NEW",
    }
    for field, value in expected_row.items():
        if str(row.get(field, "")).upper() != value.upper():
            raise ProtectionVerificationError(f"saved_protection_order_mismatch:{field}")
    if str(row.get("stopType") or "FIXED_STOP").upper() != "FIXED_STOP":
        raise ProtectionVerificationError("saved_protection_is_not_fixed_stop")
    if str(row.get("type", "")).upper() not in {
        "STOP_PROFIT_LOSS", "STOP_PROFIT_LOSS_MARKET",
    }:
        raise ProtectionVerificationError("saved_protection_wrong_order_family")
    if Decimal(str(row.get("stopPrice", "0"))) != Decimal(str(expected_price)):
        raise ProtectionVerificationError("saved_protection_trigger_price_changed")
    if str(row.get("triggerBy") or "CONTRACT_PRICE").upper() != trigger.upper():
        raise ProtectionVerificationError("saved_protection_trigger_source_changed")
    try:
        configured_quantity = Decimal(str(row.get("origQty")))
    except (InvalidOperation, TypeError, ValueError):
        raise ProtectionVerificationError("saved_protection_quantity_invalid") from None
    if not configured_quantity.is_finite() or configured_quantity < 0:
        raise ProtectionVerificationError("saved_protection_quantity_invalid")
    try:
        previously_protected = Decimal(str(meta.get("protected_quantity", "")))
    except (InvalidOperation, TypeError, ValueError):
        raise ProtectionVerificationError("previous_protected_quantity_invalid") from None
    if not previously_protected.is_finite() or previously_protected <= 0:
        raise ProtectionVerificationError("previous_protected_quantity_invalid")
    pending_state = "STOP_LOSS_VERIFY_PENDING" if normalized_leg == "STOP_LOSS" else "TAKE_PROFIT_VERIFY_PENDING"
    in_flight_state = "STOP_LOSS_AMENDMENT_IN_FLIGHT" if normalized_leg == "STOP_LOSS" else "TAKE_PROFIT_AMENDMENT_IN_FLIGHT"
    amendment_state = str(meta.get("amendment_state") or "")
    if configured_quantity > 0 and configured_quantity != previously_protected:
        if not (configured_quantity == quantity and amendment_state == pending_state):
            raise ProtectionVerificationError("exchange_protection_quantity_differs_from_saved_baseline")

    fresh_position = await client.get_positions(symbol=symbol, side=meta["position_side"])
    fresh_available = verify_position_available_for_full_protection(
        fresh_position, symbol=symbol,
        position_side=meta["position_side"], quantity=quantity,
    )
    if fresh_available != available_quantity:
        raise ProtectionVerificationError("position_changed_before_protection_verification")

    if amendment_state == in_flight_state:
        raise ProtectionVerificationError("protection_amendment_outcome_unknown_manual_reconciliation_required")
    if amendment_state and amendment_state != pending_state:
        raise ProtectionVerificationError("another_protection_amendment_requires_reconciliation")
    if configured_quantity not in (Decimal("0"), quantity):
        if amendment_state != pending_state:
            _set_protection_amendment_state(
                path, client_order_id, state=in_flight_state,
                order_id=saved_order_id, client_order_id=saved_client_id,
                symbol=symbol, side=meta["close_side"],
                position_side=meta["position_side"], leg=normalized_leg,
                quantity=format(quantity, "f"), stop_price=expected_price,
                trigger_by=trigger,
            )
        # Do not retry if the request outcome becomes ambiguous.
        amended = await client.amend_fixed_tpsl_order(
            order_id=saved_order_id,
            symbol=symbol,
            side=meta["close_side"],
            position_side=meta["position_side"],
            stop_order_type=normalized_leg,
            quantity=format(quantity, "f"),
            stop_price=expected_price,
            trigger_by=trigger,
        )
        data = amended.get("data")
        if not isinstance(data, dict):
            raise ProtectionVerificationError("amended_protection_response_missing_data")
        replacement = {
            "order_id": str(data.get("orderId") or ""),
            ("stop_client_order_id" if normalized_leg == "STOP_LOSS"
             else "take_profit_client_order_id"): str(data.get("clientOrderId") or ""),
        }
        _replace_one_verified_protection_id(
            path, client_order_id, leg=normalized_leg,
            expected_order_id=saved_order_id,
            expected_client_order_id=saved_client_id,
            replacement=replacement,
        )
        meta[order_key] = replacement["order_id"]
        meta[client_key] = replacement[
            "stop_client_order_id" if normalized_leg == "STOP_LOSS"
            else "take_profit_client_order_id"
        ]
        algo_payload = await client.list_open_algo_orders(symbol=symbol)
        rows = algo_payload.get("data")
        matches = [
            item for item in rows
            if isinstance(item, dict)
            and str(item.get("orderId", "")).strip() == meta[order_key]
        ] if isinstance(rows, list) else []
        if len(matches) != 1:
            raise ProtectionVerificationError("amended_protection_not_visible_or_ambiguous")
        row = matches[0]
        if (
            str(row.get("clientOrderId", "")).strip() != meta[client_key]
            or str(row.get("status", "")).upper() != "ORDER_NEW"
        ):
            raise ProtectionVerificationError("amended_protection_identity_not_effective")
        fresh_position = await client.get_positions(symbol=symbol, side=meta["position_side"])
        fresh_available = verify_position_available_for_full_protection(
            fresh_position, symbol=symbol,
            position_side=meta["position_side"], quantity=quantity,
        )
        if fresh_available != available_quantity:
            raise ProtectionVerificationError("position_changed_after_protection_amendment")

    verified = verifier(
        {"code": 200, "data": [row]},
        symbol=symbol,
        position_side=meta["position_side"],
        close_side=meta["close_side"],
        quantity=quantity,
        **(
            {"stop_price": expected_price}
            if normalized_leg == "STOP_LOSS"
            else {"take_profit_price": expected_price}
        ),
        trigger_by=trigger,
        available_quantity=available_quantity,
    )
    current_meta = _get_meta(path, client_order_id)
    if str(current_meta.get("amendment_state") or "") == pending_state:
        _clear_protection_amendment_state(path, client_order_id, expected_state=pending_state)
    return verified, algo_payload


def _amendment_candidate_matches(
    row: dict[str, Any], *, meta: dict[str, str], old_order_id: str,
    started_ms: int, now_ms: int,
) -> bool:
    """Strictly match a replacement candidate against the persisted amendment intent."""
    if not isinstance(row, dict) or str(row.get("orderId", "")).strip() == old_order_id:
        return False
    expected = {
        "symbol": meta["amendment_symbol"],
        "side": meta["amendment_side"],
        "positionSide": meta["amendment_position_side"],
        "stopOrderType": meta["amendment_leg"],
        "stopType": "FIXED_STOP",
    }
    for field, value in expected.items():
        if str(row.get(field, "")).upper() != str(value).upper():
            return False
    if str(row.get("type", "")).upper() not in {"STOP_PROFIT_LOSS", "STOP_PROFIT_LOSS_MARKET"}:
        return False
    try:
        if Decimal(str(row.get("origQty"))) != Decimal(meta["amendment_quantity"]):
            return False
        if Decimal(str(row.get("stopPrice"))) != Decimal(meta["amendment_stop_price"]):
            return False
        event_ms = int(str(row.get("time", "0")))
    except (InvalidOperation, TypeError, ValueError):
        return False
    if str(row.get("triggerBy", "")).upper() != meta["amendment_trigger_by"].upper():
        return False
    return started_ms - 10000 <= event_ms <= now_ms + 5000


async def _recover_ambiguous_protection_amendment(
    client: ToobitV2OrderClient, *, path: str, client_order_id: str,
    symbol: str, meta: dict[str, str],
) -> bool:
    """Read-only recovery: persist a replacement only with unique exchange evidence."""
    state = str(meta.get("amendment_state") or "")
    leg = str(meta.get("amendment_leg") or "").upper()
    expected_state = "STOP_LOSS_AMENDMENT_IN_FLIGHT" if leg == "STOP_LOSS" else "TAKE_PROFIT_AMENDMENT_IN_FLIGHT"
    if state != expected_state:
        return False
    required = ("amendment_started_at", "amendment_order_id", "amendment_client_order_id",
                "amendment_symbol", "amendment_side", "amendment_position_side",
                "amendment_quantity", "amendment_stop_price", "amendment_trigger_by")
    if any(not str(meta.get(key, "")).strip() for key in required):
        raise ProtectionVerificationError("amendment_recovery_intent_incomplete")
    try:
        started = datetime.fromisoformat(meta["amendment_started_at"])
        if started.tzinfo is None:
            raise ValueError("timezone_required")
        started_ms = int(started.timestamp() * 1000)
    except (TypeError, ValueError, OverflowError):
        raise ProtectionVerificationError("amendment_recovery_timestamp_invalid") from None
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    old_id = meta["amendment_order_id"]
    old_payload = await client.get_algo_order(order_id=old_id)
    old_row = old_payload.get("data") if isinstance(old_payload, dict) else None
    if not isinstance(old_row, dict):
        raise ProtectionVerificationError("amendment_recovery_original_order_unavailable")
    old_expected = {
        "orderId": old_id, "clientOrderId": meta["amendment_client_order_id"],
        "symbol": meta["amendment_symbol"], "side": meta["amendment_side"],
        "positionSide": meta["amendment_position_side"], "stopOrderType": leg,
        "stopType": "FIXED_STOP", "stopPrice": meta["amendment_stop_price"],
        "triggerBy": meta["amendment_trigger_by"],
    }
    for field, value in old_expected.items():
        if str(old_row.get(field, "")).upper() != str(value).upper():
            raise ProtectionVerificationError(f"amendment_recovery_original_mismatch:{field}")
    if str(old_row.get("type", "")).upper() not in {"STOP_PROFIT_LOSS", "STOP_PROFIT_LOSS_MARKET"}:
        raise ProtectionVerificationError("amendment_recovery_original_wrong_order_family")
    try:
        if Decimal(str(old_row.get("origQty"))) != Decimal(str(meta.get("protected_quantity", "0"))):
            raise ProtectionVerificationError("amendment_recovery_original_quantity_mismatch")
    except (InvalidOperation, TypeError, ValueError):
        raise ProtectionVerificationError("amendment_recovery_original_quantity_invalid") from None
    if str(old_row.get("status", "")).upper() != "ORDER_CANCELED":
        raise ProtectionVerificationError("amendment_recovery_original_not_replaced")
    open_payload = await client.list_open_algo_orders_all(symbol=symbol)
    history_payload = await client.list_history_algo_orders(
        symbol=symbol, start_time_ms=max(1, started_ms - 10000), end_time_ms=now_ms + 5000,
    )
    open_rows = open_payload.get("data") if isinstance(open_payload, dict) else None
    history_rows = history_payload.get("data") if isinstance(history_payload, dict) else None
    if not isinstance(open_rows, list) or not isinstance(history_rows, list):
        raise ProtectionVerificationError("amendment_recovery_exchange_history_unavailable")
    open_candidates = [
        row for row in open_rows
        if _amendment_candidate_matches(row, meta=meta, old_order_id=old_id,
                                        started_ms=started_ms, now_ms=now_ms)
        and str(row.get("status", "")).upper() == "ORDER_NEW"
    ]
    history_candidates = [
        row for row in history_rows
        if _amendment_candidate_matches(row, meta=meta, old_order_id=old_id,
                                        started_ms=started_ms, now_ms=now_ms)
    ]
    if history_candidates:
        raise ProtectionVerificationError("amendment_recovery_terminal_candidate_requires_manual_review")
    if len(open_candidates) != 1:
        raise ProtectionVerificationError("amendment_recovery_candidate_not_unique")
    candidate_id = str(open_candidates[0].get("orderId") or "").strip()
    if not candidate_id:
        raise ProtectionVerificationError("amendment_recovery_candidate_id_missing")
    exact_payload = await client.get_algo_order(order_id=candidate_id)
    exact_row = exact_payload.get("data") if isinstance(exact_payload, dict) else None
    if not _amendment_candidate_matches(exact_row, meta=meta, old_order_id=old_id,
                                        started_ms=started_ms, now_ms=now_ms):
        raise ProtectionVerificationError("amendment_recovery_exact_candidate_mismatch")
    if str(exact_row.get("status", "")).upper() != "ORDER_NEW":
        raise ProtectionVerificationError("amendment_recovery_candidate_not_effective")
    replacement = {
        "order_id": candidate_id,
        ("stop_client_order_id" if leg == "STOP_LOSS" else "take_profit_client_order_id"):
            str(exact_row.get("clientOrderId") or "").strip(),
    }
    order_key = "stop_loss_order_id" if leg == "STOP_LOSS" else "take_profit_order_id"
    client_key = "stop_loss_client_order_id" if leg == "STOP_LOSS" else "take_profit_client_order_id"
    _replace_one_verified_protection_id(
        path, client_order_id, leg=leg, expected_order_id=meta[order_key],
        expected_client_order_id=meta[client_key], replacement=replacement,
    )
    return True

async def reconcile_live_protection_growth_once(*, limit: int = 50) -> dict[str, int]:
    """Background-only reconciliation: resize known fixed TP/SL legs on confirmed entry growth."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        raise ValueError("invalid_protection_reconciliation_limit")
    path = _db_path()
    _meta_db(path)
    ledger = SQLiteOrderLedger(path)
    with closing(sqlite3.connect(path, timeout=10)) as db:
        rows = db.execute(
            """SELECT l.client_order_id, l.symbol, l.executed_quantity,
                      m.protected_quantity
               FROM samer_order_ledger AS l
               JOIN samer_live_order_protection AS m
                 ON m.client_order_id=l.client_order_id
               WHERE m.stop_loss_order_id IS NOT NULL
                 AND m.stop_loss_client_order_id IS NOT NULL
                 AND m.take_profit_order_id IS NOT NULL
                 AND m.take_profit_client_order_id IS NOT NULL
                 AND l.executed_quantity <> COALESCE(m.protected_quantity, '0')
               ORDER BY l.updated_at ASC""",
        ).fetchall()
    candidates = []
    for candidate in rows:
        try:
            executed_value = Decimal(str(candidate[2]))
            protected_value = Decimal(str(candidate[3] or "0"))
            if executed_value > protected_value:
                candidates.append(candidate)
        except (InvalidOperation, TypeError, ValueError):
            candidates.append(candidate)
        if len(candidates) >= limit:
            break
    rows = candidates
    stats = {"scanned": 0, "growth_detected": 0, "verified": 0, "attention": 0}
    if not rows:
        return stats
    key, secret = _credentials()
    client = ToobitV2OrderClient(key, secret, mutations_enabled=True)
    try:
        for cid, symbol, raw_executed, raw_protected in rows:
            stats["scanned"] += 1
            try:
                executed_hint = Decimal(str(raw_executed))
                protected_hint = Decimal(str(raw_protected or "0"))
                if (
                    not executed_hint.is_finite()
                    or not protected_hint.is_finite()
                    or executed_hint <= protected_hint
                    or protected_hint <= 0
                ):
                    continue
                stats["growth_detected"] += 1
                async with _SUBMIT_LOCK:
                    record = ledger.get(str(cid))
                    result = await _reconcile(
                        client, ledger, path, str(cid), str(symbol)
                    )
                    quantity = Decimal(str(result["executed_quantity"]))
                    meta = _get_meta(path, str(cid))
                    if str(meta.get("amendment_state") or "").endswith("_AMENDMENT_IN_FLIGHT"):
                        await _recover_ambiguous_protection_amendment(
                            client, path=path, client_order_id=str(cid),
                            symbol=str(symbol), meta=meta,
                        )
                        meta = _get_meta(path, str(cid))
                    protected = Decimal(meta["protected_quantity"])
                    if quantity <= protected:
                        continue
                    position_payload = await client.get_positions(
                        symbol=str(symbol), side=meta["position_side"],
                    )
                    available = verify_position_available_for_full_protection(
                        position_payload, symbol=str(symbol),
                        position_side=meta["position_side"], quantity=quantity,
                    )
                    algo_payload = await client.list_open_algo_orders_all(symbol=str(symbol))
                    stop_verified, algo_payload = await _sync_one_fixed_protection_leg(
                        client, path=path, client_order_id=str(cid), symbol=str(symbol),
                        meta=meta, quantity=quantity, available_quantity=available,
                        algo_payload=algo_payload, leg="STOP_LOSS",
                    )
                    # Re-read the live position between the two independent exchange mutations.
                    position_payload = await client.get_positions(
                        symbol=str(symbol), side=meta["position_side"],
                    )
                    available = verify_position_available_for_full_protection(
                        position_payload, symbol=str(symbol),
                        position_side=meta["position_side"], quantity=quantity,
                    )
                    tp_verified, algo_payload = await _sync_one_fixed_protection_leg(
                        client, path=path, client_order_id=str(cid), symbol=str(symbol),
                        meta=meta, quantity=quantity, available_quantity=available,
                        algo_payload=algo_payload, leg="TAKE_PROFIT",
                    )
                    # Final fresh snapshot before the durable quantity baseline is advanced.
                    position_payload = await client.get_positions(
                        symbol=str(symbol), side=meta["position_side"],
                    )
                    available = verify_position_available_for_full_protection(
                        position_payload, symbol=str(symbol),
                        position_side=meta["position_side"], quantity=quantity,
                    )
                    _save_verified_protection_ids(
                        path, str(cid), stop=stop_verified,
                        take_profit=tp_verified, protected_quantity=quantity,
                    )
                    stats["verified"] += 1
            except (ProtectionVerificationError, ToobitV2OrderError, HTTPException,
                    InvalidOperation, ValueError, sqlite3.Error) as exc:
                stats["attention"] += 1
                logger.warning(
                    "Automatic TP/SL growth reconciliation requires attention cid=%s error=%s",
                    str(cid)[:48], type(exc).__name__,
                )
    finally:
        await client.aclose()
    return stats


def _replace_verified_protection_ids(
    path: str, cid: str, *,
    expected_stop_order_id: str, expected_stop_client_order_id: str,
    expected_take_profit_order_id: str, expected_take_profit_client_order_id: str,
    stop: dict[str, Any], take_profit: dict[str, Any],
    protected_quantity: Decimal,
) -> None:
    """Compare-and-swap protection identities after both replacement legs verify."""
    expected = (
        expected_stop_order_id, expected_stop_client_order_id,
        expected_take_profit_order_id, expected_take_profit_client_order_id,
    )
    replacement = (
        str(stop.get("order_id") or "").strip(),
        str(stop.get("stop_client_order_id") or "").strip(),
        str(take_profit.get("order_id") or "").strip(),
        str(take_profit.get("take_profit_client_order_id") or "").strip(),
    )
    if not all(expected) or not all(replacement) or protected_quantity <= 0:
        raise ProtectionVerificationError("protection_amendment_identity_incomplete")
    if len(set(replacement)) != 4 or replacement[0] == expected[0] or replacement[2] == expected[2]:
        raise ProtectionVerificationError("protection_amendment_identity_not_replaced")
    _meta_db(path)
    with closing(sqlite3.connect(path, timeout=10)) as db:
        row = db.execute(
            """SELECT stop_loss_order_id, stop_loss_client_order_id,
                      take_profit_order_id, take_profit_client_order_id
               FROM samer_live_order_protection WHERE client_order_id=?""",
            (cid,),
        ).fetchone()
        if row is None or tuple(map(str, row)) != expected:
            raise ProtectionVerificationError("protection_amendment_identity_stale")
        db.execute(
            """UPDATE samer_live_order_protection
               SET stop_loss_order_id=?, stop_loss_client_order_id=?,
                   take_profit_order_id=?, take_profit_client_order_id=?,
                   protected_quantity=?
               WHERE client_order_id=?""",
            (*replacement, str(protected_quantity), cid),
        )
        db.commit()


def _get_meta(path: str, cid: str) -> dict[str, str]:
    _meta_db(path)
    with closing(sqlite3.connect(path, timeout=10)) as db:
        row = db.execute(
            """SELECT position_side, stop_price, trigger_by, close_side,
                      take_profit_price, tp_trigger_by, stop_loss_order_id,
                      stop_loss_client_order_id, take_profit_order_id,
                      take_profit_client_order_id, protected_quantity,
                      amendment_state, amendment_status, amendment_started_at,
                      amendment_order_id, amendment_client_order_id, amendment_symbol,
                      amendment_side, amendment_position_side, amendment_leg,
                      amendment_quantity, amendment_stop_price, amendment_trigger_by,
                      amendment_replacement_order_id, amendment_replacement_client_order_id,
                      pre_entry_position_contracts, pre_entry_opposite_position_contracts,
                      pre_entry_snapshot_at, initial_net_risk_estimate_usdt,
                      initial_order_quantity
               FROM samer_live_order_protection WHERE client_order_id=?""",
            (cid,),
        ).fetchone()
    if row is None or row[4] is None or row[5] is None:
        raise HTTPException(status_code=404, detail="Complete TP/SL protection record not found")
    keys = (
        "position_side", "stop_price", "trigger_by", "close_side",
        "take_profit_price", "tp_trigger_by", "stop_loss_order_id",
        "stop_loss_client_order_id", "take_profit_order_id",
        "take_profit_client_order_id", "protected_quantity",
        "amendment_state", "amendment_status", "amendment_started_at",
        "amendment_order_id", "amendment_client_order_id", "amendment_symbol",
        "amendment_side", "amendment_position_side", "amendment_leg",
        "amendment_quantity", "amendment_stop_price", "amendment_trigger_by",
        "amendment_replacement_order_id", "amendment_replacement_client_order_id",
        "pre_entry_position_contracts", "pre_entry_opposite_position_contracts",
        "pre_entry_snapshot_at", "initial_net_risk_estimate_usdt",
        "initial_order_quantity",
    )
    return {key: (str(value) if value is not None else "") for key, value in zip(keys, row)}


def _staged_close_quantity_rules(filters: ContractFilters) -> tuple[Decimal, Decimal]:
    """Return a contract-unit step and minimum satisfying both Toobit quantity rules."""
    try:
        multiplier = Decimal(str(filters.contract_multiplier))
        precision_step = Decimal(str(filters.quantity_precision))
        underlying_step = Decimal(str(filters.step_size_underlying))
        minimum_underlying = Decimal(str(filters.min_qty_underlying))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("staged_close_exchange_quantity_rules_missing") from None
    if min(multiplier, precision_step, underlying_step, minimum_underlying) <= 0:
        raise ValueError("staged_close_exchange_quantity_rules_invalid")
    underlying_contract_step = underlying_step / multiplier
    exponent = max(
        0,
        -precision_step.as_tuple().exponent,
        -underlying_contract_step.as_tuple().exponent,
    )
    scale = Decimal(10) ** exponent
    left = int(precision_step * scale)
    right = int(underlying_contract_step * scale)
    common_step = Decimal(abs(left * right) // gcd(left, right)) / scale
    minimum_contracts = minimum_underlying / multiplier
    minimum_order = (
        (minimum_contracts / common_step).to_integral_value(rounding=ROUND_CEILING)
        * common_step
    )
    return common_step, minimum_order


def _signed_v1_query(secret: str, params: dict[str, Any]) -> str:
    query = urlencode(params)
    signature = hmac.new(secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{query}&signature={signature}"


async def _positions(key: str, secret: str) -> tuple:
    """Read positions with bounded retries for transient read-only transport failures.

    This endpoint is safe to retry: it is a GET and cannot mutate exchange state.
    Never retry malformed payloads or client/authentication errors.
    """
    max_attempts = 3
    retryable_statuses = {500, 502, 503, 504}
    try:
        async with httpx.AsyncClient(
            base_url=BASE_URL,
            timeout=httpx.Timeout(12.0, connect=5.0),
            follow_redirects=False,
        ) as http:
            for attempt in range(1, max_attempts + 1):
                # Sign a fresh timestamp for each attempt so recvWindow is not
                # consumed by a previous connection timeout.
                params = {
                    "timestamp": int(datetime.now(timezone.utc).timestamp() * 1000),
                    "recvWindow": 5000,
                }
                query = _signed_v1_query(secret, params)
                try:
                    response = await http.get(
                        f"/api/v1/futures/positions?{query}",
                        headers={"X-BB-APIKEY": key},
                    )
                    response.raise_for_status()
                    payload = response.json()
                    return parse_futures_positions(payload)
                except httpx.RequestError as exc:
                    if attempt >= max_attempts:
                        raise HTTPException(
                            status_code=502,
                            detail="Unable to reconcile Toobit positions",
                        ) from exc
                except httpx.HTTPStatusError as exc:
                    if (
                        exc.response.status_code not in retryable_statuses
                        or attempt >= max_attempts
                    ):
                        raise HTTPException(
                            status_code=502,
                            detail="Unable to reconcile Toobit positions",
                        ) from exc
                except (ValueError, PositionSnapshotError) as exc:
                    raise HTTPException(
                        status_code=502,
                        detail="Unable to reconcile Toobit positions",
                    ) from exc

                await asyncio.sleep(0.25 * (2 ** (attempt - 1)))
    except HTTPException:
        raise
    except (httpx.RequestError, httpx.HTTPStatusError, ValueError, PositionSnapshotError) as exc:
        raise HTTPException(
            status_code=502,
            detail="Unable to reconcile Toobit positions",
        ) from exc
    raise HTTPException(status_code=502, detail="Unable to reconcile Toobit positions")


async def get_live_open_positions_readonly() -> tuple:
    """Return a fresh authenticated Toobit positions snapshot without mutations."""
    key, secret = _credentials()
    return await _positions(key, secret)


@router.get("/api/private/toobit/positions")
async def read_live_toobit_positions(authorization: str | None = Header(default=None)):
    """Return current open Toobit positions for the authenticated dashboard."""
    _authorize(authorization)
    positions = await get_live_open_positions_readonly()
    checked_at = datetime.now(timezone.utc).isoformat()
    return {
        "status": "connected",
        "mode": "READ_ONLY_PRIVATE_POSITIONS",
        "source": "Toobit authenticated GET /api/v1/futures/positions",
        "count": len(positions),
        "checked_at": checked_at,
        "positions": [
            {
                "symbol": p.symbol,
                "side": p.side,
                "contracts": str(p.contracts),
                "available_contracts": str(p.available_contracts),
                "average_price": str(p.average_price),
                "mark_price": str(p.mark_price),
                "unrealized_pnl": str(p.unrealized_pnl),
                "leverage": str(p.leverage),
                "margin_type": p.margin_type,
            }
            for p in positions
        ],
    }



async def _fetch_complete_user_trade_history(
    client: ToobitV2OrderClient, *, symbol: str,
    start_time_ms: int, end_time_ms: int,
    page_limit: int = 1000, max_pages: int = 100,
) -> list[dict[str, Any]]:
    """Read every V1 userTrades page in a bounded interval or fail closed."""
    if start_time_ms <= 0 or end_time_ms < start_time_ms:
        raise ValueError("invalid_trade_history_range")
    if end_time_ms - start_time_ms > 90 * 24 * 60 * 60 * 1000:
        raise ValueError("trade_history_window_exceeds_documented_90_days")
    by_id: dict[str, dict[str, Any]] = {}
    cursor: str | None = None
    complete = False
    for _ in range(max_pages):
        payload = await client.get_user_trades(
            symbol=symbol, start_time_ms=start_time_ms,
            end_time_ms=end_time_ms, limit=page_limit, from_id=cursor,
        )
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(rows, list) or len(rows) > page_limit or any(not isinstance(row, dict) for row in rows):
            raise ToobitV2OrderError("user_trade_page_shape_invalid")
        if any(str(row.get("symbol") or "").strip().upper() != symbol.upper() for row in rows):
            raise ToobitV2OrderError("user_trade_page_symbol_mismatch")
        if not rows:
            complete = True
            break
        new_ids = 0
        numeric_ids: list[int] = []
        for row in rows:
            trade_id = str(row.get("id") or "").strip()
            if not trade_id.isdigit() or int(trade_id) <= 0:
                raise ToobitV2OrderError("user_trade_page_missing_trade_id")
            numeric_ids.append(int(trade_id))
            try:
                trade_time = int(str(row.get("time")))
            except (TypeError, ValueError):
                raise ToobitV2OrderError("user_trade_page_invalid_trade_time") from None
            if trade_time < start_time_ms or trade_time > end_time_ms:
                raise ToobitV2OrderError("user_trade_page_outside_requested_time_range")
            previous = by_id.get(trade_id)
            if previous is not None and previous != row:
                raise ToobitV2OrderError("conflicting_duplicate_user_trade")
            if previous is None:
                by_id[trade_id] = dict(row)
                new_ids += 1
        if any(
            numeric_ids[index] <= numeric_ids[index + 1]
            for index in range(len(numeric_ids) - 1)
        ):
            raise ToobitV2OrderError("user_trade_page_not_strictly_descending")
        if len(rows) < page_limit:
            complete = True
            break
        if new_ids == 0:
            raise ToobitV2OrderError("user_trade_pagination_made_no_progress")
        next_cursor = str(min(numeric_ids))
        if cursor is not None and int(next_cursor) >= int(cursor):
            raise ToobitV2OrderError("user_trade_pagination_cursor_did_not_decrease")
        cursor = next_cursor
    if not complete:
        raise ToobitV2OrderError("user_trade_history_page_limit_reached")
    return sorted(
        by_id.values(),
        key=lambda row: (int(str(row["time"])), int(str(row["id"]))),
    )


def _canonicalize_balance_flow_symbol(value: str) -> str:
    normalized = str(value).strip().upper()
    if normalized.endswith("USDT") and "-SWAP-" not in normalized:
        return f"{normalized[:-4]}-SWAP-USDT"
    return normalized


def _balance_flow_row_symbol(row: dict[str, Any]) -> str:
    """Resolve the exchange's compact/full symbol aliases without guessing."""
    observed_by_field = {
        field: _canonicalize_balance_flow_symbol(str(row.get(field)))
        for field in ("symbol", "symbolId")
        if str(row.get(field) or "").strip()
    }
    observed = list(observed_by_field.values())
    if not observed:
        raise ToobitV2OrderError("balance_flow_page_symbol_missing")
    if len(set(observed)) != 1:
        safe_values = {
            field: re.sub(r"[^A-Z0-9_-]", "", value.upper())[:64]
            for field, value in observed_by_field.items()
        }
        raise ToobitV2OrderError(
            "balance_flow_page_symbol_conflict:"
            f"symbol={safe_values.get('symbol', 'MISSING')}:"
            f"symbolId={safe_values.get('symbolId', 'MISSING')}"
        )
    return observed[0]


def _balance_flow_row_matches_symbol(row: dict[str, Any], symbol: str) -> bool:
    """Resolve compact/full aliases; fail on missing or conflicting identities."""
    return _balance_flow_row_symbol(row) == _canonicalize_balance_flow_symbol(symbol)


async def _fetch_complete_futures_balance_flow(
    client: ToobitV2OrderClient, *, symbol: str | None,
    start_time_ms: int, end_time_ms: int,
    page_limit: int = 1000, max_pages: int = 100,
) -> list[dict[str, Any]]:
    """Read complete V1 futures balance-flow pages, optionally retaining one symbol."""
    if start_time_ms <= 0 or end_time_ms < start_time_ms:
        raise ValueError("invalid_balance_flow_range")
    if end_time_ms - start_time_ms > 90 * 24 * 60 * 60 * 1000:
        raise ValueError("balance_flow_window_exceeds_documented_90_days")
    by_id: dict[str, dict[str, Any]] = {}
    cursor: str | None = None
    complete = False
    for _ in range(max_pages):
        request_kwargs = {
            "start_time_ms": start_time_ms,
            "end_time_ms": end_time_ms,
            "limit": page_limit,
            "from_id": cursor,
        }
        if symbol is not None:
            request_kwargs["symbol"] = symbol
        payload = await client.get_futures_balance_flow(**request_kwargs)
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(rows, list) or len(rows) > page_limit or any(not isinstance(row, dict) for row in rows):
            raise ToobitV2OrderError("balance_flow_page_shape_invalid")
        if not rows:
            complete = True
            break
        new_ids = 0
        numeric_ids: list[int] = []
        for row in rows:
            flow_id = str(row.get("id") or "").strip()
            if not flow_id.isdigit() or int(flow_id) <= 0:
                raise ToobitV2OrderError("balance_flow_page_missing_id")
            numeric_ids.append(int(flow_id))
            is_target_symbol = symbol is None or _balance_flow_row_matches_symbol(row, symbol)
            previous = by_id.get(flow_id)
            if previous is not None and previous != row:
                raise ToobitV2OrderError("conflicting_duplicate_balance_flow")
            if previous is None:
                if is_target_symbol:
                    try:
                        created = int(str(row.get("created")))
                    except (TypeError, ValueError):
                        raise ToobitV2OrderError("balance_flow_page_invalid_timestamp") from None
                    if created < start_time_ms or created > end_time_ms:
                        raise ToobitV2OrderError("balance_flow_page_outside_requested_time_range")
                    by_id[flow_id] = dict(row)
                new_ids += 1
        if any(
            numeric_ids[index] <= numeric_ids[index + 1]
            for index in range(len(numeric_ids) - 1)
        ):
            raise ToobitV2OrderError("balance_flow_page_not_strictly_descending")
        if len(rows) < page_limit:
            complete = True
            break
        if new_ids == 0:
            raise ToobitV2OrderError("balance_flow_pagination_made_no_progress")
        next_cursor = str(min(numeric_ids))
        if cursor is not None and int(next_cursor) >= int(cursor):
            raise ToobitV2OrderError("balance_flow_pagination_cursor_did_not_decrease")
        cursor = next_cursor
    if not complete:
        raise ToobitV2OrderError("balance_flow_history_page_limit_reached")
    return sorted(
        by_id.values(),
        key=lambda row: (int(str(row["created"])), int(str(row["id"]))),
    )


async def _fetch_complete_funding_settlements(
    client: ToobitV2OrderClient, *, target_symbol: str | None,
    start_time_ms: int, end_time_ms: int,
    page_limit: int = 1000, max_pages: int = 100,
    row_errors: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Read V1 futures flows account-wide or for one symbol; retain USDT funding rows.

    The V1 endpoint supports an optional symbol filter. Omitting it allows one
    paginated account-wide read instead of one request series per contract.
    Funding rows are still validated against their exact exchange symbol.
    """
    target = None if target_symbol is None else _canonicalize_balance_flow_symbol(target_symbol)
    rows = await _fetch_complete_futures_balance_flow(
        client, symbol=target, start_time_ms=start_time_ms,
        end_time_ms=end_time_ms, page_limit=page_limit, max_pages=max_pages,
    )
    funding_rows: list[dict[str, Any]] = []
    for row in rows:
        flow_type = str(row.get("flowType") or "").strip().upper()
        if flow_type != "FUNDING_SETTLEMENT":
            continue
        coin = str(row.get("coin") or row.get("coinId") or "").strip().upper()
        if coin != "USDT":
            raise ToobitV2OrderError("unexpected_funding_settlement_asset")
        normalized_row = dict(row)
        try:
            observed_symbol = _balance_flow_row_symbol(row)
            if target is not None and observed_symbol != target:
                raise ToobitV2OrderError("funding_settlement_symbol_mismatch")
            normalized_row["symbol_identity_status"] = "VERIFIED"
        except ToobitV2OrderError as exc:
            # Account-wide funding totals remain complete when a single symbol
            # alias conflicts: amount, asset, flow ID and timestamp are still
            # independently validated below. Preserve it as unattributed and
            # never use it for symbol/position lifecycle allocation.
            if target is None and "balance_flow_page_symbol_conflict" in str(exc):
                normalized_row["symbol_identity_status"] = "UNRESOLVED_CONFLICT"
            else:
                if row_errors is None:
                    raise
                row_errors.append(str(exc)[:160])
                continue
        try:
            created = int(str(row.get("created")))
            flow_id = str(row.get("id") or "").strip()
            change = Decimal(str(row.get("change")))
        except (InvalidOperation, TypeError, ValueError):
            raise ToobitV2OrderError("funding_settlement_fields_invalid") from None
        if not flow_id.isdigit() or int(flow_id) <= 0:
            raise ToobitV2OrderError("funding_settlement_missing_id")
        if created < start_time_ms or created > end_time_ms:
            raise ToobitV2OrderError("funding_settlement_outside_requested_window")
        if not change.is_finite():
            raise ToobitV2OrderError("funding_settlement_change_invalid")
        funding_rows.append(normalized_row)
    return sorted(
        funding_rows,
        key=lambda row: (int(str(row["created"])), int(str(row["id"]))),
    )


def _candidate_has_pre_entry_snapshot_metadata(candidate: dict[str, Any]) -> bool:
    """Whether a ledger candidate has complete, well-formed pre-entry evidence.

    Legacy or malformed candidates are not proof of a lifecycle. They may be
    skipped while other candidates are independently reconciled; if no
    candidate verifies, the lifecycle remains blocked.
    """
    quantity = candidate.get("pre_entry_position_contracts")
    timestamp = str(candidate.get("pre_entry_snapshot_at") or "").strip()
    if quantity in (None, "") or not timestamp:
        return False
    try:
        parsed_quantity = Decimal(str(quantity))
    except (InvalidOperation, TypeError, ValueError):
        return False
    return parsed_quantity.is_finite() and parsed_quantity >= 0


def _candidate_is_terminal_without_fill(candidate: dict[str, Any]) -> bool:
    """Whether the ledger shows a terminal order that never executed anything."""
    if str(candidate.get("state") or "").upper() not in {"REJECTED", "CANCELLED", "CANCELED", "EXPIRED"}:
        return False
    try:
        return Decimal(str(candidate.get("executed_quantity"))) == 0
    except (InvalidOperation, TypeError, ValueError):
        return False


def _candidate_snapshot_predates_history_window(
    candidate: dict[str, Any], earliest_supported_ms: int,
) -> bool:
    """Whether a readable, timezone-aware snapshot is older than complete history.

    Missing or malformed timestamps return False so the normal checks still
    reject them.
    """
    text = str(candidate.get("pre_entry_snapshot_at") or "").strip()
    try:
        snapshot = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return False
    if snapshot.tzinfo is None:
        return False
    return int(snapshot.timestamp() * 1000) < earliest_supported_ms


def _select_verified_lifecycle_entry(
    lifecycle: dict[str, Any],
    verified_entries: list[dict[str, Any]],
) -> dict[str, Any]:
    """Select the exact ledger entry proven by the lifecycle resolver.

    Do not rely on list order: older, fully reconciled entries can precede the
    one that opened the currently active non-flat position.
    """
    client_id = str(lifecycle.get("client_order_id") or "").strip()
    exchange_id = str(lifecycle.get("exchange_order_id") or "").strip()
    if not client_id or not exchange_id:
        raise StagedPositionLifecycleError("resolved_entry_identity_missing")
    matches = [
        item for item in verified_entries
        if str(item.get("client_order_id") or "").strip() == client_id
        and str(item.get("exchange_order_id") or "").strip() == exchange_id
    ]
    if len(matches) != 1:
        raise StagedPositionLifecycleError("resolved_entry_identity_not_unique")
    return matches[0]


async def _lookup_history_order_by_client_id(
    trade_client: ToobitV2OrderClient, *, symbol: str, client_order_id: str,
    pre_entry_snapshot_at: Any, end_time_ms: int,
) -> dict[str, Any]:
    """Resolve a missing single-order lookup from complete read-only historyOrders."""
    snapshot_text = str(pre_entry_snapshot_at or "").strip()
    try:
        snapshot_dt = datetime.fromisoformat(snapshot_text.replace("Z", "+00:00"))
    except ValueError:
        raise ToobitV2OrderError("history_order_lookup_snapshot_invalid") from None
    if snapshot_dt.tzinfo is None:
        raise ToobitV2OrderError("history_order_lookup_snapshot_timezone_missing")
    start_ms = int(snapshot_dt.timestamp() * 1000)
    earliest_supported_ms = end_time_ms - 90 * 24 * 60 * 60 * 1000 + 60_000
    if start_ms < earliest_supported_ms or start_ms > end_time_ms:
        raise ToobitV2OrderError("history_order_lookup_outside_supported_window")
    payload = await trade_client.list_history_orders(
        symbol=symbol, start_time_ms=start_ms, end_time_ms=end_time_ms,
        page_size=1000, max_pages=20,
    )
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ToobitV2OrderError("history_order_lookup_unexpected_shape")
    matches = [
        row for row in rows
        if isinstance(row, dict)
        and str(row.get("symbol") or "").upper() == symbol.upper()
        and str(row.get("clientOrderId") or "").strip() == client_order_id
    ]
    if len(matches) != 1:
        reason = "history_order_client_id_not_found" if not matches else "history_order_client_id_ambiguous"
        raise ToobitV2OrderError(reason)
    return {"code": 200, "data": matches[0], "source": "V1_HISTORY_ORDERS_CLIENT_ID_FALLBACK"}


async def _read_entry_order_with_history_fallback(
    trade_client: ToobitV2OrderClient, *, symbol: str, client_order_id: str,
    exchange_order_id: str | None, pre_entry_snapshot_at: Any, end_time_ms: int,
) -> dict[str, Any]:
    try:
        return await trade_client.get_order(
            symbol=symbol, orig_client_order_id=client_order_id,
            exchange_order_id=exchange_order_id,
        )
    except ToobitV2OrderError as exc:
        lookup_error = str(exc)
        documented_not_found = (
            "toobit_order_lookup_failed" in lookup_error
            and ":-2013:" in lookup_error
            and (":-1130:" in lookup_error or "toobit_v2_order_lookup_empty" in lookup_error)
        )
        if not documented_not_found:
            raise
        payload = await _lookup_history_order_by_client_id(
            trade_client, symbol=symbol, client_order_id=client_order_id,
            pre_entry_snapshot_at=pre_entry_snapshot_at, end_time_ms=end_time_ms,
        )
        logger.info(
            "STAGED_PROFIT_ENTRY_ORDER_HISTORY_RECONCILED symbol=%s "
            "client_order_id=%s order_id_present=%s",
            symbol, client_order_id, bool(_order_data(payload).get("orderId")),
        )
        return payload


async def _build_staged_profit_lifecycle_audit(response: Response) -> dict[str, Any]:
    """Build read-only lifecycle and net-R plans; never submits or mutates an order."""
    path = _db_path()
    positions = await get_live_open_positions_readonly()
    try:
        _meta_db(path)
        SQLiteOrderLedger(path)
        SQLiteStagedProfitLedger(path)
        with closing(sqlite3.connect(path, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            entry_rows = db.execute(
                """
                SELECT l.client_order_id, l.exchange_order_id, l.symbol,
                       l.side, l.state, l.executed_quantity,
                       COALESCE(
                           NULLIF(UPPER(m.position_side), ''),
                           CASE UPPER(l.side)
                               WHEN 'BUY' THEN 'LONG'
                               WHEN 'SELL' THEN 'SHORT'
                               ELSE ''
                           END
                       ) AS position_side,
                       m.stop_loss_order_id, m.stop_loss_client_order_id,
                       m.take_profit_order_id, m.take_profit_client_order_id,
                       m.stop_price, m.take_profit_price, m.protected_quantity,
                       m.pre_entry_position_contracts,
                       m.pre_entry_opposite_position_contracts, m.pre_entry_snapshot_at,
                       m.initial_net_risk_estimate_usdt, m.initial_order_quantity
                FROM samer_order_ledger AS l
                LEFT JOIN samer_live_order_protection AS m
                  ON m.client_order_id = l.client_order_id
                ORDER BY l.created_at DESC
                """
            ).fetchall()
            stage_rows = db.execute(
                "SELECT position_key, stage, state, requested_quantity, executed_quantity, exchange_order_id "
                "FROM samer_staged_profit_intents ORDER BY created_at"
            ).fetchall()
        stages = [dict(row) for row in stage_rows]
        entries_by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for row in entry_rows:
            item = dict(row)
            key = (str(item.get("symbol") or "").upper(), str(item.get("position_side") or "").upper())
            entries_by_key.setdefault(key, []).append({
                "client_order_id": item.get("client_order_id"),
                "exchange_order_id": item.get("exchange_order_id"),
                "symbol": item.get("symbol"),
                "position_side": item.get("position_side"),
                "state": item.get("state"),
                "executed_quantity": item.get("executed_quantity"),
                # Set true only after complete trade-history replay proves
                # this order opened the currently non-flat lifecycle.
                "lifecycle_verified": False,
                "pre_entry_position_contracts": item.get("pre_entry_position_contracts"),
                "pre_entry_opposite_position_contracts": item.get("pre_entry_opposite_position_contracts"),
                "pre_entry_snapshot_at": item.get("pre_entry_snapshot_at"),
                "initial_net_risk_estimate_usdt": item.get("initial_net_risk_estimate_usdt"),
                "initial_order_quantity": item.get("initial_order_quantity"),
                "protection": {
                    "stop_loss_order_id": item.get("stop_loss_order_id"),
                    "stop_loss_client_order_id": item.get("stop_loss_client_order_id"),
                    "take_profit_order_id": item.get("take_profit_order_id"),
                    "take_profit_client_order_id": item.get("take_profit_client_order_id"),
                    "stop_price": item.get("stop_price"),
                    "take_profit_price": item.get("take_profit_price"),
                    "protected_quantity": item.get("protected_quantity"),
                },
            })
    except (sqlite3.Error, OSError, ValueError) as exc:
        logger.warning("Staged-profit lifecycle audit unavailable error=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Staged-profit lifecycle records unavailable") from exc

    results: list[dict[str, Any]] = []
    key_secret = _credentials()
    trade_client = ToobitV2OrderClient(*key_secret)
    contract_filters_by_symbol: dict[str, Any] = {}
    try:
        for position in positions:
            key = (position.symbol.upper(), position.side.upper())
            verified_entries: list[dict[str, Any]] = []
            unresolved_reason: str | None = None
            legacy_missing_snapshot_candidates = 0
            outside_history_window_candidates = 0
            try:
                raw_candidates = entries_by_key.get(key, [])
                now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
                earliest_supported_ms = now_ms - 90 * 24 * 60 * 60 * 1000 + 60_000
                for candidate in raw_candidates:
                    # A terminal order with no fill cannot own any position,
                    # whether or not it carries pre-entry evidence.
                    if _candidate_is_terminal_without_fill(candidate):
                        continue
                    # Do not let an unrelated legacy order row with no pre-entry
                    # snapshot prevent reconciliation of a newer, fully evidenced
                    # entry for the currently open lifecycle. The legacy row is
                    # never trusted or repaired from inferred data.
                    if not _candidate_has_pre_entry_snapshot_metadata(candidate):
                        legacy_missing_snapshot_candidates += 1
                        continue
                    # An entry older than the complete trade-history window can
                    # never be verified. Skip it without trusting it: a newer
                    # entry must still prove it owns the current lifecycle.
                    if _candidate_snapshot_predates_history_window(candidate, earliest_supported_ms):
                        outside_history_window_candidates += 1
                        continue
                    state = str(candidate.get("state") or "").upper()
                    try:
                        executed = Decimal(str(candidate.get("executed_quantity")))
                    except (InvalidOperation, TypeError, ValueError):
                        raise StagedPositionLifecycleError("entry_executed_quantity_invalid") from None
                    if state not in {"FILLED", "PARTIALLY_FILLED", "CANCELED"} or executed <= 0:
                        # Ledger state can lag an accepted entry when the process
                        # loses the response. Resolve from the exchange by the
                        # durable client ID; this audit remains read-only and
                        # never resubmits or changes the local ledger.
                        client_id = str(candidate.get("client_order_id") or "").strip()
                        if not client_id:
                            raise StagedPositionLifecycleError("entry_order_state_not_reconciled")
                        try:
                            exchange_payload = await _read_entry_order_with_history_fallback(
                                trade_client, symbol=position.symbol,
                                client_order_id=client_id,
                                exchange_order_id=str(candidate.get("exchange_order_id") or ""),
                                pre_entry_snapshot_at=candidate.get("pre_entry_snapshot_at"),
                                end_time_ms=now_ms,
                            )
                            exchange_data = _order_data(exchange_payload)
                            returned_symbol = str(exchange_data.get("symbol") or "").upper()
                            returned_client_id = str(
                                exchange_data.get("clientOrderId")
                                or exchange_data.get("origClientOrderId")
                                or ""
                            ).strip()
                            returned_exchange_id = str(exchange_data.get("orderId") or "").strip()
                            exchange_status = str(exchange_data.get("status") or "").upper()
                            if (
                                returned_symbol != position.symbol.upper()
                                or returned_client_id != client_id
                                or (
                                    candidate.get("exchange_order_id")
                                    and returned_exchange_id != str(candidate["exchange_order_id"])
                                )
                            ):
                                raise StagedPositionLifecycleError("entry_order_exchange_identity_mismatch")
                            if exchange_status == "CANCELLED":
                                exchange_status = "CANCELED"
                            exchange_executed = Decimal(str(
                                exchange_data.get("executedQty", exchange_data.get("executeQty", "0"))
                            ))
                            if not exchange_executed.is_finite() or exchange_executed < 0:
                                raise StagedPositionLifecycleError("entry_order_exchange_quantity_invalid")
                            state = exchange_status
                            executed = exchange_executed
                            logger.info(
                                "STAGED_PROFIT_ENTRY_ORDER_READONLY_RECONCILED symbol=%s client_order_id=%s state=%s executed=%s",
                                position.symbol, client_id, state, executed,
                            )
                        except (ToobitV2OrderError, HTTPException, InvalidOperation, TypeError, ValueError) as reconcile_exc:
                            # The order client sanitizes exchange errors; retain its
                            # safe reason code so a read-only lookup failure can be
                            # diagnosed without exposing signed URLs or credentials.
                            safe_reason = re.sub(r"[\r\n\t]+", " ", str(reconcile_exc))[:500]
                            logger.warning(
                                "STAGED_PROFIT_ENTRY_ORDER_READONLY_RECONCILE_FAILED symbol=%s "
                                "exchange_order_id_present=%s exchange_order_id_length=%s "
                                "client_order_id_present=%s client_order_id_length=%s "
                                "lookup_mode=%s reason_type=%s reason=%s",
                                position.symbol,
                                bool(str(candidate.get("exchange_order_id") or "").strip()),
                                len(str(candidate.get("exchange_order_id") or "").strip()),
                                bool(str(candidate.get("client_order_id") or "").strip()),
                                len(str(candidate.get("client_order_id") or "").strip()),
                                "exchange_order_id" if str(candidate.get("exchange_order_id") or "").strip()
                                else "client_order_id",
                                type(reconcile_exc).__name__, safe_reason,
                            )
                            raise StagedPositionLifecycleError("entry_order_state_not_reconciled") from None
                    if state in {"REJECTED", "CANCELLED", "EXPIRED"} and executed == 0:
                        continue
                    if state not in {"FILLED", "PARTIALLY_FILLED", "CANCELED"} or executed <= 0:
                        raise StagedPositionLifecycleError("entry_order_state_not_reconciled")

                    try:
                        pre_qty = Decimal(str(candidate.get("pre_entry_position_contracts")))
                    except (InvalidOperation, TypeError, ValueError):
                        raise StagedPositionLifecycleError("entry_preflight_position_snapshot_missing") from None
                    if not pre_qty.is_finite() or pre_qty != 0:
                        raise StagedPositionLifecycleError("entry_preflight_position_not_proven_flat")
                    snapshot_text = str(candidate.get("pre_entry_snapshot_at") or "").strip()
                    if not snapshot_text:
                        raise StagedPositionLifecycleError("entry_preflight_snapshot_timestamp_missing")
                    try:
                        snapshot_dt = datetime.fromisoformat(snapshot_text.replace("Z", "+00:00"))
                    except ValueError:
                        raise StagedPositionLifecycleError("entry_preflight_snapshot_timestamp_invalid") from None
                    if snapshot_dt.tzinfo is None:
                        raise StagedPositionLifecycleError("entry_preflight_snapshot_timezone_missing")
                    start_ms = int(snapshot_dt.timestamp() * 1000)
                    if start_ms < earliest_supported_ms or start_ms > now_ms:
                        raise StagedPositionLifecycleError("entry_trade_history_outside_complete_90_day_window")

                    trade_rows = await _fetch_complete_user_trade_history(
                        trade_client, symbol=position.symbol,
                        start_time_ms=start_ms, end_time_ms=now_ms,
                    )
                    position_key = (
                        f"toobit-entry:{candidate['client_order_id']}:"
                        f"{candidate['exchange_order_id']}"
                    )
                    authorized_close_ids = {
                        str(candidate["protection"].get("stop_loss_order_id") or "").strip(),
                        str(candidate["protection"].get("take_profit_order_id") or "").strip(),
                    }
                    authorized_close_ids.update(
                        str(item.get("exchange_order_id") or "").strip()
                        for item in stages
                        if str(item.get("position_key") or "") == position_key
                    )
                    authorized_close_ids.discard("")
                    if position.symbol not in contract_filters_by_symbol:
                        contract_filters_by_symbol[position.symbol] = await _contract_filters(position.symbol)
                    filters = contract_filters_by_symbol[position.symbol]
                    try:
                        trade_reconciliation = reconcile_current_position_trade_lifecycle(
                            symbol=position.symbol,
                            position_side=position.side,
                            exchange_contracts=position.contracts,
                            exchange_average_price=position.average_price,
                            price_tick=filters.tick_size,
                            entry_exchange_order_id=str(candidate.get("exchange_order_id") or ""),
                            trades=trade_rows,
                            history_complete=True,
                            authorized_close_order_ids=authorized_close_ids,
                        )
                    except TradeLifecycleReconciliationError as trade_exc:
                        # A complete replay that proves another order started
                        # the current non-flat run makes this a historical entry.
                        if str(trade_exc) == "current_lifecycle_not_owned_by_entry_order":
                            continue
                        raise StagedPositionLifecycleError(
                            f"trade_history_reconciliation:{str(trade_exc)[:100]}"
                        ) from trade_exc

                    # Widen the server-side query slightly because Toobit
                    # documents variable boundary inclusion; only post-snapshot
                    # settlements are passed into the attribution replay.
                    funding_rows_page = await _fetch_complete_funding_settlements(
                        trade_client, target_symbol=position.symbol,
                        start_time_ms=max(1, start_ms - 60_000), end_time_ms=now_ms,
                    )
                    funding_rows = [
                        row for row in funding_rows_page
                        if int(str(row.get("created"))) >= start_ms
                    ]
                    opposite_side = "SHORT" if position.side == "LONG" else "LONG"
                    opposite_position = next(
                        (
                            item for item in positions
                            if item.symbol == position.symbol and item.side == opposite_side
                        ),
                        None,
                    )
                    current_opposite_quantity = (
                        opposite_position.contracts if opposite_position is not None
                        else Decimal("0")
                    )
                    try:
                        funding_attribution = attribute_symbol_funding_to_position(
                            symbol=position.symbol,
                            position_side=position.side,
                            start_time_ms=start_ms,
                            end_time_ms=now_ms,
                            pre_entry_target_contracts=candidate.get("pre_entry_position_contracts"),
                            pre_entry_opposite_contracts=candidate.get("pre_entry_opposite_position_contracts"),
                            current_target_contracts=position.contracts,
                            current_opposite_contracts=current_opposite_quantity,
                            trades=trade_rows,
                            funding_flows=funding_rows,
                            trade_history_complete=True,
                            funding_history_complete=True,
                            trade_flow_ambiguity_window_ms=60_000,
                        )
                    except FundingAttributionError as funding_exc:
                        raise StagedPositionLifecycleError(
                            f"funding_attribution:{str(funding_exc)[:100]}"
                        ) from funding_exc

                    if not position.unrealized_pnl_reported or not position.realized_pnl_reported:
                        raise StagedPositionLifecycleError("exchange_pnl_fields_not_reported")
                    commission_payload = await trade_client.get_commission_rate(
                        symbol=position.symbol
                    )
                    commission_data = commission_payload.get("data") if isinstance(commission_payload, dict) else None
                    if not isinstance(commission_data, dict):
                        raise StagedPositionLifecycleError("commission_rate_snapshot_invalid")
                    try:
                        close_taker_rate = Decimal(str(commission_data["closeTakerFee"]))
                        slippage_rate = Decimal(
                            os.getenv("SAMER_PREFLIGHT_SLIPPAGE_RATE", "0.001")
                        )
                    except (KeyError, InvalidOperation, TypeError, ValueError):
                        raise StagedPositionLifecycleError("exit_cost_configuration_invalid") from None
                    if (
                        not close_taker_rate.is_finite() or close_taker_rate < 0 or close_taker_rate >= 1
                        or not slippage_rate.is_finite() or slippage_rate < 0 or slippage_rate >= 1
                    ):
                        raise StagedPositionLifecycleError("exit_cost_rate_out_of_range")
                    # Never treat a zero slippage assumption as a verified exit cost.
                    slippage_rate = max(slippage_rate, Decimal("0.001"))
                    current_notional = (
                        position.contracts * filters.contract_multiplier * position.mark_price
                    )
                    estimated_exit_fee = current_notional * close_taker_rate
                    estimated_exit_slippage = current_notional * slippage_rate
                    try:
                        net_profit = calculate_verified_net_profit_after_costs(
                            position_side=position.side,
                            position_contracts=position.contracts,
                            average_entry_price=position.average_price,
                            mark_price=position.mark_price,
                            contract_multiplier=filters.contract_multiplier,
                            exchange_unrealized_pnl=position.unrealized_pnl,
                            exchange_realized_pnl=position.realized_pnl,
                            trade_realized_pnl=trade_reconciliation["realized_pnl_from_close_trades"],
                            opening_net_commission=trade_reconciliation["opening_net_commission_usdt"],
                            closing_net_commission=trade_reconciliation["closing_net_commission_usdt"],
                            funding_cashflow=funding_attribution["funding_cashflow_usdt"],
                            estimated_exit_fee=estimated_exit_fee,
                            estimated_exit_slippage_cost=estimated_exit_slippage,
                            trade_history_complete=True,
                            funding_attribution_verified=True,
                        )
                    except NetProfitAccountingError as pnl_exc:
                        if str(pnl_exc) == "exchange_unrealized_pnl_geometry_mismatch":
                            expected_geometry_pnl = (
                                position.contracts * filters.contract_multiplier
                                * (
                                    position.mark_price - position.average_price
                                    if position.side == "LONG"
                                    else position.average_price - position.mark_price
                                )
                            )
                            logger.warning(
                                "STAGED_PROFIT_PNL_GEOMETRY_EVIDENCE symbol=%s side=%s "
                                "contracts=%s multiplier=%s average_price=%s mark_price=%s "
                                "exchange_unrealized_pnl=%s expected_geometry_pnl=%s",
                                position.symbol, position.side, position.contracts,
                                filters.contract_multiplier, position.average_price,
                                position.mark_price, position.unrealized_pnl,
                                expected_geometry_pnl,
                            )
                        raise StagedPositionLifecycleError(
                            f"net_profit_accounting:{str(pnl_exc)[:220]}"
                        ) from pnl_exc

                    candidate["lifecycle_verified"] = True
                    candidate["funding_cashflow_usdt"] = funding_attribution["funding_cashflow_usdt"]
                    candidate["trade_reconciliation"] = trade_reconciliation
                    candidate["net_profit_after_costs"] = net_profit["net_profit_after_costs"]
                    candidate["net_profit_accounting"] = net_profit
                    verified_entries.append(candidate)

                if not verified_entries and legacy_missing_snapshot_candidates:
                    raise StagedPositionLifecycleError("entry_preflight_position_snapshot_missing")
                if not verified_entries and outside_history_window_candidates:
                    raise StagedPositionLifecycleError("entry_trade_history_outside_complete_90_day_window")
                lifecycle = resolve_staged_position_lifecycle(
                    symbol=position.symbol,
                    position_side=position.side,
                    exchange_contracts=position.contracts,
                    entry_orders=verified_entries,
                    stage_intents=stages,
                )
                verified_entry = _select_verified_lifecycle_entry(lifecycle, verified_entries)
                try:
                    history_opened_quantity = Decimal(
                        str(verified_entry["trade_reconciliation"]["initial_open_quantity"])
                    )
                    ledger_opened_quantity = Decimal(str(lifecycle["entry_executed_quantity"]))
                    if (
                        not history_opened_quantity.is_finite()
                        or history_opened_quantity != ledger_opened_quantity
                    ):
                        raise ValueError("entry_trade_quantity_ledger_mismatch")
                    initial_order_quantity = Decimal(str(verified_entry.get("initial_order_quantity")))
                    initial_risk_estimate = Decimal(str(verified_entry.get("initial_net_risk_estimate_usdt")))
                    filled_initial_quantity = Decimal(str(lifecycle["entry_executed_quantity"]))
                    if (
                        not initial_order_quantity.is_finite() or initial_order_quantity <= 0
                        or not initial_risk_estimate.is_finite() or initial_risk_estimate <= 0
                        or not filled_initial_quantity.is_finite() or filled_initial_quantity <= 0
                        or filled_initial_quantity > initial_order_quantity
                    ):
                        raise ValueError("initial_net_risk_metadata_invalid")
                    initial_net_risk = (
                        initial_risk_estimate * filled_initial_quantity / initial_order_quantity
                    )
                    quantity_step, minimum_close_quantity = _staged_close_quantity_rules(filters)
                    completed_stages = {
                        str(item.get("stage") or "").upper()
                        for item in stages
                        if str(item.get("position_key") or "") == lifecycle["position_key"]
                        and str(item.get("state") or "").upper() == "VERIFIED"
                    }
                    net_profit_value = Decimal(str(verified_entry["net_profit_after_costs"]))
                    stage_plan = plan_staged_profit_take(
                        side=position.side,
                        initial_quantity=filled_initial_quantity,
                        remaining_quantity=position.contracts,
                        net_profit_after_costs=net_profit_value,
                        initial_risk_amount=initial_net_risk,
                        quantity_step=quantity_step,
                        minimum_quantity=minimum_close_quantity,
                        completed_stages=completed_stages,
                    )
                    if position.available_contracts != position.contracts:
                        stage_plan = {
                            "action": "HOLD",
                            "reason": "position_not_fully_available_to_close",
                            "net_r": stage_plan.get("net_r"),
                        }
                    elif stage_plan.get("action") == "PARTIAL_CLOSE":
                        maximum_close_quantity = (
                            Decimal(str(filters.max_qty_underlying))
                            / Decimal(str(filters.contract_multiplier))
                        )
                        if Decimal(str(stage_plan["close_quantity"])) > maximum_close_quantity:
                            stage_plan = {
                                "action": "HOLD",
                                "reason": "stage_exceeds_current_exchange_maximum",
                                "stage": stage_plan.get("stage"),
                                "net_r": stage_plan.get("net_r"),
                            }
                except (InvalidOperation, TypeError, ValueError, KeyError) as plan_exc:
                    initial_net_risk = None
                    stage_plan = {
                        "action": "HOLD",
                        "reason": f"stage_plan_unavailable:{str(plan_exc)[:100]}",
                    }
                available_matches = position.available_contracts == position.contracts
                results.append({
                    "symbol": position.symbol,
                    "position_side": position.side,
                    "status": "MAPPED",
                    "position_key": lifecycle["position_key"],
                    "entry_client_order_id": lifecycle["client_order_id"],
                    "entry_exchange_order_id": lifecycle["exchange_order_id"],
                    "first_open_time_ms": int(verified_entry["trade_reconciliation"]["first_open_time_ms"]),
                    "lifecycle_verified": True,
                    "exchange_contracts": str(position.contracts),
                    "available_contracts": str(position.available_contracts),
                    "verified_staged_close_quantity": lifecycle["verified_staged_close_quantity"],
                    "protection_verified_quantity": lifecycle["protection_verified_quantity"],
                    "protection": {
                        "stop_loss_order_id": verified_entry["protection"].get("stop_loss_order_id"),
                        "stop_loss_client_order_id": verified_entry["protection"].get("stop_loss_client_order_id"),
                        "take_profit_order_id": verified_entry["protection"].get("take_profit_order_id"),
                        "take_profit_client_order_id": verified_entry["protection"].get("take_profit_client_order_id"),
                    },
                    "available_quantity_matches": available_matches,
                    "trade_history_verified": True,
                    "funding_attribution_verified": True,
                    "funding_cashflow_usdt": verified_entry.get("funding_cashflow_usdt"),
                    "exchange_mark_price": str(position.mark_price),
                    "exchange_unrealized_pnl_usdt": str(position.unrealized_pnl),
                    "exchange_realized_pnl_usdt": str(position.realized_pnl),
                    "trade_opening_net_commission_usdt": verified_entry["trade_reconciliation"]["opening_net_commission_usdt"],
                    "trade_closing_net_commission_usdt": verified_entry["trade_reconciliation"]["closing_net_commission_usdt"],
                    "trade_realized_pnl_from_close_trades_usdt": verified_entry["trade_reconciliation"]["realized_pnl_from_close_trades"],
                    "trade_weighted_average_open_price": verified_entry["trade_reconciliation"]["weighted_average_open_price"],
                    "trade_count": verified_entry["trade_reconciliation"]["trade_count"],
                    "net_profit_accounting_verified": True,
                    "net_profit_after_costs_usdt": verified_entry["net_profit_after_costs"],
                    "realized_pnl_fee_basis": verified_entry["net_profit_accounting"]["realized_pnl_fee_basis"],
                    "estimated_exit_fee_usdt": verified_entry["net_profit_accounting"]["estimated_exit_fee"],
                    "estimated_exit_slippage_cost_usdt": verified_entry["net_profit_accounting"]["estimated_exit_slippage_cost"],
                    "initial_net_risk_estimate_usdt": str(initial_net_risk) if initial_net_risk is not None else None,
                    "net_r": stage_plan.get("net_r"),
                    "profit_stage_plan": stage_plan,
                    "stage_candidate_ready": stage_plan.get("action") == "PARTIAL_CLOSE",
                    "profit_trigger_ready": False,
                    "profit_trigger_block_reason": "execution_requires_fresh_locked_preflight_and_exchange_acknowledgment",
                    "skipped_legacy_missing_snapshot_candidates": legacy_missing_snapshot_candidates,
                    "skipped_outside_history_window_candidates": outside_history_window_candidates,
                })
            except (StagedPositionLifecycleError, ToobitV2OrderError, HTTPException, ValueError) as exc:
                unresolved_reason = str(getattr(exc, "detail", None) or exc)
                results.append({
                    "symbol": position.symbol,
                    "position_side": position.side,
                    "status": "UNRESOLVED",
                    "exchange_contracts": str(position.contracts),
                    "available_contracts": str(position.available_contracts),
                    "reason": unresolved_reason[:140],
                    "profit_trigger_ready": False,
                    "skipped_legacy_missing_snapshot_candidates": legacy_missing_snapshot_candidates,
                    "skipped_outside_history_window_candidates": outside_history_window_candidates,
                })
    finally:
        await trade_client.aclose()

    mapped_count = sum(item["status"] == "MAPPED" for item in results)
    unresolved_items = [item for item in results if item["status"] == "UNRESOLVED"]
    logger.info(
        "STAGED_PROFIT_LIFECYCLE_AUDIT positions_seen=%d mapped=%d unresolved=%d",
        len(positions), mapped_count, len(unresolved_items),
    )
    for item in unresolved_items:
        logger.warning(
            "STAGED_PROFIT_LIFECYCLE_UNRESOLVED symbol=%s side=%s reason=%s "
            "skipped_legacy=%s skipped_outside_window=%s",
            item.get("symbol"), item.get("position_side"), item.get("reason"),
            item.get("skipped_legacy_missing_snapshot_candidates"),
            item.get("skipped_outside_history_window_candidates"),
        )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return {
        "status": "completed",
        "mode": "READ_ONLY_STAGED_PROFIT_LIFECYCLE_AUDIT",
        "positions_seen": len(positions),
        "mapped_positions": sum(item["status"] == "MAPPED" for item in results),
        "unresolved_positions": sum(item["status"] == "UNRESOLVED" for item in results),
        "profit_trigger_ready_positions": 0,
        "live_order_submission": False,
        "positions_closed": False,
        "results": results,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/api/private/toobit/staged-profit/lifecycle-audit")
async def read_staged_profit_lifecycle_audit(
    response: Response,
    authorization: str | None = Header(default=None),
):
    _authorize(authorization)
    return await _build_staged_profit_lifecycle_audit(response)


@router.get("/api/private/toobit/protection-intents")
async def read_live_protection_intents(authorization: str | None = Header(default=None)):
    """Read stored strategy TP/SL intents for reconciliation; never mutates positions."""
    _authorize(authorization)
    path = _db_path()
    try:
        _meta_db(path)
        SQLiteOrderLedger(path)
        with closing(sqlite3.connect(path, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                """
                SELECT l.client_order_id, l.symbol, l.side, l.state,
                       l.executed_quantity, l.original_quantity, l.updated_at,
                       m.position_side, m.stop_price, m.trigger_by, m.close_side,
                       m.take_profit_price, m.tp_trigger_by, m.created_at
                FROM samer_order_ledger AS l
                JOIN samer_live_order_protection AS m
                  ON m.client_order_id = l.client_order_id
                WHERE CAST(l.executed_quantity AS REAL) > 0
                ORDER BY l.updated_at DESC
                """
            ).fetchall()
        intents = [
            {
                "client_order_id": str(row["client_order_id"]),
                "symbol": str(row["symbol"]).upper(),
                "entry_side": str(row["side"]).upper(),
                "position_side": str(row["position_side"]).upper(),
                "state": str(row["state"]).upper(),
                "executed_quantity": str(row["executed_quantity"]),
                "original_quantity": str(row["original_quantity"]),
                "stop_price": str(row["stop_price"]),
                "stop_trigger_by": str(row["trigger_by"]).upper(),
                "close_side": str(row["close_side"]).upper(),
                "take_profit_price": str(row["take_profit_price"]),
                "take_profit_trigger_by": str(row["tp_trigger_by"]).upper(),
                "created_at": str(row["created_at"]),
                "updated_at": str(row["updated_at"]),
            }
            for row in rows
        ]
    except (sqlite3.Error, OSError, HTTPException) as exc:
        if isinstance(exc, HTTPException):
            raise
        logger.warning("Stored TP/SL intent read failed error=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Stored TP/SL intents are unavailable") from exc
    return {
        "status": "connected",
        "mode": "READ_ONLY_STORED_PROTECTION_INTENTS",
        "count": len(intents),
        "intents": intents,
        "live_order_submission": False,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


@router.post("/api/private/toobit/protect-existing-from-stored-intents")
async def protect_existing_positions_from_stored_intents(
    response: Response,
    confirm: bool = Query(False),
    authorization: str | None = Header(default=None),
):
    """Apply only the exact saved strategy TP/SL to uniquely matched live positions."""
    _authorize(authorization)
    if confirm is not True:
        raise HTTPException(status_code=400, detail="explicit_protection_confirmation_required")

    key, secret = _credentials()
    positions = await get_live_open_positions_readonly()
    path = _db_path()
    try:
        _meta_db(path)
        SQLiteOrderLedger(path)
        with closing(sqlite3.connect(path, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                """
                SELECT l.client_order_id, l.symbol, l.state, l.executed_quantity,
                       m.position_side, m.stop_price, m.trigger_by, m.close_side,
                       m.take_profit_price, m.tp_trigger_by
                FROM samer_order_ledger AS l
                JOIN samer_live_order_protection AS m
                  ON m.client_order_id = l.client_order_id
                WHERE CAST(l.executed_quantity AS REAL) > 0
                ORDER BY l.updated_at DESC
                """
            ).fetchall()
        intents = [dict(row) for row in rows]
    except (sqlite3.Error, OSError) as exc:
        logger.warning("Stored TP/SL intent read failed error=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Stored TP/SL intents are unavailable") from exc

    client = ToobitV2OrderClient(key, secret, mutations_enabled=True)
    results: list[dict[str, Any]] = []
    try:
        async with _SUBMIT_LOCK:
            for position in positions:
                candidates = []
                for item in intents:
                    try:
                        executed = Decimal(str(item["executed_quantity"]))
                    except (KeyError, InvalidOperation, TypeError, ValueError):
                        continue
                    if (
                        str(item.get("symbol", "")).upper() == position.symbol
                        and str(item.get("position_side", "")).upper() == position.side
                        and str(item.get("state", "")).upper() in {"FILLED", "PARTIALLY_FILLED", "CANCELED"}
                        and executed.is_finite()
                        and executed == position.contracts
                    ):
                        candidates.append(item)
                if len(candidates) != 1:
                    results.append({
                        "symbol": position.symbol, "side": position.side,
                        "status": "SKIPPED",
                        "reason": "stored_intent_missing_or_ambiguous",
                    })
                    continue
                intent_row = candidates[0]
                try:
                    stop_price = Decimal(str(intent_row["stop_price"]))
                    take_profit_price = Decimal(str(intent_row["take_profit_price"]))
                except (KeyError, InvalidOperation, TypeError, ValueError):
                    results.append({
                        "symbol": position.symbol, "side": position.side,
                        "status": "SKIPPED", "reason": "stored_protection_price_invalid",
                    })
                    continue
                if (
                    not stop_price.is_finite() or stop_price <= 0
                    or not take_profit_price.is_finite() or take_profit_price <= 0
                ):
                    results.append({
                        "symbol": position.symbol, "side": position.side,
                        "status": "SKIPPED", "reason": "stored_protection_price_invalid",
                    })
                    continue
                trigger_by = str(intent_row["trigger_by"]).upper()
                tp_trigger_by = str(intent_row["tp_trigger_by"]).upper()
                close_side = str(intent_row["close_side"]).upper()
                if (
                    position.available_contracts != position.contracts
                    or close_side != ("SELL" if position.side == "LONG" else "BUY")
                    or trigger_by not in {"MARK_PRICE", "CONTRACT_PRICE"}
                    or tp_trigger_by not in {"MARK_PRICE", "CONTRACT_PRICE"}
                ):
                    results.append({
                        "symbol": position.symbol, "side": position.side,
                        "status": "SKIPPED", "reason": "position_or_trigger_validation_failed",
                    })
                    continue
                if position.side == "LONG":
                    geometry_ok = (
                        stop_price < position.average_price < take_profit_price
                        and stop_price < position.mark_price < take_profit_price
                    )
                else:
                    geometry_ok = (
                        take_profit_price < position.average_price < stop_price
                        and take_profit_price < position.mark_price < stop_price
                    )
                if not geometry_ok:
                    results.append({
                        "symbol": position.symbol, "side": position.side,
                        "status": "SKIPPED", "reason": "stored_prices_do_not_bracket_live_position",
                    })
                    continue
                try:
                    filters = await _contract_filters(position.symbol)
                except HTTPException:
                    results.append({
                        "symbol": position.symbol, "side": position.side,
                        "status": "SKIPPED", "reason": "exchange_tick_rules_unavailable",
                    })
                    continue
                tick = filters.tick_size
                if tick <= 0 or stop_price % tick != 0 or take_profit_price % tick != 0:
                    results.append({
                        "symbol": position.symbol, "side": position.side,
                        "status": "SKIPPED", "reason": "stored_prices_not_aligned_to_exchange_tick",
                    })
                    continue

                try:
                    before = await client.list_open_algo_orders(symbol=position.symbol)
                    before_rows = before.get("data")
                    if not isinstance(before_rows, list):
                        raise ToobitV2OrderError("unexpected_preexisting_tpsl_response")
                    active_for_side = [
                        order for order in before_rows
                        if isinstance(order, dict)
                        and str(order.get("symbol", "")).upper() == position.symbol
                        and str(order.get("positionSide", "")).upper() == position.side
                        and str(order.get("status", "")).upper() == "ORDER_NEW"
                        and str(order.get("stopOrderType", "")).upper() in {"STOP_LOSS", "TAKE_PROFIT"}
                    ]
                    existing_sl = [
                        order for order in active_for_side
                        if str(order.get("stopOrderType", "")).upper() == "STOP_LOSS"
                    ]
                    existing_tp = [
                        order for order in active_for_side
                        if str(order.get("stopOrderType", "")).upper() == "TAKE_PROFIT"
                    ]
                    if len(existing_sl) > 1 or len(existing_tp) > 1:
                        results.append({
                            "symbol": position.symbol, "side": position.side,
                            "status": "SKIPPED", "reason": "duplicate_existing_protection",
                        })
                        continue
                    if existing_sl:
                        try:
                            verify_effective_stop_loss(
                                before, symbol=position.symbol,
                                position_side=position.side, close_side=close_side,
                                quantity=position.contracts, stop_price=stop_price,
                                trigger_by=trigger_by,
                                available_quantity=position.available_contracts,
                            )
                        except ProtectionVerificationError:
                            results.append({
                                "symbol": position.symbol, "side": position.side,
                                "status": "SKIPPED", "reason": "existing_stop_loss_conflict",
                            })
                            continue
                    if existing_tp:
                        try:
                            verify_effective_take_profit(
                                before, symbol=position.symbol,
                                position_side=position.side, close_side=close_side,
                                quantity=position.contracts, take_profit_price=take_profit_price,
                                trigger_by=tp_trigger_by,
                                available_quantity=position.available_contracts,
                            )
                        except ProtectionVerificationError:
                            results.append({
                                "symbol": position.symbol, "side": position.side,
                                "status": "SKIPPED", "reason": "existing_take_profit_conflict",
                            })
                            continue
                    stop_to_apply = None if existing_sl else str(stop_price)
                    target_to_apply = None if existing_tp else str(take_profit_price)
                    if stop_to_apply is None and target_to_apply is None:
                        results.append({
                            "symbol": position.symbol, "side": position.side,
                            "status": "ALREADY_VERIFIED",
                            "stop_loss": str(stop_price),
                            "take_profit": str(take_profit_price),
                        })
                        continue
                except ToobitV2OrderError as exc:
                    results.append({
                        "symbol": position.symbol, "side": position.side,
                        "status": "FAILED", "reason": f"preflight_tpsl_read_failed:{str(exc)[:100]}",
                    })
                    continue

                mutation_error = None
                try:
                    await client.set_trading_stop(
                        symbol=position.symbol,
                        side=position.side,
                        stop_loss=stop_to_apply,
                        take_profit=target_to_apply,
                        sl_trigger_by=trigger_by,
                        tp_trigger_by=tp_trigger_by,
                    )
                except ToobitV2OrderError as exc:
                    mutation_error = str(exc)[:140]
                except ValueError as exc:
                    mutation_error = str(exc)[:140]

                try:
                    after = await client.list_open_algo_orders(symbol=position.symbol)
                    verify_effective_stop_loss(
                        after, symbol=position.symbol,
                        position_side=position.side, close_side=close_side,
                        quantity=position.contracts, stop_price=stop_price,
                        trigger_by=trigger_by,
                        available_quantity=position.available_contracts,
                    )
                    verify_effective_take_profit(
                        after, symbol=position.symbol,
                        position_side=position.side, close_side=close_side,
                        quantity=position.contracts, take_profit_price=take_profit_price,
                        trigger_by=tp_trigger_by,
                        available_quantity=position.available_contracts,
                    )
                    results.append({
                        "symbol": position.symbol, "side": position.side,
                        "status": "VERIFIED",
                        "stop_loss": str(stop_price),
                        "take_profit": str(take_profit_price),
                        "mutation_response_warning": mutation_error,
                    })
                except (ProtectionVerificationError, ToobitV2OrderError) as exc:
                    results.append({
                        "symbol": position.symbol, "side": position.side,
                        "status": "UNVERIFIED",
                        "reason": str(exc)[:140],
                        "mutation_response_warning": mutation_error,
                    })
    finally:
        await client.aclose()

    verified_count = sum(item["status"] in {"VERIFIED", "ALREADY_VERIFIED"} for item in results)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return {
        "status": "completed",
        "mode": "RECOVER_AND_VERIFY_STORED_TPSL_ONLY",
        "positions_seen": len(positions),
        "verified_positions": verified_count,
        "skipped_positions": sum(item["status"] == "SKIPPED" for item in results),
        "failed_positions": sum(item["status"] in {"FAILED", "UNVERIFIED"} for item in results),
        "results": results,
        "new_entry_orders_submitted": False,
        "positions_closed": False,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


async def _get_history_positions_with_retry(
    http: httpx.AsyncClient, *, key: str, secret: str, params: dict[str, Any],
    max_attempts: int = 3,
) -> httpx.Response:
    """Retry only transient transport/5xx/429 failures for the idempotent history GET."""
    for attempt in range(1, max_attempts + 1):
        signed_params = dict(params)
        signed_params["timestamp"] = int(datetime.now(timezone.utc).timestamp() * 1000)
        query = _signed_v1_query(secret, signed_params)
        try:
            response = await http.get(
                f"/api/v1/futures/historyPositions?{query}",
                headers={"X-BB-APIKEY": key},
            )
        except httpx.RequestError:
            if attempt >= max_attempts:
                raise
            await asyncio.sleep(0.15 * attempt)
            continue
        retryable_status = response.status_code >= 500 or response.status_code == 429
        if retryable_status and attempt < max_attempts:
            if response.status_code == 429:
                try:
                    retry_after = float(response.headers.get("Retry-After", "0.5"))
                except (TypeError, ValueError):
                    retry_after = 0.5 * attempt
                retry_delay = min(5.0, max(0.15, retry_after))
            else:
                retry_delay = 0.15 * attempt
            await asyncio.sleep(retry_delay)
            continue
        response.raise_for_status()
        return response
    raise RuntimeError("history_positions_retry_exhausted")


async def _fetch_history_positions_range(
    http: httpx.AsyncClient, *, key: str, secret: str,
    start_ms: int, end_ms: int, limit: int, depth: int = 0,
) -> list[dict[str, Any]]:
    """Fetch every closed-position row in an inclusive time range.

    Toobit sorts historyPositions by closeTime but its ID cursor is not the
    sort key. Split saturated time windows instead of risking skipped rows.
    """
    if depth > 32:
        raise HTTPException(status_code=502, detail="Toobit history pagination depth exceeded")
    params = {
        "startTime": start_ms, "endTime": end_ms, "limit": limit,
        "recvWindow": 5000,
    }
    result = await _get_history_positions_with_retry(
        http, key=key, secret=secret, params=params,
    )
    payload = result.json()
    rows = payload if isinstance(payload, list) else (
        payload.get("data", []) if isinstance(payload, dict)
        and isinstance(payload.get("data"), list) else None
    )
    if rows is None or any(not isinstance(row, dict) for row in rows):
        raise HTTPException(status_code=502, detail="Unexpected Toobit history-position response")
    if len(rows) < limit:
        return rows
    if start_ms >= end_ms:
        raise HTTPException(
            status_code=502,
            detail="Toobit history range is saturated at one millisecond; completeness cannot be proven",
        )
    midpoint = (start_ms + end_ms) // 2
    left = await _fetch_history_positions_range(
        http, key=key, secret=secret, start_ms=start_ms,
        end_ms=midpoint, limit=limit, depth=depth + 1,
    )
    right = await _fetch_history_positions_range(
        http, key=key, secret=secret, start_ms=midpoint + 1,
        end_ms=end_ms, limit=limit, depth=depth + 1,
    )
    return left + right


def _history_decimal(value: Any, field: str) -> Decimal:
    """Parse a required finite Toobit amount; never silently turn malformed data into zero."""
    if value in (None, "") or isinstance(value, bool):
        raise HTTPException(status_code=502, detail=f"Toobit history row is missing {field}")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise HTTPException(status_code=502, detail=f"Toobit history row has invalid {field}") from None
    if not number.is_finite():
        raise HTTPException(status_code=502, detail=f"Toobit history row has non-finite {field}")
    return number


def _history_optional_decimal(value: Any, field: str) -> Decimal:
    if value in (None, ""):
        return Decimal("0")
    return _history_decimal(value, field)


def _verified_tpsl_execution_order_ids(
    row: dict[str, Any], *, stop_loss_order_ids: set[str],
    take_profit_order_ids: set[str], history_order_rows: list[dict[str, Any]],
) -> tuple[set[str], set[str]]:
    """Resolve saved TP/SL algo IDs to exact V1 executed order IDs."""
    symbol = str(row.get("symbol") or "").strip().upper()
    position_side = str(row.get("side") or "").strip().upper()
    if not symbol or position_side not in {"LONG", "SHORT"}:
        return set(), set()
    expected_stop = "STOP_LONG_LOSS" if position_side == "LONG" else "STOP_SHORT_LOSS"
    expected_take = "STOP_LONG_PROFIT" if position_side == "LONG" else "STOP_SHORT_PROFIT"
    expected_v2_side = "SELL" if position_side == "LONG" else "BUY"
    expected_v1_side = "SELL_CLOSE" if position_side == "LONG" else "BUY_CLOSE"
    stop_execution_ids: set[str] = set()
    take_execution_ids: set[str] = set()
    for order in history_order_rows:
        if str(order.get("symbol") or "").strip().upper() != symbol:
            continue
        observed_position_side = str(order.get("positionSide") or "").strip().upper()
        if observed_position_side and observed_position_side != position_side:
            continue
        observed_side = str(order.get("side") or "").strip().upper()
        if observed_side and observed_side not in {expected_v2_side, expected_v1_side}:
            continue
        observed_status = str(order.get("status") or "").strip().upper()
        if observed_status and observed_status not in {
            "ORDER_FILLED", "FILLED", "ORDER_CANCELED", "CANCELED", "PARTIALLY_FILLED",
        }:
            continue
        algo_order_id = str(order.get("orderId") or "").strip()
        executed_order_id = str(order.get("executedOrderId") or "").strip()
        if not re.fullmatch(r"[0-9]{1,32}", executed_order_id) or int(executed_order_id) <= 0:
            continue
        stop_type = str(order.get("stopOrderType") or order.get("orderType") or "").strip().upper()
        if algo_order_id in stop_loss_order_ids and stop_type in {"STOP_LOSS", expected_stop}:
            stop_execution_ids.add(executed_order_id)
        if algo_order_id in take_profit_order_ids and stop_type in {"TAKE_PROFIT", expected_take}:
            take_execution_ids.add(executed_order_id)
    return stop_execution_ids, take_execution_ids


def _verified_saved_tpsl_execution_history(
    saved_protection_order_records: list[dict[str, Any]],
    history_algo_rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Link only exact saved SAMER algo IDs to validated Toobit V2 execution IDs."""
    saved_by_id: dict[str, dict[str, Any]] = {}
    conflicts: set[str] = set()
    for record in saved_protection_order_records:
        algo_id = str(record.get("order_id") or "").strip()
        symbol = str(record.get("symbol") or "").strip().upper()
        position_side = str(record.get("position_side") or "").strip().upper()
        leg = str(record.get("stop_order_type") or "").strip().upper()
        if (
            not re.fullmatch(r"[0-9]{1,32}", algo_id)
            or not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", symbol)
            or position_side not in {"LONG", "SHORT"}
            or leg not in {"STOP_LOSS", "TAKE_PROFIT"}
        ):
            continue
        normalized = {
            "order_id": algo_id, "symbol": symbol,
            "position_side": position_side, "stop_order_type": leg,
        }
        previous = saved_by_id.get(algo_id)
        if previous is not None and previous != normalized:
            saved_by_id.pop(algo_id, None)
            conflicts.add(algo_id)
        elif algo_id not in conflicts:
            saved_by_id[algo_id] = normalized

    mapped: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for order in history_algo_rows:
        if not isinstance(order, dict):
            continue
        algo_id = str(order.get("orderId") or "").strip()
        record = saved_by_id.get(algo_id)
        if record is None:
            continue
        symbol = str(order.get("symbol") or "").strip().upper()
        position_side = str(order.get("positionSide") or "").strip().upper()
        expected_side = "SELL" if record["position_side"] == "LONG" else "BUY"
        allowed_sides = {
            expected_side,
            "SELL_CLOSE" if record["position_side"] == "LONG" else "BUY_CLOSE",
        }
        expected_order_type = (
            ("STOP_LONG_LOSS" if record["position_side"] == "LONG" else "STOP_SHORT_LOSS")
            if record["stop_order_type"] == "STOP_LOSS"
            else ("STOP_LONG_PROFIT" if record["position_side"] == "LONG" else "STOP_SHORT_PROFIT")
        )
        observed_order_type = str(
            order.get("stopOrderType") or order.get("orderType") or ""
        ).strip().upper()
        observed_side = str(order.get("side") or "").strip().upper()
        observed_status = str(order.get("status") or "").strip().upper()
        executed_id = str(order.get("executedOrderId") or "").strip()
        valid = (
            symbol == record["symbol"]
            and position_side == record["position_side"]
            and observed_side in allowed_sides
            and observed_order_type == expected_order_type
            and str(order.get("type") or "").strip().upper() in {"STOP", "STOP_PROFIT_LOSS"}
            and re.fullmatch(r"[0-9]{1,32}", executed_id) is not None
            and int(executed_id) > 0
            and observed_status in {
                "ORDER_FILLED", "FILLED", "ORDER_CANCELED", "CANCELED", "PARTIALLY_FILLED",
            }
        )
        if not valid:
            errors.append("history_algo_execution_identity_mismatch")
            continue
        normalized = {
            "orderId": algo_id,
            "executedOrderId": executed_id,
            "symbol": symbol,
            "positionSide": position_side,
            "side": observed_side,
            "status": observed_status,
            "stopOrderType": record["stop_order_type"],
            "orderType": observed_order_type,
        }
        previous = mapped.get(algo_id)
        if previous is not None and previous != normalized:
            mapped.pop(algo_id, None)
            errors.append("history_algo_execution_conflicting_duplicate")
        else:
            mapped[algo_id] = normalized
    return list(mapped.values()), errors


async def _attach_tpsl_execution_order_ids(
    client: ToobitV2OrderClient,
    saved_protection_order_records: list[dict[str, Any]],
    *,
    request_spacing_seconds: float = 0.20,
    max_concurrency: int = 4,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Resolve saved TP/SL IDs with bounded concurrency and a shared request pace."""
    if isinstance(max_concurrency, bool) or not 1 <= int(max_concurrency) <= 8:
        raise ValueError("invalid_algo_execution_lookup_concurrency")
    enriched: list[dict[str, Any]] = []
    errors: list[str] = []
    semaphore = asyncio.Semaphore(int(max_concurrency))
    pace_lock = asyncio.Lock()
    next_request_at = 0.0

    async def resolve(record: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        nonlocal next_request_at
        algo_id = str(record.get("order_id") or "").strip()
        symbol = str(record.get("symbol") or "").strip().upper()
        position_side = str(record.get("position_side") or "").strip().upper()
        leg = str(record.get("stop_order_type") or "").strip().upper()
        if (
            not re.fullmatch(r"[0-9]{1,32}", algo_id)
            or not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", symbol)
            or position_side not in {"LONG", "SHORT"}
            or leg not in {"STOP_LOSS", "TAKE_PROFIT"}
        ):
            return None, "saved_tpsl_order_identity_invalid"

        async with semaphore:
            async with pace_lock:
                now = time.monotonic()
                scheduled_at = max(now, next_request_at)
                next_request_at = scheduled_at + max(0.0, float(request_spacing_seconds))
            delay = scheduled_at - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            try:
                payload = await client.get_algo_execution_order(order_id=algo_id)
                detail = payload.get("data") if isinstance(payload, dict) else None
                if not isinstance(detail, dict):
                    raise ToobitV2OrderError("algo_execution_detail_missing")
                if str(detail.get("orderId") or "").strip() != algo_id:
                    raise ToobitV2OrderError("algo_execution_order_id_mismatch")
                if str(detail.get("type") or "").strip().upper() not in {"STOP", "STOP_PROFIT_LOSS"}:
                    raise ToobitV2OrderError("algo_execution_type_missing")
                if str(detail.get("symbol") or "").strip().upper() != symbol:
                    raise ToobitV2OrderError("algo_execution_symbol_mismatch")
                expected_close_side = "SELL_CLOSE" if position_side == "LONG" else "BUY_CLOSE"
                allowed_sides = {expected_close_side, "SELL" if position_side == "LONG" else "BUY"}
                observed_side = str(detail.get("side") or "").strip().upper()
                if observed_side not in allowed_sides:
                    raise ToobitV2OrderError("algo_execution_side_mismatch")
                expected_order_type = (
                    ("STOP_LONG_LOSS" if position_side == "LONG" else "STOP_SHORT_LOSS")
                    if leg == "STOP_LOSS"
                    else ("STOP_LONG_PROFIT" if position_side == "LONG" else "STOP_SHORT_PROFIT")
                )
                observed_order_type = str(detail.get("orderType") or "").strip().upper()
                if observed_order_type != expected_order_type:
                    raise ToobitV2OrderError("algo_execution_order_type_mismatch")
                executed_id = str(detail.get("executedOrderId") or "").strip()
                if not re.fullmatch(r"[0-9]{1,32}", executed_id):
                    raise ToobitV2OrderError("algo_execution_id_invalid")
                if int(executed_id) == 0:
                    return None, None
                observed_status = str(detail.get("status") or "").strip().upper()
                if observed_status and observed_status not in {
                    "ORDER_FILLED", "FILLED", "ORDER_CANCELED", "CANCELED", "PARTIALLY_FILLED",
                }:
                    raise ToobitV2OrderError("algo_execution_status_not_terminal")
                return ({
                    "orderId": algo_id,
                    "executedOrderId": executed_id,
                    "symbol": symbol,
                    "positionSide": position_side,
                    "side": observed_side,
                    "status": observed_status or "ORDER_FILLED",
                    "stopOrderType": leg,
                    "orderType": observed_order_type,
                }, None)
            except (ToobitV2OrderError, ValueError, KeyError, TypeError):
                return None, "history_algo_execution_link_unavailable"

    results = await asyncio.gather(*(resolve(record) for record in saved_protection_order_records))
    for enriched_row, error in results:
        if enriched_row is not None:
            enriched.append(enriched_row)
        if error:
            errors.append(error)
    return enriched, errors


def _load_saved_tpsl_order_ids(path: str) -> set[str]:
    """Read only the persisted TP/SL algo IDs needed for exact close-reason linking."""
    try:
        _meta_db(path, busy_timeout_seconds=REPORT_SQLITE_BUSY_TIMEOUT_SECONDS)
        with closing(sqlite3.connect(path, timeout=REPORT_SQLITE_BUSY_TIMEOUT_SECONDS)) as db:
            rows = db.execute(
                """SELECT stop_loss_order_id, take_profit_order_id
                   FROM samer_live_order_protection
                   WHERE stop_loss_order_id IS NOT NULL OR take_profit_order_id IS NOT NULL"""
            ).fetchall()
            values = [value for row in rows for value in row]
            staged_exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='samer_staged_profit_intents'"
            ).fetchone() is not None
            if staged_exists:
                staged_rows = db.execute(
                    """SELECT pre_close_stop_order_id, pre_close_take_profit_order_id
                       FROM samer_staged_profit_intents
                       WHERE pre_close_stop_order_id IS NOT NULL
                          OR pre_close_take_profit_order_id IS NOT NULL"""
                ).fetchall()
                values.extend(value for row in staged_rows for value in row)
        return {
            str(value).strip()
            for value in values
            if value not in (None, "") and re.fullmatch(r"[0-9]{1,32}", str(value).strip())
        }
    except (sqlite3.Error, OSError):
        return set()


def _load_saved_tpsl_order_records_for_entries(
    path: str, user_trade_rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], str | None]:
    """Select TP/SL IDs linked to exact executed SAMER entry fills, including staged prior IDs."""
    try:
        _meta_db(path, busy_timeout_seconds=REPORT_SQLITE_BUSY_TIMEOUT_SECONDS)
        with closing(sqlite3.connect(path, timeout=REPORT_SQLITE_BUSY_TIMEOUT_SECONDS)) as db:
            ledger_exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='samer_order_ledger'"
            ).fetchone() is not None
            if not ledger_exists:
                return [], "order_ledger_unavailable"
            staged_exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='samer_staged_profit_intents'"
            ).fetchone() is not None
            records_by_id: dict[str, dict[str, Any]] = {}
            conflicts: set[str] = set()
            seen_entries: set[tuple[str, str, str]] = set()

            def add_record(raw_id: Any, symbol: str, position_side: str, leg: str) -> None:
                algo_id = str(raw_id or "").strip()
                if not re.fullmatch(r"[0-9]{1,32}", algo_id):
                    return
                record = {
                    "order_id": algo_id, "symbol": symbol,
                    "position_side": position_side, "stop_order_type": leg,
                }
                previous = records_by_id.get(algo_id)
                if previous is not None and previous != record:
                    records_by_id.pop(algo_id, None)
                    conflicts.add(algo_id)
                elif algo_id not in conflicts:
                    records_by_id[algo_id] = record

            for fill in user_trade_rows:
                if not isinstance(fill, dict):
                    continue
                entry_side = str(fill.get("side") or "").strip().upper()
                if entry_side not in {"BUY_OPEN", "SELL_OPEN"}:
                    continue
                order_id = str(fill.get("orderId") or "").strip()
                symbol = str(fill.get("symbol") or "").strip().upper()
                if not re.fullmatch(r"[0-9]{1,32}", order_id):
                    continue
                if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", symbol):
                    continue
                entry_key = (order_id, symbol, entry_side)
                if entry_key in seen_entries:
                    continue
                seen_entries.add(entry_key)
                position_side = "LONG" if entry_side == "BUY_OPEN" else "SHORT"
                ledger_side = "BUY" if entry_side == "BUY_OPEN" else "SELL"
                rows = db.execute(
                    """SELECT l.client_order_id,m.symbol,m.position_side,
                              m.stop_loss_order_id,m.take_profit_order_id
                       FROM samer_order_ledger AS l
                       JOIN samer_live_order_protection AS m
                         ON m.client_order_id=l.client_order_id
                       WHERE l.exchange_order_id=? AND UPPER(l.symbol)=? AND UPPER(l.side)=?
                         AND CAST(l.executed_quantity AS REAL)>0
                         AND UPPER(COALESCE(m.symbol,''))=?
                         AND UPPER(m.position_side)=? AND m.strategy_event_id IS NOT NULL""",
                    (order_id, symbol, ledger_side, symbol, position_side),
                ).fetchall()
                for client_order_id, protection_symbol, protection_side, stop_id, take_id in rows:
                    if (
                        str(protection_symbol or "").strip().upper() != symbol
                        or str(protection_side or "").strip().upper() != position_side
                    ):
                        continue
                    add_record(stop_id, symbol, position_side, "STOP_LOSS")
                    add_record(take_id, symbol, position_side, "TAKE_PROFIT")
                    if staged_exists:
                        position_key = f"toobit-entry:{client_order_id}:{order_id}"
                        staged_rows = db.execute(
                            """SELECT pre_close_stop_order_id,pre_close_take_profit_order_id
                               FROM samer_staged_profit_intents WHERE position_key=?""",
                            (position_key,),
                        ).fetchall()
                        for prior_stop_id, prior_take_id in staged_rows:
                            add_record(prior_stop_id, symbol, position_side, "STOP_LOSS")
                            add_record(prior_take_id, symbol, position_side, "TAKE_PROFIT")
            records = sorted(
                records_by_id.values(), key=lambda item: int(item["order_id"]),
            )
            return records, None
    except (sqlite3.Error, OSError):
        return [], "saved_tpsl_order_records_unavailable"


def _strategy_history_order_fill_windows(
    trade_fill_rows: list[dict[str, Any]],
    strategy_symbols: set[str],
) -> dict[str, list[int]]:
    """Build history-order windows only for symbols with verified SAMER TP/SL entries."""
    normalized_symbols = {
        str(symbol or "").strip().upper()
        for symbol in strategy_symbols
        if re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", str(symbol or "").strip().upper())
    }
    windows: dict[str, list[int]] = {}
    for fill in trade_fill_rows:
        if not isinstance(fill, dict):
            continue
        symbol = str(fill.get("symbol") or "").strip().upper()
        if symbol not in normalized_symbols:
            continue
        try:
            fill_ms = int(str(fill.get("time")))
        except (TypeError, ValueError, OverflowError):
            continue
        if fill_ms <= 0:
            continue
        bounds = windows.setdefault(symbol, [fill_ms, fill_ms])
        bounds[0] = min(bounds[0], fill_ms)
        bounds[1] = max(bounds[1], fill_ms)
    return windows


def _close_fill_order_ids_for_position(
    row: dict[str, Any], trade_fill_rows: list[dict[str, Any]], end_ms: int,
) -> set[str]:
    """Return exact closing fill order IDs within the exchange position's lifetime."""
    if str(row.get("status") or "").upper() != "CLOSED":
        return set()
    symbol = str(row.get("symbol") or "").strip().upper()
    position_side = str(row.get("side") or "").strip().upper()
    closing_side = "SELL_CLOSE" if position_side == "LONG" else "BUY_CLOSE" if position_side == "SHORT" else ""
    if not symbol or not closing_side:
        return set()
    open_ms = _history_open_time(row, end_ms)
    if open_ms is None:
        return set()
    try:
        close_ms = _history_close_time(row)
    except HTTPException:
        return set()
    if close_ms < open_ms:
        return set()
    order_ids: set[str] = set()
    for fill in trade_fill_rows:
        if (
            str(fill.get("symbol") or "").strip().upper() != symbol
            or str(fill.get("side") or "").strip().upper() != closing_side
            or fill.get("orderId") in (None, "")
        ):
            continue
        try:
            fill_time_ms = int(str(fill.get("time")))
        except (TypeError, ValueError, OverflowError):
            continue
        if open_ms <= fill_time_ms <= close_ms + 5000:
            order_ids.add(str(fill.get("orderId") or "").strip())
    return order_ids


def _verified_samer_exit_order_types(
    db: sqlite3.Connection, row: dict[str, Any], trade_fill_rows: list[dict[str, Any]], end_ms: int,
) -> dict[str, str]:
    """Match close fills to SAMER's order ledger by exact exchange order ID."""
    symbol = str(row.get("symbol") or "").strip().upper()
    position_side = str(row.get("side") or "").strip().upper()
    expected_ledger_side = "SELL" if position_side == "LONG" else "BUY" if position_side == "SHORT" else ""
    if not symbol or not expected_ledger_side:
        return {}
    result: dict[str, str] = {}
    conflicts: set[str] = set()
    for order_id in _close_fill_order_ids_for_position(row, trade_fill_rows, end_ms):
        try:
            rows = db.execute(
                """SELECT symbol,UPPER(side),UPPER(order_type),
                          CAST(COALESCE(executed_quantity,'0') AS REAL)
                   FROM samer_order_ledger WHERE exchange_order_id=?""",
                (order_id,),
            ).fetchall()
        except sqlite3.Error:
            continue
        matched_types = {
            str(order_type or "").strip().upper() or "UNKNOWN"
            for ledger_symbol, ledger_side, order_type, executed_qty in rows
            if str(ledger_symbol or "").strip().upper() == symbol
            and str(ledger_side or "").strip().upper() == expected_ledger_side
            and float(executed_qty or 0) > 0
        }
        if len(matched_types) == 1:
            result[order_id] = next(iter(matched_types))
        elif len(matched_types) > 1:
            conflicts.add(order_id)
    for order_id in conflicts:
        result.pop(order_id, None)
    return result


def _verified_exchange_exit_order_types(
    row: dict[str, Any],
    trade_fill_rows: list[dict[str, Any]],
    history_order_rows: list[dict[str, Any]],
    *,
    end_ms: int,
) -> dict[str, str]:
    """Map exact close-fill order IDs to Toobit order types without claiming SAMER ownership."""
    symbol = str(row.get("symbol") or "").strip().upper()
    position_side = str(row.get("side") or "").strip().upper()
    closing_side = "SELL_CLOSE" if position_side == "LONG" else "BUY_CLOSE" if position_side == "SHORT" else ""
    exchange_side = "SELL" if position_side == "LONG" else "BUY" if position_side == "SHORT" else ""
    if not symbol or not closing_side:
        return {}
    open_ms = _history_open_time(row, end_ms)
    if open_ms is None:
        return {}
    try:
        close_ms = _history_close_time(row)
    except HTTPException:
        return {}
    if close_ms < open_ms:
        return {}
    fill_order_ids: set[str] = set()
    for fill in trade_fill_rows:
        if (
            str(fill.get("symbol") or "").strip().upper() != symbol
            or str(fill.get("side") or "").strip().upper() != closing_side
            or fill.get("orderId") in (None, "")
        ):
            continue
        try:
            fill_ms = int(str(fill.get("time")))
        except (TypeError, ValueError, OverflowError):
            continue
        order_id = str(fill.get("orderId") or "").strip()
        if open_ms <= fill_ms <= close_ms + 5000 and re.fullmatch(r"[0-9]{1,32}", order_id):
            fill_order_ids.add(order_id)
    if not fill_order_ids:
        return {}
    result: dict[str, str] = {}
    conflicts: set[str] = set()
    for order in history_order_rows:
        order_id = str(order.get("orderId") or "").strip()
        if order_id not in fill_order_ids:
            continue
        if str(order.get("symbol") or "").strip().upper() != symbol:
            continue
        observed_side = str(order.get("side") or "").strip().upper()
        if observed_side not in {exchange_side, closing_side}:
            continue
        status = str(order.get("status") or "").strip().upper()
        if status not in {"FILLED", "ORDER_FILLED", "PARTIALLY_FILLED"}:
            continue
        try:
            order_ms = int(str(order.get("time")))
        except (TypeError, ValueError, OverflowError):
            continue
        if not (open_ms <= order_ms <= close_ms + 5000):
            continue
        order_type = str(order.get("orderType") or order.get("type") or "").strip().upper()
        if order_type not in {"MARKET", "LIMIT"}:
            order_type = "OTHER"
        previous = result.get(order_id)
        if previous is not None and previous != order_type:
            conflicts.add(order_id)
        else:
            result[order_id] = order_type
    for order_id in conflicts:
        result.pop(order_id, None)
    return result


def _verified_close_reason_from_fills(
    row: dict[str, Any],
    trade_fill_rows: list[dict[str, Any]],
    *,
    stop_loss_order_ids: set[str],
    take_profit_order_ids: set[str],
    staged_profit_order_ids: set[str],
    strategy_exit_order_types: dict[str, str] | None = None,
    exchange_exit_order_types: dict[str, str] | None = None,
    end_ms: int,
) -> str | None:
    """Classify only a close whose exact executed order ID is in SAMER's protection ledger."""
    if str(row.get("status") or "").upper() != "CLOSED":
        return None
    symbol = str(row.get("symbol") or "").strip().upper()
    position_side = str(row.get("side") or "").strip().upper()
    closing_side = "SELL_CLOSE" if position_side == "LONG" else "BUY_CLOSE" if position_side == "SHORT" else ""
    if not symbol or not closing_side:
        return None
    open_ms = _history_open_time(row, end_ms)
    if open_ms is None:
        return None
    try:
        close_ms = _history_close_time(row)
    except HTTPException:
        return None
    if close_ms < open_ms:
        return None
    matched_reasons: set[str] = set()
    for fill in trade_fill_rows:
        if (
            str(fill.get("symbol") or "").strip().upper() != symbol
            or str(fill.get("side") or "").strip().upper() != closing_side
            or fill.get("orderId") in (None, "")
        ):
            continue
        try:
            fill_time_ms = int(str(fill.get("time")))
        except (TypeError, ValueError, OverflowError):
            continue
        if fill_time_ms < open_ms or fill_time_ms > close_ms + 5000:
            continue
        order_id = str(fill.get("orderId") or "").strip()
        if order_id in stop_loss_order_ids:
            matched_reasons.add("STOP_LOSS")
        if order_id in take_profit_order_ids:
            matched_reasons.add("TAKE_PROFIT")
        if order_id in staged_profit_order_ids:
            matched_reasons.add("STAGED_PROFIT_TAKE")
    for fill in trade_fill_rows:
        if (
            str(fill.get("symbol") or "").strip().upper() != symbol
            or str(fill.get("side") or "").strip().upper() != closing_side
            or fill.get("orderId") in (None, "")
        ):
            continue
        try:
            fill_time_ms = int(str(fill.get("time")))
        except (TypeError, ValueError, OverflowError):
            continue
        if fill_time_ms < open_ms or fill_time_ms > close_ms + 5000:
            continue
        order_id = str(fill.get("orderId") or "").strip()
        order_type = (strategy_exit_order_types or {}).get(order_id)
        if order_type is not None:
            normalized_type = str(order_type).strip().upper()
            reason = (
                "SAMER_MARKET_EXIT" if normalized_type == "MARKET"
                else "SAMER_LIMIT_EXIT" if normalized_type == "LIMIT"
                else "SAMER_MANAGED_EXIT"
            )
            matched_reasons.add(reason)
        elif order_id in (exchange_exit_order_types or {}):
            normalized_type = str((exchange_exit_order_types or {})[order_id]).strip().upper()
            reason = (
                "EXCHANGE_MARKET_EXIT" if normalized_type == "MARKET"
                else "EXCHANGE_LIMIT_EXIT" if normalized_type == "LIMIT"
                else "EXCHANGE_OTHER_EXIT"
            )
            matched_reasons.add(reason)
    return next(iter(matched_reasons)) if len(matched_reasons) == 1 else None


def _close_reason_evidence_bucket(
    row: dict[str, Any],
    trade_fill_rows: list[dict[str, Any]],
    *,
    stop_loss_order_ids: set[str],
    take_profit_order_ids: set[str],
    staged_profit_order_ids: set[str],
    strategy_exit_order_types: dict[str, str] | None = None,
    exchange_exit_order_types: dict[str, str] | None = None,
    end_ms: int,
) -> str:
    """Explain why a close cannot be assigned to an exact protected order ID."""
    if str(row.get("status") or "").upper() != "CLOSED":
        return "not_closed"
    symbol = str(row.get("symbol") or "").strip().upper()
    position_side = str(row.get("side") or "").strip().upper()
    closing_side = "SELL_CLOSE" if position_side == "LONG" else "BUY_CLOSE" if position_side == "SHORT" else ""
    if not symbol or not closing_side:
        return "invalid_window"
    open_ms = _history_open_time(row, end_ms)
    if open_ms is None:
        return "invalid_window"
    try:
        close_ms = _history_close_time(row)
    except HTTPException:
        return "invalid_window"
    if close_ms < open_ms:
        return "invalid_window"
    exit_fills = []
    for fill in trade_fill_rows:
        if (
            str(fill.get("symbol") or "").strip().upper() != symbol
            or str(fill.get("side") or "").strip().upper() != closing_side
            or fill.get("orderId") in (None, "")
        ):
            continue
        try:
            fill_time_ms = int(str(fill.get("time")))
        except (TypeError, ValueError, OverflowError):
            continue
        if open_ms <= fill_time_ms <= close_ms + 5000:
            exit_fills.append(str(fill.get("orderId") or "").strip())
    if not exit_fills:
        return "no_exit_fill"
    strategy_exit_ids = set((strategy_exit_order_types or {}).keys())
    exchange_exit_ids = set((exchange_exit_order_types or {}).keys())
    known_ids = stop_loss_order_ids | take_profit_order_ids | staged_profit_order_ids | strategy_exit_ids | exchange_exit_ids
    if not known_ids:
        return "protection_ids_missing"
    matched_reasons: set[str] = set()
    for order_id in exit_fills:
        if order_id in stop_loss_order_ids:
            matched_reasons.add("STOP_LOSS")
        if order_id in take_profit_order_ids:
            matched_reasons.add("TAKE_PROFIT")
        if order_id in staged_profit_order_ids:
            matched_reasons.add("STAGED_PROFIT_TAKE")
        if order_id in strategy_exit_ids:
            matched_reasons.add("SAMER_MANAGED_EXIT")
        if order_id in exchange_exit_ids:
            matched_reasons.add("EXCHANGE_ORDER_EXIT")
    if not matched_reasons:
        return "exit_fill_unmapped"
    if len(matched_reasons) > 1:
        return "ambiguous"
    if "SAMER_MANAGED_EXIT" in matched_reasons:
        return "exit_fill_samer_ledger_mapped"
    return "exit_fill_exchange_order_mapped" if "EXCHANGE_ORDER_EXIT" in matched_reasons else "exact_match"


def _history_close_time(row: dict[str, Any]) -> int:
    raw = row.get("closeTime")
    if isinstance(raw, bool) or raw in (None, ""):
        raise HTTPException(status_code=502, detail="Toobit history row is missing closeTime")
    text_value = str(raw).strip()
    if not re.fullmatch(r"[0-9]+", text_value):
        raise HTTPException(status_code=502, detail="Toobit history row has invalid closeTime")
    stamp = int(text_value)
    if stamp <= 0:
        raise HTTPException(status_code=502, detail="Toobit history row has invalid closeTime")
    return stamp


def _validated_history_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate all documented Toobit history states without dropping partial closes."""
    validated = []
    for row in rows:
        if not isinstance(row, dict):
            raise HTTPException(status_code=502, detail="Toobit history response contains a non-object row")
        row_id = str(row.get("id", "")).strip()
        if not row_id:
            raise HTTPException(status_code=502, detail="Toobit history row is missing its stable position ID")
        status = str(row.get("status", "")).strip().upper()
        if status not in {"CLOSED", "PARTIAL_CLOSE"}:
            raise HTTPException(status_code=502, detail="Toobit history row has unknown status")
        if not str(row.get("symbol", "")).strip():
            raise HTTPException(status_code=502, detail="Toobit history row is missing symbol")
        if str(row.get("side", "")).strip().upper() not in {"LONG", "SHORT"}:
            raise HTTPException(status_code=502, detail="Toobit history row has invalid side")
        _history_close_time(row)
        validated.append(row)
    return validated


def _history_unrealized_pnl(row: dict[str, Any]) -> Decimal:
    if str(row.get("status", "")).upper() == "PARTIAL_CLOSE":
        return _history_decimal(row.get("unrealizedPnL"), "unrealizedPnL")
    return _history_optional_decimal(row.get("unrealizedPnL"), "unrealizedPnL")


def _summarize_history_positions(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize exchange-reported PnL without inventing missing fee values."""
    closed = [row for row in rows if str(row.get("status", "")).upper() == "CLOSED"]
    net_values: list[Decimal] = []
    gross_values: list[Decimal] = []
    fee_values: list[Decimal] = []
    fee_complete = True
    gross_complete = True
    partial_unrealized_values: list[Decimal] = []
    for row in rows:
        net = _history_decimal(row.get("realizedPnL"), "realizedPnL")
        open_raw, close_raw = row.get("openFee"), row.get("closeFee")
        open_fee = None if open_raw in (None, "") else _history_decimal(open_raw, "openFee")
        close_fee = None if close_raw in (None, "") else _history_decimal(close_raw, "closeFee")
        if open_fee is None or close_fee is None:
            fee_complete = False
        else:
            fee_values.append(open_fee + close_fee)
        gross_raw = row.get("realizedPnlWithoutFee")
        if gross_raw not in (None, ""):
            gross_values.append(_history_decimal(gross_raw, "realizedPnlWithoutFee"))
        elif open_fee is not None and close_fee is not None:
            gross_values.append(net + open_fee + close_fee)
        else:
            gross_complete = False
        net_values.append(net)
        if str(row.get("status", "")).upper() == "PARTIAL_CLOSE":
            partial_unrealized_values.append(_history_unrealized_pnl(row))
    closed_net = [_history_decimal(row.get("realizedPnL"), "realizedPnL") for row in closed]
    wins = sum(1 for value in closed_net if value > 0)
    losses = sum(1 for value in closed_net if value < 0)
    total_realized_net = sum(net_values, Decimal("0"))
    partial_unrealized = sum(partial_unrealized_values, Decimal("0"))
    gross_profit = sum((max(value, Decimal("0")) for value in gross_values), Decimal("0")) if gross_complete else None
    gross_loss = abs(sum((min(value, Decimal("0")) for value in gross_values), Decimal("0"))) if gross_complete else None
    fees = sum(fee_values, Decimal("0")) if fee_complete else None
    return {
        "closed_count": len(closed),
        "partial_close_count": len(rows) - len(closed),
        "win_count": wins,
        "loss_count": losses,
        "breakeven_count": len(closed) - wins - losses,
        "win_rate_pct": ((Decimal(wins) * 100 / Decimal(len(closed))).quantize(Decimal("0.01")) if closed else None),
        "gross_profit": gross_profit,
        "gross_loss": gross_loss,
        "gross_pnl_complete": gross_complete,
        "realized_net_pnl": total_realized_net,
        "partial_unrealized_pnl": partial_unrealized,
        "realized_plus_partial_unrealized_pnl": total_realized_net + partial_unrealized,
        "reported_open_and_close_fees": fees,
        "fee_data_complete": fee_complete,
        "fee_missing_rows": sum(1 for row in rows if row.get("openFee") in (None, "") or row.get("closeFee") in (None, "")),
    }

_DAY_MS = 24 * 60 * 60 * 1000
FUNDING_HISTORY_MAX_AGE_MS = 90 * _DAY_MS
FUNDING_WINDOW_MS = 89 * _DAY_MS
FUNDING_WINDOW_OVERLAP_MS = 60 * 60 * 1000
FUNDING_MAX_FETCH_OPERATIONS = 300
FUNDING_FETCH_DEADLINE_SECONDS = 90.0
REPORT_SQLITE_BUSY_TIMEOUT_SECONDS = 3.0


class ReportPersistenceConflict(ValueError):
    """An exchange flow ID was reused with conflicting immutable data."""


class _BudgetedFundingClient:
    """Count every balance-flow page request made for one report."""

    def __init__(self, client: ToobitV2OrderClient, max_operations: int) -> None:
        self._client = client
        self._remaining = max_operations
        self.exhausted = False

    async def get_futures_balance_flow(self, **kwargs: Any) -> dict[str, Any]:
        if self._remaining <= 0:
            self.exhausted = True
            raise ToobitV2OrderError("funding_fetch_operation_cap_reached")
        self._remaining -= 1
        return await self._client.get_futures_balance_flow(**kwargs)


def _history_open_time(row: dict[str, Any], end_ms: int) -> int | None:
    """Return a plausible millisecond open time, or None when it is unreliable."""
    text_value = str(row.get("openTime")).strip()
    if not re.fullmatch(r"[0-9]{13}", text_value):
        return None
    value = int(text_value)
    return value if value <= end_ms else None


def _funding_position_open_times(
    history_rows: list[dict[str, Any]], open_positions: tuple, end_ms: int,
) -> list[int | None]:
    """Open time of each history row and open position; None means unknown.

    The positions endpoint carries no open time, so an open position is only
    dated by a PARTIAL_CLOSE history row for the same symbol and side.
    """
    times = [_history_open_time(row, end_ms) for row in history_rows]
    for position in open_positions:
        identity = (str(position.symbol).upper(), str(getattr(position, "side", "")).upper())
        matches = [
            _history_open_time(row, end_ms) for row in history_rows
            if str(row.get("status", "")).upper() == "PARTIAL_CLOSE"
            and (str(row.get("symbol", "")).upper(), str(row.get("side", "")).upper()) == identity
        ]
        times.append(min(matches) if matches and None not in matches else None)
    return times


async def _collect_funding_flows(
    client: ToobitV2OrderClient, *, symbols: list[str], start_ms: int, end_ms: int,
) -> tuple[list[dict[str, Any]], list[str], bool]:
    """Fetch account-wide funding settlements under one shared cap and deadline.

    The symbols argument guards against running without a verified futures
    symbol universe. The V1 endpoint's optional symbol filter is omitted here
    to avoid hundreds of redundant requests.
    """
    if not symbols:
        return [], ["funding_symbol_universe_unavailable"], False
    budgeted = _BudgetedFundingClient(client, FUNDING_MAX_FETCH_OPERATIONS)
    deadline = time.monotonic() + FUNDING_FETCH_DEADLINE_SECONDS
    flows: dict[int, dict[str, Any]] = {}
    conflicts: set[int] = set()
    errors: list[str] = []
    operations = 0
    observed_any = False
    window_start = start_ms
    while True:
        window_end = min(end_ms, window_start + FUNDING_WINDOW_MS)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            errors.append("funding_fetch_deadline_reached")
            return list(flows.values()), errors, observed_any
        if operations >= FUNDING_MAX_FETCH_OPERATIONS:
            errors.append("funding_fetch_operation_cap_reached")
            return list(flows.values()), errors, observed_any
        operations += 1
        try:
            row_errors: list[str] = []
            chunk = await asyncio.wait_for(
                _fetch_complete_funding_settlements(
                    budgeted, target_symbol=None,
                    start_time_ms=window_start, end_time_ms=window_end,
                    row_errors=row_errors,
                ),
                timeout=remaining,
            )
            errors.extend(row_errors)
        except (asyncio.TimeoutError, TimeoutError):
            errors.append("funding_fetch_deadline_reached")
            return list(flows.values()), errors, observed_any
        except (ToobitV2OrderError, ValueError) as exc:
            if budgeted.exhausted:
                errors.append("funding_fetch_operation_cap_reached")
                return list(flows.values()), errors, observed_any
            errors.append(str(exc)[:100])
            return list(flows.values()), errors, observed_any
        observed_any = True
        for flow in chunk:
            flow_id = int(str(flow["id"]))
            if flow_id in conflicts:
                continue
            previous = flows.get(flow_id)
            if previous is None:
                flows[flow_id] = flow
            elif previous != flow:
                conflicts.add(flow_id)
                del flows[flow_id]
                errors.append(f"conflicting_duplicate_funding_flow:{flow_id}")
        if window_end >= end_ms:
            break
        window_start = window_end - FUNDING_WINDOW_OVERLAP_MS
    return list(flows.values()), errors, observed_any

USER_TRADES_MAX_FETCH_OPERATIONS = 300
USER_TRADES_FETCH_DEADLINE_SECONDS = 90.0


class _BudgetedUserTradesClient:
    """Count every userTrades page request made for one report."""

    def __init__(self, client: ToobitV2OrderClient, max_operations: int) -> None:
        self._client = client
        self._remaining = max_operations
        self.exhausted = False

    async def get_user_trades(self, **kwargs: Any) -> dict[str, Any]:
        if self._remaining <= 0:
            self.exhausted = True
            raise ToobitV2OrderError("user_trade_fetch_operation_cap_reached")
        self._remaining -= 1
        return await self._client.get_user_trades(**kwargs)


def _user_trade_fill_data_complete(row: dict[str, Any]) -> bool:
    required = (
        "time", "id", "orderId", "symbol", "price", "qty",
        "commissionAsset", "commission", "makerRebate", "type",
        "isMaker", "side", "realizedPnl", "ticketId",
    )
    if any(row.get(field) in (None, "") for field in required):
        return False
    if not isinstance(row.get("isMaker"), bool):
        return False
    if str(row.get("side") or "").upper() not in {
        "BUY_OPEN", "SELL_OPEN", "BUY_CLOSE", "SELL_CLOSE",
    }:
        return False
    try:
        values = {
            field: Decimal(str(row[field]))
            for field in ("price", "qty", "commission", "makerRebate", "realizedPnl")
        }
    except (InvalidOperation, TypeError, ValueError):
        return False
    return (
        all(value.is_finite() for value in values.values())
        and values["price"] > 0 and values["qty"] > 0
    )


async def _collect_user_trade_fills(
    client: ToobitV2OrderClient, *, symbols: list[str], start_ms: int, end_ms: int,
) -> tuple[list[dict[str, Any]], list[str], bool]:
    """Fetch complete per-fill history for each symbol under one shared budget."""
    budgeted = _BudgetedUserTradesClient(client, USER_TRADES_MAX_FETCH_OPERATIONS)
    deadline = time.monotonic() + USER_TRADES_FETCH_DEADLINE_SECONDS
    fills: dict[int, dict[str, Any]] = {}
    conflicts: set[int] = set()
    errors: list[str] = []
    observed_any = False
    for symbol in symbols:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            errors.append("user_trade_fetch_deadline_reached")
            return list(fills.values()), errors, observed_any
        if budgeted.exhausted:
            errors.append("user_trade_fetch_operation_cap_reached")
            return list(fills.values()), errors, observed_any
        try:
            rows = await asyncio.wait_for(
                _fetch_complete_user_trade_history(
                    budgeted, symbol=symbol, start_time_ms=start_ms,
                    end_time_ms=end_ms, page_limit=1000, max_pages=100,
                ),
                timeout=remaining,
            )
        except (asyncio.TimeoutError, TimeoutError):
            errors.append("user_trade_fetch_deadline_reached")
            return list(fills.values()), errors, observed_any
        except (ToobitV2OrderError, ValueError, AttributeError) as exc:
            if budgeted.exhausted:
                errors.append("user_trade_fetch_operation_cap_reached")
                return list(fills.values()), errors, observed_any
            errors.append(f"{symbol}:{str(exc)[:100]}")
            continue
        observed_any = True
        for row in rows:
            trade_id = int(str(row["id"]))
            if trade_id in conflicts:
                continue
            previous = fills.get(trade_id)
            if previous is None:
                fills[trade_id] = dict(row)
            elif previous != row:
                conflicts.add(trade_id)
                del fills[trade_id]
                errors.append(f"conflicting_duplicate_user_trade:{trade_id}")
    return sorted(
        fills.values(),
        key=lambda row: (int(str(row["time"])), int(str(row["id"]))),
    ), errors, observed_any


def _classify_unmatched_toobit_ledger_rows(
    db: sqlite3.Connection,
    entry_order_ids: set[str],
    symbol: str,
    position_side: str,
    entry_side: str,
) -> str:
    """Classify why exact strategy metadata did not match, without exposing IDs."""
    if not entry_order_ids:
        return "no_ledger_order_row"
    placeholders = ",".join("?" for _ in entry_order_ids)
    rows = db.execute(
        "SELECT l.symbol, UPPER(l.side), CAST(COALESCE(l.executed_quantity,'0') AS REAL), "
        "m.client_order_id, m.symbol, UPPER(m.position_side), "
        "COALESCE(m.strategy_entry_submitted,0), m.strategy_event_id "
        "FROM samer_order_ledger AS l "
        "LEFT JOIN samer_live_order_protection AS m ON m.client_order_id=l.client_order_id "
        f"WHERE l.exchange_order_id IN ({placeholders})",
        tuple(sorted(entry_order_ids)),
    ).fetchall()
    if not rows:
        return "no_ledger_order_row"
    metadata_rows = [row for row in rows if row[3] is not None]
    if not metadata_rows:
        return "ledger_row_missing_protection_meta"
    strategy_rows = [row for row in metadata_rows if int(row[6] or 0) == 1]
    if not strategy_rows:
        return "ledger_row_not_strategy_entry"
    event_rows = [row for row in strategy_rows if row[7] not in (None, "")]
    if not event_rows:
        return "ledger_row_missing_strategy_event"
    context_rows = [
        row for row in event_rows
        if str(row[0] or "").strip().upper() == symbol
        and str(row[1] or "").strip().upper() == entry_side
        and str(row[4] or "").strip().upper() == symbol
        and str(row[5] or "").strip().upper() == position_side
    ]
    if not context_rows:
        return "ledger_row_symbol_side_mismatch"
    if not any(float(row[2] or 0) > 0 for row in context_rows):
        return "ledger_row_no_execution"
    return "ledger_row_other"


def _load_persisted_attribution_trade_fills(
    db: sqlite3.Connection,
    history_rows: list[dict[str, Any]],
    current_trade_fill_rows: list[dict[str, Any]],
    end_ms: int,
) -> list[dict[str, Any]]:
    """Reuse previously archived exact Toobit fills for each position lifecycle."""
    fills_by_id: dict[str, dict[str, Any]] = {}
    for fill in current_trade_fill_rows:
        if not isinstance(fill, dict):
            continue
        trade_id = str(fill.get("id") or "").strip()
        if trade_id:
            fills_by_id[trade_id] = dict(fill)

    intervals_by_symbol: dict[str, list[tuple[int, int]]] = {}
    for position in history_rows:
        if not isinstance(position, dict):
            continue
        open_ms = _history_open_time(position, end_ms)
        if open_ms is None:
            continue
        try:
            close_ms = _history_close_time(position)
        except HTTPException:
            continue
        if close_ms < open_ms:
            continue
        symbol = str(position.get("symbol") or "").strip().upper()
        if symbol:
            intervals_by_symbol.setdefault(symbol, []).append((
                max(0, open_ms - 300_000), close_ms + 300_000,
            ))

    for symbol, intervals in intervals_by_symbol.items():
        merged: list[list[int]] = []
        for start_ms, finish_ms in sorted(intervals):
            if merged and start_ms <= merged[-1][1] + 1:
                merged[-1][1] = max(merged[-1][1], finish_ms)
            else:
                merged.append([start_ms, finish_ms])
        for start_ms, finish_ms in merged:
            rows = db.execute(
                """SELECT trade_id,order_id,symbol,time_ms,side,source_payload_json
                   FROM samer_user_trade_fill_history
                   WHERE symbol=? AND time_ms BETWEEN ? AND ?
                   ORDER BY time_ms,CAST(trade_id AS INTEGER)""",
                (symbol, start_ms, finish_ms),
            ).fetchall()
            for trade_id, order_id, stored_symbol, time_ms, side, payload_json in rows:
                try:
                    fill = json.loads(payload_json)
                    if not isinstance(fill, dict):
                        continue
                    if (
                        str(fill.get("id") or "").strip() != str(trade_id)
                        or str(fill.get("symbol") or "").strip().upper() != str(stored_symbol).upper()
                        or int(str(fill.get("time"))) != int(time_ms)
                        or str(fill.get("side") or "").strip().upper() != str(side).upper()
                        or str(fill.get("orderId") or "") != str(order_id or "")
                    ):
                        continue
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                fills_by_id.setdefault(str(trade_id), fill)

    return sorted(
        fills_by_id.values(),
        key=lambda fill: (
            int(str(fill.get("time") or 0)),
            str(fill.get("id") or ""),
        ),
    )


def _persist_report_history(
    history_rows: list[dict[str, Any]], funding_rows: list[dict[str, Any]],
    trade_fill_rows: list[dict[str, Any]],
    history_order_rows: list[dict[str, Any]] | None = None,
    *,
    include_attribution: bool = False,
) -> tuple[bool, str | None] | tuple[bool, str | None, dict[str, str], dict[str, int]]:
    """Persist history; optionally return exact close-reason evidence for the report."""
    try:
        db_path = _db_path()
        _meta_db(db_path, busy_timeout_seconds=REPORT_SQLITE_BUSY_TIMEOUT_SECONDS)
        recorded_at = datetime.now(timezone.utc).isoformat()
        with closing(sqlite3.connect(db_path, timeout=REPORT_SQLITE_BUSY_TIMEOUT_SECONDS)) as db, db:
            # One-time quarantine of outcomes attributed by the superseded
            # symbol/side/time heuristic. Preserve the old PnL and identity for
            # audit, but exclude it from strategy performance until an exact
            # Toobit entry order ID is proven.
            db.execute("""
                CREATE TABLE IF NOT EXISTS samer_strategy_attribution_migrations (
                    version TEXT PRIMARY KEY, applied_at TEXT NOT NULL
                )
            """)
            migration_version = "exact_toobit_entry_order_id_v1"
            migrated = db.execute(
                "SELECT 1 FROM samer_strategy_attribution_migrations WHERE version=?",
                (migration_version,),
            ).fetchone()
            if migrated is None:
                journal_exists = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='samer_strategy_journal'"
                ).fetchone() is not None
                if journal_exists:
                    db.execute("""
                        UPDATE samer_strategy_journal
                        SET event_type='LEGACY_UNVERIFIED',
                            outcome_status='LEGACY_UNVERIFIED'
                        WHERE event_type='OUTCOME'
                          AND event_id IN (
                              SELECT strategy_event_id FROM samer_strategy_live_attribution
                              WHERE attribution_status IN ('CLOSED','PARTIAL')
                          )
                    """)
                db.execute("""
                    UPDATE samer_strategy_live_attribution
                    SET attribution_status='LEGACY_UNVERIFIED'
                    WHERE attribution_status IN ('CLOSED','PARTIAL')
                """)
                db.execute(
                    "INSERT INTO samer_strategy_attribution_migrations(version,applied_at) VALUES(?,?)",
                    (migration_version, recorded_at),
                )
            for flow in funding_rows:
                symbol = str(flow.get("symbol") or flow.get("symbolId") or "").strip().upper()
                flow_id = str(flow["id"])
                created_ms = int(str(flow["created"]))
                change_usdt = str(flow["change"])
                expected_identity = (symbol, "USDT", "FUNDING_SETTLEMENT", created_ms, change_usdt)
                existing = db.execute(
                    "SELECT symbol, asset, flow_type, created_ms, change_usdt "
                    "FROM samer_funding_flow_ledger WHERE exchange_flow_id=?",
                    (flow_id,),
                ).fetchone()
                if existing is not None and tuple(existing) != expected_identity:
                    raise ReportPersistenceConflict("funding_flow_id_conflict")
                db.execute("""
                    INSERT INTO samer_funding_flow_ledger (
                        exchange_flow_id, symbol, asset, flow_type, created_ms,
                        change_usdt, attribution_status, source_payload_json,
                        first_recorded_at, last_seen_at
                    ) VALUES (?, ?, 'USDT', 'FUNDING_SETTLEMENT', ?,
                              ?, 'SYMBOL_LEVEL_UNATTRIBUTED', ?, ?, ?)
                    ON CONFLICT(exchange_flow_id) DO UPDATE SET
                        symbol=excluded.symbol, asset=excluded.asset,
                        flow_type=excluded.flow_type, created_ms=excluded.created_ms,
                        change_usdt=excluded.change_usdt,
                        source_payload_json=excluded.source_payload_json,
                        last_seen_at=excluded.last_seen_at
                """, (
                    flow_id, symbol, created_ms,
                    change_usdt,
                    json.dumps(flow, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str),
                    recorded_at, recorded_at,
                ))
            # Attribute only when Toobit's per-fill history identifies the exact
            # entry order ID. Symbol/side/time proximity alone can collide with
            # manual orders or a second SAMER entry and is insufficient evidence.
            attribution_now = datetime.now(timezone.utc)
            attribution_end_ms = int(attribution_now.timestamp() * 1000) + 5000
            has_order_ledger = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='samer_order_ledger'"
            ).fetchone() is not None
            attribution_trade_fill_rows = (
                _load_persisted_attribution_trade_fills(
                    db, history_rows, trade_fill_rows, attribution_end_ms,
                )
                if has_order_ledger else list(trade_fill_rows)
            )
            persisted_fills_reused = max(
                0, len(attribution_trade_fill_rows) - len(trade_fill_rows),
            )
            attribution_diagnostics = {
                "history_rows": len(history_rows),
                "persisted_fills_reused": persisted_fills_reused,
                "attribution_fill_rows": len(attribution_trade_fill_rows),
                "ledger_available": int(has_order_ledger),
                "missing_open_time": 0,
                "unsupported_side": 0,
                "no_entry_fill": 0,
                "no_ledger_match": 0,
                "no_ledger_order_row": 0,
                "ledger_order_row_present_but_unmatched": 0,
                "ledger_row_missing_protection_meta": 0,
                "ledger_row_not_strategy_entry": 0,
                "ledger_row_missing_strategy_event": 0,
                "ledger_row_symbol_side_mismatch": 0,
                "ledger_row_no_execution": 0,
                "ledger_row_other": 0,
                "ambiguous_match": 0,
                "invalid_realized_pnl": 0,
                "missing_position_id": 0,
                "matched": 0,
                "journal_updated": 0,
                "journal_missing": 0,
                "close_reason_stop_loss": 0,
                "close_reason_take_profit": 0,
                "close_reason_staged_profit": 0,
                "close_reason_samer_market_exit": 0,
                "close_reason_samer_limit_exit": 0,
                "close_reason_samer_managed_exit": 0,
                "close_reason_exchange_market_exit": 0,
                "close_reason_exchange_limit_exit": 0,
                "close_reason_exchange_other_exit": 0,
                "close_reason_unknown": 0,
                "close_reason_evidence_no_exit_fill": 0,
                "close_reason_evidence_protection_ids_missing": 0,
                "close_reason_evidence_exit_fill_unmapped": 0,
                "close_reason_evidence_ambiguous": 0,
                "close_reason_evidence_invalid_window": 0,
                "close_reason_evidence_not_closed": 0,
                "close_reason_evidence_exact_match": 0,
                "close_reason_evidence_exit_fill_samer_ledger_mapped": 0,
                "close_reason_evidence_exit_fill_exchange_order_mapped": 0,
                "history_order_rows": len(history_order_rows or []),
                "history_order_execution_links": sum(
                    1 for order in (history_order_rows or [])
                    if str(order.get("executedOrderId") or "").strip().isdigit()
                    and int(str(order.get("executedOrderId") or "0")) > 0
                ),
            }
            close_reason_by_position: dict[str, str] = {}
            has_staged_intents = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='samer_staged_profit_intents'"
            ).fetchone() is not None
            if has_order_ledger:
                for row in history_rows:
                    open_ms = _history_open_time(row, attribution_end_ms)
                    if open_ms is None:
                        attribution_diagnostics["missing_open_time"] += 1
                        continue
                    symbol = str(row.get("symbol") or "").strip().upper()
                    position_side = str(row.get("side") or "").strip().upper()
                    entry_side = "BUY" if position_side == "LONG" else "SELL" if position_side == "SHORT" else ""
                    fill_side = "BUY_OPEN" if position_side == "LONG" else "SELL_OPEN" if position_side == "SHORT" else ""
                    if not entry_side:
                        attribution_diagnostics["unsupported_side"] += 1
                        continue
                    entry_order_ids = set()
                    for fill in attribution_trade_fill_rows:
                        if (
                            str(fill.get("symbol") or "").strip().upper() != symbol
                            or str(fill.get("side") or "").strip().upper() != fill_side
                            or fill.get("orderId") in (None, "")
                        ):
                            continue
                        try:
                            fill_time_ms = int(str(fill.get("time")))
                        except (TypeError, ValueError, OverflowError):
                            continue
                        if abs(open_ms - fill_time_ms) <= 300000:
                            entry_order_ids.add(str(fill["orderId"]).strip())
                    if not entry_order_ids:
                        attribution_diagnostics["no_entry_fill"] += 1
                        continue
                    matched: dict[tuple[str, str], set[str]] = {}
                    for exchange_order_id in entry_order_ids:
                        candidates = db.execute(
                            """SELECT m.client_order_id,m.strategy_event_id
                               FROM samer_order_ledger AS l
                               JOIN samer_live_order_protection AS m
                                 ON m.client_order_id=l.client_order_id
                               WHERE l.exchange_order_id=? AND l.symbol=? AND UPPER(l.side)=?
                                 AND CAST(l.executed_quantity AS REAL)>0
                                 AND m.symbol=? AND UPPER(m.position_side)=?
                                 AND m.strategy_event_id IS NOT NULL
                                 AND m.strategy_entry_submitted=1""",
                            (exchange_order_id, symbol, entry_side, symbol, position_side),
                        ).fetchall()
                        for client_order_id, strategy_event_id in candidates:
                            matched.setdefault((client_order_id, strategy_event_id), set()).add(
                                str(exchange_order_id)
                            )
                    if len(matched) != 1:
                        if not matched:
                            attribution_diagnostics["no_ledger_match"] += 1
                            reason = _classify_unmatched_toobit_ledger_rows(
                                db, entry_order_ids, symbol, position_side, entry_side,
                            )
                            attribution_diagnostics[reason] += 1
                            if reason != "no_ledger_order_row":
                                attribution_diagnostics["ledger_order_row_present_but_unmatched"] += 1
                        else:
                            attribution_diagnostics["ambiguous_match"] += 1
                        continue
                    (client_order_id, event_id), verified_entry_order_ids = next(iter(matched.items()))
                    verified_entry_order_id = sorted(verified_entry_order_ids)[0]
                    protection_ids = db.execute(
                        "SELECT stop_loss_order_id,take_profit_order_id FROM samer_live_order_protection WHERE client_order_id=?",
                        (client_order_id,),
                    ).fetchone()
                    stop_loss_order_ids = {str(protection_ids[0]).strip()} if protection_ids and protection_ids[0] else set()
                    take_profit_order_ids = {str(protection_ids[1]).strip()} if protection_ids and protection_ids[1] else set()
                    staged_profit_order_ids: set[str] = set()
                    if has_staged_intents:
                        for entry_order_id in verified_entry_order_ids:
                            position_key = f"toobit-entry:{client_order_id}:{entry_order_id}"
                            staged_rows = db.execute(
                                """SELECT exchange_order_id,pre_close_stop_order_id,pre_close_take_profit_order_id
                                   FROM samer_staged_profit_intents WHERE position_key=?""",
                                (position_key,),
                            ).fetchall()
                            for staged_order_id, prior_stop_id, prior_tp_id in staged_rows:
                                if staged_order_id not in (None, ""):
                                    staged_profit_order_ids.add(str(staged_order_id).strip())
                                if prior_stop_id not in (None, ""):
                                    stop_loss_order_ids.add(str(prior_stop_id).strip())
                                if prior_tp_id not in (None, ""):
                                    take_profit_order_ids.add(str(prior_tp_id).strip())
                    stop_execution_ids, take_execution_ids = _verified_tpsl_execution_order_ids(
                        row, stop_loss_order_ids=stop_loss_order_ids,
                        take_profit_order_ids=take_profit_order_ids,
                        history_order_rows=history_order_rows or [],
                    )
                    stop_loss_order_ids.update(stop_execution_ids)
                    take_profit_order_ids.update(take_execution_ids)
                    strategy_exit_order_types = _verified_samer_exit_order_types(
                        db, row, attribution_trade_fill_rows, attribution_end_ms,
                    )
                    exchange_exit_order_types = _verified_exchange_exit_order_types(
                        row, attribution_trade_fill_rows, history_order_rows or [],
                        end_ms=attribution_end_ms,
                    )
                    for protected_order_id in stop_loss_order_ids | take_profit_order_ids | staged_profit_order_ids:
                        strategy_exit_order_types.pop(protected_order_id, None)
                        exchange_exit_order_types.pop(protected_order_id, None)
                    close_reason_evidence = _close_reason_evidence_bucket(
                        row, attribution_trade_fill_rows,
                        stop_loss_order_ids=stop_loss_order_ids,
                        take_profit_order_ids=take_profit_order_ids,
                        staged_profit_order_ids=staged_profit_order_ids,
                        strategy_exit_order_types=strategy_exit_order_types,
                        exchange_exit_order_types=exchange_exit_order_types,
                        end_ms=attribution_end_ms,
                    )
                    attribution_diagnostics[f"close_reason_evidence_{close_reason_evidence}"] += 1
                    close_reason = _verified_close_reason_from_fills(
                        row, attribution_trade_fill_rows,
                        stop_loss_order_ids=stop_loss_order_ids,
                        take_profit_order_ids=take_profit_order_ids,
                        staged_profit_order_ids=staged_profit_order_ids,
                        strategy_exit_order_types=strategy_exit_order_types,
                        exchange_exit_order_types=exchange_exit_order_types,
                        end_ms=attribution_end_ms,
                    )
                    position_id = str(row.get("id") or "").strip()
                    if close_reason and position_id:
                        close_reason_by_position[position_id] = close_reason
                        reason_counter_key = {
                            "STOP_LOSS": "close_reason_stop_loss",
                            "TAKE_PROFIT": "close_reason_take_profit",
                            "STAGED_PROFIT_TAKE": "close_reason_staged_profit",
                            "SAMER_MARKET_EXIT": "close_reason_samer_market_exit",
                            "SAMER_LIMIT_EXIT": "close_reason_samer_limit_exit",
                            "SAMER_MANAGED_EXIT": "close_reason_samer_managed_exit",
                            "EXCHANGE_MARKET_EXIT": "close_reason_exchange_market_exit",
                            "EXCHANGE_LIMIT_EXIT": "close_reason_exchange_limit_exit",
                            "EXCHANGE_OTHER_EXIT": "close_reason_exchange_other_exit",
                        }.get(close_reason)
                        if reason_counter_key:
                            attribution_diagnostics[reason_counter_key] += 1
                    else:
                        attribution_diagnostics["close_reason_unknown"] += 1
                    try:
                        pnl = Decimal(str(row.get("realizedPnL")))
                    except Exception:
                        attribution_diagnostics["invalid_realized_pnl"] += 1
                        continue
                    if not pnl.is_finite():
                        attribution_diagnostics["invalid_realized_pnl"] += 1
                        continue
                    status = "CLOSED" if str(row.get("status") or "").upper() == "CLOSED" else "PARTIAL"
                    position_id = str(row.get("id") or "").strip()
                    if not position_id:
                        attribution_diagnostics["missing_position_id"] += 1
                        continue
                    db.execute(
                        """INSERT INTO samer_strategy_live_attribution
                           (exchange_position_id,client_order_id,strategy_event_id,attribution_status,
                            realized_pnl_usdt,matched_at,updated_at)
                           VALUES(?,?,?,?,?,?,?)
                           ON CONFLICT(exchange_position_id) DO UPDATE SET
                           attribution_status=excluded.attribution_status,
                           realized_pnl_usdt=excluded.realized_pnl_usdt,updated_at=excluded.updated_at""",
                        (position_id, client_order_id, event_id, status, str(pnl),
                         attribution_now.isoformat(), attribution_now.isoformat()),
                    )
                    try:
                        journal_updated = record_exactly_attributed_strategy_outcome(
                            db, event_id=event_id, net_pnl=float(pnl),
                            outcome_status=status,
                            verified_entry_order_id=verified_entry_order_id,
                            recorded_at=attribution_now.isoformat(),
                        )
                        attribution_diagnostics[
                            "journal_updated" if journal_updated else "journal_missing"
                        ] += 1
                    except sqlite3.OperationalError:
                        # Strategy journaling may not have been enabled at order time.
                        pass
                    attribution_diagnostics["matched"] += 1
            print(
                "TOOBIT_STRATEGY_ATTRIBUTION_DIAGNOSTICS "
                "history_rows=%s ledger_available=%s persisted_fills_reused=%s attribution_fill_rows=%s missing_open_time=%s "
                "unsupported_side=%s no_entry_fill=%s no_ledger_match=%s "
                "no_ledger_order_row=%s ledger_order_row_present_but_unmatched=%s "
                "ledger_row_missing_protection_meta=%s ledger_row_not_strategy_entry=%s "
                "ledger_row_missing_strategy_event=%s ledger_row_symbol_side_mismatch=%s "
                "ledger_row_no_execution=%s ledger_row_other=%s "
                "ambiguous_match=%s invalid_realized_pnl=%s missing_position_id=%s "
                "matched=%s journal_updated=%s journal_missing=%s close_reason_stop_loss=%s "
                "close_reason_take_profit=%s close_reason_staged_profit=%s "
                "close_reason_samer_market_exit=%s close_reason_samer_limit_exit=%s "
                "close_reason_samer_managed_exit=%s close_reason_exchange_market_exit=%s "
                "close_reason_exchange_limit_exit=%s close_reason_exchange_other_exit=%s "
                "close_reason_unknown=%s evidence_no_exit_fill=%s evidence_protection_ids_missing=%s "
                "evidence_exit_fill_unmapped=%s evidence_ambiguous=%s "
                "evidence_invalid_window=%s evidence_not_closed=%s evidence_exact_match=%s "
                "evidence_exit_fill_samer_ledger_mapped=%s "
                "history_order_rows=%s history_order_execution_links=%s"
                % (
                    attribution_diagnostics["history_rows"],
                    attribution_diagnostics["ledger_available"],
                    attribution_diagnostics["persisted_fills_reused"],
                    attribution_diagnostics["attribution_fill_rows"],
                    attribution_diagnostics["missing_open_time"],
                    attribution_diagnostics["unsupported_side"],
                    attribution_diagnostics["no_entry_fill"],
                    attribution_diagnostics["no_ledger_match"],
                    attribution_diagnostics["no_ledger_order_row"],
                    attribution_diagnostics["ledger_order_row_present_but_unmatched"],
                    attribution_diagnostics["ledger_row_missing_protection_meta"],
                    attribution_diagnostics["ledger_row_not_strategy_entry"],
                    attribution_diagnostics["ledger_row_missing_strategy_event"],
                    attribution_diagnostics["ledger_row_symbol_side_mismatch"],
                    attribution_diagnostics["ledger_row_no_execution"],
                    attribution_diagnostics["ledger_row_other"],
                    attribution_diagnostics["ambiguous_match"],
                    attribution_diagnostics["invalid_realized_pnl"],
                    attribution_diagnostics["missing_position_id"],
                    attribution_diagnostics["matched"],
                    attribution_diagnostics["journal_updated"],
                    attribution_diagnostics["journal_missing"],
                    attribution_diagnostics["close_reason_stop_loss"],
                    attribution_diagnostics["close_reason_take_profit"],
                    attribution_diagnostics["close_reason_staged_profit"],
                    attribution_diagnostics["close_reason_samer_market_exit"],
                    attribution_diagnostics["close_reason_samer_limit_exit"],
                    attribution_diagnostics["close_reason_samer_managed_exit"],
                    attribution_diagnostics["close_reason_exchange_market_exit"],
                    attribution_diagnostics["close_reason_exchange_limit_exit"],
                    attribution_diagnostics["close_reason_exchange_other_exit"],
                    attribution_diagnostics["close_reason_unknown"],
                    attribution_diagnostics["close_reason_evidence_no_exit_fill"],
                    attribution_diagnostics["close_reason_evidence_protection_ids_missing"],
                    attribution_diagnostics["close_reason_evidence_exit_fill_unmapped"],
                    attribution_diagnostics["close_reason_evidence_ambiguous"],
                    attribution_diagnostics["close_reason_evidence_invalid_window"],
                    attribution_diagnostics["close_reason_evidence_not_closed"],
                    attribution_diagnostics["close_reason_evidence_exact_match"],
                    attribution_diagnostics["close_reason_evidence_exit_fill_samer_ledger_mapped"],
                    attribution_diagnostics["history_order_rows"],
                    attribution_diagnostics["history_order_execution_links"],
                ),
                flush=True,
            )
            # Unknown funding and close reason remain NULL, never zero or guessed.
            for row in history_rows:
                db.execute("""
                    INSERT INTO samer_closed_trade_history (
                        exchange_position_id, symbol, side, status, open_time, close_time,
                        open_avg_price, close_avg_price, position_quantity, closed_quantity,
                        leverage, realized_pnl_usdt, realized_pnl_without_fee_usdt,
                        open_fee_usdt, close_fee_usdt, funding_cost_usdt, close_reason,
                        source_payload_json, first_recorded_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)
                    ON CONFLICT(exchange_position_id) DO UPDATE SET
                        symbol=excluded.symbol, side=excluded.side,
                        status=CASE WHEN samer_closed_trade_history.status='CLOSED'
                                    THEN 'CLOSED' ELSE excluded.status END,
                        open_time=excluded.open_time,
                        close_time=CASE WHEN samer_closed_trade_history.status='CLOSED'
                                        THEN samer_closed_trade_history.close_time ELSE excluded.close_time END,
                        open_avg_price=excluded.open_avg_price,
                        close_avg_price=CASE WHEN samer_closed_trade_history.status='CLOSED'
                                             THEN samer_closed_trade_history.close_avg_price
                                             ELSE COALESCE(excluded.close_avg_price, samer_closed_trade_history.close_avg_price) END,
                        position_quantity=excluded.position_quantity,
                        closed_quantity=CASE WHEN samer_closed_trade_history.status='CLOSED'
                                             THEN samer_closed_trade_history.closed_quantity
                                             ELSE COALESCE(excluded.closed_quantity, samer_closed_trade_history.closed_quantity) END,
                        leverage=excluded.leverage,
                        realized_pnl_usdt=CASE WHEN samer_closed_trade_history.status='CLOSED'
                                               THEN samer_closed_trade_history.realized_pnl_usdt
                                               ELSE excluded.realized_pnl_usdt END,
                        realized_pnl_without_fee_usdt=COALESCE(
                            excluded.realized_pnl_without_fee_usdt,
                            samer_closed_trade_history.realized_pnl_without_fee_usdt),
                        open_fee_usdt=COALESCE(excluded.open_fee_usdt, samer_closed_trade_history.open_fee_usdt),
                        close_fee_usdt=COALESCE(excluded.close_fee_usdt, samer_closed_trade_history.close_fee_usdt),
                        close_reason=COALESCE(excluded.close_reason,samer_closed_trade_history.close_reason),
                        source_payload_json=CASE
                            WHEN samer_closed_trade_history.status='CLOSED' AND excluded.status!='CLOSED'
                            THEN samer_closed_trade_history.source_payload_json
                            ELSE excluded.source_payload_json END,
                        last_seen_at=excluded.last_seen_at
                """, (
                    str(row["id"]), str(row["symbol"]), str(row["side"]).upper(),
                    str(row["status"]).upper(), row.get("openTime"), _history_close_time(row),
                    None if row.get("openAvgPrice") is None else str(row.get("openAvgPrice")),
                    None if row.get("closeAvgPrice") is None else str(row.get("closeAvgPrice")),
                    None if row.get("position") is None else str(row.get("position")),
                    None if row.get("closeTotalQty") is None else str(row.get("closeTotalQty")),
                    None if row.get("leverage") is None else str(row.get("leverage")),
                    str(_history_decimal(row.get("realizedPnL"), "realizedPnL")),
                    None if row.get("realizedPnlWithoutFee") in (None, "") else str(row.get("realizedPnlWithoutFee")),
                    None if row.get("openFee") in (None, "") else str(_history_decimal(row.get("openFee"), "openFee")),
                    None if row.get("closeFee") in (None, "") else str(_history_decimal(row.get("closeFee"), "closeFee")),
                    close_reason_by_position.get(str(row.get("id") or "")),
                    json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str),
                    recorded_at, recorded_at,
                ))
            for fill in trade_fill_rows:
                trade_id = str(fill["id"])
                symbol = str(fill["symbol"]).strip().upper()
                time_ms = int(str(fill["time"]))
                order_id = None if fill.get("orderId") in (None, "") else str(fill.get("orderId"))
                side = str(fill.get("side") or "").upper()
                price = None if fill.get("price") in (None, "") else str(fill.get("price"))
                qty = None if fill.get("qty") in (None, "") else str(fill.get("qty"))
                commission_asset = None if fill.get("commissionAsset") in (None, "") else str(fill.get("commissionAsset")).upper()
                commission = None if fill.get("commission") in (None, "") else str(fill.get("commission"))
                maker_rebate = None if fill.get("makerRebate") in (None, "") else str(fill.get("makerRebate"))
                order_type = None if fill.get("type") in (None, "") else str(fill.get("type"))
                is_maker = int(fill["isMaker"]) if isinstance(fill.get("isMaker"), bool) else None
                realized_pnl = None if fill.get("realizedPnl") in (None, "") else str(fill.get("realizedPnl"))
                ticket_id = None if fill.get("ticketId") in (None, "") else str(fill.get("ticketId"))
                existing = db.execute(
                    "SELECT order_id, symbol, time_ms, price, qty, commission_asset, "
                    "commission, maker_rebate, order_type, is_maker, side, realized_pnl, ticket_id "
                    "FROM samer_user_trade_fill_history WHERE trade_id=?",
                    (trade_id,),
                ).fetchone()
                expected = (
                    order_id, symbol, time_ms, price, qty, commission_asset,
                    commission, maker_rebate, order_type, is_maker, side, realized_pnl, ticket_id,
                )
                if existing is not None:
                    for old_value, new_value in zip(existing, expected):
                        if old_value is not None and new_value is not None and old_value != new_value:
                            raise ReportPersistenceConflict("user_trade_id_conflict")
                db.execute("""
                    INSERT INTO samer_user_trade_fill_history (
                        trade_id, order_id, symbol, time_ms, price, qty,
                        commission_asset, commission, maker_rebate, order_type,
                        is_maker, side, realized_pnl, ticket_id, source_payload_json,
                        first_recorded_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(trade_id) DO UPDATE SET
                        order_id=COALESCE(excluded.order_id, samer_user_trade_fill_history.order_id),
                        price=COALESCE(excluded.price, samer_user_trade_fill_history.price),
                        qty=COALESCE(excluded.qty, samer_user_trade_fill_history.qty),
                        commission_asset=COALESCE(excluded.commission_asset, samer_user_trade_fill_history.commission_asset),
                        commission=COALESCE(excluded.commission, samer_user_trade_fill_history.commission),
                        maker_rebate=COALESCE(excluded.maker_rebate, samer_user_trade_fill_history.maker_rebate),
                        order_type=COALESCE(excluded.order_type, samer_user_trade_fill_history.order_type),
                        is_maker=COALESCE(excluded.is_maker, samer_user_trade_fill_history.is_maker),
                        realized_pnl=COALESCE(excluded.realized_pnl, samer_user_trade_fill_history.realized_pnl),
                        ticket_id=COALESCE(excluded.ticket_id, samer_user_trade_fill_history.ticket_id),
                        source_payload_json=excluded.source_payload_json,
                        last_seen_at=excluded.last_seen_at
                """, (
                    trade_id, order_id, symbol, time_ms, price, qty,
                    commission_asset, commission, maker_rebate, order_type,
                    is_maker, side, realized_pnl, ticket_id,
                    json.dumps(fill, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str),
                    recorded_at, recorded_at,
                ))
    except ReportPersistenceConflict as exc:
        code = str(exc) if str(exc) in {"funding_flow_id_conflict", "user_trade_id_conflict"} else "report_persistence_conflict"
        logging.getLogger(__name__).warning("report_persistence_failed:%s", code)
        return (False, code, {}, {}) if include_attribution else (False, code)
    except Exception as exc:
        # Never surface paths or SQL; the report itself is still valid.
        code = "sqlite_error" if isinstance(exc, sqlite3.Error) else "storage_unavailable"
        logging.getLogger(__name__).warning("report_persistence_failed:%s", type(exc).__name__)
        failure = (False, f"{code}:{type(exc).__name__}")
        return (*failure, {}, {}) if include_attribution else failure
    return (
        (True, None, close_reason_by_position, attribution_diagnostics)
        if include_attribution else (True, None)
    )


def _merge_verified_close_reasons(
    exchange_attributed: dict[str, str],
    persisted_protection: dict[str, str],
) -> dict[str, str]:
    """Merge exact order-fill attribution; saved TP/SL evidence has priority."""
    merged = dict(exchange_attributed)
    merged.update(persisted_protection)
    return merged


def _load_persisted_close_reasons(path: str, position_ids: list[str]) -> dict[str, str]:
    """Read only verified SAMER close reasons persisted by the exact-order matcher."""
    ids = [str(value).strip() for value in position_ids if str(value).strip()]
    if not ids:
        return {}
    result: dict[str, str] = {}
    try:
        with closing(sqlite3.connect(path, timeout=5)) as db:
            db.execute("PRAGMA busy_timeout=5000")
            for offset in range(0, len(ids), 400):
                chunk = ids[offset:offset + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = db.execute(
                    "SELECT exchange_position_id,close_reason FROM samer_closed_trade_history "
                    f"WHERE exchange_position_id IN ({placeholders}) AND close_reason IS NOT NULL",
                    chunk,
                ).fetchall()
                for position_id, reason in rows:
                    normalized = str(reason or "").strip().upper()
                    if normalized in {"STOP_LOSS", "TAKE_PROFIT", "STAGED_PROFIT_TAKE"}:
                        result[str(position_id)] = normalized
    except (sqlite3.Error, OSError):
        return {}
    return result


def _validate_history_report_query(days: int, limit: int) -> None:
    if days not in (0, 1, 7, 30, 89, 90) or limit < 1 or limit > 1000:
        raise HTTPException(
            status_code=422,
            detail="days must be 0 (all available), 1, 7, 30, 89 or 90 and limit 1..1000",
        )


@router.get("/api/private/toobit/reports")
async def read_live_toobit_reports(
    response: Response,
    days: int = 30,
    limit: int = 500,
    authorization: str | None = Header(default=None),
):
    """Read-only, paginated account-wide realized/unrealized position history from Toobit."""
    _authorize(authorization)
    _validate_history_report_query(days, limit)
    key, secret = _credentials()
    now = datetime.now(timezone.utc)
    end_ms = int(now.timestamp() * 1000)
    start_ms = 0 if days == 0 else end_ms - days * _DAY_MS
    try:
        async with httpx.AsyncClient(
            base_url=BASE_URL, timeout=httpx.Timeout(15.0, connect=5.0)
        ) as http:
            rows = await _fetch_history_positions_range(
                http, key=key, secret=secret, start_ms=start_ms,
                end_ms=end_ms, limit=limit,
            )
    except HTTPException:
        raise
    except (httpx.RequestError, httpx.HTTPStatusError, ValueError) as exc:
        raise HTTPException(status_code=502, detail="Unable to fetch complete Toobit position history") from exc

    by_id: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise HTTPException(status_code=502, detail="Toobit history response contains a non-object row")
        row_id = str(row.get("id", "")).strip()
        if not row_id:
            raise HTTPException(status_code=502, detail="Toobit history row is missing its stable position ID")
        previous = by_id.get(row_id)
        if previous is not None and previous != row:
            raise HTTPException(status_code=502, detail="Conflicting duplicate Toobit history position")
        by_id[row_id] = row

    history_rows = _validated_history_rows(list(by_id.values()))
    summary = _summarize_history_positions(history_rows)
    # Fetch exact-symbol funding settlements separately. These are symbol-level
    # cash flows; do not assign them to a trade without a complete, uniquely
    # reconstructed position lifecycle.
    funding_rows: list[dict[str, Any]] = []
    funding_errors: list[str] = []
    funding_observation_available = False
    # Include symbols from currently open positions as well as closed/partial
    # history; otherwise funding on a symbol with only an open position is missed.
    symbols_set = {str(row["symbol"]).strip().upper() for row in history_rows}
    key, secret = _credentials()
    open_positions: tuple = ()
    try:
        open_positions = tuple(await _positions(key, secret))
        symbols_set.update(
            str(position.symbol).strip().upper()
            for position in open_positions
            if str(getattr(position, "symbol", "")).strip()
        )
    except (HTTPException, PositionSnapshotError, ValueError) as exc:
        funding_errors.append(f"open_position_symbol_fetch_failed:{str(getattr(exc, 'detail', None) or exc)[:100]}")
    symbols = sorted(symbols_set)
    if not symbols:
        funding_errors.append("funding_symbol_universe_unavailable")

    open_times = _funding_position_open_times(history_rows, open_positions, end_ms)
    known_open_times = [value for value in open_times if value is not None]
    earliest_supported_ms = end_ms - FUNDING_HISTORY_MAX_AGE_MS + 60_000
    if days == 0:
        requested_start_ms = min(known_open_times) if known_open_times else None
        if symbols and (requested_start_ms is None or None in open_times):
            funding_errors.append("funding_start_time_unavailable")
            # The true start is unknown: observe everything still available.
            requested_start_ms = min(known_open_times + [earliest_supported_ms])
    else:
        requested_start_ms = start_ms
    funding_window_start_ms = None
    if requested_start_ms is not None:
        if requested_start_ms < earliest_supported_ms:
            funding_errors.append("funding_history_exceeds_90_days")
        funding_window_start_ms = max(requested_start_ms, earliest_supported_ms)
    user_trade_window_start_ms = funding_window_start_ms

    async def fetch_funding_report() -> tuple[list[dict[str, Any]], list[str], bool]:
        if not symbols or funding_window_start_ms is None:
            return [], list(funding_errors), False
        funding_client = ToobitV2OrderClient(key, secret, mutations_enabled=False)
        try:
            return await _collect_funding_flows(
                funding_client, symbols=symbols,
                start_ms=funding_window_start_ms, end_ms=end_ms,
            )
        finally:
            await funding_client.aclose()

    async def fetch_user_trade_report() -> tuple[list[dict[str, Any]], list[str], bool]:
        errors: list[str] = []
        if any(error.startswith("open_position_symbol_fetch_failed") for error in funding_errors):
            errors.append("open_position_symbol_fetch_failed")
        if not symbols:
            errors.append("user_trade_symbol_universe_unavailable")
            return [], errors, False
        if user_trade_window_start_ms is None:
            errors.append("user_trade_start_time_unavailable")
            return [], errors, False
        if days == 0 and (requested_start_ms is None or None in open_times):
            errors.append("user_trade_start_time_unavailable")
        if requested_start_ms is None or requested_start_ms < earliest_supported_ms:
            errors.append("user_trade_history_exceeds_90_days")
        user_trade_client = ToobitV2OrderClient(key, secret, mutations_enabled=False)
        try:
            rows, fetch_errors, observed = await _collect_user_trade_fills(
                user_trade_client, symbols=symbols,
                start_ms=user_trade_window_start_ms, end_ms=end_ms,
            )
            errors.extend(fetch_errors)
            return rows, errors, observed
        finally:
            await user_trade_client.aclose()

    history_order_saved_id_count = 0
    history_order_lookup_fallback_count = 0

    async def fetch_history_order_report(
        fills: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[str], bool]:
        """Fetch exact exchange order history for every symbol represented by fills.

        Order history is bounded to the observed fill lifecycle per symbol. This
        captures ordinary MARKET/LIMIT exits as well as algo executions without
        guessing that an untracked order belongs to SAMER.
        """
        nonlocal history_order_saved_id_count, history_order_lookup_fallback_count

        # Use the complete persisted position lifecycle when requesting order
        # history. A later one-day sync can contain only the close fill while
        # the entry and saved TP/SL IDs are present in the durable fill archive.
        try:
            def load_lifecycle_fills() -> list[dict[str, Any]]:
                with closing(sqlite3.connect(
                    _db_path(), timeout=REPORT_SQLITE_BUSY_TIMEOUT_SECONDS,
                )) as db:
                    db.execute(
                        f"PRAGMA busy_timeout={int(REPORT_SQLITE_BUSY_TIMEOUT_SECONDS * 1000)}"
                    )
                    return _load_persisted_attribution_trade_fills(
                        db, history_rows, fills, end_ms,
                    )

            lifecycle_fills = await asyncio.to_thread(load_lifecycle_fills)
        except (sqlite3.Error, OSError, ValueError, TypeError):
            return [], ["persisted_attribution_fill_history_unavailable"], False

        saved_records, load_error = await asyncio.to_thread(
            _load_saved_tpsl_order_records_for_entries, _db_path(), lifecycle_fills,
        )
        history_order_saved_id_count = len(saved_records)
        if load_error:
            return [], [load_error], False
        if not lifecycle_fills:
            return [], [], True

        # The history endpoint is account-wide. Query V1 orders only for symbols
        # where exact SAMER entry fills have saved protection metadata; manual-only
        # symbols add latency but cannot contribute verified SAMER exit attribution.
        strategy_symbols = {
            str(record.get("symbol") or "").strip().upper()
            for record in saved_records
        }
        if not strategy_symbols:
            return [], [], True
        windows = _strategy_history_order_fill_windows(lifecycle_fills, strategy_symbols)
        if not windows:
            return [], ["history_order_fill_windows_unavailable"], False

        history_order_client = ToobitV2OrderClient(key, secret, mutations_enabled=False)
        try:
            rows_by_identity: dict[tuple[str, str], dict[str, Any]] = {}
            errors: list[str] = []
            for index, (symbol, bounds) in enumerate(sorted(windows.items())):
                if index:
                    await asyncio.sleep(0.20)
                try:
                    payload = await history_order_client.list_history_orders(
                        symbol=symbol,
                        start_time_ms=max(1, bounds[0] - 60_000),
                        end_time_ms=bounds[1] + 60_000,
                        page_size=1000,
                        max_pages=20,
                    )
                except (ToobitV2OrderError, ValueError) as exc:
                    errors.append(f"history_orders_{symbol}:{str(exc)[:100]}")
                    continue
                page_rows = payload.get("data") if isinstance(payload, dict) else None
                if not isinstance(page_rows, list):
                    errors.append(f"history_orders_{symbol}:unexpected_response_shape")
                    continue
                for order in page_rows:
                    order_id = str(order.get("orderId") or "").strip()
                    order_symbol = str(order.get("symbol") or "").strip().upper()
                    if (
                        not re.fullmatch(r"[0-9]{1,32}", order_id)
                        or order_symbol != symbol
                    ):
                        errors.append(f"history_orders_{symbol}:invalid_order_identity")
                        continue
                    identity = (order_symbol, order_id)
                    previous = rows_by_identity.get(identity)
                    if previous is not None and previous != order:
                        errors.append(f"history_orders_{symbol}:conflicting_duplicate")
                        continue
                    rows_by_identity[identity] = dict(order)

            if errors:
                return [], errors[:20], False

            # Query algo history per observed fill symbol to keep pagination
            # bounded; match only exact saved SAMER IDs after all reads complete.
            if saved_records:
                algo_rows: list[dict[str, Any]] = []
                bulk_lookup_complete = True
                saved_symbols = sorted({
                    str(record.get("symbol") or "").strip().upper()
                    for record in saved_records
                    if str(record.get("symbol") or "").strip().upper() in windows
                })
                try:
                    for symbol in saved_symbols:
                        bounds = windows[symbol]
                        algo_payload = await history_order_client.list_history_algo_orders_v2_all(
                            start_time_ms=max(1, bounds[0] - 60_000),
                            end_time_ms=bounds[1] + 60_000,
                            stop_category="STOP_PROFIT_LOSS",
                            page_size=1000,
                            max_pages=20,
                            symbol=symbol,
                        )
                        symbol_algo_rows = (
                            algo_payload.get("data") if isinstance(algo_payload, dict) else None
                        )
                        if not isinstance(symbol_algo_rows, list):
                            bulk_lookup_complete = False
                            break
                        algo_rows.extend(symbol_algo_rows)
                except (ToobitV2OrderError, ValueError):
                    bulk_lookup_complete = False

                enriched_rows, link_errors = _verified_saved_tpsl_execution_history(
                    saved_records, algo_rows if bulk_lookup_complete else [],
                )
                mapped_algo_ids = {
                    str(order.get("orderId") or "").strip() for order in enriched_rows
                }
                fallback_records = [
                    record for record in saved_records
                    if str(record.get("order_id") or "").strip() not in mapped_algo_ids
                ]
                if fallback_records:
                    history_order_lookup_fallback_count += len(fallback_records)
                    fallback_rows, fallback_errors = await _attach_tpsl_execution_order_ids(
                        history_order_client, fallback_records,
                        request_spacing_seconds=0.20, max_concurrency=4,
                    )
                    enriched_rows.extend(fallback_rows)
                    link_errors.extend(fallback_errors)
                for order in enriched_rows:
                    order_id = str(order.get("orderId") or "").strip()
                    symbol = str(order.get("symbol") or "").strip().upper()
                    identity = (symbol, order_id)
                    existing = rows_by_identity.get(identity)
                    if existing is None:
                        rows_by_identity[identity] = dict(order)
                    else:
                        existing.update({
                            key: value for key, value in order.items()
                            if value not in (None, "")
                        })
                if link_errors:
                    errors.extend(link_errors)

            return list(rows_by_identity.values()), errors, True
        except (ToobitV2OrderError, ValueError) as exc:
            return [], [str(exc)[:120]], False
        finally:
            await history_order_client.aclose()

    # Exact userTrades entry IDs select SAMER-owned protection IDs from SQLite.
    # V1 GET /api/v1/futures/order?type=STOP resolves each saved algo ID.
    (
        (funding_rows, funding_fetch_errors, funding_observation_available),
        (user_trade_rows, user_trade_errors, user_trade_observation_available),
    ) = await asyncio.gather(fetch_funding_report(), fetch_user_trade_report())
    history_order_rows, history_order_errors, history_order_observation_available = (
        await fetch_history_order_report(user_trade_rows)
    )
    funding_errors.extend(funding_fetch_errors)
    funding_fetch_complete = not funding_errors
    funding_covers_full_lifecycle = (
        funding_fetch_complete and bool(open_times)
        and all(value is not None and value >= funding_window_start_ms for value in open_times)
    )
    user_trade_fetch_complete = not user_trade_errors
    user_trade_data_errors = [
        f"user_trade_fill_data_incomplete:{row.get('id')}"
        for row in user_trade_rows if not _user_trade_fill_data_complete(row)
    ]
    user_trade_data_complete = (
        user_trade_observation_available and not user_trade_data_errors
    )
    user_trade_close_rows = [
        row for row in user_trade_rows
        if str(row.get("side") or "").upper() in {"BUY_CLOSE", "SELL_CLOSE"}
    ]
    user_trade_open_rows = [
        row for row in user_trade_rows
        if str(row.get("side") or "").upper() in {"BUY_OPEN", "SELL_OPEN"}
    ]
    user_trade_observed_partial_realized_total = (
        sum((Decimal(str(row["realizedPnl"])) for row in user_trade_rows), Decimal("0"))
        if user_trade_observation_available and user_trade_data_complete else None
    )
    user_trade_realized_total = (
        user_trade_observed_partial_realized_total
        if user_trade_fetch_complete else None
    )
    user_trade_fee_data_complete = (
        user_trade_fetch_complete and user_trade_data_complete and all(
            str(row.get("commissionAsset") or "").upper() == "USDT"
            for row in user_trade_rows
        )
    )
    user_trade_observed_partial_commission_total = (
        sum((
            Decimal(str(row["commission"])) - Decimal(str(row["makerRebate"]))
            for row in user_trade_rows
        ), Decimal("0"))
        if user_trade_observation_available and user_trade_data_complete and all(
            str(row.get("commissionAsset") or "").upper() == "USDT"
            for row in user_trade_rows
        ) else None
    )
    user_trade_commission_total = (
        user_trade_observed_partial_commission_total
        if user_trade_fee_data_complete else None
    )
    safe_trade_fills = []
    for row in sorted(
        user_trade_rows,
        key=lambda item: int(str(item["id"])),
        reverse=True,
    )[:limit]:
        net_commission = None
        if (
            str(row.get("commissionAsset") or "").upper() == "USDT"
            and row.get("commission") not in (None, "")
            and row.get("makerRebate") not in (None, "")
        ):
            try:
                net_commission = str(
                    Decimal(str(row["commission"])) - Decimal(str(row["makerRebate"]))
                )
            except (InvalidOperation, TypeError, ValueError):
                net_commission = None
        safe_trade_fills.append({
            "trade_id": str(row["id"]),
            "order_id": None if row.get("orderId") in (None, "") else str(row.get("orderId")),
            "symbol": str(row.get("symbol") or "").upper(),
            "time_ms": int(str(row["time"])),
            "price": row.get("price"),
            "quantity_contracts": row.get("qty"),
            "commission_asset": row.get("commissionAsset"),
            "commission": row.get("commission"),
            "maker_rebate": row.get("makerRebate"),
            "net_commission_usdt": net_commission,
            "order_type": row.get("type"),
            "is_maker": row.get("isMaker"),
            "side": str(row.get("side") or "").upper(),
            "realized_pnl": row.get("realizedPnl"),
            "ticket_id": row.get("ticketId"),
            "close_reason": None,
            "close_reason_status": "NOT_PROVIDED_BY_EXCHANGE",
        })
    user_trade_covers_full_lifecycle = (
        user_trade_fetch_complete and bool(open_times)
        and all(
            value is not None and value >= user_trade_window_start_ms
            for value in open_times
        )
    )
    (
        persistence_complete, persistence_error,
        exchange_attributed_close_reasons, close_reason_diagnostics,
    ) = await asyncio.to_thread(
        _persist_report_history, history_rows, funding_rows, user_trade_rows,
        history_order_rows if history_order_observation_available else [],
        include_attribution=True,
    )
    persisted_close_reasons = await asyncio.to_thread(
        _load_persisted_close_reasons,
        _db_path(),
        [str(row.get("id") or "") for row in history_rows],
    )
    verified_close_reasons = _merge_verified_close_reasons(
        exchange_attributed_close_reasons, persisted_close_reasons,
    )
    funding_total = sum((Decimal(str(row["change"])) for row in funding_rows), Decimal("0"))
    funding_paid = abs(sum((min(Decimal(str(row["change"])), Decimal("0")) for row in funding_rows), Decimal("0")))
    funding_received = sum((max(Decimal(str(row["change"])), Decimal("0")) for row in funding_rows), Decimal("0"))
    safe_rows = []
    for row in sorted(history_rows, key=_history_close_time, reverse=True):
        safe_rows.append({
            "id": str(row["id"]),
            "symbol": str(row["symbol"]),
            "side": str(row["side"]).upper(),
            "status": str(row["status"]).upper(),
            "open_time": row.get("openTime"),
            "close_time": _history_close_time(row),
            "open_avg_price": row.get("openAvgPrice"),
            "close_avg_price": row.get("closeAvgPrice"),
            "quantity": row.get("position"),
            "closed_quantity": row.get("closeTotalQty"),
            "leverage": row.get("leverage"),
            "realized_pnl_usdt": str(_history_decimal(row.get("realizedPnL"), "realizedPnL")),
            "realized_pnl_without_fee_usdt": row.get("realizedPnlWithoutFee"),
            "unrealized_pnl_usdt": str(_history_unrealized_pnl(row)),
            "close_reason": verified_close_reasons.get(str(row["id"])),
            "close_reason_status": (
                "EXACT_SAMER_PROTECTION_ORDER_ID_MATCH"
                if str(row["id"]) in persisted_close_reasons
                else "EXACT_ENTRY_AND_EXIT_FILL_ORDER_ID_MATCH"
                if str(row["id"]) in exchange_attributed_close_reasons
                else "NOT_EXACTLY_ATTRIBUTED"
            ),
            "open_fee": None if row.get("openFee") in (None, "") else str(_history_decimal(row.get("openFee"), "openFee")),
            "close_fee": None if row.get("closeFee") in (None, "") else str(_history_decimal(row.get("closeFee"), "closeFee")),
            "fee_status": "EXCHANGE_REPORTED" if row.get("openFee") not in (None, "") and row.get("closeFee") not in (None, "") else "INCOMPLETE_EXCHANGE_DATA",
            "margin_type": row.get("marginType"),
        })
    response.headers["Cache-Control"] = "no-store"
    return {
        "status": "connected",
        "mode": "TOOBIT_ACCOUNT_WIDE_HISTORY_POSITIONS",
        "source": "Toobit authenticated read-only historyPositions, userTrades, balanceFlow, V1 regular-order history, and symbol-scoped V2 TP/SL algo history",
        "scope": "تمام معاملات حساب توبیت؛ انتساب اختصاصی به ربات از این endpoint قابل اثبات نیست.",
        "pnl_scope": "سود تحقق‌یافته historyPositions شامل CLOSED و PARTIAL_CLOSE است؛ سود/زیان per-fill از userTrades جداگانه گزارش می‌شود و دوباره به جمع historyPositions اضافه نمی‌شود؛ درصد برد فقط از CLOSED محاسبه می‌شود. Funding نیز جدا و منتسب‌نشده است.",
        "period_days": days,
        "page_limit": limit,
        "records_complete": True,
        "history_order_fetch_complete": history_order_observation_available and not history_order_errors,
        "history_order_count": len(history_order_rows),
        "history_order_saved_id_count": history_order_saved_id_count,
        "history_order_error_count": len(history_order_errors),
        "history_order_lookup_fallback_count": history_order_lookup_fallback_count,
        "history_order_execution_link_count": sum(
            1 for order in history_order_rows
            if str(order.get("executedOrderId") or "").strip().isdigit()
            and int(str(order.get("executedOrderId") or "0")) > 0
        ),
        "returned_history_positions": len(safe_rows),
        "returned_closed_positions": summary["closed_count"],
        "close_reason_classified_positions": len(verified_close_reasons),
        "close_reason_unclassified_positions": max(0, len(safe_rows) - len(verified_close_reasons)),
        "close_reason_diagnostics": close_reason_diagnostics,
        "close_reason_scope": "A reason is classified only when the exact entry fill order is linked to a SAMER strategy ledger row and the exact closing fill order is verified against Toobit history; saved TP/SL protection IDs take priority. Other or ambiguous account-wide records remain unclassified.",
        "returned_partial_close_positions": summary["partial_close_count"],
        "win_count": summary["win_count"],
        "loss_count": summary["loss_count"],
        "breakeven_count": summary["breakeven_count"],
        "win_rate_pct": str(summary["win_rate_pct"]) if summary["win_rate_pct"] is not None else None,
        "gross_profit_usdt": str(summary["gross_profit"]) if summary["gross_profit"] is not None else None,
        "gross_loss_usdt": str(summary["gross_loss"]) if summary["gross_loss"] is not None else None,
        "realized_net_pnl_usdt": str(summary["realized_net_pnl"]),
        "realized_pnl_usdt": str(summary["realized_net_pnl"]),
        "partial_unrealized_pnl_usdt": str(summary["partial_unrealized_pnl"]),
        "realized_plus_partial_unrealized_pnl_usdt": str(summary["realized_plus_partial_unrealized_pnl"]),
        "reported_open_and_close_fees_usdt": str(summary["reported_open_and_close_fees"]) if summary["reported_open_and_close_fees"] is not None else None,
        "fee_data_complete": summary["fee_data_complete"],
        "fee_missing_rows": summary["fee_missing_rows"],
        "gross_pnl_complete": summary["gross_pnl_complete"],
        "user_trade_fill_fetch_complete": user_trade_fetch_complete,
        "user_trade_fill_data_complete": user_trade_data_complete,
        "user_trade_fill_fee_data_complete": user_trade_fee_data_complete,
        "user_trade_fill_observation_available": user_trade_observation_available,
        "user_trade_fill_count": len(user_trade_rows),
        "user_trade_close_fill_count": len(user_trade_close_rows),
        "user_trade_open_fill_count": len(user_trade_open_rows),
        "user_trade_fill_records_returned": len(safe_trade_fills),
        "user_trade_fill_records_complete": (
            user_trade_fetch_complete and user_trade_data_complete
            and len(user_trade_rows) <= limit
        ),
        "user_trade_realized_pnl_usdt": (
            str(user_trade_realized_total) if user_trade_realized_total is not None else None
        ),
        "user_trade_observed_partial_realized_pnl_usdt": (
            str(user_trade_observed_partial_realized_total)
            if user_trade_observed_partial_realized_total is not None else None
        ),
        "user_trade_observed_partial_net_commission_usdt": (
            str(user_trade_observed_partial_commission_total)
            if user_trade_observed_partial_commission_total is not None else None
        ),
        "user_trade_net_commission_usdt": (
            str(user_trade_commission_total) if user_trade_commission_total is not None else None
        ),
        "user_trade_fill_fetch_errors": user_trade_errors,
        "user_trade_fill_data_errors": user_trade_data_errors,
        "user_trade_fill_window_start_ms": user_trade_window_start_ms,
        "user_trade_fill_window_end_ms": end_ms,
        "user_trade_fills_cover_full_lifecycle": user_trade_covers_full_lifecycle,
        "user_trade_scope": "ACCOUNT_WIDE; manual and bot fills are not distinguishable from this endpoint",
        "user_trade_pnl_note": "Per-fill realizedPnl is shown separately and is not added again to the historyPositions realized PnL total.",
        "user_trade_fills": safe_trade_fills,
        "funding_fetch_complete": funding_fetch_complete,
        "funding_flow_count": len(funding_rows),
        "funding_symbol_identity_conflict_count": sum(
            1 for row in funding_rows
            if row.get("symbol_identity_status") == "UNRESOLVED_CONFLICT"
        ),
        "funding_paid_usdt": str(funding_paid) if funding_fetch_complete else None,
        "funding_received_usdt": str(funding_received) if funding_fetch_complete else None,
        "funding_net_cashflow_usdt": str(funding_total) if funding_fetch_complete else None,
        "funding_observed_partial_paid_usdt": str(funding_paid) if funding_observation_available else None,
        "funding_observed_partial_received_usdt": str(funding_received) if funding_observation_available else None,
        "funding_observed_partial_net_cashflow_usdt": str(funding_total) if funding_observation_available else None,
        "funding_observation_available": funding_observation_available,
        "funding_attribution_status": "SYMBOL_LEVEL_UNATTRIBUTED; not deducted from individual trade PnL",
        "funding_fetch_errors": funding_errors,
        "funding_window_start_ms": funding_window_start_ms,
        "funding_window_end_ms": end_ms,
        "funding_covers_full_lifecycle": funding_covers_full_lifecycle,
        "persistence_complete": persistence_complete,
        "persistence_error": persistence_error,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "positions": safe_rows,
        "note": "تاریخچه پوزیشن‌های CLOSED و PARTIAL_CLOSE و هر Fill ثبت‌شده در userTrades جداگانه ذخیره می‌شود؛ هر Fill با شناسه معامله مستقل است و هر partial close fill جداگانه باقی می‌ماند. realizedPnl per-fill دوباره به جمع historyPositions اضافه نمی‌شود. گزارش حساب‌گسترده است و معاملات دستی را از معاملات ربات تفکیک نمی‌کند؛ close reason در API رسمی ارائه نشده است.",
    }


def _read_persisted_user_trade_fills(
    *, limit: int, before_trade_id: str | None = None,
    symbol: str | None = None, side: str | None = None,
) -> dict[str, Any]:
    db_path = _db_path()
    _meta_db(db_path, busy_timeout_seconds=REPORT_SQLITE_BUSY_TIMEOUT_SECONDS)
    clauses: list[str] = []
    params: list[Any] = []
    if before_trade_id is not None:
        clauses.append("CAST(trade_id AS INTEGER) < CAST(? AS INTEGER)")
        params.append(before_trade_id)
    if symbol:
        clauses.append("symbol=?")
        params.append(symbol)
    if side:
        clauses.append("side=?")
        params.append(side)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    with closing(sqlite3.connect(db_path, timeout=REPORT_SQLITE_BUSY_TIMEOUT_SECONDS)) as db:
        total_where = " WHERE " + " AND ".join(
            clause for clause in clauses if "CAST(trade_id AS INTEGER)" not in clause
        ) if symbol or side else ""
        total_params = ([symbol] if symbol else []) + ([side] if side else [])
        total = db.execute(
            "SELECT COUNT(*) FROM samer_user_trade_fill_history" + total_where,
            total_params,
        ).fetchone()[0]
        rows = db.execute(
            "SELECT trade_id, order_id, symbol, time_ms, price, qty, commission_asset, "
            "commission, maker_rebate, order_type, is_maker, side, realized_pnl, ticket_id, "
            "source_payload_json, first_recorded_at, last_seen_at "
            "FROM samer_user_trade_fill_history" + where
            + " ORDER BY CAST(trade_id AS INTEGER) DESC LIMIT ?",
            [*params, limit + 1],
        ).fetchall()
    has_more = len(rows) > limit
    rows = rows[:limit]
    fills = []
    for row in rows:
        (
            trade_id, order_id, row_symbol, time_ms, price, qty, commission_asset,
            commission, maker_rebate, order_type, is_maker, row_side, realized_pnl,
            ticket_id, raw_json, first_recorded_at, last_seen_at,
        ) = row
        net_commission = None
        if (
            str(commission_asset or "").upper() == "USDT"
            and commission is not None and maker_rebate is not None
        ):
            try:
                net_commission = str(Decimal(str(commission)) - Decimal(str(maker_rebate)))
            except (InvalidOperation, TypeError, ValueError):
                net_commission = None
        try:
            raw_payload = json.loads(raw_json)
        except (TypeError, ValueError):
            raw_payload = None
        fills.append({
            "trade_id": trade_id, "order_id": order_id, "symbol": row_symbol,
            "time_ms": time_ms, "price": price, "quantity_contracts": qty,
            "commission_asset": commission_asset, "commission": commission,
            "maker_rebate": maker_rebate, "net_commission_usdt": net_commission,
            "order_type": order_type, "is_maker": None if is_maker is None else bool(is_maker),
            "side": row_side, "realized_pnl": realized_pnl, "ticket_id": ticket_id,
            "close_reason": None, "close_reason_status": "NOT_PROVIDED_BY_EXCHANGE",
            "source_payload": raw_payload,
            "first_recorded_at": first_recorded_at, "last_seen_at": last_seen_at,
        })
    return {
        "trade_fills": fills,
        "total_persisted_count": total,
        "returned_count": len(fills),
        "has_more": has_more,
        "next_before_trade_id": fills[-1]["trade_id"] if has_more and fills else None,
    }


@router.get("/api/private/toobit/trade-fills")
async def read_persisted_toobit_trade_fills(
    limit: int = 500,
    before_trade_id: str | None = None,
    symbol: str | None = None,
    side: str | None = None,
    authorization: str | None = Header(default=None),
):
    """Read paginated, already-persisted account-wide Toobit userTrades fills."""
    _authorize(authorization)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise HTTPException(status_code=422, detail="limit must be 1..1000")
    if before_trade_id is not None and (
        not str(before_trade_id).isdigit() or int(before_trade_id) <= 0
    ):
        raise HTTPException(status_code=422, detail="before_trade_id must be a positive numeric ID")
    normalized_symbol = str(symbol).strip().upper() if symbol else None
    if normalized_symbol and not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", normalized_symbol):
        raise HTTPException(status_code=422, detail="invalid symbol")
    normalized_side = str(side).strip().upper() if side else None
    if normalized_side and normalized_side not in {"BUY_OPEN", "SELL_OPEN", "BUY_CLOSE", "SELL_CLOSE"}:
        raise HTTPException(status_code=422, detail="invalid side")
    try:
        result = await asyncio.to_thread(
            _read_persisted_user_trade_fills,
            limit=limit, before_trade_id=before_trade_id,
            symbol=normalized_symbol, side=normalized_side,
        )
    except Exception as exc:
        logger.warning("persisted_trade_fill_read_failed:%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Persisted Toobit trade-fill history unavailable") from exc
    return {
        "status": "connected",
        "mode": "PERSISTED_TOOBIT_USER_TRADES",
        "scope": "Account-wide persisted observations; manual and bot fills are not distinguishable.",
        "exchange_history_completeness": "Not implied by this endpoint; consult the latest reports response.",
        "page_limit": limit,
        **result,
    }


@router.get("/api/private/toobit/portfolio")
async def read_live_portfolio_analytics(
    response: Response,
    authorization: str | None = Header(default=None),
):
    """Authenticated read-only portfolio exposure and capital analytics."""
    _authorize(authorization)
    key, secret = _credentials()
    params = {"timestamp": int(datetime.now(timezone.utc).timestamp() * 1000), "recvWindow": 5000}
    signed_query = _signed_v1_query(secret, params)
    try:
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=httpx.Timeout(12.0, connect=5.0)) as http:
            balance_response, info_response = await asyncio.gather(
                http.get(f"/api/v1/futures/balance?{signed_query}", headers={"X-BB-APIKEY": key}),
                http.get("/api/v1/exchangeInfo"),
            )
            balance_response.raise_for_status()
            info_response.raise_for_status()
            balance_payload = balance_response.json()
            exchange_info = info_response.json()
        positions = await _positions(key, secret)
    except (httpx.RequestError, httpx.HTTPStatusError, ValueError, PositionSnapshotError) as exc:
        upstream_status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        logger.warning(
            "Live portfolio upstream snapshot failed type=%s status=%s",
            type(exc).__name__, upstream_status,
        )
        raise HTTPException(status_code=502, detail="Unable to build a fresh Toobit portfolio snapshot") from exc

    balance_rows = (
        balance_payload if isinstance(balance_payload, list)
        else balance_payload.get("data", []) if isinstance(balance_payload, dict)
        and isinstance(balance_payload.get("data"), list)
        else [balance_payload] if isinstance(balance_payload, dict) else []
    )
    usdt_rows = [row for row in balance_rows if isinstance(row, dict) and str(row.get("coin", "")).upper() == "USDT"]
    if len(usdt_rows) != 1:
        logger.warning(
            "Live portfolio balance schema mismatch payload_shape=%s row_count=%s usdt_row_count=%s",
            type(balance_payload).__name__, len(balance_rows), len(usdt_rows),
        )
        raise HTTPException(status_code=502, detail="USDT futures balance row missing or ambiguous")

    multipliers = {}
    unknown = []
    for position in positions:
        try:
            spec = parse_contract_spec(exchange_info, position.symbol)
            multipliers[position.symbol] = spec["contract_multiplier"]
        except (ValueError, TypeError, KeyError):
            unknown.append(position.symbol)
    try:
        result = build_live_portfolio_analytics(
            usdt_balance=usdt_rows[0],
            positions=positions,
            contract_multipliers=multipliers,
            checked_at=datetime.now(timezone.utc).isoformat(),
        )
    except PortfolioAnalyticsError as exc:
        logger.warning("Live portfolio balance validation failed reason=%s", str(exc))
        raise HTTPException(status_code=502, detail="Invalid Toobit portfolio balance snapshot") from exc
    if unknown:
        result["unpriced_or_unverified_symbols"] = sorted(set(result["unpriced_or_unverified_symbols"]) | set(unknown))
        result["status"] = "partial"
    response.headers["Cache-Control"] = "no-store"
    return result


def _require_openable_contract(spec: dict[str, Any]) -> None:
    # A protected position must be both openable and closeable. Toobit can
    # expose CLOSE_FORBIDDEN while allowing new entries; opening in that state
    # would make attached TP/SL exits ineffective, so fail closed.
    if spec.get("can_open") is not True or spec.get("can_close") is not True:
        status = str(spec.get("status") or "UNKNOWN").upper()
        raise HTTPException(status_code=409, detail=f"toobit_contract_not_fully_tradable:{status}")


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


async def _reconcile(
    client: ToobitV2OrderClient,
    ledger: SQLiteOrderLedger,
    path: str,
    client_order_id: str,
    symbol: str,
) -> dict[str, Any]:
    """Fetch one exchange order by client ID and persist its authoritative state."""
    record = ledger.get(client_order_id)
    try:
        payload = await client.get_order(
            symbol=symbol, orig_client_order_id=client_order_id
        )
    except ToobitV2OrderError as exc:
        # Keep the durable UNKNOWN/SUBMITTING state. Never resubmit an order
        # merely because a status lookup failed.
        raise HTTPException(
            status_code=409,
            detail=f"order_reconciliation_unavailable:{str(exc)[:120]}",
        ) from exc

    data = _order_data(payload)
    if not data:
        raise HTTPException(status_code=409, detail="exchange_order_not_yet_queryable")
    returned_symbol = str(data.get("symbol") or symbol).upper()
    returned_client_id = str(
        data.get("clientOrderId") or data.get("origClientOrderId") or client_order_id
    )
    if returned_symbol != symbol.upper() or returned_client_id != client_order_id:
        raise HTTPException(status_code=502, detail="exchange_order_identity_mismatch")

    exchange_id = str(data.get("orderId") or record.exchange_order_id or "")
    status = str(data.get("status") or "").upper()
    if not exchange_id or status not in {
        "NEW", "PARTIALLY_FILLED", "FILLED", "CANCELED", "REJECTED"
    }:
        raise HTTPException(status_code=409, detail="exchange_order_state_incomplete")

    executed = data.get("executedQty", data.get("executeQty", "0"))
    if record.state.value not in {"FILLED", "CANCELED", "REJECTED"}:
        ledger.acknowledge(client_order_id, exchange_id)
    updated = ledger.apply_exchange_update(
        client_order_id, status=status, executed_quantity=executed
    )
    original = updated.original_quantity
    remaining = max(original - updated.executed_quantity, Decimal("0"))
    return {
        "order_state": updated.state.value,
        "exchange_status": status,
        "exchange_order_id": exchange_id,
        "executed_quantity": str(updated.executed_quantity),
        "original_quantity": str(original),
        "remaining_quantity": str(remaining),
        "average_price": str(data.get("avgPrice") or "0"),
        "fully_filled": updated.state.value == "FILLED",
    }



async def _ensure_saved_position_protection(
    client: ToobitV2OrderClient, *, symbol: str, position_side: str,
    quantity: Decimal, stop_loss: str, take_profit: str, trigger_by: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Repair missing attached TP/SL for this exact confirmed bot entry, then verify both."""
    close_side = "SELL" if position_side == "LONG" else "BUY"
    position_payload = await client.get_positions(symbol=symbol, side=position_side)
    available = verify_position_available_for_full_protection(
        position_payload, symbol=symbol, position_side=position_side,
        quantity=quantity,
    )
    before = await client.list_open_algo_orders_all(symbol=symbol)
    before_rows = before.get("data") if isinstance(before, dict) else None
    if not isinstance(before_rows, list):
        raise ProtectionVerificationError("unexpected_preexisting_tpsl_response")
    active = [
        row for row in before_rows
        if isinstance(row, dict)
        and str(row.get("symbol", "")).upper() == symbol.upper()
        and str(row.get("positionSide", "")).upper() == position_side.upper()
        and str(row.get("side", "")).upper() == close_side
        and str(row.get("status", "")).upper() == "ORDER_NEW"
        and str(row.get("stopOrderType", "")).upper() in {"STOP_LOSS", "TAKE_PROFIT"}
    ]
    existing_sl = [row for row in active if str(row.get("stopOrderType", "")).upper() == "STOP_LOSS"]
    existing_tp = [row for row in active if str(row.get("stopOrderType", "")).upper() == "TAKE_PROFIT"]
    if len(existing_sl) > 1 or len(existing_tp) > 1:
        raise ProtectionVerificationError("duplicate_existing_protection")
    expected_stop = Decimal(stop_loss)
    expected_target = Decimal(take_profit)
    if existing_sl:
        verify_effective_stop_loss(
            before, symbol=symbol, position_side=position_side,
            close_side=close_side, quantity=quantity, stop_price=expected_stop,
            trigger_by=trigger_by, available_quantity=available,
        )
    if existing_tp:
        verify_effective_take_profit(
            before, symbol=symbol, position_side=position_side,
            close_side=close_side, quantity=quantity, take_profit_price=expected_target,
            trigger_by=trigger_by, available_quantity=available,
        )
    stop_to_apply = None if existing_sl else stop_loss
    target_to_apply = None if existing_tp else take_profit
    if stop_to_apply is not None or target_to_apply is not None:
        await client.set_trading_stop(
            symbol=symbol, side=position_side,
            stop_loss=stop_to_apply, take_profit=target_to_apply,
            sl_trigger_by=trigger_by, tp_trigger_by=trigger_by,
        )
    # A mutation response is never proof. Re-read both the position and the
    # exchange algo-order book and require full-quantity coverage for both legs.
    after_position = await client.get_positions(symbol=symbol, side=position_side)
    after_available = verify_position_available_for_full_protection(
        after_position, symbol=symbol, position_side=position_side,
        quantity=quantity,
    )
    after = await client.list_open_algo_orders_all(symbol=symbol)
    stop_verified = verify_effective_stop_loss(
        after, symbol=symbol, position_side=position_side, close_side=close_side,
        quantity=quantity, stop_price=expected_stop, trigger_by=trigger_by,
        available_quantity=after_available,
    )
    tp_verified = verify_effective_take_profit(
        after, symbol=symbol, position_side=position_side, close_side=close_side,
        quantity=quantity, take_profit_price=expected_target, trigger_by=trigger_by,
        available_quantity=after_available,
    )
    return stop_verified, tp_verified


def _is_definitive_insufficient_margin_rejection(exc: ToobitV2OrderError) -> bool:
    """Recognize Toobit's explicit business rejection; it cannot represent a fill."""
    message = str(exc)
    return (
        "POST /api/v2/futures/order:-1131:" in message
        or "toobit_rejected_request:-1131:" in message
    )


@router.post("/api/private/toobit/order")
async def submit_toobit_live_order(
    response: Response,
    intent: dict[str, Any] = Body(...),
    authorization: str | None = Header(default=None),
):
    """Submit one Toobit opening order with attached TP/SL and verify both exits."""
    _authorize(authorization)
    if not live_trading_environment_enabled():
        raise HTTPException(status_code=503, detail="Live execution is disabled by SAMER_LIVE_TRADING_ENABLED")
    if not adaptive_profit_protection_enabled():
        raise HTTPException(status_code=503, detail="adaptive_profit_protection_required_for_live_entries")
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
    # Leverage is configured by the account owner in Toobit; never change it here.
    try:
        sized = await prepare_live_signal(signal)
    except LiveSignalPreflightError as exc:
        raise HTTPException(status_code=409, detail=f"live_signal_preflight_blocked:{str(exc)[:120]}") from exc
    if sized["symbol"] != symbol or sized["position_side"] != position_side:
        raise HTTPException(status_code=422, detail="strategy_signal_order_identity_mismatch")
    # Re-read exchangeInfo after account sizing, immediately before local order
    # validation. This makes the final quantity check use the newest available
    # minimum, maximum, multiplier, precision and LOT_SIZE step.
    filters = await _contract_filters(symbol)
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

    async with _SUBMIT_LOCK:
        # Timestamp the beginning of the authenticated position snapshot, not
        # its completion: trade-history replay must include every event that
        # could have occurred while the exchange response was in flight.
        pre_entry_snapshot_at = datetime.now(timezone.utc).isoformat()
        positions = await _positions(key, secret)
        if any(p.symbol == symbol and p.side == position_side and p.contracts > 0 for p in positions):
            raise HTTPException(status_code=409, detail="existing_position_on_symbol_side; ambiguous_stop_link")
        # Persist evidence that the exact symbol/side was flat at this fresh
        # pre-entry snapshot. Trade-history reconciliation must still prove
        # no intervening manual open/close/reopen occurred after this time.
        opposite_position_side = "SHORT" if position_side == "LONG" else "LONG"
        pre_entry_opposite_quantity = next(
            (
                p.contracts for p in positions
                if p.symbol == symbol and p.side == opposite_position_side
            ),
            Decimal("0"),
        )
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
            record = ledger.register_submission(prepared)
            stop_loss = str(sized["stop_loss"])
            take_profit = str(sized["take_profit"])
            trigger_by = "MARK_PRICE"
            close_side = "SELL" if position_side == "LONG" else "BUY"
            _save_meta(
                path, cid, position_side, stop_loss, trigger_by,
                close_side, take_profit, trigger_by,
                pre_entry_position_contracts="0",
                pre_entry_opposite_position_contracts=str(pre_entry_opposite_quantity),
                pre_entry_snapshot_at=pre_entry_snapshot_at,
                initial_net_risk_estimate_usdt=str(sized["estimated_net_loss_usdt"]),
                initial_order_quantity=prepared.quantity,
                symbol=prepared.symbol,
                strategy_event_id=str(signal.get("strategy_event_id") or "") or None,
                strategy_id=str(signal.get("strategy_id") or "") or None,
                strategy_version=str(signal.get("strategy_version") or "") or None,
                market_regime=str(signal.get("market_regime") or "") or None,
                setup_score=str(signal.get("setup_score")) if signal.get("setup_score") is not None else None,
            )
            body = {
                "category": "USDT", "symbol": prepared.symbol, "side": prepared.side,
                "positionSide": position_side, "type": prepared.order_type,
                "newClientOrderId": cid, "quantity": prepared.quantity,
                "takeProfit": take_profit, "tpTriggerBy": trigger_by,
                "tpOrderType": "MARKET",
                "stopLoss": stop_loss, "slTriggerBy": trigger_by,
                "slOrderType": "MARKET",
            }
            if prepared.price is not None:
                body["price"] = prepared.price
                body["timeInForce"] = intent["timeInForce"]
            try:
                submitted = await client.create_order(body)
                data = _order_data(submitted)
                _mark_strategy_entry_submitted(path, cid)
            except ToobitV2OrderError as submit_exc:
                # Toobit -1131 is an explicit business rejection, not an
                # ambiguous transport result: persist terminal REJECTED.
                if _is_definitive_insufficient_margin_rejection(submit_exc):
                    ledger.apply_exchange_update(
                        cid, status="REJECTED", executed_quantity="0"
                    )
                    raise HTTPException(
                        status_code=409,
                        detail="exchange_rejected_order:insufficient_available_margin",
                    ) from submit_exc
                # Any other failed write may have reached the exchange. Persist
                # UNKNOWN and perform read-only reconciliation; never retry.
                ledger.mark_unknown(cid)
                try:
                    data = _order_data(await client.get_order(symbol=symbol, orig_client_order_id=cid))
                except ToobitV2OrderError as lookup_exc:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "submission_state_unknown; "
                            f"submit={str(submit_exc)[:120]}; "
                            f"lookup={str(lookup_exc)[:180]}; "
                            "do_not_resubmit"
                        ),
                    ) from lookup_exc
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
                "stop_loss": stop_loss,
                "take_profit": take_profit,
                "protection_trigger_by": trigger_by,
                "protection_execution": "MARKET",
                "protected": False,
            })
            executed_quantity = Decimal(str(result.get("executed_quantity", "0")))
            if executed_quantity <= 0:
                result["protection_status"] = "WAITING_FOR_ENTRY_FILL"
            else:
                # The attached orders are created by Toobit from the entry request.
                # Verify both are effective on the exchange; never infer protection
                # from an accepted entry response alone and never resubmit the entry.
                protection_error = "effective_attached_protection_not_yet_visible"
                for attempt in range(4):
                    try:
                        position_payload = await client.get_positions(
                            symbol=symbol, side=position_side,
                        )
                        available_quantity = verify_position_available_for_full_protection(
                            position_payload, symbol=symbol,
                            position_side=position_side, quantity=executed_quantity,
                        )
                        algo_payload = await client.list_open_algo_orders(symbol=symbol)
                        stop_verified = verify_effective_stop_loss(
                            algo_payload, symbol=symbol,
                            position_side=position_side, close_side=close_side,
                            quantity=executed_quantity, stop_price=stop_loss,
                            trigger_by=trigger_by,
                            available_quantity=available_quantity,
                        )
                        tp_verified = verify_effective_take_profit(
                            algo_payload, symbol=symbol,
                            position_side=position_side, close_side=close_side,
                            quantity=executed_quantity, take_profit_price=take_profit,
                            trigger_by=trigger_by,
                            available_quantity=available_quantity,
                        )
                        result["protection_status"] = "VERIFIED"
                        result["protected"] = True
                        result["stop_loss_order_id"] = stop_verified["order_id"]
                        result["take_profit_order_id"] = tp_verified["order_id"]
                        result["protected_quantity"] = str(executed_quantity)
                        _save_verified_protection_ids(
                            path, cid, stop=stop_verified,
                            take_profit=tp_verified,
                            protected_quantity=executed_quantity,
                        )
                        fill_price = Decimal(str(result.get("average_price", "0")))
                        multiplier = Decimal(str(sized["contract_multiplier"]))
                        underlying_filled = executed_quantity * multiplier
                        if fill_price <= 0:
                            result["entry_quality_status"] = "FILL_PRICE_UNAVAILABLE"
                            response.status_code = 202
                        else:
                            if position_side == "LONG":
                                geometry_ok = Decimal(stop_loss) < fill_price < Decimal(take_profit)
                            else:
                                geometry_ok = Decimal(take_profit) < fill_price < Decimal(stop_loss)
                            try:
                                actual_economics = _actual_fill_net_economics(
                                    position_side=position_side,
                                    fill_price=fill_price,
                                    stop_price=Decimal(stop_loss),
                                    target_price=Decimal(take_profit),
                                    underlying_quantity=underlying_filled,
                                    open_fee_rate=Decimal(str(sized["open_taker_fee_rate"])),
                                    close_fee_rate=Decimal(str(sized["close_taker_fee_rate"])),
                                    slippage_rate_each_side=Decimal(str(sized["estimated_slippage_rate_each_side"])),
                                    funding_rate=Decimal(str(sized["funding_rate"])),
                                    funding_periods=int(sized["funding_periods_assumed"]),
                                )
                            except (KeyError, TypeError, ValueError, ArithmeticError):
                                actual_economics = None
                            actual_net_rr = (
                                actual_economics["net_reward_risk_ratio"]
                                if actual_economics is not None else Decimal("0")
                            )
                            result["actual_fill_price"] = str(fill_price)
                            result["actual_net_reward_risk_ratio"] = format(actual_net_rr, "f")
                            if actual_economics is not None:
                                result["actual_estimated_funding_cost_usdt"] = format(
                                    actual_economics["funding_cost_usdt"], "f"
                                )
                                result["actual_estimated_net_reward_usdt"] = format(
                                    actual_economics["net_reward_usdt"], "f"
                                )
                                result["actual_estimated_net_loss_usdt"] = format(
                                    actual_economics["net_loss_usdt"], "f"
                                )
                            if (
                                not geometry_ok or actual_economics is None
                                or actual_economics["net_reward_usdt"] <= 0
                                or actual_net_rr < MIN_NET_REWARD_RISK_RATIO
                            ):
                                result["entry_quality_status"] = "DEGRADED_AFTER_ACTUAL_FILL_COSTS"
                                response.status_code = 202
                            else:
                                result["entry_quality_status"] = "PASSED_AT_ACTUAL_FILL"
                        break
                    except (ProtectionVerificationError, ToobitV2OrderError) as exc:
                        protection_error = str(exc)[:120]
                        if attempt < 3:
                            await asyncio.sleep(0.25)
                else:
                    # Attached TP/SL can be accepted with the entry but become
                    # visible asynchronously. Make one exact-position fallback
                    # attempt using the already-persisted strategy prices; never
                    # submit a second entry order and never overwrite a verified leg.
                    try:
                        stop_verified, tp_verified = await _ensure_saved_position_protection(
                            client, symbol=symbol, position_side=position_side,
                            quantity=executed_quantity, stop_loss=stop_loss,
                            take_profit=take_profit, trigger_by=trigger_by,
                        )
                        _save_verified_protection_ids(
                            path, cid, stop=stop_verified,
                            take_profit=tp_verified,
                            protected_quantity=executed_quantity,
                        )
                        result.update({
                            "protection_status": "VERIFIED",
                            "protected": True,
                            "stop_loss_order_id": stop_verified["order_id"],
                            "take_profit_order_id": tp_verified["order_id"],
                            "protected_quantity": str(executed_quantity),
                            "protection_repaired_after_entry": True,
                        })
                    except (ProtectionVerificationError, ToobitV2OrderError, HTTPException, ValueError) as repair_exc:
                        result["protection_status"] = "PENDING_EXCHANGE_CONFIRMATION"
                        result["protection_error"] = str(getattr(repair_exc, "detail", None) or str(repair_exc))[:140]
                        result["protected_quantity"] = "0"
                        response.status_code = 202
            response.headers["Cache-Control"] = "no-store"
            return result
        except HTTPException:
            raise
        except (ValueError, ToobitV2OrderError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)[:160]) from exc
        finally:
            await client.aclose()


@router.post("/api/private/toobit/order/{client_order_id}/sync-protection")
async def sync_toobit_live_order_protection(
    client_order_id: str,
    response: Response,
    confirm: bool = Query(False),
    authorization: str | None = Header(default=None),
):
    """Explicitly resize the saved fixed TP/SL orders for a uniquely matched live position."""
    _authorize(authorization)
    if confirm is not True:
        raise HTTPException(status_code=400, detail="explicit_protection_sync_confirmation_required")
    key, secret = _credentials()
    path = _db_path()
    ledger = SQLiteOrderLedger(path)
    record = ledger.get(client_order_id)
    client = ToobitV2OrderClient(key, secret, mutations_enabled=True)
    leg_status: dict[str, str] = {
        "STOP_LOSS": "NOT_STARTED",
        "TAKE_PROFIT": "NOT_STARTED",
    }
    try:
        async with _SUBMIT_LOCK:
            result = await _reconcile(
                client, ledger, path, client_order_id, record.intent.symbol
            )
            quantity = Decimal(str(result.get("executed_quantity", "0")))
            if not quantity.is_finite() or quantity <= 0:
                raise ProtectionVerificationError("entry_has_no_confirmed_fill")
            meta = _get_meta(path, client_order_id)
            try:
                previously_protected = Decimal(meta["protected_quantity"])
            except (InvalidOperation, KeyError, TypeError, ValueError):
                raise ProtectionVerificationError("previous_protected_quantity_invalid") from None
            if (
                not previously_protected.is_finite()
                or previously_protected <= 0
                or quantity <= previously_protected
            ):
                raise ProtectionVerificationError("no_confirmed_entry_quantity_increase")
            if not all(meta.get(key) for key in (
                "stop_loss_order_id", "stop_loss_client_order_id",
                "take_profit_order_id", "take_profit_client_order_id",
            )):
                raise ProtectionVerificationError("saved_protection_identity_missing")
            position_payload = await client.get_positions(
                symbol=record.intent.symbol, side=meta["position_side"],
            )
            available = verify_position_available_for_full_protection(
                position_payload,
                symbol=record.intent.symbol,
                position_side=meta["position_side"],
                quantity=quantity,
            )
            algo_payload = await client.list_open_algo_orders(
                symbol=record.intent.symbol,
            )
            leg_status["STOP_LOSS"] = "CHECKING_OR_AMENDING"
            stop_verified, algo_payload = await _sync_one_fixed_protection_leg(
                client, path=path, client_order_id=client_order_id,
                symbol=record.intent.symbol, meta=meta, quantity=quantity,
                available_quantity=available, algo_payload=algo_payload,
                leg="STOP_LOSS",
            )
            leg_status["STOP_LOSS"] = "VERIFIED"
            leg_status["TAKE_PROFIT"] = "CHECKING_OR_AMENDING"
            tp_verified, algo_payload = await _sync_one_fixed_protection_leg(
                client, path=path, client_order_id=client_order_id,
                symbol=record.intent.symbol, meta=meta, quantity=quantity,
                available_quantity=available, algo_payload=algo_payload,
                leg="TAKE_PROFIT",
            )
            leg_status["TAKE_PROFIT"] = "VERIFIED"
            _save_verified_protection_ids(
                path, client_order_id, stop=stop_verified,
                take_profit=tp_verified, protected_quantity=quantity,
            )
            response.headers["Cache-Control"] = "no-store"
            return {
                "client_order_id": client_order_id,
                "symbol": record.intent.symbol,
                "protection_status": "VERIFIED",
                "protected": True,
                "protected_quantity": str(quantity),
                "stop_loss_order_id": stop_verified["order_id"],
                "take_profit_order_id": tp_verified["order_id"],
                "legs": leg_status,
                "live_mutations_enabled": True,
            }
    except (ProtectionVerificationError, ToobitV2OrderError, HTTPException) as exc:
        detail = str(exc.detail) if isinstance(exc, HTTPException) else str(exc)
        response.status_code = 202
        response.headers["Cache-Control"] = "no-store"
        return {
            "client_order_id": client_order_id,
            "symbol": record.intent.symbol,
            "protection_status": "PARTIAL_OR_PENDING_REQUIRES_ATTENTION",
            "protected": False,
            "protected_quantity": _get_meta(path, client_order_id).get("protected_quantity", "0"),
            "legs": leg_status,
            "protection_error": detail[:180],
            "do_not_repeat_if_exchange_outcome_is_ambiguous": True,
        }
    finally:
        await client.aclose()


@router.get("/api/private/toobit/order/{client_order_id}")
async def reconcile_toobit_live_order(
    client_order_id: str,
    response: Response,
    authorization: str | None = Header(default=None),
):
    """Reconcile entry fills and re-verify full-position TP/SL without mutations."""
    _authorize(authorization)
    key, secret = _credentials()
    path = _db_path()
    ledger = SQLiteOrderLedger(path)
    record = ledger.get(client_order_id)
    client = ToobitV2OrderClient(key, secret)
    try:
        result = await _reconcile(client, ledger, path, client_order_id, record.intent.symbol)
        executed_quantity = Decimal(str(result.get("executed_quantity", "0")))
        if executed_quantity <= 0:
            result["protection_status"] = "WAITING_FOR_ENTRY_FILL"
            result["protected"] = False
        else:
            protection_error = "effective_attached_protection_not_yet_visible"
            try:
                meta = _get_meta(path, client_order_id)
                for attempt in range(4):
                    try:
                        position_payload = await client.get_positions(
                            symbol=record.intent.symbol,
                            side=meta["position_side"],
                        )
                        available_quantity = verify_position_available_for_full_protection(
                            position_payload,
                            symbol=record.intent.symbol,
                            position_side=meta["position_side"],
                            quantity=executed_quantity,
                        )
                        algo_payload = await client.list_open_algo_orders(
                            symbol=record.intent.symbol
                        )
                        stop_verified = verify_effective_stop_loss(
                            algo_payload,
                            symbol=record.intent.symbol,
                            position_side=meta["position_side"],
                            close_side=meta["close_side"],
                            quantity=executed_quantity,
                            stop_price=meta["stop_price"],
                            trigger_by=meta["trigger_by"],
                            available_quantity=available_quantity,
                        )
                        tp_verified = verify_effective_take_profit(
                            algo_payload,
                            symbol=record.intent.symbol,
                            position_side=meta["position_side"],
                            close_side=meta["close_side"],
                            quantity=executed_quantity,
                            take_profit_price=meta["take_profit_price"],
                            trigger_by=meta["tp_trigger_by"],
                            available_quantity=available_quantity,
                        )
                        _save_verified_protection_ids(
                            path, client_order_id, stop=stop_verified,
                            take_profit=tp_verified,
                            protected_quantity=executed_quantity,
                        )
                        result.update({
                            "protection_status": "VERIFIED",
                            "protected": True,
                            "protected_quantity": str(executed_quantity),
                            "stop_loss_order_id": stop_verified["order_id"],
                            "take_profit_order_id": tp_verified["order_id"],
                        })
                        break
                    except (ProtectionVerificationError, ToobitV2OrderError) as exc:
                        protection_error = str(exc)[:120]
                        if attempt < 3:
                            await asyncio.sleep(0.25)
                else:
                    result.update({
                        "protection_status": "PENDING_EXCHANGE_CONFIRMATION",
                        "protected": False,
                        "protected_quantity": "0",
                        "protection_error": protection_error,
                    })
                    response.status_code = 202
            except HTTPException as exc:
                result.update({
                    "protection_status": "PENDING_EXCHANGE_CONFIRMATION",
                    "protected": False,
                    "protected_quantity": "0",
                    "protection_error": str(exc.detail)[:120],
                })
                response.status_code = 202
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
