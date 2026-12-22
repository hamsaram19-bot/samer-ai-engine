"""Apply fresh ATR-based TP/SL to uncovered live Toobit positions only."""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import time
import uuid
from pathlib import Path

from datetime import datetime, timezone
from decimal import Decimal, ROUND_FLOOR, ROUND_CEILING
from typing import Any

import httpx
from fastapi import APIRouter, Header, HTTPException, Query, Response

from app.toobit_live_adapter import (
    BASE_URL, _SUBMIT_LOCK, _authorize, _contract_filters, get_live_open_positions_readonly,
)
from app.toobit_tpsl_lifecycle import (
    ProtectionVerificationError, verify_effective_stop_loss, verify_effective_take_profit,
)
from app.toobit_v2_order_client import ToobitV2OrderClient, ToobitV2OrderError

router = APIRouter()
logger = logging.getLogger("samer.toobit.protection")


def protection_audit_worker_enabled() -> bool:
    return os.getenv("SAMER_TOOBIT_PROTECTION_AUDIT_ENABLED", "false").strip().lower() in {"1", "true", "yes"}


async def protection_audit_background_worker() -> None:
    """Periodic read-only exchange audit; never submits or amends orders."""
    startup_state = (
        "TOOBIT_PROTECTION_AUDIT_WORKER_STARTED "
        f"enabled={protection_audit_worker_enabled()} "
        f"internal_auth_configured={bool(os.getenv('SAMER_INTERNAL_API_TOKEN', '').strip())}"
    )
    print(startup_state, flush=True)
    logger.info("%s", startup_state)
    while True:
        if not protection_audit_worker_enabled():
            await asyncio.sleep(60)
            continue
        token = os.getenv("SAMER_INTERNAL_API_TOKEN", "").strip()
        if not token:
            logger.error("Read-only Toobit protection audit skipped: internal authorization is not configured")
            await asyncio.sleep(60)
            continue
        try:
            result = await audit_live_position_protection(authorization=f"Bearer {token}")
            counts: dict[str, int] = {}
            for item in result.get("results", []):
                status = str(item.get("status", "UNKNOWN"))
                counts[status] = counts.get(status, 0) + 1
            audit_summary = (
                "TOOBIT_PROTECTION_AUDIT_WORKER "
                f"positions={result.get('positions')} "
                f"fully_protected={result.get('fully_protected')} "
                f"needs_attention={result.get('needs_attention')} "
                f"status_counts={counts} "
                f"intent_state_counts={result.get('intent_state_counts')}"
            )
            print(audit_summary, flush=True)
            logger.info("%s", audit_summary)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Read-only Toobit protection audit failed error=%s", type(exc).__name__)
        await asyncio.sleep(60)


_APPROVED_PROTECTION_REPAIR_TARGETS = frozenset({
    ("BTC-SWAP-USDT", "SHORT"),
    ("ASR-SWAP-USDT", "SHORT"),
    ("AKT-SWAP-USDT", "LONG"),
    ("AT-SWAP-USDT", "SHORT"),
    ("CRCL-SWAP-USDT", "SHORT"),
    ("G-SWAP-USDT", "SHORT"),
    ("BEAMX-SWAP-USDT", "SHORT"),
    ("ETH-SWAP-USDT", "SHORT"),
    ("FOGO-SWAP-USDT", "SHORT"),
    ("GTC-SWAP-USDT", "SHORT"),
    ("NXPC-SWAP-USDT", "SHORT"),
    ("PEOPLE-SWAP-USDT", "SHORT"),
    ("AVAAI-SWAP-USDT", "SHORT"),
    ("ATOM-SWAP-USDT", "SHORT"),
    ("ACU-SWAP-USDT", "SHORT"),
    ("EIGEN-SWAP-USDT", "SHORT"),
    ("IO-SWAP-USDT", "SHORT"),
    ("DYDX-SWAP-USDT", "SHORT"),
    ("AERO-SWAP-USDT", "SHORT"),
    ("ARKM-SWAP-USDT", "SHORT"),
    ("BABY-SWAP-USDT", "SHORT"),
    ("CETUS-SWAP-USDT", "SHORT"),
    ("1000SATS-SWAP-USDT", "SHORT"),
    ("AEVO-SWAP-USDT", "SHORT"),
    ("BANANA-SWAP-USDT", "LONG"),
    ("AIXBT-SWAP-USDT", "SHORT"),
    ("ARPA-SWAP-USDT", "SHORT"),
    ("BIO-SWAP-USDT", "SHORT"),
})


def approved_protection_repair_targets(positions: Any) -> tuple[tuple[str, str], ...] | None:
    """Return unique currently-open members of the fixed repair allowlist.

    None means the snapshot is ambiguous and the worker must fail closed;
    an empty tuple means there is nothing in the allowlist to repair.
    """
    if not isinstance(positions, (list, tuple)):
        return None
    counts: dict[tuple[str, str], int] = {}
    for position in positions:
        symbol = str(getattr(position, "symbol", "") or "").strip().upper()
        side = str(getattr(position, "side", "") or "").strip().upper()
        target = (symbol, side)
        if target in _APPROVED_PROTECTION_REPAIR_TARGETS:
            counts[target] = counts.get(target, 0) + 1
    if any(count != 1 for count in counts.values()):
        return None
    return tuple(sorted(counts))


def protection_repair_worker_enabled() -> bool:
    return os.getenv("SAMER_TOOBIT_PROTECTION_REPAIR_ENABLED", "").strip().lower() in {"1", "true", "yes"}


def _is_duplicate_protection_repair_cycle(exc: BaseException) -> bool:
    """A competing replica holding the durable lease is an expected no-op."""
    return (
        isinstance(exc, HTTPException)
        and exc.status_code == 409
        and exc.detail == "protection_repair_already_running"
    )


async def protection_repair_background_worker() -> None:
    """Opt-in, fail-closed periodic TP/SL repair; disabled unless its dedicated flag is true."""
    startup_state = (
        "TOOBIT_PROTECTION_REPAIR_WORKER_STARTED "
        f"enabled={protection_repair_worker_enabled()} "
        f"internal_auth_configured={bool(os.getenv('SAMER_INTERNAL_API_TOKEN', '').strip())}"
    )
    print(startup_state, flush=True)
    logger.info("%s", startup_state)
    while True:
        if not protection_repair_worker_enabled():
            await asyncio.sleep(60)
            continue
        token = os.getenv("SAMER_INTERNAL_API_TOKEN", "").strip()
        if not token:
            logger.error("Automatic Toobit protection repair skipped: internal authorization is not configured")
            await asyncio.sleep(60)
            continue
        stage = "cycle_start"
        print("TOOBIT_PROTECTION_REPAIR_STAGE stage=cycle_start", flush=True)
        logger.info("Automatic Toobit protection repair cycle starting")
        try:
            stage = "read_only_target_preflight"
            current_positions = await get_live_open_positions_readonly()
            targets = approved_protection_repair_targets(current_positions)
            if targets is None:
                line = "TOOBIT_PROTECTION_REPAIR_RESULT skipped=1 reason=ambiguous_allowlisted_position_snapshot"
                print(line, flush=True)
                logger.warning("%s", line)
                await asyncio.sleep(60)
                continue
            if not targets:
                line = "TOOBIT_PROTECTION_REPAIR_RESULT processed=0 verified=0 skipped=0 reason=no_open_allowlisted_targets"
                print(line, flush=True)
                logger.info("%s", line)
                await asyncio.sleep(60)
                continue
            stage = "repair_function_entered"
            print(
                "TOOBIT_PROTECTION_REPAIR_STAGE stage=repair_function_entered "
                f"approved_targets={len(targets)}",
                flush=True,
            )
            result = await protect_uncovered_positions_from_atr(
                response=Response(),
                position_sides=",".join(f"{symbol}:{side}" for symbol, side in targets),
                confirm=True, authorization=f"Bearer {token}"
            )
            stage = "repair_function_returned"
            print("TOOBIT_PROTECTION_REPAIR_STAGE stage=repair_function_returned", flush=True)
            skip_reasons: dict[str, int] = {}
            for item in result.get("results", []):
                if str(item.get("status", "")).upper() == "SKIPPED":
                    reason = str(item.get("reason", "unknown"))[:120]
                    skip_reasons[reason] = skip_reasons.get(reason, 0) + 1
            repair_result_summary = (
                "TOOBIT_PROTECTION_REPAIR_RESULT "
                f"processed={result.get('processed')} "
                f"verified={result.get('verified')} "
                f"skipped={result.get('skipped')} "
                f"status_counts={result.get('status_counts')} "
                f"skip_reason_counts={skip_reasons}"
            )
            print(repair_result_summary, flush=True)
            logger.info("%s", repair_result_summary)
        except asyncio.CancelledError:
            raise
        except HTTPException as exc:
            # Multiple replicas may observe the same uncovered position. The
            # durable lease intentionally lets only one replica repair it;
            # another replica receiving this exact conflict is an expected
            # no-op, not a failed repair cycle.
            if _is_duplicate_protection_repair_cycle(exc):
                logger.info(
                    "TOOBIT_PROTECTION_REPAIR_RESULT skipped=1 reason=protection_repair_already_running"
                )
            else:
                print(f"TOOBIT_PROTECTION_REPAIR_STAGE stage=exception type={type(exc).__name__}", flush=True)
                logger.error(
                    "Automatic Toobit protection repair cycle failed error=%s status_code=%s detail=%s",
                    type(exc).__name__, exc.status_code, str(exc.detail)[:160],
                )
        except Exception as exc:
            print(f"TOOBIT_PROTECTION_REPAIR_STAGE stage=exception type={type(exc).__name__}", flush=True)
            logger.error("Automatic Toobit protection repair cycle failed error=%s detail=%s", type(exc).__name__, str(exc)[:160])
        await asyncio.sleep(60)



_PROTECTION_LEASE_NAME = "toobit_atr_protection_repair"
_PROTECTION_LEASE_SECONDS = 900


def _protection_db_connect() -> sqlite3.Connection:
    raw_path = os.getenv("SAMER_SQLITE_PATH", "/data/samer.db").strip()
    if not raw_path or raw_path == ":memory:":
        raise RuntimeError("persistent_protection_state_unavailable")
    path = Path(raw_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), timeout=10, isolation_level=None)
    db.execute("PRAGMA busy_timeout=10000")
    db.execute("""CREATE TABLE IF NOT EXISTS samer_protection_leases (
        lease_name TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at REAL NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS samer_protection_intents (
        intent_key TEXT PRIMARY KEY, state TEXT NOT NULL, created_at REAL NOT NULL,
        updated_at REAL NOT NULL, detail TEXT
    )""")
    return db


def _acquire_protection_lease(owner: str) -> bool:
    db = _protection_db_connect()
    now = time.time()
    try:
        db.execute("BEGIN IMMEDIATE")
        cursor = db.execute(
            """INSERT INTO samer_protection_leases(lease_name, owner, expires_at)
               VALUES(?, ?, ?)
               ON CONFLICT(lease_name) DO UPDATE SET owner=excluded.owner, expires_at=excluded.expires_at
               WHERE samer_protection_leases.expires_at <= ?""",
            (_PROTECTION_LEASE_NAME, owner, now + _PROTECTION_LEASE_SECONDS, now),
        )
        acquired = cursor.rowcount == 1
        db.execute("COMMIT")
        return acquired
    except Exception:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
    finally:
        db.close()


def _renew_protection_lease(owner: str) -> bool:
    db = _protection_db_connect()
    try:
        with db:
            cursor = db.execute(
                "UPDATE samer_protection_leases SET expires_at=? WHERE lease_name=? AND owner=?",
                (time.time() + _PROTECTION_LEASE_SECONDS, _PROTECTION_LEASE_NAME, owner),
            )
            return cursor.rowcount == 1
    finally:
        db.close()


def _release_protection_lease(owner: str) -> None:
    db = _protection_db_connect()
    try:
        with db:
            db.execute("DELETE FROM samer_protection_leases WHERE lease_name=? AND owner=?",
                       (_PROTECTION_LEASE_NAME, owner))
    finally:
        db.close()


def _begin_protection_intent(intent_key: str) -> bool:
    db = _protection_db_connect()
    now = time.time()
    # Unknown/in-flight outcomes remain fenced. A previously VERIFIED or
    # SUPERSEDED key (same symbol/side/size reopened) may be claimed only after the caller's fresh exchange snapshot proved a leg
    # is currently missing; the caller invokes this function only after that check.
    position_prefix = intent_key.rsplit("|", 1)[0] + "|"
    try:
        with db:
            unresolved = db.execute(
                """SELECT 1 FROM samer_protection_intents
                   WHERE substr(intent_key, 1, ?) = ?
                     AND state IN ('SUBMITTING', 'AMBIGUOUS')
                   LIMIT 1""",
                (len(position_prefix), position_prefix),
            ).fetchone()
            if unresolved:
                return False
            cursor = db.execute(
                """UPDATE samer_protection_intents
                   SET state='SUBMITTING', updated_at=?, detail=NULL
                   WHERE intent_key=? AND state IN ('VERIFIED', 'SUPERSEDED')""",
                (now, intent_key),
            )
            if cursor.rowcount == 1:
                return True
            cursor = db.execute(
                """INSERT OR IGNORE INTO samer_protection_intents
                   (intent_key, state, created_at, updated_at, detail)
                   VALUES(?, 'SUBMITTING', ?, ?, NULL)""",
                (intent_key, now, now),
            )
            return cursor.rowcount == 1
    finally:
        db.close()


def _finish_protection_intent(intent_key: str, state: str, detail: str | None = None) -> None:
    if state not in {"VERIFIED", "AMBIGUOUS"}:
        raise ValueError("invalid_protection_intent_state")
    db = _protection_db_connect()
    try:
        with db:
            db.execute(
                "UPDATE samer_protection_intents SET state=?, updated_at=?, detail=? WHERE intent_key=? AND state='SUBMITTING'",
                (state, time.time(), (detail or "")[:160] or None, intent_key),
            )
    finally:
        db.close()



def _reconcile_ambiguous_protection_intents(verified_position_keys: list[str]) -> int:
    """Resolve only exact AMBIGUOUS intents whose full TP/SL coverage was just exchange-verified."""
    keys = sorted({str(key).strip() for key in verified_position_keys if str(key).strip()})
    if not keys:
        return 0
    db = _protection_db_connect()
    try:
        placeholders = ",".join("?" for _ in keys)
        with db:
            cursor = db.execute(
                f"""UPDATE samer_protection_intents
                    SET state='VERIFIED', updated_at=?,
                        detail='both_legs_verified_by_readonly_exchange_audit'
                    WHERE state='AMBIGUOUS' AND intent_key IN ({placeholders})""",
                (time.time(), *keys),
            )
            return int(cursor.rowcount)
    finally:
        db.close()


def _read_ambiguous_protection_intent_keys() -> list[str]:
    """Read unresolved intent keys without creating or mutating the persistent database."""
    raw_path = os.getenv("SAMER_SQLITE_PATH", "/data/samer.db").strip()
    if not raw_path or raw_path == ":memory:":
        return []
    path = Path(raw_path)
    if not path.is_file():
        return []
    db = None
    try:
        db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
        rows = db.execute(
            "SELECT intent_key FROM samer_protection_intents WHERE state='AMBIGUOUS' ORDER BY updated_at"
        ).fetchall()
        return [str(row[0]) for row in rows if row and row[0]]
    except (sqlite3.Error, OSError, ValueError):
        return []
    finally:
        if db is not None:
            db.close()


def _supersede_closed_ambiguous_protection_intents(intent_keys: list[str]) -> int:
    """Resolve only exact ambiguous intents proven to have no position or active TP/SL on exchange."""
    keys = sorted({str(key).strip() for key in intent_keys if str(key).strip()})
    if not keys:
        return 0
    db = _protection_db_connect()
    try:
        placeholders = ",".join("?" for _ in keys)
        with db:
            cursor = db.execute(
                f"""UPDATE samer_protection_intents
                    SET state='SUPERSEDED', updated_at=?,
                        detail='exchange_verified_position_absent_no_active_protection'
                    WHERE state='AMBIGUOUS' AND intent_key IN ({placeholders})""",
                (time.time(), *keys),
            )
            return int(cursor.rowcount)
    finally:
        db.close()


def _read_protection_intent_state_counts() -> dict[str, Any]:
    """Read durable repair intent counts without creating or mutating the SQLite database."""
    raw_path = os.getenv("SAMER_SQLITE_PATH", "/data/samer.db").strip()
    if not raw_path or raw_path == ":memory:":
        return {"status": "UNAVAILABLE", "reason": "persistent_database_path_not_configured"}
    path = Path(raw_path)
    if not path.is_file():
        return {"status": "UNAVAILABLE", "reason": "persistent_database_file_missing"}
    db = None
    try:
        db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='samer_protection_intents'"
        ).fetchone()
        if not exists:
            return {"status": "UNAVAILABLE", "reason": "intent_table_missing"}
        rows = db.execute(
            "SELECT state, COUNT(*) FROM samer_protection_intents GROUP BY state"
        ).fetchall()
        counts = {str(state): int(count) for state, count in rows}
        return {
            "status": "READ_ONLY_OK",
            "SUBMITTING": counts.get("SUBMITTING", 0),
            "AMBIGUOUS": counts.get("AMBIGUOUS", 0),
            "VERIFIED": counts.get("VERIFIED", 0),
            "other": sum(count for state, count in counts.items()
                         if state not in {"SUBMITTING", "AMBIGUOUS", "VERIFIED"}),
        }
    except (sqlite3.Error, OSError, ValueError):
        return {"status": "UNAVAILABLE", "reason": "readonly_intent_query_failed"}
    finally:
        if db is not None:
            db.close()


def _trigger_by(row: dict[str, Any]) -> str:
    """Read an algo trigger type, applying Toobit documented default."""
    return str(row.get("triggerBy") or "CONTRACT_PRICE").upper()


def _supported_trigger_by(row: dict[str, Any]) -> bool:
    return _trigger_by(row) in {"MARK_PRICE", "CONTRACT_PRICE"}


def _d(value: Any) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("non_finite_market_value")
    return result


def _floor_tick(value: Decimal, tick: Decimal) -> Decimal:
    return (value / tick).to_integral_value(rounding=ROUND_FLOOR) * tick


def _ceil_tick(value: Decimal, tick: Decimal) -> Decimal:
    return (value / tick).to_integral_value(rounding=ROUND_CEILING) * tick


def _covers_full_position_protection(
    row: dict[str, Any], *, quantity: Any, available_quantity: Any
) -> bool:
    """Only count TP/SL as full coverage when the whole position is closable."""
    try:
        expected = _d(quantity)
        available = _d(available_quantity)
        configured = _d(row.get("origQty"))
        return available == expected and configured in {Decimal("0"), expected}
    except (ValueError, ArithmeticError, TypeError):
        return False


def _protection_audit_detail(
    *, sl: list[dict[str, Any]], tp: list[dict[str, Any]],
    sl_full: list[dict[str, Any]], tp_full: list[dict[str, Any]],
    quantity: Any, available_quantity: Any,
) -> str:
    """Return a precise read-only coverage classification without changing orders."""
    expected = _d(quantity)
    available = _d(available_quantity)
    if available != expected:
        return "POSITION_NOT_FULLY_AVAILABLE"
    if len(sl) > 1 or len(tp) > 1:
        return "AMBIGUOUS_DUPLICATE_PROTECTION"
    if len(sl_full) == 1 and len(tp_full) == 1:
        return "FULLY_PROTECTED"
    if not sl_full and not tp_full:
        if sl or tp:
            return "PARTIAL_OR_INVALID_QUANTITY"
        return "BOTH_MISSING"
    if not sl_full:
        return "MISSING_STOP_LOSS"
    return "MISSING_TAKE_PROFIT"


async def _atr_15m(symbol: str) -> Decimal:
    now = int(datetime.now(timezone.utc).timestamp() * 1000)
    params = {"symbol": symbol, "interval": "15m", "from": now - 60 * 15 * 1000 * 60, "to": now, "limit": 60}
    try:
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=httpx.Timeout(12.0, connect=5.0), follow_redirects=False) as http:
            response = await http.get("/quote/v1/markPrice/klines", params=params)
            response.raise_for_status()
            payload = response.json()
    except (httpx.RequestError, httpx.HTTPStatusError, ValueError) as exc:
        raise ValueError("fresh_15m_candles_unavailable") from exc
    rows = payload.get("data") if isinstance(payload, dict) else payload
    if isinstance(rows, dict):
        rows = rows.get("list") or rows.get("rows") or rows.get("klines")
    if not isinstance(rows, list) or len(rows) < 16:
        raise ValueError("insufficient_15m_candles")
    candles: list[tuple[Decimal, Decimal, Decimal]] = []
    for row in rows:
        try:
            if isinstance(row, dict):
                high = _d(row.get("high", row.get("h")))
                low = _d(row.get("low", row.get("l")))
                close = _d(row.get("close", row.get("c")))
            elif isinstance(row, (list, tuple)) and len(row) >= 5:
                high, low, close = _d(row[2]), _d(row[3]), _d(row[4])
            else:
                raise ValueError("invalid_candle_shape")
            if low <= 0 or high < low or close <= 0:
                raise ValueError("invalid_candle_ohlc")
            candles.append((high, low, close))
        except (ValueError, TypeError, ArithmeticError, KeyError):
            raise ValueError("invalid_15m_candle_data") from None
    true_ranges = []
    for i in range(1, len(candles)):
        high, low, _ = candles[i]
        previous_close = candles[i - 1][2]
        true_ranges.append(max(high - low, abs(high - previous_close), abs(low - previous_close)))
    if len(true_ranges) < 14:
        raise ValueError("insufficient_atr_samples")
    atr = sum(true_ranges[-14:], Decimal("0")) / Decimal("14")
    if atr <= 0:
        raise ValueError("non_positive_atr")
    return atr


@router.post("/api/private/toobit/protect-uncovered-from-atr")
async def protect_uncovered_positions_from_atr(
    response: Response,
    symbols: str = "",
    position_sides: str = "",
    confirm: bool = Query(False),
    authorization: str | None = Header(default=None),
):
    """Add only missing TP/SL legs; preserve and verify any existing active leg."""
    print("TOOBIT_PROTECTION_REPAIR_FUNCTION stage=entered", flush=True)
    _authorize(authorization)
    if confirm is not True:
        raise HTTPException(status_code=400, detail="explicit_protection_confirmation_required")
    requested_symbols = [item.strip().upper() for item in symbols.split(",") if item.strip()]
    requested_position_sides = [item.strip().upper() for item in position_sides.split(",") if item.strip()]
    if requested_position_sides:
        parsed_targets = []
        for item in requested_position_sides:
            parts = item.rsplit(":", 1)
            if len(parts) != 2 or parts[1] not in {"LONG", "SHORT"}:
                raise HTTPException(status_code=400, detail="invalid_protection_position_side_allowlist")
            symbol = parts[0]
            if not symbol.replace("-", "").isalnum() or len(symbol) > 80:
                raise HTTPException(status_code=400, detail="invalid_protection_position_side_allowlist")
            parsed_targets.append((symbol, parts[1]))
        if len(parsed_targets) > 15 or len(set(parsed_targets)) != len(parsed_targets) or requested_symbols:
            raise HTTPException(status_code=400, detail="invalid_protection_position_side_allowlist")
        target_position_sides = set(parsed_targets)
        approved_position_sides = _APPROVED_PROTECTION_REPAIR_TARGETS
        if not target_position_sides or not target_position_sides.issubset(approved_position_sides):
            raise HTTPException(status_code=400, detail="protection_position_side_targets_not_approved")
        target_symbols = {symbol for symbol, _ in target_position_sides}
    else:
        if (
            not requested_symbols
            or len(requested_symbols) > 15
            or len(set(requested_symbols)) != len(requested_symbols)
            or any(not item.replace("-", "").isalnum() or len(item) > 80 for item in requested_symbols)
        ):
            raise HTTPException(status_code=400, detail="invalid_protection_symbol_allowlist")
        target_symbols = set(requested_symbols)
        target_position_sides = None
    print("TOOBIT_PROTECTION_REPAIR_FUNCTION stage=before_initial_positions_read", flush=True)
    positions = await get_live_open_positions_readonly()
    print(f"TOOBIT_PROTECTION_REPAIR_FUNCTION stage=initial_positions_read count={len(positions)}", flush=True)
    key, secret = __import__("os").getenv("TOOBIT_LIVE_API_KEY", ""), __import__("os").getenv("TOOBIT_LIVE_API_SECRET", "")
    client = ToobitV2OrderClient(key, secret, mutations_enabled=True)
    results: list[dict[str, Any]] = []
    lease_owner = uuid.uuid4().hex
    try:
        try:
            lease_acquired = _acquire_protection_lease(lease_owner)
        except (OSError, sqlite3.Error, RuntimeError) as exc:
            raise HTTPException(status_code=503, detail="persistent_protection_state_unavailable") from exc
        if not lease_acquired:
            raise HTTPException(status_code=409, detail="protection_repair_already_running")
        print("TOOBIT_PROTECTION_REPAIR_FUNCTION stage=lease_acquired", flush=True)
        async with _SUBMIT_LOCK:
            print("TOOBIT_PROTECTION_REPAIR_FUNCTION stage=submit_lock_acquired", flush=True)
            # Refresh positions inside the mutation lock to avoid acting on a stale snapshot.
            positions = await get_live_open_positions_readonly()
            selected_positions = [
                p for p in positions
                if p.symbol.upper() in target_symbols
                and (target_position_sides is None or (p.symbol.upper(), p.side.upper()) in target_position_sides)
            ]
            if target_position_sides is not None:
                selected_pairs = [(p.symbol.upper(), p.side.upper()) for p in selected_positions]
                if set(selected_pairs) != target_position_sides or len(selected_pairs) != len(target_position_sides):
                    raise HTTPException(status_code=409, detail="target_positions_changed_or_not_unique")
            else:
                selected_symbols = [p.symbol.upper() for p in selected_positions]
                if set(selected_symbols) != target_symbols or len(selected_symbols) != len(target_symbols):
                    raise HTTPException(status_code=409, detail="target_positions_changed_or_not_unique")
            positions = selected_positions
            for position in positions:
                symbol, side = position.symbol, position.side
                # Read each symbol independently. An account-wide snapshot can be
                # truncated by exchange pagination and must never be used to infer
                # that another symbol has no active TP/SL.
                snapshot = await client.list_open_algo_orders_all(
                    symbol=symbol, page_size=20, max_pages=20
                )
                snapshot_rows = snapshot.get("data") if isinstance(snapshot, dict) else None
                print(
                    "TOOBIT_PROTECTION_REPAIR_FUNCTION stage=symbol_orders_snapshot_read "
                    f"symbol={symbol} rows={len(snapshot_rows) if isinstance(snapshot_rows, list) else -1}",
                    flush=True,
                )
                if not isinstance(snapshot_rows, list):
                    raise ToobitV2OrderError("unexpected_symbol_open_algo_orders_snapshot")
                intent_key = None
                if not _renew_protection_lease(lease_owner):
                    raise HTTPException(status_code=409, detail="protection_repair_lease_lost")
                result = {"symbol": symbol, "side": side}
                if position.contracts <= 0 or position.available_contracts != position.contracts:
                    results.append({**result, "status": "SKIPPED", "reason": "position_not_fully_available"})
                    continue
                try:
                    rows = [row for row in snapshot_rows if isinstance(row, dict) and str(row.get("symbol", "")).upper() == symbol.upper()]
                    before = {"code": 200, "data": rows}
                    active = [
                        row for row in rows if isinstance(row, dict)
                        and str(row.get("symbol", "")).upper() == symbol
                        and str(row.get("positionSide", "")).upper() == side
                        and str(row.get("status", "")).upper() == "ORDER_NEW"
                        and str(row.get("stopOrderType", "")).upper() in {"STOP_LOSS", "TAKE_PROFIT"}
                    ]
                    close_side = "SELL" if side == "LONG" else "BUY"
                    existing_sl = [r for r in active if str(r.get("stopOrderType", "")).upper() == "STOP_LOSS"]
                    existing_tp = [r for r in active if str(r.get("stopOrderType", "")).upper() == "TAKE_PROFIT"]
                    if len(existing_sl) > 1 or len(existing_tp) > 1:
                        results.append({**result, "status": "SKIPPED", "reason": "duplicate_existing_protection"})
                        continue

                    sl_price_existing = None
                    sl_trigger_existing = None
                    tp_price_existing = None
                    tp_trigger_existing = None
                    if existing_sl:
                        sl_price_existing = _d(existing_sl[0].get("stopPrice"))
                        sl_trigger_existing = _trigger_by(existing_sl[0])
                        if sl_trigger_existing not in {"MARK_PRICE", "CONTRACT_PRICE"}:
                            raise ValueError("existing_stop_loss_trigger_invalid")
                        verify_effective_stop_loss(
                            before, symbol=symbol, position_side=side, close_side=close_side,
                            quantity=position.contracts, stop_price=sl_price_existing,
                            trigger_by=sl_trigger_existing,
                            available_quantity=position.available_contracts,
                        )
                        if (side == "LONG" and sl_price_existing >= position.mark_price) or (
                            side == "SHORT" and sl_price_existing <= position.mark_price
                        ):
                            raise ValueError("existing_stop_loss_not_safe_vs_mark")
                    if existing_tp:
                        tp_price_existing = _d(existing_tp[0].get("stopPrice"))
                        tp_trigger_existing = _trigger_by(existing_tp[0])
                        if tp_trigger_existing not in {"MARK_PRICE", "CONTRACT_PRICE"}:
                            raise ValueError("existing_take_profit_trigger_invalid")
                        verify_effective_take_profit(
                            before, symbol=symbol, position_side=side, close_side=close_side,
                            quantity=position.contracts, take_profit_price=tp_price_existing,
                            trigger_by=tp_trigger_existing,
                            available_quantity=position.available_contracts,
                        )
                        if (side == "LONG" and tp_price_existing <= position.mark_price) or (
                            side == "SHORT" and tp_price_existing >= position.mark_price
                        ):
                            raise ValueError("existing_take_profit_not_safe_vs_mark")

                    if sl_price_existing is not None and tp_price_existing is not None:
                        results.append({
                            **result, "status": "ALREADY_VERIFIED",
                            "stop_loss": format(sl_price_existing, "f"),
                            "take_profit": format(tp_price_existing, "f"),
                        })
                        continue

                    atr = await _atr_15m(symbol)
                    filters = await _contract_filters(symbol)
                    tick = filters.tick_size
                    if tick <= 0:
                        raise ValueError("invalid_exchange_tick")
                    entry, mark = position.average_price, position.mark_price
                    # Anchor newly calculated protection to the current mark, not
                    # the historical average entry. This keeps both trigger prices
                    # on the correct side of the live market after price has moved.
                    distance = max(atr * Decimal("1.5"), mark * Decimal("0.001"))
                    stop = sl_price_existing
                    target = tp_price_existing
                    if stop is None:
                        if side == "LONG":
                            stop = _floor_tick(mark - distance, tick)
                            safe_stop = Decimal("0") < stop < mark
                        else:
                            stop = _ceil_tick(mark + distance, tick)
                            safe_stop = stop > mark
                        if not safe_stop:
                            results.append({**result, "status": "SKIPPED", "reason": "atr_stop_does_not_bracket_live_mark"})
                            continue
                    if target is None:
                        if side == "LONG":
                            target = _ceil_tick(mark + distance * 2, tick)
                            safe_target = target > mark
                        else:
                            target = _floor_tick(mark - distance * 2, tick)
                            safe_target = Decimal("0") < target < mark
                        if not safe_target:
                            results.append({**result, "status": "SKIPPED", "reason": "atr_target_does_not_bracket_live_mark"})
                            continue

                    # Only submit the missing leg. The client omits None fields from
                    # the signed request, preserving the already-verified exchange order.
                    stop_to_apply = None if sl_price_existing is not None else format(stop, "f")
                    target_to_apply = None if tp_price_existing is not None else format(target, "f")
                    intent_key = f"{symbol}|{side}|{format(position.contracts, 'f')}"
                    if not _begin_protection_intent(intent_key):
                        results.append({**result, "status": "SKIPPED", "reason": "prior_or_ambiguous_protection_intent_exists"})
                        continue
                    await client.set_trading_stop(
                        symbol=symbol, side=side,
                        stop_loss=stop_to_apply, take_profit=target_to_apply,
                        sl_trigger_by="MARK_PRICE", tp_trigger_by="MARK_PRICE",
                    )
                    verified_payload = await client.list_open_algo_orders(symbol=symbol)
                    verify_effective_stop_loss(
                        verified_payload, symbol=symbol, position_side=side,
                        close_side=close_side, quantity=position.contracts,
                        stop_price=stop, trigger_by=sl_trigger_existing or "MARK_PRICE",
                        available_quantity=position.available_contracts,
                    )
                    verify_effective_take_profit(
                        verified_payload, symbol=symbol, position_side=side,
                        close_side=close_side, quantity=position.contracts,
                        take_profit_price=target, trigger_by=tp_trigger_existing or "MARK_PRICE",
                        available_quantity=position.available_contracts,
                    )
                    fresh = await client.get_positions(symbol=symbol, side=side)
                    fresh_rows = fresh.get("data", [])
                    matching = [
                        r for r in fresh_rows
                        if str(r.get("symbol", "")).upper() == symbol
                        and str(r.get("side", "")).upper() == side
                    ]
                    if (
                        len(matching) != 1
                        or _d(matching[0].get("position")) != position.contracts
                        or _d(matching[0].get("available")) != position.contracts
                    ):
                        raise ProtectionVerificationError("position_changed_during_protection")
                    _finish_protection_intent(intent_key, "VERIFIED", "both_legs_exchange_verified")
                    results.append({
                        **result, "status": "VERIFIED",
                        "stop_loss": format(stop, "f"),
                        "take_profit": format(target, "f"),
                        "stop_loss_price_reused": sl_price_existing is not None,
                        "take_profit_price_reused": tp_price_existing is not None,
                        "atr_15m": format(atr, "f"),
                    })
                except (ValueError, ArithmeticError, ToobitV2OrderError, ProtectionVerificationError, HTTPException) as exc:
                    reason = str(getattr(exc, "detail", None) or str(exc))[:140]
                    if intent_key is not None:
                        try:
                            _finish_protection_intent(intent_key, "AMBIGUOUS", reason)
                        except (OSError, sqlite3.Error, RuntimeError):
                            logger.exception("Could not persist ambiguous TP/SL intent symbol=%s side=%s", symbol, side)
                    results.append({
                        **result, "status": "SKIPPED",
                        "reason": reason,
                        "intent_state": "MANUAL_RECONCILIATION_REQUIRED" if intent_key is not None else None,
                    })
        response.headers["Cache-Control"] = "no-store"
        status_counts: dict[str, int] = {}
        for item in results:
            item_status = str(item.get("status", "UNKNOWN"))
            status_counts[item_status] = status_counts.get(item_status, 0) + 1
        repair_summary = {
            "processed": len(results),
            "verified": sum(r["status"] in {"VERIFIED", "ALREADY_VERIFIED"} for r in results),
            "skipped": sum(r["status"] == "SKIPPED" for r in results),
            "status_counts": status_counts,
        }
        logging.getLogger("samer.toobit.protection").info(
            "TOOBIT_UNCOVERED_PROTECTION_REPAIR %s", repair_summary
        )
        return {
            "status": "completed_with_exchange_readback",
            **repair_summary,
            "results": results,
        }
    finally:
        try:
            await client.aclose()
        finally:
            try:
                _release_protection_lease(lease_owner)
            except (OSError, sqlite3.Error, RuntimeError):
                logger.exception("Could not release persistent TP/SL repair lease")


@router.get("/api/private/toobit/protection-audit")
async def audit_live_position_protection(
    authorization: str | None = Header(default=None),
):
    """Read-only exchange audit: report active SL and TP coverage per live position."""
    import logging
    _authorize(authorization)
    positions = await get_live_open_positions_readonly()
    key = __import__("os").getenv("TOOBIT_LIVE_API_KEY", "")
    secret = __import__("os").getenv("TOOBIT_LIVE_API_SECRET", "")
    client = ToobitV2OrderClient(key, secret, mutations_enabled=False)
    results: list[dict[str, Any]] = []
    try:
        exchange_order_diagnostics: dict[str, Any] = {}
        snapshots_by_symbol: dict[str, list[dict[str, Any]]] = {}
        snapshot_errors: dict[str, str] = {}
        # Query each live symbol directly. The account-wide V1 openOrders
        # response can be a moving/latest-order snapshot; symbol-scoped reads
        # prevent unrelated or omitted pages from being mistaken for missing TP/SL.
        for normalized_symbol in sorted({str(p.symbol).upper() for p in positions}):
            try:
                snapshot = await client.list_open_algo_orders_all(
                    symbol=normalized_symbol, page_size=20, max_pages=20
                )
                raw_snapshot = snapshot.get("data") if isinstance(snapshot, dict) else None
                if not isinstance(raw_snapshot, list):
                    raise ProtectionVerificationError("unexpected_open_algo_orders")
                snapshots_by_symbol[normalized_symbol] = raw_snapshot
            except (ToobitV2OrderError, ValueError, ProtectionVerificationError) as exc:
                snapshot_errors[normalized_symbol] = str(exc)[:140]

        for position in positions:
            symbol, side = position.symbol, position.side
            snapshot_error = snapshot_errors.get(symbol.upper())
            if snapshot_error:
                exchange_order_diagnostics[symbol] = {"error": snapshot_error}
                results.append({
                    "symbol": symbol, "side": side,
                    "contracts": str(position.contracts),
                    "available_contracts": str(position.available_contracts),
                    "stop_loss_active": False, "take_profit_active": False,
                    "status": "AUDIT_ERROR", "reason": snapshot_error,
                })
                continue
            symbol_rows = snapshots_by_symbol.get(symbol.upper(), [])
            payload = {"data": symbol_rows}
            exchange_order_diagnostics[symbol] = {
                "rows": len(symbol_rows),
                "statuses": sorted({str(r.get("status", ""))[:40] for r in symbol_rows}),
                "types": sorted({str(r.get("orderType", r.get("stopOrderType", "")))[:40] for r in symbol_rows}),
                "trigger_by": sorted({str(r.get("triggerBy", ""))[:40] for r in symbol_rows}),
                "samples": [
                    {k: str(r.get(k, ""))[:48] for k in ("orderId", "side", "orderType", "status", "triggerBy", "origQty", "quantity", "stopPrice")}
                    for r in symbol_rows[:12]
                ],
            }
            close_side = "SELL" if side == "LONG" else "BUY"
            rows = [
                row for row in payload["data"]
                if isinstance(row, dict)
                and str(row.get("symbol", "")).upper() == symbol.upper()
                and str(row.get("positionSide", "")).upper() == side.upper()
                and str(row.get("side", "")).upper() == close_side
                and str(row.get("status", "")).upper() == "ORDER_NEW"
                and _supported_trigger_by(row)
                and str(row.get("stopOrderType", "")).upper() in {"STOP_LOSS", "TAKE_PROFIT"}
            ]
            sl = [row for row in rows if str(row.get("stopOrderType", "")).upper() == "STOP_LOSS"]
            tp = [row for row in rows if str(row.get("stopOrderType", "")).upper() == "TAKE_PROFIT"]
            qty = position.contracts
            available = position.available_contracts
            sl_full = [
                row for row in sl
                if _covers_full_position_protection(
                    row, quantity=qty, available_quantity=available
                )
            ]
            tp_full = [
                row for row in tp
                if _covers_full_position_protection(
                    row, quantity=qty, available_quantity=available
                )
            ]
            detail = _protection_audit_detail(
                sl=sl, tp=tp, sl_full=sl_full, tp_full=tp_full,
                quantity=qty, available_quantity=available,
            )
            if detail != "FULLY_PROTECTED":
                logger.warning(
                    "TOOBIT_PROTECTION_AUDIT_POSITION symbol=%s side=%s detail=%s "
                    "sl_active=%s tp_active=%s sl_full=%s tp_full=%s",
                    symbol, side, detail, len(sl), len(tp), len(sl_full), len(tp_full),
                )
            results.append({
                "symbol": symbol, "side": side,
                "contracts": str(qty), "available_contracts": str(available),
                "stop_loss_active": len(sl_full) == 1,
                "take_profit_active": len(tp_full) == 1,
                "stop_loss_active_count": len(sl),
                "take_profit_active_count": len(tp),
                "stop_loss_full_coverage_count": len(sl_full),
                "take_profit_full_coverage_count": len(tp_full),
                "stop_loss_price": str(sl_full[0].get("stopPrice")) if len(sl_full) == 1 else None,
                "take_profit_price": str(tp_full[0].get("stopPrice")) if len(tp_full) == 1 else None,
                "protection_detail": detail,
                "status": "FULLY_PROTECTED" if detail == "FULLY_PROTECTED" else "UNPROTECTED_OR_AMBIGUOUS",
            })
        verified_position_keys = [
            f"{item['symbol']}|{item['side']}|{format(Decimal(str(item['contracts'])), 'f')}"
            for item in results if item.get("status") == "FULLY_PROTECTED"
        ]
        reconciled_ambiguous_intents = 0
        superseded_ambiguous_intents = 0
        try:
            reconciled_ambiguous_intents = _reconcile_ambiguous_protection_intents(
                verified_position_keys
            )
            # An old ambiguous intent may belong to a position that has since
            # closed. Supersede it only after the current position snapshot proves
            # that exact symbol/side is absent AND a complete symbol-scoped algo
            # order snapshot proves no active TP/SL remains for that side.
            live_position_sides = {
                (str(position.symbol).upper(), str(position.side).upper())
                for position in positions
            }
            safe_closed_intents = []
            for intent_key in _read_ambiguous_protection_intent_keys():
                try:
                    stale_symbol, stale_side, stale_contracts = intent_key.rsplit("|", 2)
                    stale_symbol = stale_symbol.strip().upper()
                    stale_side = stale_side.strip().upper()
                    stale_quantity = Decimal(stale_contracts)
                    if (
                        not stale_symbol or stale_side not in {"LONG", "SHORT"}
                        or not stale_quantity.is_finite() or stale_quantity <= 0
                        or (stale_symbol, stale_side) in live_position_sides
                    ):
                        continue
                    if stale_symbol not in snapshots_by_symbol:
                        stale_snapshot = await client.list_open_algo_orders_all(
                            symbol=stale_symbol, page_size=20, max_pages=20
                        )
                        stale_rows = stale_snapshot.get("data") if isinstance(stale_snapshot, dict) else None
                        if not isinstance(stale_rows, list):
                            continue
                        snapshots_by_symbol[stale_symbol] = stale_rows
                    close_side = "SELL" if stale_side == "LONG" else "BUY"
                    stale_active_protection = [
                        row for row in snapshots_by_symbol[stale_symbol]
                        if isinstance(row, dict)
                        and str(row.get("symbol", "")).upper() == stale_symbol
                        and str(row.get("positionSide", "")).upper() == stale_side
                        and str(row.get("side", "")).upper() == close_side
                        and str(row.get("status", "")).upper() == "ORDER_NEW"
                        and str(row.get("stopOrderType", "")).upper() in {"STOP_LOSS", "TAKE_PROFIT"}
                    ]
                    if not stale_active_protection:
                        safe_closed_intents.append(intent_key)
                except (ValueError, ArithmeticError, ToobitV2OrderError, ProtectionVerificationError, HTTPException):
                    continue
            superseded_ambiguous_intents = _supersede_closed_ambiguous_protection_intents(
                safe_closed_intents
            )
        except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
            logging.getLogger("samer.toobit.protection").warning(
                "TOOBIT_AMBIGUOUS_INTENT_RECONCILIATION_UNAVAILABLE error=%s",
                type(exc).__name__,
            )
        intent_state_counts = _read_protection_intent_state_counts()
        summary = {
            "status": "read_only_exchange_audit",
            "intent_state_counts": intent_state_counts,
            "ambiguous_intents_reconciled": reconciled_ambiguous_intents,
            "ambiguous_intents_superseded": superseded_ambiguous_intents,
            "positions": len(results),
            "fully_protected": sum(r["status"] == "FULLY_PROTECTED" for r in results),
            "needs_attention": sum(r["status"] != "FULLY_PROTECTED" for r in results),
            "exchange_order_diagnostics": exchange_order_diagnostics,
            "results": results,
        }
        logging.getLogger("samer.toobit.protection").info("TOOBIT_PROTECTION_AUDIT %s", summary)
        return summary
    finally:
        await client.aclose()
