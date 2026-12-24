from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import asyncio
import logging
import math
from pathlib import Path
from typing import Any
import re
import html
import hmac
import hashlib
from urllib.parse import urlencode
import json
import os
import uuid
import xml.etree.ElementTree as ET

import httpx
from fastapi import FastAPI, Body, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from app import persistence
from app.position_sync import PositionSnapshotError, parse_futures_positions
from app.internal_auth import internal_token_is_configured, valid_internal_bearer
from app.browser_session import SESSION_COOKIE_NAME, SESSION_TTL_SECONDS, issue_session_cookie_value, verify_session_cookie_value
from app.live_kill_switch import DurableLiveKillSwitch, KillSwitchUnavailable, live_kill_switch_available, live_execution_must_be_blocked
from app.toobit_v2_readonly import router as toobit_v2_readonly_router
from app.toobit_contracts_readonly import router as toobit_contracts_readonly_router
from app.toobit_live_adapter import (
    router as toobit_live_adapter_router,
    submit_toobit_live_order,
    get_live_open_positions_readonly,
    reconcile_live_protection_growth_once,
    read_staged_profit_lifecycle_audit,
    persist_staged_protection_metadata,
    _SUBMIT_LOCK,
    _contract_filters,
    read_live_toobit_reports,
)
from app.toobit_atr_protection import (
    router as toobit_atr_protection_router,
    protection_repair_background_worker,
    protection_audit_background_worker,
    audit_live_position_protection,
    _begin_protection_intent,
    _finish_protection_intent,
)
from app.multi_agent_research import evaluate_multi_agent_research
from app.multi_agent_research_adapter import (
    configured_risk_fraction, funding_rate_value, open_interest_delta, orderbook_metrics,
)
from app.toobit_live_adapter import read_live_portfolio_analytics
from app.adaptive_market_data import (
    build_adaptive_market_snapshot,
    toobit_public_quote_symbol,
    normalize_toobit_mark_price_klines,
)
from app.adaptive_position_data import run_read_only_adaptive_position_audit
from app.adaptive_profit_protection_worker import run_adaptive_profit_protection_cycle
from app.staged_profit_ledger import SQLiteStagedProfitLedger
from app.staged_profit_flags import should_run_staged_profit_executor
from app.staged_profit_executor import run_staged_profit_taking_cycle
from app.toobit_v2_order_client import ToobitV2OrderClient
from app.adaptive_shadow_evaluator import record_adaptive_shadow_audit_result
from app.adaptive_audit_worker import adaptive_readonly_audit_background_worker
from app.adaptive_shadow_worker import adaptive_shadow_background_worker
from app.adaptive_strategy_engine import select_regime_aware_strategy
from app.short_horizon_objective import evaluate_15m_trade_objective, evaluate_open_position_15m_monitor
from app.adaptive_strategy_backtest import run_regime_adaptive_backtest, compare_stop_geometry_out_of_sample, compare_exit_geometry_out_of_sample
from app.freqtrade_reference_backtest import compare_samer_to_freqtrade_reference
from app.correlation_risk import close_returns, assess_candidate_correlation
from app.adaptive_risk_policy import evaluate_and_record_adaptive_risk, risk_policy_report
from app.live_portfolio_analytics import verified_equity_from_analytics
from app.strategy_learning_journal import record_strategy_signal, record_strategy_outcome, mark_strategy_signal_status, strategy_performance_summary
from app.market_candle_history import (
    market_candle_history_count, persist_market_candles,
    load_market_candle_history, merge_market_candle_history,
    mark_market_history_backfill_attempted,
)
from app.adaptive_paper_management import manage_paper_position
from app.paper_sample_quality import assess_paper_sample
from app.live_signal_bridge import LiveSignalPreflightError, prepare_live_signal
from app.live_execution import (
    LIVE_SUBMISSION_IMPLEMENTED, LIVE_RISK_CONTROLS_ENFORCED,
    live_trading_environment_enabled, live_release_gates_satisfied,
)
from app.live_candidate_selector import rank_live_candidates, live_preflight_is_executable, exclude_candidates_with_open_positions, candidate_symbol_is_selected

ROOT = Path(__file__).resolve().parent.parent
TOOBIT_BASE = "https://api.toobit.com"
TIMEOUT = httpx.Timeout(12.0, connect=5.0)
BACKTEST_POSITION_NOTIONAL_PCT = 10.0
logger = logging.getLogger("samer.toobit")

# Bound concurrent public Toobit reads and share a cooldown after HTTP 429.
# This prevents each scanner task from independently retrying into the same
# exchange-wide rate limit. No stale market data is served from this gate.
_TOOBIT_PUBLIC_REQUESTS = asyncio.Semaphore(3)
# Keep CPU-heavy research backtests off FastAPI's event loop. Serialize these
# large-window calculations so concurrent dashboard requests cannot saturate
# the worker thread pool or starve lightweight health/position endpoints.
_ADAPTIVE_BACKTEST_CPU = asyncio.Semaphore(1)


async def _run_adaptive_backtest_cpu(function, *args, **kwargs):
    async with _ADAPTIVE_BACKTEST_CPU:
        return await asyncio.to_thread(function, *args, **kwargs)
_TOOBIT_COOLDOWN_LOCK = asyncio.Lock()
_TOOBIT_COOLDOWN_UNTIL = 0.0


async def _wait_for_toobit_public_cooldown() -> None:
    while True:
        async with _TOOBIT_COOLDOWN_LOCK:
            delay = _TOOBIT_COOLDOWN_UNTIL - asyncio.get_running_loop().time()
        if delay <= 0:
            return
        await asyncio.sleep(min(delay, 5.0))


async def _extend_toobit_public_cooldown(delay: float) -> None:
    global _TOOBIT_COOLDOWN_UNTIL
    bounded = min(5.0, max(0.25, float(delay)))
    async with _TOOBIT_COOLDOWN_LOCK:
        _TOOBIT_COOLDOWN_UNTIL = max(
            _TOOBIT_COOLDOWN_UNTIL,
            asyncio.get_running_loop().time() + bounded,
        )


app = FastAPI(title="SAMER OODA PRO", version="0.3.0", description="Mobile-first market intelligence and paper trading platform")

@app.middleware("http")
async def samer_browser_session_auth(request: Request, call_next):
    """Translate a verified HttpOnly browser session into the existing internal bearer auth."""
    path = request.url.path
    if path.startswith("/api/private/"):
        configured = os.getenv("SAMER_INTERNAL_API_TOKEN", "")
        cookie_value = request.cookies.get(SESSION_COOKIE_NAME)
        if internal_token_is_configured(configured) and verify_session_cookie_value(configured, cookie_value):
            headers = list(request.scope.get("headers", []))
            headers = [(key, value) for key, value in headers if key.lower() != b"authorization"]
            headers.append((b"authorization", f"Bearer {configured}".encode("ascii")))
            request.scope["headers"] = headers
    return await call_next(request)


@app.post("/api/auth/session")
async def create_dashboard_browser_session(response: Response, payload: dict[str, Any] = Body(...)):
    """Exchange the internal dashboard token for a signed, HttpOnly browser session."""
    configured = os.getenv("SAMER_INTERNAL_API_TOKEN", "")
    supplied = payload.get("token") if isinstance(payload, dict) else None
    if not internal_token_is_configured(configured) or not valid_internal_bearer(configured, f"Bearer {supplied}" if isinstance(supplied, str) else None):
        raise HTTPException(status_code=401, detail="Invalid dashboard credentials")
    value = issue_session_cookie_value(configured)
    response.set_cookie(
        key=SESSION_COOKIE_NAME, value=value, max_age=SESSION_TTL_SECONDS,
        httponly=True, secure=True, samesite="strict", path="/",
    )
    response.headers["Cache-Control"] = "no-store"
    return {"authenticated": True, "expires_in": SESSION_TTL_SECONDS}


@app.get("/api/auth/session")
async def dashboard_browser_session_status(request: Request, response: Response):
    configured = os.getenv("SAMER_INTERNAL_API_TOKEN", "")
    authenticated = internal_token_is_configured(configured) and verify_session_cookie_value(
        configured, request.cookies.get(SESSION_COOKIE_NAME)
    )
    response.headers["Cache-Control"] = "no-store"
    return {"authenticated": bool(authenticated)}


@app.delete("/api/auth/session")
async def delete_dashboard_browser_session(response: Response):
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/", httponly=True, secure=True, samesite="strict")
    response.headers["Cache-Control"] = "no-store"
    return {"authenticated": False}

app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
app.include_router(toobit_v2_readonly_router)
app.include_router(toobit_contracts_readonly_router)
if not any(getattr(route, "path", None) == "/api/private/toobit/order" for route in app.routes):
    app.include_router(toobit_live_adapter_router)
# The ATR protection router is independent of the order router guard.
# Always register it so its authenticated repair endpoint is available.
app.include_router(toobit_atr_protection_router)


async def toobit_get(path: str) -> Any:
    """Fetch public market data through a shared concurrency and 429 cooldown gate."""
    last_error = None
    async with httpx.AsyncClient(base_url=TOOBIT_BASE, timeout=TIMEOUT) as client:
        for attempt in range(4):
            try:
                # The semaphore limits concurrent exchange requests across all
                # scan tasks; the cooldown is shared across every caller.
                async with _TOOBIT_PUBLIC_REQUESTS:
                    await _wait_for_toobit_public_cooldown()
                    response = await client.get(path)
                response.raise_for_status()
                return response.json()
            except httpx.HTTPStatusError as exc:
                last_error = exc
                status = exc.response.status_code
                try:
                    error_payload = exc.response.json()
                except ValueError:
                    error_payload = {}
                # Toobit returns -100011 for symbols not supported by an
                # optional market-data endpoint (notably open interest).
                # Treat this as unavailable data, not a transient exchange
                # outage; optional_toobit_get will degrade gracefully.
                if isinstance(error_payload, dict) and str(error_payload.get("code")) == "-100011":
                    raise HTTPException(
                        status_code=404, detail="toobit_symbol_not_supported"
                    ) from exc
                retryable = status == 429 or status in (500, 502, 503, 504)
                excerpt = (exc.response.text or "")[:300].replace("\\n", " ")
                logger.warning(
                    "Toobit HTTP failure status=%s attempt=%s path=%s body_excerpt=%r",
                    status, attempt + 1, path.split("?", 1)[0], excerpt
                )
                if not retryable or attempt == 3:
                    break
                if status == 429:
                    # Honor Retry-After where present and pause all concurrent
                    # callers, not just the task that received the 429.
                    await _extend_toobit_public_cooldown(
                        public_retry_delay(exc.response, attempt)
                    )
            except httpx.RequestError as exc:
                last_error = exc
                logger.warning(
                    "Toobit transport failure attempt=%s path=%s error=%s",
                    attempt + 1, path.split("?", 1)[0], type(exc).__name__
                )
                if attempt == 3:
                    break
            except ValueError as exc:
                logger.exception("Toobit returned invalid JSON path=%s", path.split("?", 1)[0])
                raise HTTPException(status_code=502, detail="Toobit returned invalid JSON") from exc
            await asyncio.sleep(min(5.0, 0.4 * (2 ** attempt)))

    logger.error(
        "Toobit request exhausted retries path=%s error=%s",
        path.split("?", 1)[0], type(last_error).__name__ if last_error else "UnknownError"
    )
    raise HTTPException(
        status_code=502,
        detail=f"Toobit public market API unavailable: {type(last_error).__name__ if last_error else 'UnknownError'}"
    ) from last_error


def _live_strategy_execution_enabled() -> bool:
    # Keep Paper running until the explicit flag, source gates, and the complete
    # runtime readiness report all pass. Missing credentials or storage must not
    # silently switch the engine into a blocked LIVE_ONLY mode.
    if not live_trading_environment_enabled() or not live_release_gates_satisfied():
        return False
    try:
        return bool(live_trading_readiness_report().get("ready_for_live_trading"))
    except Exception:
        return False


def _live_new_entries_paused() -> bool:
    """Pause only strategy-originated new entries; keep live position management online."""
    return os.getenv("SAMER_LIVE_NEW_ENTRIES_PAUSED", "false").strip().lower() in {"1", "true", "yes", "on"}


def toobit_futures_symbol(symbol: str) -> str | None:
    """Normalize Toobit futures symbols; spot-style and TBV aliases must not hit futures APIs."""
    normalized = str(symbol or "").strip().upper()
    if normalized.startswith("TBV_"):
        normalized = normalized[4:]
    if re.fullmatch(r"[A-Z0-9]+USDT", normalized):
        normalized = f"{normalized[:-4]}-SWAP-USDT"
    return normalized if re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", normalized) else None

def live_candidate_is_selected(symbol: str, selected_symbols: set[str] | None) -> bool:
    """Only exact, preflight-approved USDT-M candidates may reach live execution."""
    return candidate_symbol_is_selected(symbol, selected_symbols or set())


@app.get("/api/account/toobit")
async def toobit_account_readonly():
    """Read the authenticated Toobit account; never place or cancel orders."""
    # API credentials are single-token values. Remove accidental ASCII whitespace
    # introduced by multiline copy/paste, without logging or exposing raw values.
    api_key_raw = os.getenv("TOOBIT_LIVE_API_KEY", "")
    api_secret_raw = os.getenv("TOOBIT_LIVE_API_SECRET", "")
    api_key = "".join(ch for ch in api_key_raw if ch not in " \t\r\n\v\f")
    api_secret = "".join(ch for ch in api_secret_raw if ch not in " \t\r\n\v\f")
    if not api_key or not api_secret:
        raise HTTPException(status_code=503, detail="Toobit API credentials are not configured")

    # Validate header-safe API key bytes without ever logging or returning credentials.
    api_key_ascii = api_key.isascii()
    api_key_has_control = any(ord(ch) < 32 or ord(ch) == 127 for ch in api_key)
    api_key_header_safe = api_key_ascii and not api_key_has_control and all(33 <= ord(ch) <= 126 for ch in api_key)
    api_secret_ascii = api_secret.isascii()
    api_secret_has_control = any(ord(ch) < 32 or ord(ch) == 127 for ch in api_secret)
    api_key_alnum = api_key.isalnum() and api_key.isascii()
    logger.info(
        "Toobit credential format diagnostics key_present=%s key_length=%s key_ascii=%s key_alnum=%s key_header_safe=%s key_has_control=%s secret_present=%s secret_length=%s secret_ascii=%s secret_has_control=%s",
        bool(api_key), len(api_key), api_key_ascii, api_key_alnum, api_key_header_safe, api_key_has_control,
        bool(api_secret), len(api_secret), api_secret_ascii, api_secret_has_control
    )
    if not api_key_header_safe or not api_secret_ascii or api_secret_has_control:
        logger.error(
            "Toobit credential format check failed key_ascii=%s key_header_safe=%s key_has_control=%s secret_ascii=%s secret_has_control=%s",
            api_key_ascii, api_key_header_safe, api_key_has_control, api_secret_ascii, api_secret_has_control
        )
        raise HTTPException(
            status_code=503,
            detail={
                "message": "Toobit credential format is invalid",
                "api_key_header_safe": api_key_header_safe,
                "api_secret_ascii": api_secret_ascii,
                "api_secret_has_control": api_secret_has_control
            }
        )

    params = {
        "timestamp": int(datetime.now(timezone.utc).timestamp() * 1000),
        "recvWindow": 5000,
    }
    query = urlencode(params)
    signature = hmac.new(
        api_secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    signed_query = f"{query}&signature={signature}"

    try:
        async with httpx.AsyncClient(base_url=TOOBIT_BASE, timeout=TIMEOUT) as client:
            response = await client.get(
                f"/api/v1/futures/balance?{signed_query}",
                headers={"X-BB-APIKEY": api_key},
            )
            if response.status_code in (401, 403):
                logger.warning("Toobit account authorization rejected status=%s", response.status_code)
                raise HTTPException(status_code=502, detail="Toobit rejected the futures account API credentials or contract permissions")
            if response.is_error:
                # Log only the exchange error code/message; never log request URLs,
                # API keys, signatures, or account data.
                try:
                    error_payload = response.json()
                    error_code = error_payload.get("code") if isinstance(error_payload, dict) else None
                    error_message = error_payload.get("msg") if isinstance(error_payload, dict) else None
                except ValueError:
                    error_code, error_message = None, None
                logger.warning(
                    "Toobit account endpoint failed status=%s code=%s message=%s",
                    response.status_code, error_code, str(error_message or "")[:160]
                )
                raise HTTPException(
                    status_code=502,
                    detail={"message": "Toobit account endpoint returned an error",
                            "exchange_code": error_code,
                            "exchange_message": str(error_message or "")[:160]},
                )
            payload = response.json()
    except HTTPException:
        raise
    except (httpx.RequestError, ValueError) as exc:
        logger.warning(
            "Toobit account request failed error=%s key_header_safe=%s secret_ascii=%s secret_has_control=%s",
            type(exc).__name__, api_key_header_safe, api_secret_ascii, api_secret_has_control
        )
        raise HTTPException(status_code=502, detail="Unable to reach or parse Toobit account response") from exc

    # Toobit V1 balance returns a LIST of asset rows, not a top-level
    # object. Count only schema metadata; never expose balances or asset values
    # from this public diagnostic endpoint.
    account_rows = payload if isinstance(payload, list) else ([payload] if isinstance(payload, dict) else [])
    account_fields = sorted({
        str(key)
        for row in account_rows
        if isinstance(row, dict)
        for key in row.keys()
    })
    return {
        "status": "connected",
        "source": "Toobit authenticated GET /api/v1/futures/balance",
        "mode": "CONTRACTS_READ_ONLY",
        "route_mutability": "READ_ONLY",
        "account_readable": True,
        "account_payload_shape": "list" if isinstance(payload, list) else ("object" if isinstance(payload, dict) else "unknown"),
        "account_asset_count": sum(1 for row in account_rows if isinstance(row, dict)),
        "account_fields_count": len(account_fields),
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/api/private/toobit/positions")
async def toobit_positions_readonly(
    response: Response,
    authorization: str | None = Header(default=None),
):
    """Authenticated, read-only view of the current Toobit USDT-M Futures positions."""
    internal_token = os.getenv("SAMER_INTERNAL_API_TOKEN", "")
    if not internal_token_is_configured(internal_token):
        raise HTTPException(status_code=503, detail="Private positions endpoint is not configured")
    if not valid_internal_bearer(internal_token, authorization):
        raise HTTPException(status_code=401, detail="Unauthorized")

    api_key_raw = os.getenv("TOOBIT_LIVE_API_KEY", "")
    api_secret_raw = os.getenv("TOOBIT_LIVE_API_SECRET", "")
    api_key = "".join(ch for ch in api_key_raw if ch not in " \t\r\n\v\f")
    api_secret = "".join(ch for ch in api_secret_raw if ch not in " \t\r\n\v\f")
    if (
        not api_key or not api_secret or not api_key.isascii()
        or not all(33 <= ord(ch) <= 126 for ch in api_key)
        or not api_secret.isascii()
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in api_secret)
    ):
        raise HTTPException(status_code=503, detail="Toobit API credentials are not configured correctly")

    params = {
        "timestamp": int(datetime.now(timezone.utc).timestamp() * 1000),
        "recvWindow": 5000,
    }
    query = urlencode(params)
    signature = hmac.new(
        api_secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    signed_query = f"{query}&signature={signature}"

    try:
        async with httpx.AsyncClient(base_url=TOOBIT_BASE, timeout=TIMEOUT) as client:
            upstream = await client.get(
                f"/api/v1/futures/positions?{signed_query}",
                headers={"X-BB-APIKEY": api_key},
            )
            if upstream.is_error:
                logger.warning(
                    "Toobit positions request failed status=%s",
                    upstream.status_code,
                )
                raise HTTPException(status_code=502, detail="Toobit positions request failed")
            payload = upstream.json()
    except HTTPException:
        raise
    except (httpx.RequestError, ValueError) as exc:
        logger.warning("Toobit positions request unavailable error=%s", type(exc).__name__)
        raise HTTPException(status_code=502, detail="Unable to reach or parse Toobit positions response") from exc

    try:
        positions = parse_futures_positions(payload)
    except PositionSnapshotError as exc:
        logger.warning("Toobit positions payload rejected reason=%s", str(exc))
        raise HTTPException(status_code=502, detail="Toobit returned an unexpected positions payload") from exc

    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return {
        "status": "connected",
        "mode": "READ_ONLY_PRIVATE_POSITIONS",
        "source": "Toobit signed GET /api/v1/futures/positions",
        "units": "CONTRACTS",
        "count": len(positions),
        "positions": [
            {
                "symbol": item.symbol,
                "side": item.side,
                "contracts": str(item.contracts),
                "available_contracts": str(item.available_contracts),
                "average_price": str(item.average_price),
                "mark_price": str(item.mark_price),
                "unrealized_pnl": str(item.unrealized_pnl),
                "leverage": str(item.leverage),
                "margin_type": item.margin_type,
            }
            for item in positions
        ],
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "live_trading_enabled": False,
    }


@app.get("/health")
async def health():
    # Liveness only: upstream exchange outages must not trigger restart loops.
    return {"status": "ok", "service": "samer-ooda-pro", "time": datetime.now(timezone.utc).isoformat()}


@app.get("/api/status")
async def status():
    live_mode_enabled = _live_strategy_execution_enabled()
    live_enabled = bool(live_trading_readiness_report()["ready_for_live_trading"]) if live_mode_enabled else False
    canonical_risk = risk_policy_report()
    return {
        "mode": "LIVE" if live_enabled else ("LIVE_ONLY_BLOCKED" if live_mode_enabled else "PAPER"),
        "live_execution_mode_enabled": live_mode_enabled,
        "live_trading_enabled": live_enabled,
        "new_live_entries_paused": live_enabled and _live_new_entries_paused(),
        "market_data": "CONNECTED_ON_REQUEST",
        "research_history": {
            "worker_running": bool(
                MARKET_HISTORY_TASK is not None and not MARKET_HISTORY_TASK.done()
            ),
            **dict(MARKET_HISTORY_HEALTH),
        },
        "news": (INTELLIGENCE_CACHE["news"] or {}).get("status", "INITIALIZING"),
        "whale_monitor": (INTELLIGENCE_CACHE["whales"] or {}).get("status", "INITIALIZING"),
        "intelligence_updated_at": INTELLIGENCE_CACHE["updated_at"],
        "strategy_engine": {
            "version": "samer-multi-model-v1",
            "selection": "REGIME_CONDITIONED",
            "active_models": ["TREND_FOLLOWING", "MEAN_REVERSION", "BREAKOUT", "MOMENTUM"],
            "signal_basis": "VALIDATED_CLOSED_CANDLES_ONLY",
            "setup_score_is_win_probability": False,
        },
        "live_15m_position_monitor": {
            "task_running": bool(
                LIVE_15M_POSITION_MONITOR_TASK is not None
                and not LIVE_15M_POSITION_MONITOR_TASK.done()
            ),
            "snapshot": PAPER.get("live_15m_position_monitor"),
        },
        "learning": {
            "journal": "DURABLE_SQLITE",
            "paper_outcome_capture": True,
            "live_outcome_sync_seconds": 300 if live_mode_enabled else None,
            "live_outcome_sync_worker_running": bool(
                LIVE_RISK_LEARNING_TASK is not None
                and not LIVE_RISK_LEARNING_TASK.done()
            ),
            "live_outcome_sync_health": dict(LIVE_RISK_LEARNING_STATUS),
            "live_attribution": "EXACT_TOOBIT_ENTRY_ORDER_ID_MATCH_ONLY",
            "pnl_scope": "REALIZED_PNL_AFTER_TRADING_FEES_FUNDING_UNATTRIBUTED",
            "automatic_live_parameter_promotion": False,
        },
        "risk": ({
            "source": "PAPER_ENGINE_CONFIG",
            "per_trade_pct": PAPER_RISK_PCT,
            "portfolio_open_risk_cap_pct": PAPER_MAX_PORTFOLIO_RISK_PCT,
            "daily_loss_limit_pct": PAPER_DAILY_LOSS_PCT,
            "max_leverage": PAPER_MAX_LEVERAGE,
        } if not live_mode_enabled else {
            "source": "LIVE_ADAPTIVE_RISK_POLICY",
            **canonical_risk,
            # Backward-compatible numeric aliases for existing dashboard clients.
            "per_trade_pct": float(canonical_risk["per_trade_risk_pct"]),
            "portfolio_open_risk_soft_target_pct": float(canonical_risk["portfolio_open_risk_soft_target_pct"]),
            "portfolio_open_risk_emergency_lock_pct": float(canonical_risk["portfolio_open_risk_emergency_lock_pct"]),
            "portfolio_open_risk_cap_pct": float(canonical_risk["portfolio_open_risk_emergency_lock_pct"]),
            "aggregate_risk_size_scaling_pct": {
                key: float(value)
                for key, value in canonical_risk["aggregate_risk_size_scaling_pct"].items()
            },
            "daily_drawdown_soft_reduction_pct": float(canonical_risk["daily_drawdown_soft_reduction_pct"]),
            "daily_drawdown_half_size_pct": float(canonical_risk["daily_drawdown_half_size_pct"]),
            "daily_drawdown_quarter_size_pct": float(canonical_risk["daily_drawdown_quarter_size_pct"]),
            "daily_drawdown_entry_lock_pct": float(canonical_risk["daily_drawdown_emergency_lock_pct"]),
            "peak_drawdown_soft_reduction_pct": float(canonical_risk["peak_drawdown_soft_reduction_pct"]),
            "peak_drawdown_half_size_pct": float(canonical_risk["peak_drawdown_half_size_pct"]),
            "peak_drawdown_quarter_size_pct": float(canonical_risk["peak_drawdown_quarter_size_pct"]),
            "peak_drawdown_entry_lock_pct": float(canonical_risk["peak_drawdown_emergency_lock_pct"]),
            "max_leverage": "TOOBIT_ACCOUNT_CONFIGURED_PER_SYMBOL",
            "sizing_basis": "NET_STOP_RISK_AFTER_FEES_FUNDING_AND_SLIPPAGE",
            "account_wide_lock_scope": "NEW_ENTRIES_ONLY",
            "correlation_scaling": "CLOSED_CANDLE_DIRECTIONAL_CORRELATION",
            "correlation_size_multipliers": [0.75, 0.50, 0.35],
        }),
        "message": "ارسال سفارش واقعی پس از عبور از پیش‌نیازها و دریافت سیگنال معتبر انجام می‌شود." if live_enabled else ("حالت فقط زنده فعال است اما پیش‌نیاز اجرای سفارش مسدود است؛ هیچ معامله آزمایشی اجرا نمی‌شود." if live_mode_enabled else "داده عمومی بازار از Toobit دریافت می‌شود؛ سفارش واقعی غیرفعال است."),
    }


@app.get("/api/market/universe")
async def universe():
    data = await toobit_get("/api/v1/exchangeInfo")
    contracts = data.get("contracts", []) if isinstance(data, dict) else []
    assets = [
        {
            "symbol": item.get("symbol"),
            "underlying": item.get("underlying"),
            "quote_asset": item.get("quoteAsset"),
            "status": item.get("status"),
            "categories": item.get("categories", []),
            "inverse": item.get("inverse", False),
        }
        for item in contracts
        if item.get("symbol") and item.get("status") in ("TRADING", "ONLINE")
    ]
    return {
        "status": "connected",
        "source": "Toobit GET /api/v1/exchangeInfo",
        "count": len(assets),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "assets": assets,
    }


@app.get("/api/market/tickers")
async def market_tickers():
    data = await toobit_get("/quote/v1/contract/ticker/24hr")
    rows = data if isinstance(data, list) else data.get("data", []) if isinstance(data, dict) else []
    tickers = [
        {
            "symbol": item.get("s"),
            "last_price": item.get("c"),
            "open": item.get("o"),
            "high": item.get("h"),
            "low": item.get("l"),
            "base_volume": item.get("v"),
            "quote_volume": item.get("qv"),
            "price_change": item.get("pc"),
            "price_change_percent": item.get("pcp"),
            "bid": item.get("b"),
            "ask": item.get("a"),
            "time": item.get("t"),
        }
        for item in rows
        if isinstance(item, dict) and item.get("s")
    ]
    return {
        "status": "connected",
        "source": "Toobit GET /quote/v1/contract/ticker/24hr",
        "count": len(tickers),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "tickers": tickers,
    }


@app.get("/api/market/mark-prices")
async def mark_prices():
    data = await toobit_get("/quote/v1/markPrice")
    rows = data if isinstance(data, list) else [data] if isinstance(data, dict) else []
    return {
        "status": "connected",
        "source": "Toobit GET /quote/v1/markPrice",
        "count": len(rows),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "prices": rows,
    }


def market_category(symbol: str) -> str:
    s = symbol.upper()
    if any(k in s for k in ("XAU", "XAG", "XNI", "XPB")):
        return "فلزات"
    if any(k in s for k in ("OIL", "WTI", "BRENT", "XTI", "XBR", "NGUSDT")):
        return "انرژی"
    if any(k in s for k in ("NAS100", "SPX500", "US30", "HK50", "VIX", "EWJ", "HSCHKD")):
        return "شاخص‌ها"
    if any(k in s for k in ("NVDA", "SOXL", "TSLA", "AAPL", "MSFT", "AMZN", "META", "GOOGL")):
        return "سهام"
    return "رمزارز"


@app.get("/api/market/catalog")
async def market_catalog():
    data = await toobit_get("/quote/v1/contract/ticker/24hr")
    rows = data if isinstance(data, list) else data.get("data", []) if isinstance(data, dict) else []
    by_symbol = {}
    for item in rows:
        if not isinstance(item, dict) or not item.get("s"):
            continue
        symbol = str(item["s"])
        # Keep the canonical non-TBV ticker when an exchange alias duplicates it.
        canonical = symbol.replace("TBV_", "")
        normalized = {
            "symbol": symbol,
            "display_symbol": canonical,
            "category": market_category(symbol),
            "last_price": item.get("c"),
            "quote_volume": item.get("qv"),
            "price_change_percent": item.get("pcp"),
            "time": item.get("t"),
        }
        old = by_symbol.get(canonical)
        if old is None or (symbol.startswith("TBV_") is False and old["symbol"].startswith("TBV_")):
            by_symbol[canonical] = normalized
    assets = list(by_symbol.values())
    categories = {}
    for asset in assets:
        categories[asset["category"]] = categories.get(asset["category"], 0) + 1
    return {
        "status": "connected",
        "source": "Toobit public contract 24h ticker",
        "count": len(assets),
        "categories": categories,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "assets": sorted(assets, key=lambda x: float(x["quote_volume"] or 0), reverse=True),
    }


@app.get("/api/market/orderbook/{symbol}")
async def market_orderbook(symbol: str, limit: int = 20):
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,40}", symbol):
        raise HTTPException(status_code=400, detail="Invalid symbol")
    if limit not in (5, 10, 20, 50, 100):
        raise HTTPException(status_code=400, detail="limit must be 5, 10, 20, 50 or 100")
    data = await toobit_get(f"/quote/v1/depth?symbol={symbol}&limit={limit}")
    if not isinstance(data, dict) or not isinstance(data.get("b"), list) or not isinstance(data.get("a"), list):
        raise HTTPException(status_code=502, detail="Unexpected Toobit order book response")
    return {
        "status": "connected",
        "symbol": symbol,
        "timestamp": data.get("t"),
        "bids": data["b"],
        "asks": data["a"],
        "source": "Toobit GET /quote/v1/depth",
    }


async def optional_toobit_get(path: str):
    try:
        return await toobit_get(path)
    except HTTPException:
        return None


async def refresh_live_candidate_funding(signal: dict[str, Any]) -> None:
    """Refresh funding immediately before live preflight; never reuse scan-age funding."""
    if not isinstance(signal, dict):
        return
    futures_symbol = toobit_futures_symbol(signal.get("symbol"))
    signal["funding_rate"] = None
    signal["funding_observed_at_ms"] = None
    if not futures_symbol:
        return
    data = await optional_toobit_get(
        f"/api/v1/futures/fundingRate?symbol={futures_symbol}"
    )
    rows = data if isinstance(data, list) else [data] if isinstance(data, dict) else []
    match = next(
        (
            row for row in rows
            if isinstance(row, dict) and row.get("symbol") == futures_symbol
        ),
        None,
    )
    if match is None or match.get("rate") is None:
        return
    try:
        rate = float(match["rate"])
    except (TypeError, ValueError, OverflowError):
        return
    if not math.isfinite(rate):
        return
    signal["funding_rate"] = match["rate"]
    signal["funding_observed_at_ms"] = int(
        datetime.now(timezone.utc).timestamp() * 1000
    )


@app.get("/api/market/funding-rate/{symbol}")
async def funding_rate(symbol: str):
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,40}", symbol):
        raise HTTPException(status_code=400, detail="Invalid futures symbol")
    futures_symbol = toobit_futures_symbol(symbol)
    if not futures_symbol:
        return {"status": "unsupported_symbol", "symbol": symbol, "funding": None, "source": "Toobit USDT-M futures only"}
    data = await toobit_get(f"/api/v1/futures/fundingRate?symbol={futures_symbol}")
    rows = data if isinstance(data, list) else [data] if isinstance(data, dict) else []
    match = next((x for x in rows if x.get("symbol") == futures_symbol), None)
    return {"status": "connected" if match else "no_data", "symbol": symbol, "contract_symbol": futures_symbol, "funding": match,
            "source": "Toobit GET /api/v1/futures/fundingRate",
            "updated_at": datetime.now(timezone.utc).isoformat()}


@app.get("/api/market/open-interest/{symbol}")
async def open_interest(symbol: str):
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,40}", symbol):
        raise HTTPException(status_code=400, detail="Invalid futures symbol")
    futures_symbol = toobit_futures_symbol(symbol)
    if not futures_symbol:
        return {"status": "unsupported_symbol", "symbol": symbol, "open_interest": None, "source": "Toobit USDT-M futures only"}
    data = await optional_toobit_get(f"/quote/v1/openInterest?symbol={futures_symbol}")
    if data is None:
        # Open interest is optional market context: Toobit may not support every
        # otherwise-tradable contract on this endpoint. Keep the rest of the
        # market data and signal path available, while reporting the gap clearly.
        return {
            "status": "unavailable",
            "reason": "open_interest_endpoint_unsupported_or_temporarily_unavailable",
            "symbol": symbol,
            "contract_symbol": futures_symbol,
            "open_interest": None,
            "source": "Toobit GET /quote/v1/openInterest",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
    rows = []
    if isinstance(data, list):
        rows = data
    elif isinstance(data, dict):
        listed = data.get("openInterestList")
        nested = data.get("data")
        if isinstance(listed, list):
            rows = listed
        elif isinstance(nested, list):
            rows = nested
        elif isinstance(nested, dict):
            nested_list = nested.get("openInterestList")
            rows = nested_list if isinstance(nested_list, list) else [nested]
        else:
            rows = [data]
    matches = [
        item for item in rows
        if isinstance(item, dict)
        and str(item.get("symbol") or item.get("symbolId") or "").strip().upper() == futures_symbol
    ]
    match = matches[0] if len(matches) == 1 else None
    normalized_value = parse_open_interest_value(data, futures_symbol)
    if match is not None and normalized_value is not None:
        match = dict(match)
        match.setdefault("size", str(normalized_value))
    else:
        match = None
    return {"status": "connected" if match else "no_data", "symbol": symbol, "contract_symbol": futures_symbol, "open_interest": match,
            "source": "Toobit GET /quote/v1/openInterest",
            "updated_at": datetime.now(timezone.utc).isoformat()}


@app.get("/api/market/long-short-ratio/{symbol}")
async def long_short_ratio(symbol: str, period: str = Query("15m", pattern="^(5m|15m|30m|1h|2h|4h|6h|12h|1d)$")):
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,40}", symbol):
        raise HTTPException(status_code=400, detail="Invalid futures symbol")
    futures_symbol = toobit_futures_symbol(symbol)
    if not futures_symbol:
        return {"status": "unsupported_symbol", "symbol": symbol, "period": period, "ratios": [], "source": "Toobit USDT-M futures only"}
    data = await toobit_get(f"/quote/v1/globalLongShortAccountRatio?symbol={futures_symbol}&period={period}&limit=10")
    rows = data if isinstance(data, list) else data.get("data", []) if isinstance(data, dict) else []
    return {"status": "connected" if rows else "no_data", "symbol": symbol, "contract_symbol": futures_symbol, "period": period,
            "ratios": rows, "source": "Toobit GET /quote/v1/globalLongShortAccountRatio",
            "updated_at": datetime.now(timezone.utc).isoformat()}


def funding_pnl_pct(side: str, funding_rates: list[float]) -> float:
    """Approximate funding cash flow as a percent of entry notional."""
    if side not in ("LONG", "SHORT"):
        raise ValueError("invalid_side")
    direction = 1 if side == "LONG" else -1
    total_rate = sum(float(rate) for rate in funding_rates)
    if not math.isfinite(total_rate):
        raise ValueError("invalid_funding_rate")
    return -direction * total_rate * 100.0


def _verify_funding_event_window(candles, funding_events, *, invalid_event_count=0):
    """Verify Toobit settlement continuity for every trade-capable candle in the sample.

    The first possible reference entry is the next bar after RSI's index-15
    warmup (index 16). Require one earlier settlement as an anchor, a single
    documented period across the window, exact event spacing, and no missing
    settlement through the final closed candle. Period changes fail closed.
    """
    if invalid_event_count or not isinstance(candles, list) or len(candles) < 32:
        return {"verified": False, "reason": "invalid_or_insufficient_source"}
    try:
        earliest_entry_ms = int(candles[16]["time"])
        latest_exit_ms = int(candles[-1]["time"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return {"verified": False, "reason": "invalid_candle_window"}
    if latest_exit_ms <= earliest_entry_ms:
        return {"verified": False, "reason": "invalid_candle_window"}

    events = []
    for event in funding_events or []:
        if not isinstance(event, dict):
            return {"verified": False, "reason": "invalid_funding_event"}
        try:
            stamp = int(event["time"])
            rate = float(event["rate"])
        except (KeyError, TypeError, ValueError, OverflowError):
            return {"verified": False, "reason": "invalid_funding_event"}
        period = str(event.get("period") or "").strip().upper()
        match = re.fullmatch(r"([1-9][0-9]*)H", period)
        if stamp <= 0 or not math.isfinite(rate) or match is None:
            return {"verified": False, "reason": "missing_period_or_invalid_event"}
        period_ms = int(match.group(1)) * 3_600_000
        if not 0 < period_ms <= 8 * 3_600_000:
            return {"verified": False, "reason": "unsupported_funding_period"}
        events.append((stamp, period, period_ms))
    events.sort(key=lambda item: item[0])
    if len(events) < 3:
        return {"verified": False, "reason": "insufficient_funding_events"}
    if any(right[0] <= left[0] for left, right in zip(events, events[1:])):
        return {"verified": False, "reason": "duplicate_or_nonchronological_events"}

    anchor_indices = [i for i, event in enumerate(events) if event[0] <= earliest_entry_ms]
    if not anchor_indices:
        return {"verified": False, "reason": "no_settlement_before_trade_window"}
    anchor_index = anchor_indices[-1]
    relevant = [event for event in events[anchor_index:] if event[0] <= latest_exit_ms]
    if len(relevant) < 2:
        return {"verified": False, "reason": "insufficient_settlements_in_trade_window"}
    periods = {event[1] for event in relevant}
    intervals = [right[0] - left[0] for left, right in zip(relevant, relevant[1:])]
    expected_interval_ms = relevant[0][2]
    if len(periods) != 1 or any(event[2] != expected_interval_ms for event in relevant):
        return {"verified": False, "reason": "funding_period_changed_inside_window"}
    if any(delta != expected_interval_ms for delta in intervals):
        return {"verified": False, "reason": "missing_or_irregular_settlement"}
    last_settlement_ms = relevant[-1][0]
    if last_settlement_ms + expected_interval_ms <= latest_exit_ms:
        return {"verified": False, "reason": "missing_terminal_settlement"}
    return {
        "verified": True,
        "reason": "period_and_settlement_sequence_complete",
        "period": relevant[0][1],
        "period_hours": expected_interval_ms // 3_600_000,
        "anchor_settlement_ms": relevant[0][0],
        "last_settlement_ms": last_settlement_ms,
        "earliest_trade_entry_ms": earliest_entry_ms,
        "latest_trade_exit_ms": latest_exit_ms,
        "settlements_checked": len(relevant),
    }


def funding_coverage_summary(candles, funding_events, requested=True, *, invalid_event_count=0):
    """Report Toobit funding history and verify it only when its period sequence covers the sample."""
    if not requested:
        status = "disabled"
    elif not funding_events:
        status = "unavailable"
    else:
        status = "available_partial_possible"
    start_ms = candles[0]["time"] if candles else None
    end_ms = candles[-1]["time"] if candles else None
    in_window = [
        event for event in funding_events
        if start_ms is not None and end_ms is not None
        and start_ms < event["time"] <= end_ms
    ]
    periods = {}
    for event in in_window:
        period = str(event.get("period") or "unknown")
        periods[period] = periods.get(period, 0) + 1
    verification = (
        _verify_funding_event_window(
            candles, funding_events, invalid_event_count=invalid_event_count
        ) if requested else {"verified": False, "reason": "not_requested"}
    )
    verified = bool(verification.get("verified"))
    if verified:
        status = "verified_complete"
    return {
        "requested": bool(requested),
        "status": status,
        "coverage_completeness": "verified_complete" if verified else "unverified",
        "verification": verification,
        "candles_window_start_ms": start_ms,
        "candles_window_end_ms": end_ms,
        "history_events_returned": len(funding_events),
        "events_inside_candle_window": len(in_window),
        "first_returned_settlement_ms": funding_events[0]["time"] if funding_events else None,
        "last_returned_settlement_ms": funding_events[-1]["time"] if funding_events else None,
        "settlement_period_counts_in_window": periods,
        "history_request_limit": 1000,
        "note": "Coverage is verified only when Toobit's per-settlement period is stable and every expected settlement brackets the trade-capable candle window.",
    }


def ema(values: list[float], period: int) -> float:
    alpha = 2.0 / (period + 1)
    result = values[0]
    for value in values[1:]:
        result = alpha * value + (1 - alpha) * result
    return result


def rsi(values: list[float], period: int = 14) -> float:
    changes = [values[i] - values[i - 1] for i in range(1, len(values))]
    recent = changes[-period:]
    gains = sum(x for x in recent if x > 0) / period
    losses = -sum(x for x in recent if x < 0) / period
    if losses == 0:
        return 100.0 if gains > 0 else 50.0
    rs = gains / losses
    return 100 - (100 / (1 + rs))


def backtest_exchange_fetch_limit(requested_limit: int) -> int:
    """Allow the paginated Toobit reader to fetch the full verified research window."""
    if (
        isinstance(requested_limit, bool)
        or not isinstance(requested_limit, int)
        or requested_limit < 80
        or requested_limit > 8640
    ):
        raise ValueError("invalid_backtest_candle_limit")
    return requested_limit


def candle_sequence_quality(candles, interval_ms: int, now_ms: int):
    """Measure timestamp continuity and freshness for normalized candles."""
    if not isinstance(interval_ms, int) or isinstance(interval_ms, bool) or interval_ms <= 0:
        raise ValueError("interval_ms_must_be_positive_integer")
    if not isinstance(now_ms, int) or isinstance(now_ms, bool) or now_ms < 0:
        raise ValueError("now_ms_must_be_nonnegative_integer")
    times = []
    for item in candles:
        if not isinstance(item, dict):
            raise ValueError("invalid_candle")
        stamp = item.get("time")
        if (isinstance(stamp, bool) or not isinstance(stamp, (int, float))
                or not math.isfinite(stamp) or not float(stamp).is_integer()):
            raise ValueError("invalid_candle_timestamp")
        times.append(int(stamp))
    if any(right <= left for left, right in zip(times, times[1:])):
        raise ValueError("candles_must_be_strictly_chronological")
    misaligned_candle_count = sum(stamp % interval_ms != 0 for stamp in times)
    gaps = []
    for left, right in zip(times, times[1:]):
        delta = right - left
        if delta % interval_ms != 0:
            gaps.append({"after_ms": left, "before_ms": right, "misaligned": True})
        elif delta > interval_ms:
            gaps.append({"after_ms": left, "before_ms": right, "missing_intervals": delta // interval_ms - 1})
    last_closed_ms = times[-1] + interval_ms if times else None
    future_candle = last_closed_ms is not None and last_closed_ms > now_ms
    age_ms = max(0, now_ms - last_closed_ms) if last_closed_ms is not None else None
    stale = age_ms is None or age_ms > interval_ms * 2
    degraded = bool(gaps or stale or misaligned_candle_count or future_candle)
    return {"status": "degraded" if degraded else "ok", "candles": len(times),
            "gap_count": len(gaps), "gaps": gaps[:50],
            "misaligned_candle_count": misaligned_candle_count, "future_candle": future_candle,
            "last_closed_candle_end_ms": last_closed_ms,
            "last_closed_candle_age_ms": age_ms, "stale": stale, "interval_ms": interval_ms,
            "note": "Continuity, interval alignment, and freshness checks only; they do not prove source completeness."}

async def fetch_closed_candles(symbol: str, interval: str, limit: int = 100):
    interval_ms = {
        "1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000,
        "30m": 1_800_000, "1h": 3_600_000, "2h": 7_200_000,
        "4h": 14_400_000, "6h": 21_600_000, "8h": 28_800_000,
        "12h": 43_200_000, "1d": 86_400_000,
    }
    if interval not in interval_ms:
        raise HTTPException(status_code=400, detail="Unsupported interval for historical pagination")

    interval_length = interval_ms[interval]
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    # Fetch a small safety margin so alignment to candle boundaries and the
    # currently-forming candle cannot leave the requested closed sample short.
    target_rows = limit + 2
    pages = []
    received_rows = 0

    if target_rows <= 1000:
        raw = await toobit_get(
            f"/quote/v1/klines?symbol={symbol}&interval={interval}&limit={target_rows}"
        )
        if not isinstance(raw, list):
            raise HTTPException(status_code=502, detail=f"Unexpected Toobit kline response for {interval}")
        pages = [raw]
        received_rows = len(raw)
    else:
        # Align the beginning to an interval boundary and look back extra candles.
        # This avoids ending the pagination window before enough closed bars exist.
        start_ms = ((now_ms // interval_length) - target_rows - 20) * interval_length
        cursor = start_ms
        page_number = 0
        max_pages = min(100, max(20, (target_rows + 499) // 500 + 12))
        while cursor < now_ms and received_rows < target_rows and page_number < max_pages:
            end_ms = min(now_ms, cursor + (1000 * interval_length))
            raw = await toobit_get(
                f"/quote/v1/klines?symbol={symbol}&interval={interval}"
                f"&startTime={cursor}&endTime={end_ms}&limit=1000"
            )
            page_number += 1
            if not isinstance(raw, list):
                raise HTTPException(status_code=502, detail=f"Unexpected Toobit kline response for {interval}")
            if not raw:
                logger.warning(
                    "Toobit returned an empty historical window symbol=%s interval=%s page=%s start_ms=%s end_ms=%s",
                    symbol, interval, page_number, cursor, end_ms
                )
                cursor = end_ms
                continue
            pages.append(raw)
            valid_times = [int(item[0]) for item in raw if isinstance(item, list) and item]
            if not valid_times:
                raise HTTPException(status_code=502, detail="Toobit returned a page without candle timestamps")
            received_rows += len(raw)
            next_cursor = max(valid_times) + interval_length
            if next_cursor <= cursor:
                raise HTTPException(status_code=502, detail="Toobit historical kline pagination did not advance")
            cursor = next_cursor

        if received_rows < target_rows:
            logger.warning(
                "Toobit pagination returned fewer rows than requested symbol=%s interval=%s requested=%s received=%s pages=%s",
                symbol, interval, target_rows, received_rows, page_number
            )

    if not pages:
        raise HTTPException(status_code=502, detail=f"No Toobit candles returned for {interval}")

    candles = []
    for page in pages:
        for row in page:
            if isinstance(row, list) and len(row) >= 6:
                try:
                    candle_time = int(row[0])
                    # Keep only fully closed candles; do not blindly discard the
                    # newest row because it may already be a completed interval.
                    if candle_time + interval_length > now_ms:
                        continue
                    open_price, high_price, low_price, close_price, volume = map(float, row[1:6])
                    values = (open_price, high_price, low_price, close_price, volume)
                    if (not all(math.isfinite(value) for value in values)
                            or min(open_price, high_price, low_price, close_price) <= 0
                            or volume < 0
                            or high_price < max(open_price, close_price, low_price)
                            or low_price > min(open_price, close_price, high_price)):
                        logger.warning("Skipping malformed Toobit candle symbol=%s interval=%s time=%s", symbol, interval, candle_time)
                        continue
                    candles.append({
                        "time": candle_time, "open": open_price, "high": high_price,
                        "low": low_price, "close": close_price, "volume": volume
                    })
                except (TypeError, ValueError):
                    continue

    unique = {item["time"]: item for item in candles}
    candles = sorted(unique.values(), key=lambda x: x["time"])
    if len(candles) < limit:
        # Thin-history contracts are an expected skip, not an operational failure.
        logger.debug(
            "Toobit closed-candle coverage below request symbol=%s interval=%s requested=%s closed_received=%s raw_received=%s",
            symbol, interval, limit, len(candles), received_rows
        )
    return candles[-limit:]



async def fetch_closed_futures_mark_price_candles(symbol: str, interval: str, limit: int = 100):
    """Read closed futures mark-price candles using the contract symbol namespace."""
    interval_ms = {
        "1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000,
        "30m": 1_800_000, "1h": 3_600_000, "2h": 7_200_000,
        "4h": 14_400_000, "6h": 21_600_000, "8h": 28_800_000,
        "12h": 43_200_000, "1d": 86_400_000,
    }
    contract_symbol = toobit_futures_symbol(symbol)
    if (
        not contract_symbol or interval not in interval_ms
        or isinstance(limit, bool) or not isinstance(limit, int) or limit < 1
    ):
        raise HTTPException(status_code=400, detail="Invalid futures mark-price candle request")
    if limit > 8640:
        raise HTTPException(status_code=400, detail="Historical mark-price candle limit exceeds 90-day 15m research window")
    candle_ms = interval_ms[interval]
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    target_rows = limit + 3
    start_ms = max(0, ((now_ms // candle_ms) - target_rows - 20) * candle_ms)
    cursor = start_ms
    received: dict[int, dict[str, Any]] = {}
    page_number = 0
    # Toobit mark-price kline supports up to 2,000 rows per request.
    # Use the documented maximum, then stop safely if the exchange repeats its
    # latest retained page when the requested start predates available history.
    page_limit = 2000
    page_span_ms = page_limit * candle_ms
    max_pages = min(10, max(1, (target_rows + page_limit - 1) // page_limit + 1))
    while cursor < now_ms and len(received) < target_rows and page_number < max_pages:
        end_ms = min(now_ms, cursor + page_span_ms)
        raw = await toobit_get(
            f"/quote/v1/markPrice/klines?symbol={contract_symbol}&interval={interval}"
            f"&from={cursor}&to={end_ms}&limit={page_limit}"
        )
        page_number += 1
        try:
            page = normalize_toobit_mark_price_klines(
                raw, interval_ms=candle_ms, now_ms=now_ms, limit=page_limit
            )
        except ValueError as exc:
            logger.warning(
                "Toobit futures mark-price candle page rejected symbol=%s interval=%s page=%s reason=%s",
                contract_symbol, interval, page_number, str(exc)
            )
            raise HTTPException(status_code=502, detail="Invalid Toobit futures mark-price candles") from exc
        if not page:
            cursor = end_ms
            continue
        # Toobit's `from` boundary is exclusive. Reuse the last returned
        # candle timestamp so the next page begins at the immediately following
        # candle; adding one interval here skips one 15m bar at each page seam.
        next_cursor = max(int(candle["time"]) for candle in page)
        if next_cursor <= cursor:
            # Toobit may return the latest retained page again when the
            # requested start predates its available mark-price history.
            # Stop at the retention boundary and return the valid unique
            # candles already collected instead of failing the whole report.
            logger.info(
                "Toobit mark-price history retention boundary reached symbol=%s interval=%s page=%s received=%s",
                contract_symbol, interval, page_number, len(received)
            )
            break
        for candle in page:
            received[int(candle["time"])] = candle
        cursor = next_cursor
    candles = [received[stamp] for stamp in sorted(received)][-limit:]
    if len(candles) < limit:
        logger.debug(
            "Toobit mark-price history shorter than requested symbol=%s interval=%s requested=%s received=%s pages=%s",
            contract_symbol, interval, limit, len(candles), page_number
        )
    return candles


@app.get("/api/private/toobit/multi-agent-research/{symbol}")
async def toobit_multi_agent_research_readonly(
    symbol: str,
    authorization: str | None = Header(default=None),
):
    """Run deterministic research against fresh Toobit data; never mutate the exchange."""
    _require_internal_admin(authorization)
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,40}", symbol):
        raise HTTPException(status_code=400, detail="Invalid futures symbol")
    futures_symbol = toobit_futures_symbol(symbol)
    if not futures_symbol:
        raise HTTPException(status_code=400, detail="Unsupported Toobit USDT-M futures symbol")

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    market_jobs = await asyncio.gather(
        fetch_closed_futures_mark_price_candles(futures_symbol, "5m", limit=100),
        fetch_closed_futures_mark_price_candles(futures_symbol, "15m", limit=100),
        fetch_closed_futures_mark_price_candles(futures_symbol, "1h", limit=100),
        optional_toobit_get(f"/api/v1/futures/fundingRate?symbol={futures_symbol}"),
        optional_toobit_get(f"/quote/v1/depth?symbol={futures_symbol}&limit=20"),
        optional_toobit_get(f"/quote/v1/openInterest?symbol={futures_symbol}"),
        return_exceptions=True,
    )
    candle_5m, candle_15m, candle_1h, funding_payload, depth_payload, oi_payload = market_jobs
    candles = {
        "5m": candle_5m if isinstance(candle_5m, list) else [],
        "15m": candle_15m if isinstance(candle_15m, list) else [],
        "1h": candle_1h if isinstance(candle_1h, list) else [],
    }
    funding = funding_rate_value(funding_payload, futures_symbol)
    spread_bps, imbalance = orderbook_metrics(depth_payload, now_ms=now_ms)
    oi_value = parse_open_interest_value(oi_payload, futures_symbol)
    oi_delta = None
    if oi_value is not None and candles["15m"]:
        oi_sample = update_oi_history(
            futures_symbol, oi_value, candles["15m"][-1]["close"], now_ms=now_ms
        )
        oi_delta = open_interest_delta(oi_sample)

    portfolio = await read_live_portfolio_analytics(
        response=Response(), authorization=authorization
    )
    positions = portfolio.get("positions")
    if not isinstance(positions, list):
        positions = None
    wallet_balance = portfolio.get("wallet_balance_usdt")
    available_margin = portfolio.get("available_margin_usdt")
    # Open risk is only known to be zero when there are no live positions.
    # With any open position, risk-to-protection is deliberately unknown and blocks.
    try:
        order_margin = float(portfolio.get("order_margin_usdt"))
        if not math.isfinite(order_margin) or order_margin < 0:
            order_margin = None
    except (TypeError, ValueError, OverflowError):
        order_margin = None
    open_risk = 0.0 if positions == [] and order_margin == 0.0 and portfolio.get("status") == "complete" else None
    risk_base = wallet_balance
    account = {
        "equity_usdt": risk_base,
        "available_margin_usdt": available_margin,
        "open_risk_usdt": open_risk,
        "max_open_risk_pct": configured_risk_fraction(
            os.getenv("SAMER_RESEARCH_MAX_OPEN_RISK_PCT")
        ),
        "per_trade_risk_pct": configured_risk_fraction(
            os.getenv("SAMER_RESEARCH_PER_TRADE_RISK_PCT")
        ),
    }
    snapshot = {
        "generated_at_ms": now_ms,
        "symbol": futures_symbol,
        "market": {
            "candles": candles,
            "funding_rate": funding,
            "spread_bps": spread_bps,
            "orderbook_imbalance": imbalance,
            "open_interest_change_pct": oi_delta,
        },
        "account": account,
    }
    result = evaluate_multi_agent_research(snapshot, now_ms=now_ms)
    result["data_sources"] = {
        "candles": "Toobit public mark-price closed candles (5m/15m/1h)",
        "funding": "Toobit public futures fundingRate",
        "orderbook": "Toobit public depth; top 10 levels",
        "open_interest": "Toobit public openInterest; measured delta over 5–15 minutes",
        "account": "Toobit authenticated read-only futures balance and positions",
    }
    result["data_quality"] = {
        "candle_counts": {key: len(value) for key, value in candles.items()},
        "funding_available": funding is not None,
        "orderbook_available": spread_bps is not None and imbalance is not None,
        "open_interest_delta_available": oi_delta is not None,
        "portfolio_status": portfolio.get("status"),
        "portfolio_position_count": len(positions) if positions is not None else None,
        "portfolio_complete": portfolio.get("status") == "complete",
        "open_orders_margin_usdt": order_margin,
        "risk_policy_configured": (
            account["max_open_risk_pct"] is not None
            and account["per_trade_risk_pct"] is not None
        ),
        "risk_equity_basis": "TOOBIT_WALLET_BALANCE_PROXY",
    }
    result["account_risk_note"] = (
        "Wallet balance is used as a conservative capital proxy, not exchange-reported equity. "
        "Risk-policy or account-data gaps are advisory warnings in research and do not authorize execution. "
        "Any future execution must independently pass exchange, margin, position, protection, and kill-switch gates."
    )
    result["checked_at"] = datetime.now(timezone.utc).isoformat()
    result["endpoint_mode"] = "AUTHENTICATED_READ_ONLY"
    result["exchange_mutations"] = 0
    result["live_order_submission"] = False
    result["reverse_entries_allowed"] = False
    return result


@app.get("/api/private/toobit/adaptive-audit")
async def toobit_adaptive_position_audit_readonly(
    authorization: str | None = Header(default=None),
):
    """Authenticated read-only adaptive audit; never amends protection or submits orders."""
    _require_internal_admin(authorization)

    async def read_market(symbol: str) -> dict[str, Any]:
        # Use the futures mark-price candle endpoint with the contract symbol.
        # Spot quote klines do not exist for every listed futures contract.
        candles = await fetch_closed_futures_mark_price_candles(symbol, "15m", limit=100)
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        return build_adaptive_market_snapshot(
            candles, interval_ms=900_000, now_ms=now_ms, atr_period=14
        )

    result = await run_read_only_adaptive_position_audit(
        positions_reader=get_live_open_positions_readonly,
        protection_reader=lambda: audit_live_position_protection(authorization=authorization),
        market_reader=read_market,
        interval_ms=900_000,
    )
    return {
        **result,
        "endpoint_mode": "READ_ONLY",
        "market_interval": "15m",
        "exchange_mutations": 0,
        "live_order_submission": False,
    }


@app.get("/api/private/toobit/adaptive-shadow/history")
async def toobit_adaptive_shadow_history_readonly(
    authorization: str | None = Header(default=None),
    limit: int = Query(100, ge=1, le=500),
):
    """Return aggregate-only persisted shadow history; never expose position-level data."""
    _require_internal_admin(authorization)
    rows = persistence.list_adaptive_shadow_summaries(limit=limit)
    return {
        "mode": "READ_ONLY_SHADOW_HISTORY",
        "storage_configured": persistence.sqlite_enabled(),
        "records": rows,
        "record_count": len(rows),
        "exchange_mutations": 0,
        "live_order_submission": False,
        "reverse_entries_allowed": False,
    }


@app.get("/api/private/toobit/adaptive-shadow")
async def toobit_adaptive_shadow_readonly(
    authorization: str | None = Header(default=None),
):
    """Authenticated read-only shadow log from the same live audit snapshot."""
    _require_internal_admin(authorization)
    audit_result = await toobit_adaptive_position_audit_readonly(
        authorization=authorization
    )
    shadow_result = record_adaptive_shadow_audit_result(
        audit_result,
        event_id=f"live-audit-{uuid.uuid4().hex}",
        observed_at=datetime.now(timezone.utc).isoformat(),
    )
    return {
        **shadow_result,
        "market_interval": "15m",
        "exchange_mutations": 0,
        "live_order_submission": False,
        "reverse_entries_allowed": False,
    }


async def run_adaptive_audit_worker_cycle(authorization: str) -> dict[str, Any]:
    """Worker callback; same authenticated read-only path as the private endpoint."""
    return await toobit_adaptive_position_audit_readonly(authorization=authorization)


def trend_direction(candles: list[dict]) -> str:
    if len(candles) < 30:
        return "UNKNOWN"
    closes = [x["close"] for x in candles]
    fast, slow = ema(closes[-60:], 9), ema(closes[-60:], 21)
    if fast > slow and closes[-1] > fast:
        return "UP"
    if fast < slow and closes[-1] < fast:
        return "DOWN"
    return "SIDEWAYS"


@app.get("/api/analysis/signal/{symbol}")
async def analysis_signal(
    symbol: str,
    interval: str = Query("15m", pattern="^(1m|3m|5m|15m|30m|1h|2h|4h|6h|8h|12h|1d)$"),
):
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,40}", symbol):
        raise HTTPException(status_code=400, detail="Invalid futures symbol")

    candles = await fetch_closed_candles(symbol, interval)
    if len(candles) < 30:
        raise HTTPException(status_code=502, detail=f"Not enough closed candles for analysis: {len(candles)}")

    # Higher-timeframe confirmation is fetched independently from public Toobit candles.
    higher = await fetch_closed_candles(symbol, "1h")
    higher2 = await fetch_closed_candles(symbol, "4h")
    if len(higher) < 30 or len(higher2) < 30:
        raise HTTPException(status_code=502, detail="Not enough higher-timeframe candles for confirmation")

    # Read a current REST snapshot. Toobit's "t" field is matching/transaction
    # time, not the time the book snapshot was generated.
    futures_symbol = toobit_futures_symbol(symbol)
    if not futures_symbol:
        raise HTTPException(status_code=400, detail="Unsupported Toobit USDT-M futures symbol")

    depth_data = await optional_toobit_get(
        f"/quote/v1/depth?symbol={futures_symbol}&limit=20"
    )
    depth_received_at_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    bid_qty = ask_qty = total_depth = 0.0
    imbalance = None
    depth_age_ms = None
    depth_matching_time_age_ms = None
    orderbook_source = "UNAVAILABLE"
    orderbook_fallback_status = "NOT_REQUESTED"
    orderbook_fallback_age_ms = None
    orderbook_fallback_exchange_time_age_ms = None

    if isinstance(depth_data, dict) and isinstance(depth_data.get("b"), list) and isinstance(depth_data.get("a"), list):
        try:
            def valid_level_quantity(level):
                if not isinstance(level, list) or len(level) < 2:
                    return 0.0
                price, quantity = float(level[0]), float(level[1])
                if not math.isfinite(price) or price <= 0 or not math.isfinite(quantity) or quantity < 0:
                    return 0.0
                return quantity

            bid_qty = sum(valid_level_quantity(level) for level in depth_data["b"][:10])
            ask_qty = sum(valid_level_quantity(level) for level in depth_data["a"][:10])
            total_depth = bid_qty + ask_qty
            now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
            depth_stamp = int(depth_data.get("t") or 0)
            depth_matching_time_age_ms = now_ms - depth_stamp if depth_stamp else None
            depth_age_ms = now_ms - depth_received_at_ms
            if (
                depth_matching_time_age_ms is not None
                and depth_matching_time_age_ms >= -5000
                and 0 <= depth_age_ms <= 30000
                and math.isfinite(total_depth) and total_depth > 0
            ):
                imbalance = (bid_qty - ask_qty) / total_depth
                orderbook_source = "DEPTH"
        except (TypeError, ValueError, IndexError, OverflowError):
            imbalance = None

    funding_data, oi_data, ratio_data = await asyncio.gather(
        optional_toobit_get(f"/api/v1/futures/fundingRate?symbol={futures_symbol}"),
        optional_toobit_get(f"/quote/v1/openInterest?symbol={futures_symbol}"),
        optional_toobit_get(f"/quote/v1/globalLongShortAccountRatio?symbol={futures_symbol}&period=15m&limit=10"),
    )

    # Re-check the snapshot after the other market requests complete so a slow
    # funding/OI endpoint cannot make an earlier depth response appear fresh.
    if orderbook_source == "DEPTH":
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        depth_age_ms = now_ms - depth_received_at_ms
        depth_stamp = int(depth_data.get("t") or 0) if isinstance(depth_data, dict) else 0
        depth_matching_time_age_ms = now_ms - depth_stamp if depth_stamp else None
        if (
            not 0 <= depth_age_ms <= 30000
            or depth_matching_time_age_ms is None
            or depth_matching_time_age_ms < -5000
        ):
            imbalance = None
            orderbook_source = "UNAVAILABLE"

    if imbalance is None:
        orderbook_fallback_status = "NO_RESPONSE"
        book_ticker_data = await optional_toobit_get(
            f"/quote/v1/contract/ticker/bookTicker?symbol={futures_symbol}"
        )
        ticker_now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        ticker_rows = (
            book_ticker_data if isinstance(book_ticker_data, list)
            else [book_ticker_data] if isinstance(book_ticker_data, dict) else []
        )
        book_ticker = next(
            (row for row in ticker_rows
             if isinstance(row, dict) and row.get("s") == futures_symbol),
            None,
        )
        if book_ticker:
            try:
                ticker_stamp = int(book_ticker.get("t") or 0)
                ticker_exchange_time_age_ms = ticker_now_ms - ticker_stamp if ticker_stamp else None
                orderbook_fallback_exchange_time_age_ms = ticker_exchange_time_age_ms
                orderbook_fallback_age_ms = ticker_exchange_time_age_ms
                bid_price = float(book_ticker.get("b"))
                ask_price = float(book_ticker.get("a"))
                bid_size = float(book_ticker.get("bq"))
                ask_size = float(book_ticker.get("aq"))
                size_total = bid_size + ask_size
                if ticker_exchange_time_age_ms is None or not -5000 <= ticker_exchange_time_age_ms <= 30000:
                    orderbook_fallback_status = "STALE_OR_INVALID_EXCHANGE_TIME"
                elif not (
                    math.isfinite(bid_price) and math.isfinite(ask_price)
                    and math.isfinite(bid_size) and math.isfinite(ask_size)
                    and 0 < bid_price <= ask_price
                    and bid_size > 0 and ask_size > 0 and size_total > 0
                ):
                    orderbook_fallback_status = "INVALID_BOOK_FIELDS"
                else:
                    imbalance = (bid_size - ask_size) / size_total
                    depth_age_ms = ticker_exchange_time_age_ms
                    depth_matching_time_age_ms = None
                    orderbook_source = "FUTURES_BOOK_TICKER_FALLBACK"
                    orderbook_fallback_status = "ACCEPTED"
            except (TypeError, ValueError, OverflowError):
                orderbook_fallback_status = "INVALID_BOOK_FIELDS"

    if imbalance is None:
        logger.warning(
            "LIVE_ORDERBOOK_CONTEXT_UNAVAILABLE symbol=%s response_shape_ok=%s "
            "bid_levels=%s ask_levels=%s depth_matching_time_age_ms=%s "
            "snapshot_age_ms=%s bid_qty=%s ask_qty=%s total_qty=%s fallback_status=%s",
            futures_symbol,
            isinstance(depth_data, dict) and isinstance(depth_data.get("b"), list) and isinstance(depth_data.get("a"), list),
            len(depth_data.get("b", [])) if isinstance(depth_data, dict) and isinstance(depth_data.get("b"), list) else None,
            len(depth_data.get("a", [])) if isinstance(depth_data, dict) and isinstance(depth_data.get("a"), list) else None,
            depth_matching_time_age_ms, depth_age_ms, bid_qty, ask_qty, total_depth,
            orderbook_fallback_status,
        )
        raise HTTPException(status_code=502, detail="Toobit order book unavailable or invalid")
    funding_rows = funding_data if isinstance(funding_data, list) else [funding_data] if isinstance(funding_data, dict) else []
    funding = next((x for x in funding_rows if x.get("symbol") == futures_symbol), None) if futures_symbol else None
    if isinstance(oi_data, dict):
        oi_rows = oi_data.get("openInterestList", [])
        if not oi_rows and oi_data.get("symbol") == futures_symbol and oi_data.get("size") is not None:
            oi_rows = [oi_data]
        if not oi_rows and isinstance(oi_data.get("data"), dict):
            nested_oi = oi_data["data"]
            oi_rows = [nested_oi] if nested_oi.get("symbol") == futures_symbol else []
    else:
        oi_rows = []
    open_interest_item = next((x for x in oi_rows if x.get("symbol") == futures_symbol), None) if futures_symbol else None
    ratio_rows = ratio_data if isinstance(ratio_data, list) else ratio_data.get("data", []) if isinstance(ratio_data, dict) else []
    latest_ratio = ratio_rows[-1] if ratio_rows else None

    closes = [x["close"] for x in candles]
    volumes = [x["volume"] for x in candles]
    ema_fast = ema(closes[-60:], 9)
    ema_slow = ema(closes[-60:], 21)
    rsi_value = rsi(closes, 14)
    avg_volume = sum(volumes[-21:-1]) / 20
    volume_ratio = volumes[-1] / avg_volume if avg_volume > 0 else 0.0

    # Simple rolling levels, excluding the signal candle.
    prior = candles[-21:-1]
    support = min(x["low"] for x in prior)
    resistance = max(x["high"] for x in prior)
    last_price = closes[-1]
    support_distance_pct = ((last_price - support) / last_price * 100) if last_price else 0.0
    resistance_distance_pct = ((resistance - last_price) / last_price * 100) if last_price else 0.0

    h1_trend, h4_trend = trend_direction(higher), trend_direction(higher2)
    score = 0
    reasons = []
    if ema_fast > ema_slow:
        score += 1
        reasons.append("EMA 9 بالاتر از EMA 21")
    else:
        score -= 1
        reasons.append("EMA 9 پایین‌تر از EMA 21")
    if rsi_value >= 55:
        score += 1
        reasons.append("RSI بالاتر از 55")
    elif rsi_value <= 45:
        score -= 1
        reasons.append("RSI پایین‌تر از 45")
    else:
        reasons.append("RSI در محدوده خنثی")
    if volume_ratio >= 1.2:
        reasons.append("حجم کندل اخیر بالاتر از میانگین است")
    if imbalance >= 0.15:
        score += 1
        reasons.append("برتری حجم سفارش‌های خرید در ۱۰ سطح اول")
    elif imbalance <= -0.15:
        score -= 1
        reasons.append("برتری حجم سفارش‌های فروش در ۱۰ سطح اول")
    else:
        reasons.append("دفتر سفارش برتری واضحی ندارد")

    aligned_up = h1_trend == "UP" and h4_trend == "UP"
    aligned_down = h1_trend == "DOWN" and h4_trend == "DOWN"
    if aligned_up:
        score += 1
        reasons.append("روند ۱ساعته و ۴ساعته صعودی و هم‌جهت")
    elif aligned_down:
        score -= 1
        reasons.append("روند ۱ساعته و ۴ساعته نزولی و هم‌جهت")
    else:
        reasons.append("تایم‌فریم‌های بالاتر هم‌جهت نیستند")

    # Require multiple confirmations; otherwise stay neutral.
    if score >= 3 and aligned_up and imbalance > 0:
        signal = "LONG"
    elif score <= -3 and aligned_down and imbalance < 0:
        signal = "SHORT"
    else:
        signal = "NEUTRAL"

    return {
        "status": "ok",
        "mode": "PAPER_ANALYSIS_ONLY",
        "symbol": symbol,
        "interval": interval,
        "signal": signal,
        "score": score,
        "orderbook_source": orderbook_source,
        "orderbook_snapshot_age_ms": depth_age_ms,
        "orderbook_matching_time_age_ms": depth_matching_time_age_ms,
        "orderbook_fallback_status": orderbook_fallback_status,
        "orderbook_fallback_exchange_time_age_ms": orderbook_fallback_age_ms,
        "orderbook_fallback_exchange_time_age_ms": orderbook_fallback_exchange_time_age_ms,
        "indicators": {
            "last_closed_price": last_price,
            "ema9": round(ema_fast, 8),
            "ema21": round(ema_slow, 8),
            "rsi14": round(rsi_value, 2),
            "volume_ratio": round(volume_ratio, 3),
            "orderbook_imbalance": round(imbalance, 4),
            "bid_depth_top10": round(bid_qty, 8),
            "ask_depth_top10": round(ask_qty, 8),
            "support": round(support, 8),
            "resistance": round(resistance, 8),
            "support_distance_pct": round(support_distance_pct, 3),
            "resistance_distance_pct": round(resistance_distance_pct, 3),
            "trend_1h": h1_trend,
            "trend_4h": h4_trend,
            "higher_timeframe_confirmed": aligned_up or aligned_down,
            "funding_rate": funding.get("rate") if funding else None,
            "funding_period": funding.get("period") if funding else None,
            "open_interest": open_interest_item.get("size") if open_interest_item else None,
            "long_short_ratio": latest_ratio.get("longShortRatio") if latest_ratio else None,
            "long_account_ratio": latest_ratio.get("longAccount") if latest_ratio else None,
            "short_account_ratio": latest_ratio.get("shortAccount") if latest_ratio else None,
        },
        "reasons": reasons,
        "candles_used": len(candles),
        "last_closed_candle_time": candles[-1]["time"],
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "warning": "سیگنال آزمایشی چندعاملی است؛ پیش‌بینی قطعی نیست و سفارش واقعی ثبت نمی‌کند."
    }



def summarize_backtest_trades(trades, position_notional_pct=BACKTEST_POSITION_NOTIONAL_PCT):
    if (isinstance(position_notional_pct, bool) or not isinstance(position_notional_pct, (int, float))
            or not math.isfinite(position_notional_pct) or not 0 < position_notional_pct <= 100):
        raise ValueError("position_notional_pct_must_be_between_0_and_100")
    returns = [float(t.get("net_return_pct", 0.0)) for t in trades]
    if not all(math.isfinite(value) for value in returns):
        raise ValueError("backtest_trade_returns_must_be_finite")
    wins = [x for x in returns if x > 0]
    losses = [x for x in returns if x <= 0]
    equity = peak = 100.0
    max_drawdown = 0.0
    max_consecutive_losses = consecutive_losses = 0
    for value in returns:
        equity *= 1.0 + (value * position_notional_pct / 10000.0)
        peak = max(peak, equity)
        if peak > 0:
            max_drawdown = max(max_drawdown, (peak - equity) / peak * 100.0)
        if value <= 0:
            consecutive_losses += 1
            max_consecutive_losses = max(max_consecutive_losses, consecutive_losses)
        else:
            consecutive_losses = 0
    gross_loss = abs(sum(losses))
    mean_return = sum(returns) / len(returns) if returns else 0.0
    variance = sum((value - mean_return) ** 2 for value in returns) / len(returns) if returns else 0.0
    return_stddev = math.sqrt(variance)
    downside_deviation = math.sqrt(
        sum(min(value, 0.0) ** 2 for value in returns) / len(returns)
    ) if returns else 0.0
    # Ratios are per-trade, not annualized; trades have irregular holding periods.
    sharpe_per_trade = mean_return / return_stddev if return_stddev > 0 else None
    sortino_per_trade = mean_return / downside_deviation if downside_deviation > 0 else None
    return {
        "trades": len(returns),
        "position_notional_pct": round(position_notional_pct, 2),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round(len(wins) / len(returns) * 100.0, 2) if returns else 0.0,
        "net_compounded_return_pct": round(equity - 100.0, 4),
        "average_net_return_pct": round(mean_return, 4),
        "average_win_pct": round(sum(wins) / len(wins), 4) if wins else 0.0,
        "average_loss_pct": round(sum(losses) / len(losses), 4) if losses else 0.0,
        "best_trade_pct": round(max(returns), 4) if returns else 0.0,
        "worst_trade_pct": round(min(returns), 4) if returns else 0.0,
        "return_stddev_pct_per_trade": round(return_stddev, 4),
        "downside_deviation_pct_per_trade": round(downside_deviation, 4),
        "sharpe_ratio_per_trade": round(sharpe_per_trade, 4) if sharpe_per_trade is not None else None,
        "sortino_ratio_per_trade": round(sortino_per_trade, 4) if sortino_per_trade is not None else None,
        "max_consecutive_losses": max_consecutive_losses,
        "expectancy_pct_per_trade": round(mean_return, 4),
        "profit_factor": round(sum(wins) / gross_loss, 4) if gross_loss > 0 else None,
        "max_drawdown_pct_closed_trade_path": round(max_drawdown, 4),
    }


def rolling_out_of_sample_evaluation(trades, candles, initial_train_fraction=0.5, folds=5):
    """Evaluate fixed strategy trades in expanding-window chronological OOS folds.

    Trades crossing a test-window boundary are excluded to avoid future-window
    exit prices leaking into the current fold.
    """
    if not isinstance(candles, list) or len(candles) < 10:
        return {
            "method": "expanding_window_rolling_out_of_sample_fixed_strategy",
            "status": "insufficient_candles",
            "folds_requested": folds,
            "folds_evaluated": 0,
            "windows": [],
            "aggregated_out_of_sample": summarize_backtest_trades([]),
            "stability_summary": {
                "active_folds": 0, "positive_folds": 0, "positive_fold_rate_pct": None,
                "median_fold_return_pct": None, "best_fold_return_pct": None,
                "worst_fold_return_pct": None, "fold_return_stddev_pct": None,
            },
            "excluded_boundary_trades": 0,
        }
    if isinstance(folds, bool) or not isinstance(folds, int) or folds < 2 or folds > 10:
        raise ValueError("folds must be an integer between 2 and 10")
    if (isinstance(initial_train_fraction, bool)
            or not isinstance(initial_train_fraction, (int, float))
            or not math.isfinite(initial_train_fraction)
            or not 0.2 <= initial_train_fraction < 0.8):
        raise ValueError("initial_train_fraction must be between 0.2 and 0.8")
    initial_end = max(2, min(len(candles) - 1, int(len(candles) * initial_train_fraction)))
    remaining = len(candles) - initial_end
    windows = []
    aggregate = []
    excluded_boundary = 0
    for fold_index in range(folds):
        start_index = initial_end + (remaining * fold_index) // folds
        end_index = initial_end + (remaining * (fold_index + 1)) // folds
        if end_index <= start_index:
            continue
        start_time = candles[start_index]["time"]
        end_time = candles[end_index - 1]["time"]
        training = [trade for trade in trades if trade.get("exit_time", 0) < start_time]
        test = [
            trade for trade in trades
            if trade.get("entry_time", -1) >= start_time
            and trade.get("exit_time", float("inf")) <= end_time
        ]
        crossing = [
            trade for trade in trades
            if trade.get("entry_time", -1) >= start_time
            and trade.get("entry_time", -1) <= end_time
            and trade.get("exit_time", float("inf")) > end_time
        ]
        excluded_boundary += len(crossing)
        aggregate.extend(test)
        windows.append({
            "fold": fold_index + 1,
            "test_start_ms": start_time,
            "test_end_ms": end_time,
            "training": summarize_backtest_trades(training),
            "out_of_sample": summarize_backtest_trades(test),
            "excluded_boundary_trades": len(crossing),
        })
    aggregate.sort(key=lambda trade: trade.get("entry_time", 0))
    fold_returns = [
        float(window["out_of_sample"]["net_compounded_return_pct"])
        for window in windows
        if window["out_of_sample"]["trades"] > 0
    ]
    fold_mean = sum(fold_returns) / len(fold_returns) if fold_returns else None
    fold_stddev = (
        math.sqrt(sum((value - fold_mean) ** 2 for value in fold_returns) / len(fold_returns))
        if fold_returns else None
    )
    stability_summary = {
        "active_folds": len(fold_returns),
        "positive_folds": sum(value > 0 for value in fold_returns),
        "positive_fold_rate_pct": round(
            sum(value > 0 for value in fold_returns) / len(fold_returns) * 100.0, 2
        ) if fold_returns else None,
        "median_fold_return_pct": round(
            sorted(fold_returns)[len(fold_returns) // 2]
            if len(fold_returns) % 2 else
            (sorted(fold_returns)[len(fold_returns) // 2 - 1] + sorted(fold_returns)[len(fold_returns) // 2]) / 2,
            4
        ) if fold_returns else None,
        "best_fold_return_pct": round(max(fold_returns), 4) if fold_returns else None,
        "worst_fold_return_pct": round(min(fold_returns), 4) if fold_returns else None,
        "fold_return_stddev_pct": round(fold_stddev, 4) if fold_stddev is not None else None,
    }
    return {
        "method": "expanding_window_rolling_out_of_sample_fixed_strategy",
        "status": "ok" if windows else "insufficient_windows",
        "initial_train_fraction": round(float(initial_train_fraction), 3),
        "folds_requested": folds,
        "folds_evaluated": len(windows),
        "parameter_optimization": "none; fixed EMA/RSI/ATR rules used in every window",
        "windows": windows,
        "aggregated_out_of_sample": summarize_backtest_trades(aggregate),
        "stability_summary": stability_summary,
        "excluded_boundary_trades": excluded_boundary,
        "warning": "Fixed-parameter rolling out-of-sample evaluation, not parameter optimization. Trades crossing a test-window boundary are excluded to avoid using future-window exits.",
    }


def chronological_holdout_evaluation(trades, candles, split_fraction=0.70, minimum_oos_trades=20):
    """Split trades without allowing a position to straddle the in-sample/OOS boundary."""
    if not isinstance(candles, list) or len(candles) < 2:
        raise ValueError("holdout_requires_candles")
    if (isinstance(split_fraction, bool) or not isinstance(split_fraction, (int, float))
            or not math.isfinite(split_fraction) or not 0.5 <= split_fraction <= 0.9):
        raise ValueError("split_fraction_must_be_between_0.5_and_0.9")
    if isinstance(minimum_oos_trades, bool) or not isinstance(minimum_oos_trades, int) or minimum_oos_trades < 1:
        raise ValueError("minimum_oos_trades_must_be_positive")
    split_index = min(len(candles) - 1, max(1, int((len(candles) - 1) * split_fraction)))
    split_time = candles[split_index]["time"]
    in_sample = [
        trade for trade in trades
        if trade.get("entry_time", float("inf")) < split_time
        and trade.get("exit_time", float("inf")) < split_time
    ]
    out_of_sample = [
        trade for trade in trades
        if trade.get("entry_time", float("inf")) >= split_time
        and trade.get("exit_time", float("inf")) <= candles[-1]["time"]
    ]
    crossing = [
        trade for trade in trades
        if trade.get("entry_time", float("inf")) < split_time
        and trade.get("exit_time", float("-inf")) >= split_time
    ]
    oos_summary = summarize_backtest_trades(out_of_sample)
    sample_status = "adequate_for_screening_only" if oos_summary["trades"] >= minimum_oos_trades else "insufficient_sample"
    return {
        "method": "chronological_70_30_holdout_fixed_strategy",
        "split_time_ms": split_time,
        "split_time_utc": datetime.fromtimestamp(split_time / 1000, tz=timezone.utc).isoformat(),
        "parameter_optimization": "none; fixed rules used in both periods",
        "minimum_oos_trades_for_screening": minimum_oos_trades,
        "sample_status": sample_status,
        "in_sample": summarize_backtest_trades(in_sample),
        "out_of_sample": oos_summary,
        "excluded_boundary_trades": len(crossing),
        "warning": ("Holdout sample is below the minimum screening threshold; do not infer strategy quality from this small sample. "
                    "Even an adequate sample is historical screening, not proof of future profitability."),
    }


@app.get("/api/analysis/adaptive-backtest/{symbol}")
async def adaptive_strategy_backtest(
    symbol: str,
    interval: str = Query("15m", pattern="^15m$"),
    # Fetch the larger historical window through Toobit's documented 2,000-row pages.
    # Leave three rows for closed-candle normalization.
    limit: int = Query(1000, ge=80, le=8640),
    fee_bps_per_side: float = Query(5.0, ge=0, le=100),
    slippage_bps_per_side: float = Query(2.0, ge=0, le=100),
    compare_stop_geometry: bool = Query(False),
    compare_exit_geometry: bool = Query(False),
    compare_freqtrade_reference: bool = Query(False),
):
    """Cost-aware adaptive strategy backtest with chronological holdout; no exchange mutations."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,40}", symbol):
        raise HTTPException(status_code=400, detail="Invalid futures symbol")
    futures_symbol = toobit_futures_symbol(symbol)
    if not futures_symbol:
        raise HTTPException(status_code=400, detail="Unsupported Toobit USDT-M futures symbol")
    # Toobit exposes a bounded recent mark-price window. Merge it with the
    # durable 90-day research store, which is populated by a read-only worker.
    exchange_fetch_limit = backtest_exchange_fetch_limit(limit)
    exchange_candles = await fetch_closed_futures_mark_price_candles(
        futures_symbol, interval, limit=exchange_fetch_limit
    )
    try:
        stored_candles = await asyncio.to_thread(
            load_market_candle_history, futures_symbol, interval,
            limit=limit,
        )
    except Exception as history_exc:
        logger.warning(
            "ADAPTIVE_BACKTEST_PERSISTED_HISTORY_UNAVAILABLE symbol=%s error=%s",
            futures_symbol, type(history_exc).__name__,
        )
        stored_candles = []
    candles = merge_market_candle_history(
        stored_candles, exchange_candles, limit=limit
    )
    if not isinstance(candles, list) or len(candles) < 80:
        raise HTTPException(status_code=502, detail="Not enough closed candles for adaptive backtest")
    interval_ms = {
        "1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000,
        "30m": 1_800_000, "1h": 3_600_000, "2h": 7_200_000,
        "4h": 14_400_000, "6h": 21_600_000, "8h": 28_800_000,
        "12h": 43_200_000, "1d": 86_400_000,
    }[interval]
    quality = candle_sequence_quality(
        candles, interval_ms, int(datetime.now(timezone.utc).timestamp() * 1000)
    )
    if quality.get("status") != "ok":
        raise HTTPException(status_code=502, detail="Adaptive backtest candle sequence is stale or incomplete")
    funding_events = []
    funding_status = "UNAVAILABLE"
    try:
        funding_payload = await optional_toobit_get(
            f"/api/v1/futures/historyFundingRate?symbol={futures_symbol}&limit=1000"
        )
    except Exception as funding_exc:
        logger.warning("ADAPTIVE_BACKTEST_FUNDING_UNAVAILABLE symbol=%s error=%s", futures_symbol, type(funding_exc).__name__)
        funding_payload = None
    raw_funding = funding_payload if isinstance(funding_payload, list) else []
    invalid_funding_event_count = 0
    for row in raw_funding:
        try:
            if row.get("symbol") == futures_symbol:
                stamp, rate = int(row.get("settleTime")), float(row.get("settleRate"))
                period = str(row.get("period") or "").strip().upper()
                if stamp > 0 and math.isfinite(rate):
                    funding_events.append({"time": stamp, "rate": rate, "period": period})
                else:
                    invalid_funding_event_count += 1
        except (AttributeError, TypeError, ValueError, OverflowError):
            invalid_funding_event_count += 1
    funding_events.sort(key=lambda item: item["time"])
    funding_coverage = funding_coverage_summary(
        candles, funding_events, requested=True,
        invalid_event_count=invalid_funding_event_count,
    )
    funding_coverage_verified = (
        funding_coverage.get("coverage_completeness") == "verified_complete"
    )
    if funding_events:
        funding_status = (
            "VERIFIED_COMPLETE" if funding_coverage_verified
            else "AVAILABLE_PARTIAL_POSSIBLE"
        )
    try:
        backtest_function = (
            compare_samer_to_freqtrade_reference if compare_freqtrade_reference
            else compare_exit_geometry_out_of_sample if compare_exit_geometry
            else compare_stop_geometry_out_of_sample if compare_stop_geometry
            else run_regime_adaptive_backtest
        )
        result = await _run_adaptive_backtest_cpu(
            backtest_function,
            candles,
            fee_bps_per_side=fee_bps_per_side,
            slippage_bps_per_side=slippage_bps_per_side,
            funding_events=funding_events,
            funding_coverage_verified=funding_coverage_verified,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"adaptive_backtest_invalid:{str(exc)[:100]}") from None
    first_candle_ms = int(candles[0]["time"])
    last_candle_ms = int(candles[-1]["time"])
    return {
        **result,
        "symbol": futures_symbol,
        "interval": interval,
        "candle_quality": quality,
        "historical_coverage": {
            "requested_candles": limit,
            "returned_candles": len(candles),
            "exchange_candles": len(exchange_candles),
            "persisted_candles": len(stored_candles),
            "coverage_pct": round(len(candles) / limit * 100, 2),
            "status": "COMPLETE" if len(candles) >= limit else (
                "PARTIAL_PERSISTENT_HISTORY_BUILDING" if stored_candles else "PARTIAL_EXCHANGE_RETENTION"
            ),
            "source": "PERSISTED_TOOBIT_MARK_PRICE_PLUS_FRESH_EXCHANGE_READ",
            "start_utc": datetime.fromtimestamp(first_candle_ms / 1000, tz=timezone.utc).isoformat(),
            "end_utc": datetime.fromtimestamp(last_candle_ms / 1000, tz=timezone.utc).isoformat(),
            "approximate_days": round((last_candle_ms - first_candle_ms + interval_ms) / 86_400_000, 2),
        },
        "funding": {
            "status": funding_status,
            "events_available": len(funding_events),
            "coverage_completeness": funding_coverage["coverage_completeness"],
            "verification": funding_coverage["verification"],
            "method": "Toobit settlement period + contiguous historical settlement sequence",
        },
        "exchange_mutations": 0,
        "live_order_submission": False,
    }


@app.get("/api/backtest/{symbol}")
async def backtest(
    symbol: str,
    interval: str = Query("15m", pattern="^(1m|3m|5m|15m|30m|1h|2h|4h|6h|8h|12h|1d)$"),
    limit: int = Query(500, ge=100, le=20000),
    fee_bps: float = Query(5.0, ge=0, le=50),
    slippage_bps: float = Query(2.0, ge=0, le=50),
    include_funding: bool = Query(True),
):
    """Educational historical simulation. Uses closed candles only; no live orders."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,40}", symbol):
        raise HTTPException(status_code=400, detail="Invalid futures symbol")
    candles = await fetch_closed_candles(symbol, interval, limit=limit)
    if len(candles) < 80:
        raise HTTPException(status_code=502, detail=f"Not enough closed candles: {len(candles)}")

    funding_events = []
    funding_status = "disabled" if not include_funding else "unavailable"
    futures_symbol = toobit_futures_symbol(symbol)
    if include_funding and futures_symbol:
        funding_payload = await optional_toobit_get(
            f"/api/v1/futures/historyFundingRate?symbol={futures_symbol}&limit=1000"
        )
        raw_funding = funding_payload if isinstance(funding_payload, list) else []
        for row in raw_funding:
            try:
                if row.get("symbol") == futures_symbol:
                    stamp = int(row.get("settleTime"))
                    rate = float(row.get("settleRate"))
                    if stamp > 0 and math.isfinite(rate):
                        funding_events.append({"time": stamp, "rate": rate, "period": str(row.get("period") or "unknown")})
            except (AttributeError, TypeError, ValueError, OverflowError):
                continue
        funding_events.sort(key=lambda x: x["time"])
        if funding_events:
            funding_status = "available_partial_possible"
    closes = [c["close"] for c in candles]
    trades = []
    i = 60
    fee_rate = fee_bps / 10000.0
    slippage_rate = slippage_bps / 10000.0
    # Require a full forward holding window; never open a trade without enough future candles.
    while i < len(candles) - 21:
        hist = candles[max(0, i - 59):i + 1]
        hist_closes = [c["close"] for c in hist]
        fast = ema(hist_closes, 9)
        slow = ema(hist_closes, 21)
        momentum = rsi(closes[:i + 1], 14)
        side = "LONG" if fast > slow and momentum >= 55 else (
            "SHORT" if fast < slow and momentum <= 45 else None
        )
        if side is None:
            i += 1
            continue

        # ATR-based initial risk; entry is the next candle open to avoid look-ahead.
        true_ranges = []
        for j in range(max(1, i - 13), i + 1):
            prev_close = candles[j - 1]["close"]
            c = candles[j]
            true_ranges.append(max(c["high"] - c["low"], abs(c["high"] - prev_close), abs(c["low"] - prev_close)))
        atr = sum(true_ranges) / max(1, len(true_ranges))
        entry_index = i + 1
        entry = candles[entry_index]["open"]
        risk = max(atr * 1.5, entry * 0.001)
        stop = entry - risk if side == "LONG" else entry + risk
        target = entry + risk * 2 if side == "LONG" else entry - risk * 2
        exit_price = candles[min(entry_index + 20, len(candles) - 1)]["close"]
        exit_index = min(entry_index + 20, len(candles) - 1)
        exit_reason = "MAX_HOLD"
        for j in range(entry_index, min(entry_index + 20, len(candles) - 1) + 1):
            c = candles[j]
            if side == "LONG":
                hit_stop, hit_target = c["low"] <= stop, c["high"] >= target
            else:
                hit_stop, hit_target = c["high"] >= stop, c["low"] <= target
            # Conservative handling when both levels fall inside one candle.
            if hit_stop:
                exit_price, exit_index, exit_reason = stop, j, "STOP_LOSS"
                break
            if hit_target:
                exit_price, exit_index, exit_reason = target, j, "TAKE_PROFIT"
                break
        entry_fill = entry * (1 + slippage_rate if side == "LONG" else 1 - slippage_rate)
        exit_fill = exit_price * (1 - slippage_rate if side == "LONG" else 1 + slippage_rate)
        direction = 1 if side == "LONG" else -1
        gross = (exit_fill - entry_fill) / entry_fill * direction
        fees_pct = fee_rate * (entry_fill + exit_fill) / entry_fill * 100.0
        applicable_funding = [
            event["rate"] for event in funding_events
            if candles[entry_index]["time"] < event["time"] <= candles[exit_index]["time"]
        ]
        funding_pct = funding_pnl_pct(side, applicable_funding) if include_funding and funding_events else 0.0
        net_pct = gross * 100.0 - fees_pct + funding_pct
        trades.append({
            "side": side,
            "entry_time": candles[entry_index]["time"],
            "exit_time": candles[exit_index]["time"],
            "entry_price": round(entry_fill, 8),
            "reference_entry_price": round(entry, 8),
            "exit_price": round(exit_fill, 8),
            "reference_exit_price": round(exit_price, 8),
            "exit_reason": exit_reason,
            "funding_events": len(applicable_funding),
            "funding_pnl_pct": round(funding_pct, 5),
            "fees_pct": round(fees_pct, 5),
            "gross_return_pct": round(gross * 100, 4),
            "net_return_pct": round(net_pct, 4),
        })
        i = exit_index + 1

    wins = [t for t in trades if t["net_return_pct"] > 0]
    losses = [t for t in trades if t["net_return_pct"] <= 0]
    gross_profit = sum(t["net_return_pct"] for t in wins)
    gross_loss = abs(sum(t["net_return_pct"] for t in losses))
    equity = peak = 100.0
    max_drawdown = 0.0
    for trade in trades:
        equity *= 1 + (trade["net_return_pct"] * BACKTEST_POSITION_NOTIONAL_PCT / 10000.0)
        peak = max(peak, equity)
        if peak:
            max_drawdown = max(max_drawdown, (peak - equity) / peak * 100)

    coverage_pct = round(len(candles) / limit * 100, 2)
    interval_ms = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000,
                   "30m": 1_800_000, "1h": 3_600_000, "2h": 7_200_000,
                   "4h": 14_400_000, "6h": 21_600_000, "8h": 28_800_000,
                   "12h": 43_200_000, "1d": 86_400_000}[interval]
    candle_quality = candle_sequence_quality(candles, interval_ms, int(datetime.now(timezone.utc).timestamp() * 1000))
    # Chronological holdout excludes any trade whose exit crosses the split.
    chronological_holdout = chronological_holdout_evaluation(trades, candles)
    return {
        "status": "ok" if len(candles) == limit and candle_quality["status"] == "ok" else "partial",
        "mode": "HISTORICAL_BACKTEST_ONLY",
        "symbol": symbol,
        "interval": interval,
        "candles_used": len(candles),
        "candles_requested": limit,
        "missing_candles": max(0, limit - len(candles)),
        "data_completeness_pct": coverage_pct,
        "candle_quality": candle_quality,
        "first_candle_time": candles[0]["time"],
        "last_candle_time": candles[-1]["time"],
        "coverage_start_utc": datetime.fromtimestamp(candles[0]["time"] / 1000, tz=timezone.utc).isoformat(),
        "coverage_end_utc": datetime.fromtimestamp(candles[-1]["time"] / 1000, tz=timezone.utc).isoformat(),
        "strategy": "EMA 9/21 trend + RSI 55/45; next-open entry; ATR 1.5R stop; 2R target; max 20 candles",
        "funding_coverage": funding_coverage_summary(candles, funding_events, include_funding),
        "funding": {
            "requested": include_funding,
            "status": funding_status,
            "events_available": len(funding_events),
            "coverage_start_ms": funding_events[0]["time"] if funding_events else None,
            "coverage_end_ms": funding_events[-1]["time"] if funding_events else None,
            "included_events": sum(t["funding_events"] for t in trades),
            "method": "settleRate applied to entry notional; positive rate means longs pay and shorts receive",
        },
        "assumptions": {
            "fee_per_side_bps": fee_bps,
            "slippage_per_side_bps": slippage_bps,
            "slippage": "adverse entry and exit fill applied",
            "funding": "historical settlement events applied where available; coverage may be partial",
            "intrabar_ambiguity": "stop loss assumed first",
            "position_sizing": f"{BACKTEST_POSITION_NOTIONAL_PCT:.1f}% of current equity per sequential trade; unleveraged; no overlapping positions", 
            "historical_orderbook_and_higher_timeframe_filters": "not included",
        },
        "metrics": {
            **summarize_backtest_trades(trades),
            "net_total_return_pct": round((equity / 100 - 1) * 100, 3),
            "max_drawdown_pct": round(max_drawdown, 3),
        },
        "chronological_holdout": chronological_holdout,
        "rolling_out_of_sample": rolling_out_of_sample_evaluation(trades, candles),
        "trades_detail": trades[-100:],
        "warning": ("بک‌تست محدود است: لغزش نامطلوب و کارمزد اعمال شده و Funding تاریخی فقط برای بازه‌هایی که داده تسویه موجود است لحاظ شده؛ پوشش Funding را بررسی کنید. دفتر سفارش تاریخی، نقدشوندگی و اثر بازار کامل مدل نشده‌اند. نتیجه تضمین‌کننده آینده نیست و سفارش واقعی ثبت نمی‌شود."
                    if len(candles) >= limit else
                    f"فقط {len(candles)} کندل از {limit} کندل درخواست‌شده دریافت شد. " 
                    "لغزش و کارمزد اعمال شده‌اند؛ پوشش Funding ممکن است ناقص باشد و هیچ سفارش واقعی ثبت نمی‌شود."),
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }



def evaluate_strategy_variant(candles, strategy_id, fee_bps=5.0, slippage_bps=2.0, funding_events=None, include_funding=True):
    """Fixed-rule strategy variant; next-open fills and identical conservative execution assumptions."""
    configs = {
        "ema_rsi_9_21": {"fast": 9, "slow": 21, "rsi": True, "mode": "trend"},
        "ema_cross_12_26": {"fast": 12, "slow": 26, "rsi": False, "mode": "trend"},
        "ema_rsi_20_50": {"fast": 20, "slow": 50, "rsi": True, "mode": "trend"},
        "rsi_reversion": {"fast": 20, "slow": 50, "rsi": True, "mode": "reversion"},
    }
    if strategy_id not in configs:
        raise ValueError("unsupported_strategy")
    cfg = configs[strategy_id]
    funding_events = funding_events or []
    closes = [float(c["close"]) for c in candles]
    trades = []
    fee_rate = float(fee_bps) / 10000.0
    slippage_rate = float(slippage_bps) / 10000.0
    start = max(60, cfg["slow"] + 15)
    i = start
    while i < len(candles) - 21:
        hist_closes = closes[max(0, i - 59):i + 1]
        fast = ema(hist_closes, cfg["fast"])
        slow = ema(hist_closes, cfg["slow"])
        momentum = rsi(closes[:i + 1], 14)
        if cfg["mode"] == "reversion":
            side = ("LONG" if momentum <= 30 and fast > slow else
                    "SHORT" if momentum >= 70 and fast < slow else None)
        elif cfg["rsi"]:
            side = ("LONG" if fast > slow and momentum >= 55 else
                    "SHORT" if fast < slow and momentum <= 45 else None)
        else:
            side = "LONG" if fast > slow else ("SHORT" if fast < slow else None)
        if side is None:
            i += 1
            continue
        true_ranges = []
        for j in range(max(1, i - 13), i + 1):
            prev_close = closes[j - 1]
            c = candles[j]
            true_ranges.append(max(float(c["high"]) - float(c["low"]),
                                   abs(float(c["high"]) - prev_close),
                                   abs(float(c["low"]) - prev_close)))
        atr = sum(true_ranges) / max(1, len(true_ranges))
        entry_index = i + 1
        entry = float(candles[entry_index]["open"])
        risk = max(atr * 1.5, entry * 0.001)
        stop = entry - risk if side == "LONG" else entry + risk
        target = entry + risk * 2 if side == "LONG" else entry - risk * 2
        exit_index = min(entry_index + 20, len(candles) - 1)
        exit_price = float(candles[exit_index]["close"])
        exit_reason = "MAX_HOLD"
        for j in range(entry_index, exit_index + 1):
            c = candles[j]
            hit_stop = float(c["low"]) <= stop if side == "LONG" else float(c["high"]) >= stop
            hit_target = float(c["high"]) >= target if side == "LONG" else float(c["low"]) <= target
            if hit_stop:
                exit_price, exit_index, exit_reason = stop, j, "STOP_LOSS"
                break
            if hit_target:
                exit_price, exit_index, exit_reason = target, j, "TAKE_PROFIT"
                break
        entry_fill = entry * (1 + slippage_rate if side == "LONG" else 1 - slippage_rate)
        exit_fill = exit_price * (1 - slippage_rate if side == "LONG" else 1 + slippage_rate)
        direction = 1 if side == "LONG" else -1
        gross_pct = (exit_fill - entry_fill) / entry_fill * direction * 100.0
        fees_pct = fee_rate * (entry_fill + exit_fill) / entry_fill * 100.0
        applicable = [x["rate"] for x in funding_events
                      if candles[entry_index]["time"] < x["time"] <= candles[exit_index]["time"]]
        funding_pct = funding_pnl_pct(side, applicable) if include_funding else 0.0
        trades.append({
            "side": side, "entry_time": candles[entry_index]["time"],
            "exit_time": candles[exit_index]["time"], "net_return_pct": round(gross_pct - fees_pct + funding_pct, 4),
            "exit_reason": exit_reason, "fees_pct": round(fees_pct, 5),
            "funding_pnl_pct": round(funding_pct, 5),
        })
        i = exit_index + 1
    metrics = summarize_backtest_trades(trades)
    equity = 100.0
    for trade in trades:
        equity *= 1 + (trade["net_return_pct"] * BACKTEST_POSITION_NOTIONAL_PCT / 10000.0)
    holdout = chronological_holdout_evaluation(trades, candles)
    return {
        "strategy_id": strategy_id,
        "trades": len(trades),
        "metrics": {**metrics, "net_total_return_pct": round(equity - 100.0, 3)},
        "holdout": holdout["out_of_sample"],
        "holdout_evaluation": holdout,
        "rolling_out_of_sample": rolling_out_of_sample_evaluation(trades, candles),
    }


@app.get("/api/backtest/compare/{symbol}")
async def compare_backtest_strategies(
    symbol: str,
    interval: str = Query("15m", pattern="^(1m|3m|5m|15m|30m|1h|2h|4h|6h|8h|12h|1d)$"),
    limit: int = Query(500, ge=100, le=5000),
    fee_bps: float = Query(5.0, ge=0, le=50),
    slippage_bps: float = Query(2.0, ge=0, le=50),
    include_funding: bool = Query(True),
):
    """Compare fixed strategies on the same candles and execution costs; never places orders."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,40}", symbol):
        raise HTTPException(status_code=400, detail="Invalid futures symbol")
    candles = await fetch_closed_candles(symbol, interval, limit=limit)
    if len(candles) < 100:
        raise HTTPException(status_code=502, detail=f"Not enough closed candles: {len(candles)}")
    funding_events = []
    funding_status = "disabled" if not include_funding else "unavailable"
    futures_symbol = toobit_futures_symbol(symbol)
    if include_funding and futures_symbol:
        payload = await optional_toobit_get(f"/api/v1/futures/historyFundingRate?symbol={futures_symbol}&limit=1000")
        rows = payload if isinstance(payload, list) else []
        for row in rows:
            try:
                if row.get("symbol") == futures_symbol:
                    stamp, rate = int(row.get("settleTime")), float(row.get("settleRate"))
                    if stamp > 0 and math.isfinite(rate):
                        funding_events.append({"time": stamp, "rate": rate, "period": str(row.get("period") or "unknown")})
            except (AttributeError, TypeError, ValueError, OverflowError):
                continue
        funding_events.sort(key=lambda x: x["time"])
        if funding_events:
            funding_status = "available_partial_possible"
    strategy_ids = ("ema_rsi_9_21", "ema_cross_12_26", "ema_rsi_20_50", "rsi_reversion")
    results = [evaluate_strategy_variant(candles, strategy_id, fee_bps, slippage_bps,
                                         funding_events, include_funding)
               for strategy_id in strategy_ids]
    # Rank by chronological holdout return, then lower holdout drawdown. This is a report order,
    # not a strategy recommendation or a parameter optimization.
    results.sort(key=lambda x: (
        x["holdout"]["net_compounded_return_pct"],
        -(x["holdout"]["max_drawdown_pct_closed_trade_path"] or 0.0)
    ), reverse=True)
    return {
        "status": "ok" if len(candles) == limit else "partial",
        "mode": "HISTORICAL_BACKTEST_COMPARISON_ONLY",
        "symbol": symbol, "interval": interval,
        "candles_used": len(candles), "candles_requested": limit,
        "cost_assumptions": {"fee_per_side_bps": fee_bps, "slippage_per_side_bps": slippage_bps,
                             "funding_requested": include_funding, "funding_status": funding_status,
                             "funding_events_available": len(funding_events),
                             "position_notional_pct": BACKTEST_POSITION_NOTIONAL_PCT},
        "funding_coverage": funding_coverage_summary(candles, funding_events, include_funding),
        "ranking_basis": "chronological 70/30 holdout net compounded return; tie-breaker lower closed-trade-path drawdown",
        "strategies": results,
        "warning": "مقایسه صرفاً تاریخی است؛ رتبه‌بندی روی بخش Holdout به معنی تضمین یا انتخاب قطعی نیست. پارامترها ثابت‌اند، داده و هزینه‌ها برای همه یکسان است و هیچ سفارش واقعی ثبت نمی‌شود.",
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


INTELLIGENCE_CACHE = {"news": None, "whales": None, "sentiment": None, "updated_at": None}
INTELLIGENCE_INITIAL_REFRESH_DONE = asyncio.Event()
# A five-minute cadence reduces repeated load on public publishers while keeping
# the 90-minute high-impact-news veto supplied with reasonably fresh data.
INTELLIGENCE_REFRESH_SECONDS = 300
INTELLIGENCE_TASK = None
TOOBIT_PROTECTION_REPAIR_TASK = None
TOOBIT_PROTECTION_AUDIT_TASK = None
TOOBIT_ADAPTIVE_AUDIT_TASK = None
TOOBIT_ADAPTIVE_SHADOW_TASK = None


NEWS_FEEDS = [
    {"name": "Federal Reserve", "url": "https://www.federalreserve.gov/feeds/press_all.xml", "category": "central_bank"},
    {"name": "European Central Bank", "url": "https://www.ecb.europa.eu/rss/press.html", "category": "central_bank"},
    {"name": "Bank of England", "url": "https://www.bankofengland.co.uk/rss/news", "category": "central_bank"},
    {"name": "Bank for International Settlements", "url": "https://www.bis.org/doclist/all_pressrels.rss", "category": "central_bank"},
    {"name": "Bureau of Labor Statistics", "url": "https://www.bls.gov/feed/bls_latest.rss", "category": "economic_data"},
    {"name": "US Energy Information Administration - Press Releases", "url": "https://www.eia.gov/rss/press_rss.xml", "category": "energy_agency"},
    {"name": "US Energy Information Administration - Today in Energy", "url": "https://www.eia.gov/rss/todayinenergy.xml", "category": "energy_agency"},
]

CRYPTO_NEWS_FEEDS = [
    {"name": "CoinDesk", "url": "https://feeds.feedburner.com/CoinDesk", "category": "crypto_news"},
    {"name": "Cointelegraph", "url": "https://cointelegraph.com/rss", "category": "crypto_news"},
    {"name": "Decrypt", "url": "https://decrypt.co/feed", "category": "crypto_news"},
    {"name": "The Block", "url": "https://www.theblock.co/rss.xml", "category": "crypto_news"},
    {"name": "CryptoSlate", "url": "https://cryptoslate.com/feed/", "category": "crypto_news"},
]


def clean_feed_text(value: str | None) -> str:
    value = re.sub(r"<[^>]+>", " ", value or "")
    return re.sub(r"\s+", " ", html.unescape(value)).strip()


def parse_news_timestamp(value: str | None):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        try:
            parsed = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def keyword_match(text: str, keyword: str) -> bool:
    """Match whole words/phrases so short acronyms do not match inside unrelated words."""
    value = (text or "").lower()
    pattern = r"(?<![a-z0-9])" + re.escape(keyword.lower()) + r"(?![a-z0-9])"
    return re.search(pattern, value) is not None


def classify_headline(text: str) -> list[str]:
    value = (text or "").lower()
    tags = []
    groups = {
        "crypto": ("bitcoin", "ethereum", "crypto", "digital asset", "blockchain"),
        "rates": ("interest rate", "federal funds", "monetary policy", "rate decision", "inflation", "cpi"),
        "central_banks": ("central bank", "bank of england", "bank of japan", "bank of canada", "bank for international settlements", "bis", "monetary policy committee", "fomc", "boj", "boe"),
        "oil_energy": ("oil", "crude", "petroleum", "natural gas", "energy", "gasoline", "diesel"),
        "gold_metals": ("gold", "silver", "precious metal"),
        "jobs_economy": ("employment", "unemployment", "payroll", "jobs", "gdp", "economic growth"),
    }
    for tag, words in groups.items():
        if any(keyword_match(value, word) for word in words):
            tags.append(tag)
    return tags or ["general"]



def news_risk_for_symbol(symbol: str, now=None):
    """Treat fresh, relevant high-impact headlines as a volatility veto, never as a directional prediction."""
    cache = INTELLIGENCE_CACHE.get("news") or {}
    now = now or datetime.now(timezone.utc)
    symbol_class = market_category(symbol)
    relevant = []
    connected_feeds = cache.get("feeds_connected")
    if not isinstance(connected_feeds, int) or connected_feeds <= 0:
        return {
            "blocked": True,
            "risk_score": 100,
            "matched_count": 0,
            "matched_headlines": [],
            "window_minutes": 90,
            "source_status": cache.get("status", "INITIALIZING"),
            "reason": "NEWS_DATA_UNAVAILABLE",
        }
    macro_high_impact_terms = (
        "inflation", "consumer price", "cpi", "rate decision", "interest rate",
        "federal funds", "monetary policy decision", "monetary policy statement",
        "bank rate", "policy rate", "rate hike", "rate cut", "rate increased",
        "rate reduced", "rate maintained", "rate unchanged", "money market operations",
        "complementary deposit facility", "policy board", "payroll", "unemployment",
        "employment report", "nonfarm", "gdp", "sanction", "tariff",
        "emergency", "default", "bank failure", "financial stability",
        "war", "military", "crisis", "market halt",
        "crude oil inventories", "weekly petroleum status report",
        "natural gas storage", "energy outlook", "oil production forecast"
    )
    # Crypto publishers frequently use geopolitical language in stories that
    # are not market-wide crypto shocks. Require a crypto-specific event before
    # a crypto-only headline can veto every crypto contract.
    crypto_high_impact_terms = (
        "exchange hack", "exchange hacked", "crypto exchange exploit",
        "exchange insolvency", "exchange bankruptcy", "exchange collapse",
        "stablecoin depeg", "stablecoin depegged", "stablecoin loses peg",
        "bitcoin etf", "ethereum etf", "crypto market halt",
        "crypto ban", "crypto trading ban", "crypto exchange outage",
        "crypto exchange suspended withdrawals", "major crypto liquidation",
        "crypto market manipulation",
    )
    for item in cache.get("items", []):
        published = parse_news_timestamp(item.get("published_ts") or item.get("published"))
        if not published:
            continue
        age_minutes = (now - published).total_seconds() / 60
        if age_minutes < -5 or age_minutes > 90:
            continue
        tags = set(item.get("tags") or [])
        matched_class = (
            ("crypto" in tags and symbol_class == "رمزارز") or
            ("gold_metals" in tags and symbol_class == "فلزات") or
            ("oil_energy" in tags and symbol_class == "انرژی") or
            ("rates" in tags) or ("jobs_economy" in tags) or ("central_banks" in tags)
        )
        # Apply the high-impact veto only when the headline itself names the
        # event. RSS summaries often mention rates, sanctions, or crises as
        # background context; treating those incidental words as the event
        # caused unrelated crypto-market commentary to veto every contract.
        headline_value = (item.get("title", "") or "").lower()
        macro_tagged = bool(tags.intersection({"rates", "jobs_economy", "central_banks"}))
        crypto_specific_event = (
            "crypto" in tags and symbol_class == "رمزارز"
            and any(keyword_match(headline_value, term) for term in crypto_high_impact_terms)
        )
        macro_event = (
            (macro_tagged or symbol_class != "رمزارز")
            and any(keyword_match(headline_value, term) for term in macro_high_impact_terms)
        )
        high_impact = crypto_specific_event or macro_event
        if matched_class and high_impact:
            relevant.append({
                "title": item.get("title", "")[:240],
                "source": item.get("source"),
                "url": item.get("url"),
                "age_minutes": round(max(0, age_minutes), 1),
                "tags": sorted(tags),
            })
    relevant.sort(key=lambda x: x["age_minutes"])
    return {
        "blocked": bool(relevant),
        "risk_score": min(100, 50 + len(relevant) * 15) if relevant else 0,
        "matched_count": len(relevant),
        "matched_headlines": relevant[:3],
        "window_minutes": 90,
        "source_status": cache.get("status", "INITIALIZING"),
        "reason": "FRESH_HIGH_IMPACT_NEWS" if relevant else "NO_MATCHING_FRESH_HIGH_IMPACT_NEWS",
    }


async def fetch_rss_feed(feed: dict) -> dict:
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=4.0),
                                     headers={"User-Agent": "SAMER-OODA-PRO/0.3"}) as client:
            response = await retry_public_get(client, feed["url"])
            response.raise_for_status()
        root = ET.fromstring(response.content)
        nodes = root.findall(".//item")
        if not nodes:
            nodes = root.findall(".//{*}entry")
        items = []
        for node in nodes[:15]:
            def field(*names):
                for name in names:
                    found = node.find(name)
                    if found is not None and found.text:
                        return found.text
                return ""
            title = clean_feed_text(field("title", "{*}title"))
            link = field("link", "{*}link")
            if not link:
                link_node = node.find("{*}link")
                if link_node is not None:
                    link = link_node.attrib.get("href", "")
            published = field("pubDate", "published", "updated", "{*}published", "{*}updated")
            summary = clean_feed_text(field("description", "summary", "{*}summary", "{*}content"))[:500]
            if title and link:
                items.append({
                    "title": title, "url": link, "published": published,
                    "published_ts": parse_news_timestamp(published).isoformat() if parse_news_timestamp(published) else None,
                    "summary": summary, "source": feed["name"],
                    "tags": list(set(
                        classify_headline(title + " " + summary)
                        + (["central_banks"] if feed.get("category") == "central_bank" else [])
                        + (["oil_energy"] if feed.get("category") == "energy_agency" else [])
                        + (["crypto"] if feed.get("category") == "crypto_news" else [])
                    )),
                })
        return {"source": feed["name"], "status": "connected", "count": len(items), "items": items}
    except Exception as exc:
        logger.warning("RSS feed unavailable source=%s error=%s", feed["name"], type(exc).__name__)
        return {"source": feed["name"], "status": "unavailable", "count": 0, "items": [],
                "error": type(exc).__name__}


async def collect_intelligence_news():
    all_feeds = NEWS_FEEDS + CRYPTO_NEWS_FEEDS
    # Limit concurrent publisher requests so the 12-source refresh does not
    # trigger avoidable 429 responses during worker startup or periodic refresh.
    semaphore = asyncio.Semaphore(3)
    async def limited_fetch(feed):
        async with semaphore:
            return await fetch_rss_feed(feed)
    results = await asyncio.gather(*(limited_fetch(feed) for feed in all_feeds))
    items = [item for result in results for item in result["items"]]
    items.sort(key=lambda x: parse_news_timestamp(x.get("published_ts") or x.get("published")) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    connected = sum(1 for result in results if result["status"] == "connected")
    return {
        "status": "connected" if connected else "unavailable",
        "coverage": "Official central-bank, international financial, US labor and US energy-agency feeds; not a complete global financial or geopolitical newswire",
        "feeds_connected": connected, "feeds_total": len(results),
        "sources": results, "items": items[:30],
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


def normalize_market_sentiment(payload: Any) -> dict:
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list) or not payload["data"]:
        raise ValueError("invalid_sentiment_payload")
    item = payload["data"][0]
    if not isinstance(item, dict):
        raise ValueError("invalid_sentiment_item")
    value = int(item.get("value"))
    stamp = int(item.get("timestamp"))
    if not 0 <= value <= 100 or stamp <= 0:
        raise ValueError("invalid_sentiment_values")
    classification = clean_feed_text(str(item.get("value_classification") or ""))
    if not classification:
        raise ValueError("missing_sentiment_classification")
    return {
        "status": "connected",
        "source": "Alternative.me Crypto Fear & Greed Index",
        "scope": "crypto-wide sentiment proxy; not an asset-specific signal",
        "value": value,
        "classification": classification,
        "timestamp": datetime.fromtimestamp(stamp, tz=timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "warning": "Sentiment is contextual information only and does not predict price direction.",
    }


async def collect_intelligence_sentiment():
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=4.0),
                                     headers={"User-Agent": "SAMER-OODA-PRO/0.3"}) as client:
            response = await retry_public_get(client, "https://api.alternative.me/fng/?limit=1&format=json")
            response.raise_for_status()
            return normalize_market_sentiment(response.json())
    except Exception as exc:
        logger.warning("Crypto sentiment feed unavailable error=%s", type(exc).__name__)
        return {
            "status": "unavailable",
            "source": "Alternative.me Crypto Fear & Greed Index",
            "scope": "crypto-wide sentiment proxy",
            "error": type(exc).__name__,
            "warning": "Sentiment is not used as a trade-entry signal.",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }


@app.get("/api/intelligence/sentiment")
async def intelligence_sentiment():
    if INTELLIGENCE_CACHE["sentiment"] is not None:
        return INTELLIGENCE_CACHE["sentiment"]
    result = await collect_intelligence_sentiment()
    INTELLIGENCE_CACHE["sentiment"] = result
    return result


@app.get("/api/intelligence/news")
async def intelligence_news():
    if INTELLIGENCE_CACHE["news"] is not None:
        return INTELLIGENCE_CACHE["news"]
    result = await collect_intelligence_news()
    INTELLIGENCE_CACHE["news"] = result
    return result


def public_retry_delay(response: httpx.Response, attempt: int) -> float:
    """Honor a bounded Retry-After hint; otherwise use short exponential backoff."""
    retry_after = response.headers.get("Retry-After")
    if retry_after:
        try:
            delay = float(retry_after)
        except (TypeError, ValueError):
            try:
                retry_at = parsedate_to_datetime(retry_after)
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=timezone.utc)
                delay = (retry_at - datetime.now(timezone.utc)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                delay = 0.4 * (2 ** attempt)
        if math.isfinite(delay):
            return min(5.0, max(0.0, delay))
    return min(5.0, 0.4 * (2 ** attempt))


async def retry_public_get(client: httpx.AsyncClient, url: str):
    """Retry transient public-feed failures without hiding permanent client errors."""
    for attempt in range(3):
        try:
            response = await client.get(url)
            response.raise_for_status()
            return response
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            retryable = status == 429 or status in (500, 502, 503, 504)
            if not retryable or attempt == 2:
                raise
            logger.warning("Public feed HTTP failure status=%s attempt=%s", status, attempt + 1)
            await asyncio.sleep(public_retry_delay(exc.response, attempt))
        except httpx.RequestError as exc:
            if attempt == 2:
                raise
            logger.warning("Public feed transport failure attempt=%s error=%s", attempt + 1, type(exc).__name__)
            await asyncio.sleep(min(5.0, 0.4 * (2 ** attempt)))
    raise RuntimeError("public_feed_retries_exhausted")


async def fetch_mempool_tx(client: httpx.AsyncClient, txid: str):
    try:
        response = await retry_public_get(client, f"https://mempool.space/api/tx/{txid}")
        response.raise_for_status()
        tx = response.json()
        outputs = tx.get("vout", [])
        value_sats = sum(int(output.get("value", 0)) for output in outputs)
        btc = value_sats / 100_000_000
        return {
            "txid": txid, "output_value_btc": round(btc, 8),
            "fee_sats": tx.get("fee"), "status": tx.get("status", {}),
            "url": f"https://mempool.space/tx/{txid}",
        }
    except Exception as exc:
        logger.warning("Mempool transaction lookup failed txid=%s error=%s", txid[:12], type(exc).__name__)
        return None


async def collect_intelligence_whales(min_btc: float = 100.0):
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=4.0),
                                     headers={"User-Agent": "SAMER-OODA-PRO/0.3"}) as client:
            response = await retry_public_get(client, "https://mempool.space/api/mempool/recent")
            response.raise_for_status()
            payload = response.json()
            if isinstance(payload, dict):
                txids = payload.get("txids", payload.get("transactions", []))
            elif isinstance(payload, list):
                txids = payload
            else:
                txids = []
            normalized_ids = []
            if not isinstance(txids, list):
                txids = []
            for entry in txids:
                if isinstance(entry, dict):
                    txid = entry.get("txid") or entry.get("id")
                else:
                    txid = entry
                # Public feeds can contain malformed/non-string entries. Never
                # pass those into re.fullmatch (which raises TypeError).
                if isinstance(txid, str) and re.fullmatch(r"[a-fA-F0-9]{64}", txid):
                    normalized_ids.append(txid)
            semaphore = asyncio.Semaphore(4)
            async def limited(txid):
                async with semaphore:
                    return await fetch_mempool_tx(client, txid)
            transactions = await asyncio.gather(*(limited(txid) for txid in normalized_ids[:12]))
        large = [tx for tx in transactions if tx and tx["output_value_btc"] >= min_btc]
        large.sort(key=lambda x: x["output_value_btc"], reverse=True)
        return {
            "status": "connected",
            "coverage": "BTC unconfirmed mempool transactions only; no wallet identity, exchange-flow attribution or other chains",
            "source": "mempool.space public API",
            "threshold_btc": min_btc,
            "transactions_checked": len(normalized_ids[:12]),
            "measurement": "sum of transaction outputs; not net wallet-to-wallet transfer volume",
            "warning": "Transaction outputs can include change and do not identify the sender, recipient or exchange flow.",
            "count": len(large), "events": large[:20],
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as exc:
        logger.warning("Mempool public feed unavailable error=%s", type(exc).__name__)
        return {"status": "unavailable", "coverage": "BTC mempool only",
                "source": "mempool.space public API",
                "measurement": "sum of transaction outputs; not net wallet-to-wallet transfer volume",
                "warning": "Transaction outputs can include change and do not identify the sender, recipient or exchange flow.",
                "count": 0, "events": [],
                "error": type(exc).__name__, "updated_at": datetime.now(timezone.utc).isoformat()}


@app.get("/api/intelligence/whales")
async def intelligence_whales(min_btc: float = Query(100.0, ge=10, le=10000)):
    cached = INTELLIGENCE_CACHE["whales"]
    if cached is not None and cached.get("threshold_btc") == min_btc:
        return cached
    result = await collect_intelligence_whales(min_btc)
    if min_btc == 100.0:
        INTELLIGENCE_CACHE["whales"] = result
    return result


async def intelligence_background_worker():
    first_refresh = True
    while True:
        try:
            news, whales, sentiment = await asyncio.gather(
                collect_intelligence_news(),
                collect_intelligence_whales(100.0),
                collect_intelligence_sentiment(),
            )
            INTELLIGENCE_CACHE["news"] = news
            INTELLIGENCE_CACHE["whales"] = whales
            INTELLIGENCE_CACHE["sentiment"] = sentiment
            INTELLIGENCE_CACHE["updated_at"] = datetime.now(timezone.utc).isoformat()
            logger.info("Background intelligence refresh complete news_feeds=%s/%s btc_mempool=%s",
                        news.get("feeds_connected", 0), news.get("feeds_total", 0), whales.get("status"))
        except Exception as exc:
            logger.warning("Background intelligence refresh failed error=%s", type(exc).__name__)
        finally:
            if first_refresh:
                # The live scanner must not mistake the startup cache race for
                # a failed news provider. A completed unavailable result still
                # remains fail-closed; this event only marks the first attempt.
                INTELLIGENCE_INITIAL_REFRESH_DONE.set()
                first_refresh = False
        await asyncio.sleep(INTELLIGENCE_REFRESH_SECONDS)


@app.on_event("startup")
async def start_intelligence_worker():
    global INTELLIGENCE_TASK, TOOBIT_PROTECTION_REPAIR_TASK, TOOBIT_PROTECTION_AUDIT_TASK, TOOBIT_ADAPTIVE_AUDIT_TASK, TOOBIT_ADAPTIVE_SHADOW_TASK
    if INTELLIGENCE_TASK is None or INTELLIGENCE_TASK.done():
        INTELLIGENCE_TASK = asyncio.create_task(intelligence_background_worker())
    if TOOBIT_PROTECTION_REPAIR_TASK is None or TOOBIT_PROTECTION_REPAIR_TASK.done():
        TOOBIT_PROTECTION_REPAIR_TASK = asyncio.create_task(protection_repair_background_worker())
    if TOOBIT_PROTECTION_AUDIT_TASK is None or TOOBIT_PROTECTION_AUDIT_TASK.done():
        TOOBIT_PROTECTION_AUDIT_TASK = asyncio.create_task(protection_audit_background_worker())
    if TOOBIT_ADAPTIVE_AUDIT_TASK is None or TOOBIT_ADAPTIVE_AUDIT_TASK.done():
        TOOBIT_ADAPTIVE_AUDIT_TASK = asyncio.create_task(
            adaptive_readonly_audit_background_worker(run_adaptive_audit_worker_cycle)
        )
    if TOOBIT_ADAPTIVE_SHADOW_TASK is None or TOOBIT_ADAPTIVE_SHADOW_TASK.done():
        TOOBIT_ADAPTIVE_SHADOW_TASK = asyncio.create_task(
            adaptive_shadow_background_worker(
                run_adaptive_audit_worker_cycle, persistence.save_adaptive_shadow_summary
            )
        )


@app.on_event("shutdown")
async def stop_intelligence_worker():
    global INTELLIGENCE_TASK, TOOBIT_PROTECTION_REPAIR_TASK, TOOBIT_PROTECTION_AUDIT_TASK, TOOBIT_ADAPTIVE_AUDIT_TASK, TOOBIT_ADAPTIVE_SHADOW_TASK
    for task in (INTELLIGENCE_TASK, TOOBIT_PROTECTION_REPAIR_TASK, TOOBIT_PROTECTION_AUDIT_TASK, TOOBIT_ADAPTIVE_AUDIT_TASK, TOOBIT_ADAPTIVE_SHADOW_TASK):
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
    INTELLIGENCE_TASK = None
    TOOBIT_PROTECTION_REPAIR_TASK = None
    TOOBIT_PROTECTION_AUDIT_TASK = None
    TOOBIT_ADAPTIVE_AUDIT_TASK = None
    TOOBIT_ADAPTIVE_SHADOW_TASK = None


def groq_configuration_status():
    return {
        "configured": bool(os.getenv("GROQ_API_KEY", "").strip()),
        "provider": "Groq",
        "model": os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile"),
        "mode": "READ_ONLY_MARKET_COMMENTARY",
        "live_trading_enabled": False,
    }


def build_groq_market_prompt(signal_data: dict, market_context: dict | None = None) -> list[dict]:
    # Only compact, server-generated public market facts are sent; never credentials or user secrets.
    safe = {
        "symbol": signal_data.get("symbol"),
        "interval": signal_data.get("interval"),
        "signal": signal_data.get("signal"),
        "score": signal_data.get("score"),
        "indicators": signal_data.get("indicators", {}),
        "reasons": signal_data.get("reasons", []),
        "candles_used": signal_data.get("candles_used"),
        "generated_at": signal_data.get("generated_at"),
        "market_intelligence": market_context or {},
    }
    return [
        {
            "role": "system",
            "content": (
                "You are a cautious market research assistant. Explain only the supplied data. "
                "Do not invent prices, events, or indicators. Do not change the supplied signal. "
                "Distinguish confirmed facts from aggregate positioning and on-chain observations. "
                "Aggregate long/short account ratio is market-wide account positioning, not named top-trader positions. "
                "BTC mempool outputs do not prove whale identity, exchange flows, or net transfers. "
                "State uncertainty, conflicting evidence, stale feeds, and missing data. Never recommend "
                "leverage or real-money execution. Respond in Persian with concise sections: "
                "خلاصه، شواهد، ریسک‌ها، نتیجه آزمایشی. Explicitly say this is not financial advice."
            ),
        },
        {"role": "user", "content": json.dumps(safe, ensure_ascii=False, allow_nan=False)},
    ]


@app.get("/api/intelligence/ai/status")
async def groq_status():
    return groq_configuration_status()


@app.get("/api/intelligence/ai/brief/{symbol}")
async def groq_market_brief(
    symbol: str,
    interval: str = Query("15m", pattern="^(5m|15m|30m|1h|4h)$"),
):
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,40}", symbol):
        raise HTTPException(status_code=400, detail="Invalid futures symbol")
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        raise HTTPException(status_code=503, detail="AI provider key is not configured")
    signal_data = await analysis_signal(symbol, interval)
    # Enrich the commentary with current public intelligence. Every source is optional:
    # a failed feed is represented as unavailable and must never be guessed by the model.
    news = INTELLIGENCE_CACHE.get("news") or await collect_intelligence_news()
    sentiment = INTELLIGENCE_CACHE.get("sentiment") or await collect_intelligence_sentiment()
    whales = INTELLIGENCE_CACHE.get("whales") or await collect_intelligence_whales(100.0)
    async def optional_market_context(call):
        try:
            return await call
        except Exception as exc:
            return {"status": "unavailable", "error": type(exc).__name__}
    ratio, funding, oi = await asyncio.gather(
        optional_market_context(long_short_ratio(symbol, interval)),
        optional_market_context(funding_rate(symbol)),
        optional_market_context(open_interest(symbol)),
    )
    market_context = {
        "news": {
            "status": news.get("status"),
            "coverage": news.get("coverage"),
            "updated_at": news.get("updated_at"),
            "headlines": [
                {"title": item.get("title"), "source": item.get("source"),
                 "published": item.get("published"), "tags": item.get("tags", [])}
                for item in news.get("items", [])[:8]
            ],
        },
        "sentiment": {
            "status": sentiment.get("status"), "value": sentiment.get("value"),
            "classification": sentiment.get("classification"),
            "source": sentiment.get("source"), "timestamp": sentiment.get("timestamp"),
        },
        "btc_mempool_observations": {
            "status": whales.get("status"), "coverage": whales.get("coverage"),
            "threshold_btc": whales.get("threshold_btc"),
            "events": [
                {"output_value_btc": item.get("output_value_btc"), "txid": item.get("txid")}
                for item in whales.get("events", [])[:8]
            ],
            "warning": whales.get("warning"),
        },
        "aggregate_account_positioning": {
            "status": ratio.get("status"), "source": ratio.get("source"),
            "period": ratio.get("period"), "latest": (ratio.get("ratios") or [])[-1:] if isinstance(ratio.get("ratios"), list) else [],
            "limitation": "Aggregate long/short account ratio; no named traders or individual positions.",
        },
        "funding": {"status": funding.get("status"), "funding": funding.get("funding"), "source": funding.get("source")},
        "open_interest": {"status": oi.get("status"), "open_interest": oi.get("open_interest"), "source": oi.get("source")},
    }
    messages = build_groq_market_prompt(signal_data, market_context)
    model = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile").strip()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(25.0, connect=5.0)) as client:
            response = await client.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={"model": model, "messages": messages, "temperature": 0.2, "max_tokens": 700},
            )
            response.raise_for_status()
            payload = response.json()
            content = payload["choices"][0]["message"]["content"]
            if not isinstance(content, str) or not content.strip():
                raise ValueError("empty_ai_response")
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        error_excerpt = exc.response.text[:240].replace(api_key, "[redacted]")
        logger.warning("Groq request failed status=%s provider_error=%s", status_code, error_excerpt)
        raise HTTPException(status_code=502, detail="AI provider request failed") from exc
    except (httpx.RequestError, ValueError, KeyError, IndexError, TypeError) as exc:
        logger.warning("Groq response unavailable error=%s", type(exc).__name__)
        raise HTTPException(status_code=502, detail="AI provider response unavailable") from exc
    return {
        "status": "ok",
        "mode": "READ_ONLY_MARKET_COMMENTARY",
        "provider": "Groq",
        "model": model,
        "symbol": symbol,
        "interval": interval,
        "source_signal": signal_data,
        "analysis_fa": content.strip(),
        "live_trading_enabled": False,
        "warning": "توضیح هوش مصنوعی صرفاً پژوهشی است و سفارش واقعی ثبت نمی‌کند.",
    }


@app.get("/api/intelligence/overview")
async def intelligence():
    news, whales, sentiment = await asyncio.gather(intelligence_news(), intelligence_whales(), intelligence_sentiment())
    return {
        "status": "partial" if news["status"] == "connected" or whales["status"] == "connected" or sentiment["status"] == "connected" else "unavailable",
        "news": news, "whale_events": whales, "sentiment": sentiment,
        "large_trades": [],
        "note": "News RSS and BTC mempool observations are public signals, not proof of wallet ownership or directional intent."
    }


@app.get("/service-worker.js")
async def service_worker():
    return FileResponse(
        ROOT / "static" / "service-worker.js",
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/"},
    )


@app.get("/")
async def dashboard():
    return FileResponse(ROOT / "static" / "index.html")


# Automated paper engine. State is restored from the free GitHub snapshot on startup; no live order API is called.
PAPER={"enabled":True,"initial_balance":10000.0,"balance":10000.0,"equity":10000.0,"positions":{},"trades":[],"events":[],"day":datetime.now(timezone.utc).date().isoformat(),"day_start":10000.0,"locked":False,"last_scan":None,"last_error":None,"scanned":0,"scan_skipped":0,"scan_errors":[],"scan_quality":"unknown","scan_cursor":0,"scan_after_symbol":"","universe_count":0,"signals_considered":0,"signals_rejected":0,"confirmation_errors":0,"news_blocked":0,"flow_confirmed":0,"funding_settlements":0,"funding_pnl":0.0,"oi_history":{},"oi_scan_samples_last_cycle":0,"oi_scan_unavailable_last_cycle":0,"oi_scan_unavailable_symbols_last_cycle":[]}
PAPER_TASK=None
PAPER_STATE_PATH=os.getenv("SAMER_STATE_PATH","").strip()
PAPER_SQLITE_PATH=str(persistence.database_path() or "").strip()
PAPER_SNAPSHOT_URL="https://raw.githubusercontent.com/hamsaram19-bot/samer-ai-engine/paper-state/runtime/paper_state.json"
PAPER_STATE_KEYS=("enabled","initial_balance","balance","equity","positions","trades","events","day","day_start","locked","last_scan","last_error","scanned","scan_skipped","scan_errors","scan_quality","scan_cursor","scan_after_symbol","universe_count","signals_considered","signals_rejected","confirmation_errors","news_blocked","flow_confirmed","funding_settlements","funding_pnl","oi_history","oi_scan_samples_last_cycle","oi_scan_unavailable_last_cycle","oi_scan_unavailable_symbols_last_cycle")

def paper_state_payload():
    return {k:PAPER[k] for k in PAPER_STATE_KEYS}

def paper_persist():
    if not PAPER_STATE_PATH and not PAPER_SQLITE_PATH:return
    try:
        if PAPER_SQLITE_PATH:
            persistence.save_paper_state(paper_state_payload())
        if PAPER_STATE_PATH:
            path=Path(PAPER_STATE_PATH)
            path.parent.mkdir(parents=True,exist_ok=True)
            temp=path.with_suffix(path.suffix+".tmp")
            temp.write_text(json.dumps(paper_state_payload(),ensure_ascii=False),encoding="utf-8")
            os.replace(temp,path)
    except Exception as exc:
        PAPER["last_error"]="PERSISTENCE_"+type(exc).__name__
        logger.error("Paper state persistence failed: %s",type(exc).__name__)

def validate_paper_snapshot(saved):
    if not isinstance(saved, dict):
        raise ValueError("snapshot_not_object")
    required = {"enabled", "initial_balance", "balance", "equity", "positions", "trades", "events", "day", "day_start", "locked"}
    if not required.issubset(saved):
        raise ValueError("snapshot_missing_required_fields")
    for key in ("enabled", "locked"):
        if not isinstance(saved[key], bool):
            raise ValueError("snapshot_invalid_" + key)
    for key in ("initial_balance", "balance", "equity", "day_start"):
        value = saved[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise ValueError("snapshot_invalid_" + key)
    if not isinstance(saved["positions"], dict) or not isinstance(saved["trades"], list) or not isinstance(saved["events"], list):
        raise ValueError("snapshot_invalid_collections")
    # Validate each open position before it can affect equity, sizing or risk locks.
    # Older snapshots remain compatible because optional telemetry fields are not required.
    position_numeric = ("entry_price", "quantity", "notional", "risk_amount",
                        "stop_loss", "take_profit", "unrealized_pnl")
    for key, position in saved["positions"].items():
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{3,80}", key):
            raise ValueError("snapshot_invalid_position_symbol")
        if not isinstance(position, dict) or position.get("symbol") != key:
            raise ValueError("snapshot_invalid_position")
        side = position.get("side")
        if side not in ("LONG", "SHORT"):
            raise ValueError("snapshot_invalid_position_side")
        values = {}
        for field in position_numeric:
            value = position.get(field)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError("snapshot_invalid_position_" + field)
            values[field] = float(value)
        for field in ("entry_price", "quantity", "notional", "stop_loss", "take_profit"):
            if values[field] <= 0:
                raise ValueError("snapshot_nonpositive_position_" + field)
        if values["risk_amount"] < 0:
            raise ValueError("snapshot_negative_position_risk_amount")
        # Older snapshots may contain a zero risk_amount even though the
        # entry, stop and quantity are valid. Reconstruct the conservative
        # stop-distance risk rather than rejecting the entire saved portfolio.
        if values["risk_amount"] == 0:
            values["risk_amount"] = abs(values["entry_price"] - values["stop_loss"]) * values["quantity"]
            if values["risk_amount"] <= 0:
                raise ValueError("snapshot_unrecoverable_position_risk_amount")
            position["risk_amount"] = values["risk_amount"]
        # Position sizing and the portfolio leverage cap both rely on notional.
        # Reject internally inconsistent snapshots before they can understate exposure.
        expected_notional = values["entry_price"] * values["quantity"]
        if not math.isclose(values["notional"], expected_notional, rel_tol=0.005, abs_tol=0.01):
            raise ValueError("snapshot_position_notional_mismatch")
        if values["risk_amount"] > values["notional"] * 1.01:
            raise ValueError("snapshot_position_risk_exceeds_notional")
        if side == "LONG" and not (values["stop_loss"] < values["entry_price"] < values["take_profit"]):
            raise ValueError("snapshot_invalid_long_price_levels")
        if side == "SHORT" and not (values["take_profit"] < values["entry_price"] < values["stop_loss"]):
            raise ValueError("snapshot_invalid_short_price_levels")
        for field in ("fee_bps", "entry_fee", "funding_pnl", "leverage_cap"):
            if field in position:
                value = position[field]
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                    raise ValueError("snapshot_invalid_position_" + field)
                if field in ("fee_bps", "entry_fee") and value < 0:
                    raise ValueError("snapshot_negative_position_" + field)
                if field == "leverage_cap" and value <= 0:
                    raise ValueError("snapshot_invalid_position_" + field)
        if not isinstance(position.get("opened_at"), str) or parse_news_timestamp(position["opened_at"]) is None:
            raise ValueError("snapshot_invalid_position_opened_at")
        funding_ids = position.get("funding_applied_ids", [])
        if not isinstance(funding_ids, list) or len(funding_ids) > 1000 or any(not isinstance(item, (str, int)) for item in funding_ids):
            raise ValueError("snapshot_invalid_position_funding_ids")
    if not isinstance(saved["day"], str):
        raise ValueError("snapshot_invalid_day")
    if "scan_errors" in saved and not isinstance(saved["scan_errors"], list):
        raise ValueError("snapshot_invalid_scan_errors")
    if "scan_quality" in saved and saved["scan_quality"] not in ("unknown", "ok", "degraded"):
        raise ValueError("snapshot_invalid_scan_quality")
    if "scan_after_symbol" in saved and (
            not isinstance(saved["scan_after_symbol"], str)
            or len(saved["scan_after_symbol"]) > 80
            or (saved["scan_after_symbol"] and not re.fullmatch(r"[A-Za-z0-9_-]{3,80}", saved["scan_after_symbol"]))):
        raise ValueError("snapshot_invalid_scan_after_symbol")
    for key in ("scan_cursor", "universe_count", "signals_considered", "signals_rejected", "confirmation_errors", "news_blocked", "flow_confirmed", "funding_settlements", "scan_skipped"):
        if key in saved and (isinstance(saved[key], bool) or not isinstance(saved[key], int) or saved[key] < 0):
            raise ValueError("snapshot_invalid_" + key)
    if "funding_pnl" in saved:
        value = saved["funding_pnl"]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError("snapshot_invalid_funding_pnl")
    if "oi_history" in saved:
        if not isinstance(saved["oi_history"], dict) or len(saved["oi_history"]) > 1200:
            raise ValueError("snapshot_invalid_oi_history")
        for symbol, samples in saved["oi_history"].items():
            if not isinstance(symbol, str) or not isinstance(samples, list) or len(samples) > 24:
                raise ValueError("snapshot_invalid_oi_history")
            for sample in samples:
                if not isinstance(sample, dict):
                    raise ValueError("snapshot_invalid_oi_sample")
                for field in ("time_ms", "open_interest", "price"):
                    value = sample.get(field)
                    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                        raise ValueError("snapshot_invalid_oi_sample")
    return {key: saved[key] for key in PAPER_STATE_KEYS if key in saved}


async def paper_restore():
    restored = False
    saved = None
    if PAPER_SQLITE_PATH:
        try:
            saved = persistence.load_paper_state()
            if saved is not None:
                PAPER.update(validate_paper_snapshot(saved))
                restored = True
                PAPER["storage_backend"] = "SQLITE_PERSISTENT_VOLUME"
        except Exception as exc:
            logger.error("SQLite paper-state restore unavailable or invalid: %s", type(exc).__name__)
    try:
        if restored:
            raise RuntimeError("sqlite_state_already_restored")
        async with httpx.AsyncClient(timeout=8.0) as client:
            response = await client.get(PAPER_SNAPSHOT_URL, headers={"Cache-Control": "no-cache"})
            response.raise_for_status()
            saved = validate_paper_snapshot(response.json())
            PAPER.update(saved)
            restored = True
            PAPER["storage_backend"] = "GITHUB_ACTIONS_FREE_SNAPSHOT"
            if PAPER_SQLITE_PATH:
                persistence.save_paper_state(paper_state_payload())
    except Exception as exc:
        if not restored:
            logger.warning("GitHub paper snapshot restore unavailable or invalid: %s (%s)", type(exc).__name__, str(exc)[:120])
    if not restored and PAPER_STATE_PATH:
        try:
            path = Path(PAPER_STATE_PATH)
            if path.exists():
                saved = validate_paper_snapshot(json.loads(path.read_text(encoding="utf-8")))
                PAPER.update(saved)
                restored = True
        except Exception as exc:
            logger.error("Local paper state restore unavailable or invalid: %s", type(exc).__name__)
    PAPER["state_restored"] = restored
    if restored:
        paper_event("restored", "وضعیت معاملات آزمایشی از نسخه پشتیبان رایگان GitHub بازیابی شد")
    else:
        # Fail closed: never start a fresh virtual account after a failed restore.
        PAPER["enabled"] = False
        PAPER["last_error"] = "STATE_RESTORE_REQUIRED"
        logger.error("Paper engine remains paused because no valid persistent snapshot was restored")

PAPER_RISK_PCT=0.5
PAPER_DAILY_LOSS_PCT=2.0
PAPER_MAX_LEVERAGE=3.0
PAPER_MAX_PORTFOLIO_RISK_PCT=1.5
PAPER_SCAN_LIMIT=32
# Sample OI independently for the next 24 symbols each cycle. Together with
# the 32 full market-context symbols this refreshes the ~899-symbol universe
# faster while keeping OI sampling independent and avoiding duplicate symbols.
# The additional full-context requests increase market-data traffic by ~33%;
# monitor Toobit response errors and scan quality after deployment.
OI_SCAN_LIMIT=24
PAPER_SLIPPAGE_BPS=2.0

def paper_execution_price(reference_price, side, is_entry):
    # Conservative adverse fill assumption for both long and short positions.
    adverse = PAPER_SLIPPAGE_BPS / 10000.0
    if (side == "LONG" and is_entry) or (side == "SHORT" and not is_entry):
        return reference_price * (1 + adverse)
    return reference_price * (1 - adverse)

def paper_event(kind,message,**details):
    PAPER["events"].insert(0,{"time":datetime.now(timezone.utc).isoformat(),"kind":kind,"message":message,**details})
    PAPER["events"]=PAPER["events"][:200]
    paper_persist()
    if kind in ("opened", "closed", "risk_lock") and persistence.push_is_configured():
        try:
            asyncio.get_running_loop().create_task(
                persistence.send_web_push({"title":"SAMER AI · هشدار معاملاتی آزمایشی","body":str(message)[:180],"tag":"samer-"+kind})
            )
        except RuntimeError:
            logger.debug("Push delivery skipped outside an active event loop")

def paper_equity():
    PAPER["equity"]=round(PAPER["balance"]+sum(p.get("unrealized_pnl",0) for p in PAPER["positions"].values()),8)
    loss=max(0,(PAPER["day_start"]-PAPER["equity"])/PAPER["day_start"]*100) if PAPER["day_start"] else 0
    if loss>=PAPER_DAILY_LOSS_PCT and not PAPER["locked"]:
        PAPER["locked"]=True
        paper_event("risk_lock","حد ضرر روزانه فعال شد؛ ورود جدید متوقف است",loss_pct=round(loss,3))

def paper_close(symbol,price,reason):
    p=PAPER["positions"].pop(symbol,None)
    if not p:return
    direction=1 if p["side"]=="LONG" else -1
    fill_price=paper_execution_price(price,p["side"],False)
    gross=(fill_price-p["entry_price"])*p["quantity"]*direction
    fee=abs(fill_price*p["quantity"])*p["fee_bps"]/10000
    net=gross-fee
    # Entry fees were deducted when the position opened and funding cashflows
    # were credited when each settlement was applied. Do not book either again
    # at close; only realize gross price PnL less the exit fee here.
    PAPER["balance"]=round(PAPER["balance"]+gross-fee,8)
    trade={**p,"exit_price":round(fill_price,10),"reference_exit_price":round(price,10),"slippage_bps":PAPER_SLIPPAGE_BPS,"exit_time":datetime.now(timezone.utc).isoformat(),"exit_reason":reason,"gross_pnl":round(gross,6),"exit_fee":round(fee,6),"fees":round(float(p.get("entry_fee",0))+fee,6),"net_pnl":round(gross-float(p.get("entry_fee",0))-fee+float(p.get("funding_pnl",0)),6)}
    PAPER["trades"].insert(0,trade); PAPER["trades"]=PAPER["trades"][:500]
    strategy_meta = p.get("strategy_metadata") or {}
    if strategy_meta.get("event_id") and strategy_meta.get("journal_persisted"):
        try:
            record_strategy_outcome(
                event_id=strategy_meta["event_id"], net_pnl=trade["net_pnl"], outcome_status="CLOSED"
            )
        except Exception as journal_exc:
            logger.warning("STRATEGY_OUTCOME_JOURNAL_UNAVAILABLE symbol=%s error=%s", symbol, type(journal_exc).__name__)
    # The event ledger must report the same fully-costed result as the trade record.
    paper_event("closed",f"{symbol} {p['side']} بسته شد: {reason}",symbol=symbol,net_pnl=trade["net_pnl"])
    paper_equity()

def paper_rank_candidates(candidates):
    """Rank by quote liquidity first, with a stable symbol tie-breaker."""
    return sorted(candidates, key=lambda item: (-float(item[0]), str(item[1])))


def paper_select_batch(candidates, cursor, limit):
    if not candidates:
        return [], 0
    start = max(0, int(cursor)) % len(candidates)
    count = min(max(1, int(limit)), len(candidates) - start)
    selected = candidates[start:start + count]
    next_cursor = 0 if start + count >= len(candidates) else start + count
    return selected, next_cursor

def paper_select_batch_after_symbol(candidates, last_symbol, limit):
    """Stable symbol round-robin; rank liquidity inside each selected batch."""
    if not candidates:
        return [], str(last_symbol or "")
    ordered = sorted(candidates, key=lambda item: str(item[1]))
    cursor_symbol = str(last_symbol or "")
    start = next((i for i, item in enumerate(ordered) if str(item[1]) > cursor_symbol), 0)
    count = min(max(1, int(limit)), len(ordered))
    selected = ordered[start:start + count]
    if len(selected) < count:
        selected.extend(ordered[:count - len(selected)])
    next_symbol = str(selected[-1][1])
    return paper_rank_candidates(selected), next_symbol


def paper_select_market_and_oi_batches(candidates, last_symbol, market_limit=PAPER_SCAN_LIMIT, oi_limit=OI_SCAN_LIMIT):
    """Split each rotation into full-context and OI-only batches without overlap."""
    market_batch, market_cursor = paper_select_batch_after_symbol(
        candidates, last_symbol, market_limit
    )
    market_symbols = {str(item[1]) for item in market_batch}
    remaining = [item for item in candidates if str(item[1]) not in market_symbols]
    oi_batch, next_cursor = paper_select_batch_after_symbol(
        remaining, market_cursor, oi_limit
    )
    return market_batch, oi_batch, next_cursor if oi_batch else market_cursor


def paper_oi_refresh_rotation_minutes(universe_count, valid_samples_last_cycle):
    """Estimate real OI refresh coverage from successful, not attempted, samples."""
    if isinstance(universe_count, bool) or int(universe_count) <= 0:
        return None
    sample_rate = valid_samples_last_cycle or (PAPER_SCAN_LIMIT + OI_SCAN_LIMIT)
    return math.ceil(int(universe_count) / max(1, int(sample_rate)))


def paper_open(symbol,side,entry,atr,market_context=None):
    # Reject malformed inputs before any balance or position mutation.
    if (not isinstance(symbol, str) or not re.fullmatch(r"[A-Za-z0-9_-]{3,80}", symbol)
            or side not in ("LONG", "SHORT")
            or isinstance(entry, bool) or not isinstance(entry, (int, float))
            or isinstance(atr, bool) or not isinstance(atr, (int, float))
            or not math.isfinite(entry) or not math.isfinite(atr)
            or entry <= 0 or atr <= 0):
        return
    # Refresh equity before sizing so prior fees and mark-to-market PnL are included.
    paper_equity()
    if symbol in PAPER["positions"] or PAPER["locked"] or not PAPER["enabled"]:
        return
    entry=paper_execution_price(entry,side,True)
    distance=max(atr*1.5,entry*.001)
    equity=max(0.0,float(PAPER["equity"]))
    used_risk=sum(max(0.0,float(p.get("risk_amount",0))) for p in PAPER["positions"].values())
    used_notional=sum(max(0.0,float(p.get("notional",0))) for p in PAPER["positions"].values())
    estimated_execution_cost=entry*(2*PAPER_SLIPPAGE_BPS+2*5.0)/10000
    effective_risk_per_unit=distance+estimated_execution_cost
    entry_fee_per_unit=entry*0.0005
    if equity<=0 or effective_risk_per_unit<=0:
        return
    # Solve each sizing constraint against projected post-entry equity, including
    # the entry fee. This prevents a batch of same-cycle entries from exceeding
    # the per-trade, aggregate portfolio-risk, or leverage caps by fee leakage.
    trade_risk_pct=PAPER_RISK_PCT/100
    portfolio_risk_pct=PAPER_MAX_PORTFOLIO_RISK_PCT/100
    correlation_multiplier=float((market_context or {}).get("correlation_risk", {}).get("multiplier", 1.0))
    if not math.isfinite(correlation_multiplier) or not 0 < correlation_multiplier <= 1:
        return
    trade_risk_budget=equity*trade_risk_pct*correlation_multiplier
    portfolio_risk_budget=max(0.0,equity*portfolio_risk_pct-used_risk)
    qty_trade=trade_risk_budget/(effective_risk_per_unit+entry_fee_per_unit*trade_risk_pct)
    qty_portfolio=portfolio_risk_budget/(effective_risk_per_unit+entry_fee_per_unit*portfolio_risk_pct)
    leverage_budget=max(0.0,equity*PAPER_MAX_LEVERAGE-used_notional)
    qty_leverage=leverage_budget/(entry+entry_fee_per_unit*PAPER_MAX_LEVERAGE)
    qty=max(0.0,min(qty_trade,qty_portfolio,qty_leverage))
    qty=math.floor(qty*10000000000)/10000000000
    if qty<=0:
        return
    stop=entry-distance if side=="LONG" else entry+distance
    strategy_meta=(market_context or {}).get("strategy") or {}
    objective=strategy_meta.get("trade_objective") or {}
    # Paper entries must obey the same 15m contract as live entries; never
    # silently fall back to the legacy 2R target when objective metadata is absent.
    if (
        strategy_meta.get("expected_horizon_minutes") != 15
        or objective.get("policy_version") != "samer-15m-net-objective-v1"
        or objective.get("status") != "15M_EDGE_PRESENT"
        or objective.get("side") != side
        or objective.get("horizon_minutes") != 15
    ):
        return
    raw_target=strategy_meta.get("take_profit")
    if raw_target is None or objective.get("target_price") is None:
        return
    try:
        target=float(raw_target)
        objective_target=float(objective["target_price"])
    except (TypeError, ValueError, OverflowError):
        return
    if (
        not math.isfinite(target) or not math.isfinite(objective_target)
        or target != objective_target or target <= 0
        or (side=="LONG" and target <= entry)
        or (side=="SHORT" and target >= entry)
    ):
        return
    funding_rate = 0.0
    try:
        raw_funding = (market_context or {}).get("funding_rate")
        if raw_funding is not None:
            funding_rate = float(raw_funding)
        if not math.isfinite(funding_rate) or abs(funding_rate) >= 1:
            return
    except (TypeError, ValueError, OverflowError):
        return
    direction = 1.0 if side=="LONG" else -1.0
    estimated_target_cost = (
        entry * 0.0005 + target * 0.0005
        + (entry + target) * PAPER_SLIPPAGE_BPS / 10000
        + max(0.0, funding_rate * direction) * entry
    )
    if abs(target-entry) <= estimated_target_cost:
        paper_event(
            "entry_skipped_net_profit",
            f"ورود آزمایشی {symbol} به دلیل سود خالص ناکافی پس از هزینه‌ها رد شد",
            symbol=symbol, estimated_target_cost=round(estimated_target_cost, 10),
        )
        return
    entry_fee=qty*entry_fee_per_unit
    PAPER["balance"]=round(PAPER["balance"]-entry_fee,8)
    p={"symbol":symbol,"side":side,"entry_price":round(entry,10),"reference_entry_price":round(entry/(1+(PAPER_SLIPPAGE_BPS/10000 if side=="LONG" else -PAPER_SLIPPAGE_BPS/10000)),10),"quantity":round(qty,10),"notional":round(qty*entry,8),"risk_amount":round(qty*effective_risk_per_unit,8),"stop_loss":round(stop,10),"take_profit":round(target,10),"opened_at":datetime.now(timezone.utc).isoformat(),"unrealized_pnl":0.0,"fee_bps":5.0,"entry_fee":round(entry_fee,8),"slippage_bps":PAPER_SLIPPAGE_BPS,"leverage_cap":PAPER_MAX_LEVERAGE,"funding_pnl":0.0,"funding_applied_ids":[],"market_confirmation":market_context or {},"strategy_metadata":(market_context or {}).get("strategy") or {}}
    PAPER["positions"][symbol]=p
    paper_equity()
    paper_event("opened",f"ورود آزمایشی {side} روی {symbol}",symbol=symbol,entry=entry,stop=stop,target=target)


def market_confirmation_decision(side, orderbook_imbalance, funding_rate=None, long_account=None, oi_change_pct=None, price_change_pct=None, trade_flow_imbalance=None, news_risk=None, orderbook_source="DEPTH", oi_15m_change_pct=None, price_15m_change_pct=None):
    """Conservative confirmation gate. Open interest is context only without a time series."""
    if side not in ("LONG", "SHORT") or orderbook_imbalance is None:
        return {"eligible": False, "score": 0, "reason": "ORDERBOOK_UNAVAILABLE"}
    direction = 1 if side == "LONG" else -1
    try:
        imbalance = float(orderbook_imbalance)
    except (TypeError, ValueError):
        return {"eligible": False, "score": 0, "reason": "INVALID_ORDERBOOK"}
    if not math.isfinite(imbalance):
        return {"eligible": False, "score": 0, "reason": "INVALID_ORDERBOOK"}
    score = 0
    # Top-of-book fallback is a weaker liquidity sample than full depth;
    # require a stronger directional imbalance before it can confirm.
    book_threshold = 0.20 if orderbook_source == "FUTURES_BOOK_TICKER_FALLBACK" else 0.12
    book_confirmed = imbalance * direction >= book_threshold
    if book_confirmed:
        score += 1
    elif imbalance * direction <= -book_threshold:
        score -= 1
    if funding_rate is not None:
        try:
            rate = float(funding_rate)
            if math.isfinite(rate) and abs(rate) >= 0.0005:
                score += -1 if rate * direction > 0 else 1
        except (TypeError, ValueError):
            pass
    if long_account is not None:
        try:
            ratio = float(long_account)
            if math.isfinite(ratio) and 0 <= ratio <= 1:
                if (side == "LONG" and ratio >= 0.72) or (side == "SHORT" and ratio <= 0.28):
                    score -= 1
                elif (side == "LONG" and ratio <= 0.28) or (side == "SHORT" and ratio >= 0.72):
                    score += 1
        except (TypeError, ValueError):
            pass
    trade_flow_signal = "NO_DATA"
    if trade_flow_imbalance is not None:
        try:
            flow = float(trade_flow_imbalance)
            if math.isfinite(flow):
                if flow * direction >= 0.15:
                    score += 1
                    trade_flow_signal = "CONFIRMS"
                elif flow * direction <= -0.15:
                    score -= 1
                    trade_flow_signal = "OPPOSES"
                else:
                    trade_flow_signal = "NEUTRAL"
        except (TypeError, ValueError):
            trade_flow_signal = "INVALID"
    news_blocked = bool((news_risk or {}).get("blocked"))
    oi_signal = "NO_HISTORY"
    oi_15m_signal = "NO_HISTORY"
    if oi_15m_change_pct is not None and price_15m_change_pct is not None:
        try:
            oi_15m_delta = float(oi_15m_change_pct)
            price_15m_delta = float(price_15m_change_pct)
            if math.isfinite(oi_15m_delta) and math.isfinite(price_15m_delta):
                if oi_15m_delta >= 1.0 and abs(price_15m_delta) >= 0.5:
                    if price_15m_delta * direction > 0:
                        oi_15m_signal = "15M_BUILDUP_CONFIRMS"
                        score += 1
                    else:
                        oi_15m_signal = "15M_BUILDUP_OPPOSES"
                        score -= 1
                elif oi_15m_delta <= -1.0:
                    oi_15m_signal = "15M_DELEVERAGING"
                else:
                    oi_15m_signal = "15M_NEUTRAL"
        except (TypeError, ValueError):
            oi_15m_signal = "INVALID"
    if oi_change_pct is not None and price_change_pct is not None:
        try:
            oi_delta = float(oi_change_pct)
            price_delta = float(price_change_pct)
            if math.isfinite(oi_delta) and math.isfinite(price_delta):
                if oi_delta <= -0.5:
                    oi_signal = "DELEVERAGING"
                elif oi_delta >= 0.5 and abs(price_delta) >= 0.3:
                    oi_signal = (
                        "POSITION_BUILDUP_CONFIRMS"
                        if price_delta * direction > 0
                        else "POSITION_BUILDUP_OPPOSES"
                    )
                else:
                    oi_signal = "NEUTRAL"
                # The 15m and latest-sample OI readings overlap in time. Treat
                # them as one evidence family: score the 15m observation when
                # it is valid, and use the latest-sample delta only as fallback.
                # This prevents one OI move from being counted twice against
                # (or in favor of) an otherwise valid market setup.
                has_valid_15m_oi = (
                    oi_15m_change_pct is not None
                    and price_15m_change_pct is not None
                    and math.isfinite(float(oi_15m_change_pct))
                    and math.isfinite(float(price_15m_change_pct))
                )
                if not has_valid_15m_oi:
                    if oi_delta <= -0.5:
                        score -= 1
                    elif oi_delta >= 0.5 and abs(price_delta) >= 0.3:
                        score += 1 if price_delta * direction > 0 else -1
        except (TypeError, ValueError, OverflowError):
            oi_signal = "INVALID"
    # A directional order-book confirmation is sufficient with one supporting
    # factor. When the book is neutral/opposed, require two net independent
    # context confirmations; this avoids making order-book dominance a hard
    # veto while still rejecting weak or conflicting setups. Missing/invalid
    # order-book data and fresh high-impact news remain hard blocks.
    required_score = 1 if book_confirmed else 2
    eligible = score >= required_score and not news_blocked
    confirmation_basis = (
        "ORDERBOOK_PLUS_CONTEXT" if book_confirmed
        else "MULTI_FACTOR_CONTEXT" if eligible
        else "INSUFFICIENT"
    )
    news_reason = (news_risk or {}).get("reason")
    rejection_reason = (
        "NEWS_DATA_UNAVAILABLE" if news_blocked and news_reason == "NEWS_DATA_UNAVAILABLE"
        else "FRESH_HIGH_IMPACT_NEWS" if news_blocked
        else "CONFIRMED" if eligible
        else "INSUFFICIENT_CONFIRMATION"
    )
    return {"eligible": eligible, "score": score,
            "orderbook_confirmed": book_confirmed, "oi_signal": oi_signal,
            "oi_15m_signal": oi_15m_signal,
            "trade_flow_signal": trade_flow_signal, "news_blocked": news_blocked,
            "confirmation_basis": confirmation_basis,
            "required_score": required_score, "reason": rejection_reason}


def parse_open_interest_value(payload, futures_symbol):
    """Normalize documented/observed Toobit OI response envelopes without guessing a symbol."""
    if not isinstance(futures_symbol, str) or not futures_symbol.strip():
        return None

    candidates = []
    if isinstance(payload, list):
        candidates = payload
    elif isinstance(payload, dict):
        rows = payload.get("openInterestList")
        if isinstance(rows, list):
            candidates = rows
        elif isinstance(payload.get("data"), list):
            candidates = payload["data"]
        elif isinstance(payload.get("data"), dict):
            nested = payload["data"]
            nested_rows = nested.get("openInterestList")
            candidates = nested_rows if isinstance(nested_rows, list) else [nested]
        else:
            candidates = [payload]

    matches = [
        item for item in candidates
        if isinstance(item, dict)
        and str(item.get("symbol") or item.get("symbolId") or "").strip().upper()
        == futures_symbol.strip().upper()
    ]
    # Duplicate matches are ambiguous; never select an arbitrary OI value.
    if len(matches) != 1:
        return None
    # The REST schema documents "size"; Toobit's newer agent/CLI surface also
    # exposes the same quantity as "openInterest". Accept explicit aliases only.
    raw_value = next(
        (matches[0].get(field) for field in ("size", "openInterest", "open_interest", "openInterestValue")
         if matches[0].get(field) is not None),
        None,
    )
    try:
        value = float(raw_value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def update_oi_history(symbol, open_interest, price, now_ms=None):
    if open_interest is None or price is None:
        return None
    try:
        oi = float(open_interest)
        px = float(price)
        stamp = int(now_ms if now_ms is not None else datetime.now(timezone.utc).timestamp() * 1000)
        if not all(math.isfinite(x) for x in (oi, px)) or oi <= 0 or px <= 0 or stamp <= 0:
            return None
    except (TypeError, ValueError, OverflowError):
        return None
    history = PAPER.setdefault("oi_history", {})
    samples = history.setdefault(symbol, [])
    if samples and stamp <= int(samples[-1]["time_ms"]):
        # Out-of-order or duplicate timestamps must not create negative/zero deltas.
        return None
    previous = samples[-1] if samples else None
    # Avoid storing redundant samples more frequently than every five minutes,
    # but still calculate the current trend from the latest stored observation.
    # Returning None here discarded valid history on every fast scan revisit.
    if previous is None or stamp - int(previous["time_ms"]) >= 5 * 60 * 1000:
        samples.append({"time_ms": stamp, "open_interest": oi, "price": px})
        del samples[:-24]
        if len(history) > 1200:
            oldest = sorted(history, key=lambda key: history[key][-1]["time_ms"] if history[key] else 0)
            for key in oldest[:len(history) - 1200]:
                history.pop(key, None)
    if not previous or stamp - int(previous["time_ms"]) > 6 * 60 * 60 * 1000:
        return None
    oi_change = (oi / float(previous["open_interest"]) - 1) * 100
    price_change = (px / float(previous["price"]) - 1) * 100
    result = {"oi_change_pct": round(oi_change, 4), "price_change_pct": round(price_change, 4),
              "sample_gap_ms": stamp - int(previous["time_ms"])}
    # Keep a rolling two-hour window. Universe rotation and active-position
    # prioritization make per-symbol sample spacing irregular, so choose the
    # stored sample nearest 15 minutes ago instead of assuming samples[-4].
    reference_candidates = [
        sample for sample in samples[:-1]
        if 10 * 60 * 1000 <= stamp - int(sample["time_ms"]) <= 25 * 60 * 1000
    ]
    if reference_candidates:
        reference = min(
            reference_candidates,
            key=lambda sample: abs((stamp - int(sample["time_ms"])) - 15 * 60 * 1000),
        )
        reference_gap = stamp - int(reference["time_ms"])
        result["oi_15m_change_pct"] = round((oi / float(reference["open_interest"]) - 1) * 100, 4)
        result["price_15m_change_pct"] = round((px / float(reference["price"]) - 1) * 100, 4)
        result["sample_gap_15m_ms"] = reference_gap
    return result


async def fetch_paper_market_confirmation(symbol):
    """Fetch public Toobit derivatives context; no API key is required."""
    futures_symbol = toobit_futures_symbol(symbol)

    async def fetch_with_receipt(path):
        data = await optional_toobit_get(path)
        received_at_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        return data, received_at_ms

    depth_result, funding_result, oi_data, ratio_data, trades_data = await asyncio.gather(
        fetch_with_receipt(f"/quote/v1/depth?symbol={futures_symbol}&limit=20") if futures_symbol else asyncio.sleep(0, result=(None, None)),
        fetch_with_receipt(f"/api/v1/futures/fundingRate?symbol={futures_symbol}") if futures_symbol else asyncio.sleep(0, result=(None, None)),
        optional_toobit_get(f"/quote/v1/openInterest?symbol={futures_symbol}") if futures_symbol else asyncio.sleep(0, result=None),
        optional_toobit_get(f"/quote/v1/globalLongShortAccountRatio?symbol={futures_symbol}&period=15m&limit=2") if futures_symbol else asyncio.sleep(0, result=None),
        optional_toobit_get(f"/quote/v1/trades?symbol={futures_symbol}&limit=60") if futures_symbol else asyncio.sleep(0, result=None),
    )
    depth_data, depth_received_at_ms = depth_result
    funding_data, funding_observed_at_ms = funding_result
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    imbalance = None
    depth_age_ms = None
    depth_matching_time_age_ms = None
    orderbook_source = "UNAVAILABLE"
    orderbook_fallback_status = "NOT_REQUESTED"
    orderbook_fallback_age_ms = None
    orderbook_fallback_exchange_time_age_ms = None
    bid_qty = ask_qty = total = None

    if isinstance(depth_data, dict) and isinstance(depth_data.get("b"), list) and isinstance(depth_data.get("a"), list):
        try:
            def valid_depth_quantity(level):
                if not isinstance(level, list) or len(level) < 2:
                    return 0.0
                price = float(level[0])
                quantity = float(level[1])
                if not math.isfinite(price) or price <= 0 or not math.isfinite(quantity) or quantity < 0:
                    return 0.0
                return quantity

            bid_qty = sum(valid_depth_quantity(level) for level in depth_data["b"][:10])
            ask_qty = sum(valid_depth_quantity(level) for level in depth_data["a"][:10])
            total = bid_qty + ask_qty
            timestamp = int(depth_data.get("t") or 0)
            depth_matching_time_age_ms = now_ms - timestamp if timestamp else None
            depth_snapshot_age_ms = now_ms - depth_received_at_ms if depth_received_at_ms else None
            # Toobit "t" is the last matching-trade time, not the snapshot
            # generation time. Freshness is measured from successful receipt
            # of this REST snapshot; old matching times are valid on quiet books.
            timestamp_sane = (
                depth_matching_time_age_ms is not None
                and depth_matching_time_age_ms >= -5000
            )
            snapshot_fresh = (
                depth_snapshot_age_ms is not None
                and 0 <= depth_snapshot_age_ms <= 30000
            )
            if timestamp_sane and snapshot_fresh and math.isfinite(total) and total > 0:
                imbalance = (bid_qty - ask_qty) / total
                depth_age_ms = depth_snapshot_age_ms
                orderbook_source = "DEPTH"
        except (TypeError, ValueError, IndexError, OverflowError):
            imbalance = None

    # Keep the REST book-ticker "t" timestamp under its existing 30-second
    # freshness check; unlike depth, the REST docs label it only as "Time".
    if imbalance is None and futures_symbol:
        orderbook_fallback_status = "NO_RESPONSE"
        book_ticker_data = await optional_toobit_get(
            f"/quote/v1/contract/ticker/bookTicker?symbol={futures_symbol}"
        )
        ticker_now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        ticker_rows = (
            book_ticker_data if isinstance(book_ticker_data, list)
            else [book_ticker_data] if isinstance(book_ticker_data, dict) else []
        )
        ticker = next(
            (row for row in ticker_rows
             if isinstance(row, dict) and row.get("s") == futures_symbol),
            None,
        )
        if not ticker:
            orderbook_fallback_status = "SYMBOL_NOT_FOUND" if ticker_rows else "NO_RESPONSE"
        if ticker:
            try:
                ticker_stamp = int(ticker.get("t") or 0)
                ticker_exchange_time_age_ms = ticker_now_ms - ticker_stamp if ticker_stamp else None
                orderbook_fallback_exchange_time_age_ms = ticker_exchange_time_age_ms
                orderbook_fallback_age_ms = ticker_exchange_time_age_ms
                bid_price = float(ticker.get("b"))
                ask_price = float(ticker.get("a"))
                bid_size = float(ticker.get("bq"))
                ask_size = float(ticker.get("aq"))
                size_total = bid_size + ask_size
                if ticker_exchange_time_age_ms is None or not -5000 <= ticker_exchange_time_age_ms <= 30000:
                    orderbook_fallback_status = "STALE_OR_INVALID_EXCHANGE_TIME"
                elif not (
                    math.isfinite(bid_price) and math.isfinite(ask_price)
                    and math.isfinite(bid_size) and math.isfinite(ask_size)
                    and 0 < bid_price <= ask_price
                    and bid_size > 0 and ask_size > 0 and size_total > 0
                ):
                    orderbook_fallback_status = "INVALID_BOOK_FIELDS"
                else:
                    imbalance = (bid_size - ask_size) / size_total
                    depth_age_ms = ticker_exchange_time_age_ms
                    depth_matching_time_age_ms = None
                    orderbook_source = "FUTURES_BOOK_TICKER_FALLBACK"
                    orderbook_fallback_status = "ACCEPTED"
            except (TypeError, ValueError, OverflowError):
                orderbook_fallback_status = "INVALID_BOOK_FIELDS"
    if imbalance is None:
        orderbook_source = "UNAVAILABLE"
    funding_rows = funding_data if isinstance(funding_data, list) else [funding_data] if isinstance(funding_data, dict) else []
    funding = next((x for x in funding_rows if isinstance(x, dict) and x.get("symbol") == futures_symbol), None) if futures_symbol else None
    try:
        funding_rate = float(funding["rate"]) if funding and funding.get("rate") is not None else None
    except (TypeError, ValueError):
        funding_rate = None
    open_interest = parse_open_interest_value(oi_data, futures_symbol) if futures_symbol else None
    ratio_rows = ratio_data if isinstance(ratio_data, list) else ratio_data.get("data", []) if isinstance(ratio_data, dict) else []
    latest_ratio = ratio_rows[-1] if ratio_rows and isinstance(ratio_rows[-1], dict) else None
    long_account = None
    ratio_age_ms = None
    if latest_ratio:
        try:
            stamp = int(latest_ratio.get("timeStamp") or 0)
            ratio_age_ms = now_ms - stamp if stamp else None
            # Missing timestamps are treated as stale/unknown, never as fresh.
            if ratio_age_ms is not None and -60000 <= ratio_age_ms <= 45 * 60 * 1000:
                candidate_long_account = float(latest_ratio["longAccount"]) if latest_ratio.get("longAccount") is not None else None
                if candidate_long_account is not None and math.isfinite(candidate_long_account) and 0 <= candidate_long_account <= 1:
                    long_account = candidate_long_account
        except (TypeError, ValueError):
            long_account = None
    trade_flow_imbalance = None
    trade_flow_age_ms = None
    if isinstance(trades_data, list) and trades_data:
        try:
            buy_value = sell_value = 0.0
            valid_trade_times = []
            for trade in trades_data:
                if not isinstance(trade, dict):
                    continue
                price = float(trade.get("p"))
                quantity = float(trade.get("q"))
                stamp = int(trade.get("t") or 0)
                if price <= 0 or quantity <= 0 or stamp <= 0:
                    continue
                valid_trade_times.append(stamp)
                # Toobit ibm=true means buyer is maker, therefore taker aggressor sold.
                if trade.get("ibm") is True:
                    sell_value += price * quantity
                else:
                    buy_value += price * quantity
            total_flow = buy_value + sell_value
            trade_flow_age_ms = now_ms - max(valid_trade_times) if valid_trade_times else None
            if total_flow > 0 and trade_flow_age_ms is not None and -5000 <= trade_flow_age_ms <= 120000:
                trade_flow_imbalance = (buy_value - sell_value) / total_flow
        except (TypeError, ValueError, OverflowError):
            trade_flow_imbalance = None
    news_risk = news_risk_for_symbol(symbol)
    return {
        "orderbook_imbalance": round(imbalance, 5) if imbalance is not None else None,
        "orderbook_age_ms": depth_age_ms, "orderbook_source": orderbook_source,
        "orderbook_matching_time_age_ms": depth_matching_time_age_ms,
        "orderbook_fallback_status": orderbook_fallback_status,
        "orderbook_fallback_age_ms": orderbook_fallback_age_ms,
        "orderbook_fallback_exchange_time_age_ms": orderbook_fallback_exchange_time_age_ms,
        "trade_flow_imbalance": round(trade_flow_imbalance, 5) if trade_flow_imbalance is not None else None,
        "trade_flow_age_ms": trade_flow_age_ms, "news_risk": news_risk, "funding_rate": funding_rate,
        "funding_period": funding.get("period") if funding else None,
        "funding_observed_at_ms": funding_observed_at_ms,
        "open_interest": open_interest, "long_account": long_account,
        "short_account": (1 - long_account) if long_account is not None else None,
        "long_short_ratio": latest_ratio.get("longShortRatio") if latest_ratio else None,
        "ratio_age_ms": ratio_age_ms, "source": "Toobit public market data",
    }


def apply_paper_funding(position, funding_rows, now_ms=None):
    """Apply each published settlement once; positive funding is paid by longs."""
    if not isinstance(position, dict) or not isinstance(funding_rows, list):
        return 0.0
    now_ms = int(now_ms if now_ms is not None else datetime.now(timezone.utc).timestamp() * 1000)
    opened = parse_news_timestamp(position.get("opened_at"))
    opened_ms = int(opened.timestamp() * 1000) if opened else 0
    applied = set(str(x) for x in position.get("funding_applied_ids", []))
    direction = 1 if position.get("side") == "LONG" else -1 if position.get("side") == "SHORT" else 0
    notional = float(position.get("notional") or 0)
    if direction == 0 or notional <= 0:
        return 0.0
    total_cashflow = 0.0
    new_ids = []
    for row in funding_rows:
        if not isinstance(row, dict):
            continue
        try:
            event_id = str(row.get("id") or row.get("settleTime"))
            stamp = int(row.get("settleTime"))
            rate = float(row.get("settleRate"))
            if not event_id or event_id in applied or stamp <= opened_ms or stamp > now_ms:
                continue
            if not math.isfinite(rate) or abs(rate) > 0.05:
                continue
            cashflow = -direction * rate * notional
            total_cashflow += cashflow
            new_ids.append(event_id)
        except (TypeError, ValueError, OverflowError):
            continue
    if new_ids:
        position["funding_applied_ids"] = (position.get("funding_applied_ids", []) + new_ids)[-1000:]
        position["funding_pnl"] = round(float(position.get("funding_pnl", 0.0)) + total_cashflow, 8)
        PAPER["funding_settlements"] = int(PAPER.get("funding_settlements", 0)) + len(new_ids)
        PAPER["funding_pnl"] = round(float(PAPER.get("funding_pnl", 0.0)) + total_cashflow, 8)
        PAPER["balance"] = round(PAPER["balance"] + total_cashflow, 8)
        paper_event("funding_settlement", "تسویه Funding در حساب آزمایشی اعمال شد",
                    symbol=position.get("symbol"), events=len(new_ids), cashflow=round(total_cashflow, 8))
    return total_cashflow


async def _build_live_multi_agent_advisory(
    futures_symbol: str,
    candles_15m: list[dict[str, Any]],
    market_context: dict[str, Any],
    account_snapshot: dict[str, Any],
) -> dict[str, Any]:
    """Build read-only multi-agent evidence for the live coordinator.

    The result is advisory input only. It never changes candidate direction,
    sizing, preflight approval, or exchange execution authority.
    """
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    candle_5m, candle_1h, depth_payload = await asyncio.gather(
        fetch_closed_futures_mark_price_candles(futures_symbol, "5m", limit=100),
        fetch_closed_futures_mark_price_candles(futures_symbol, "1h", limit=100),
        optional_toobit_get(f"/quote/v1/depth?symbol={futures_symbol}&limit=20"),
        return_exceptions=True,
    )
    candles = {
        "5m": candle_5m if isinstance(candle_5m, list) else [],
        "15m": candles_15m if isinstance(candles_15m, list) else [],
        "1h": candle_1h if isinstance(candle_1h, list) else [],
    }
    spread_bps, imbalance = orderbook_metrics(depth_payload, now_ms=now_ms)
    oi_trend = market_context.get("oi_trend") or {}
    snapshot = {
        "generated_at_ms": now_ms,
        "symbol": futures_symbol,
        "market": {
            "candles": candles,
            "funding_rate": market_context.get("funding_rate"),
            "spread_bps": spread_bps,
            "orderbook_imbalance": imbalance,
            "open_interest_change_pct": oi_trend.get("oi_change_pct"),
        },
        "account": account_snapshot,
    }
    result = evaluate_multi_agent_research(snapshot, now_ms=now_ms)
    result["integration_scope"] = "LIVE_COORDINATOR_ADVISORY_INPUT"
    result["main_engine_final_authority"] = True
    result["risk_agent_execution_authority"] = "NONE"
    return result


async def paper_scan_once():
    today=datetime.now(timezone.utc).date().isoformat()
    live_execution_enabled = _live_strategy_execution_enabled()
    live_entries_paused = live_execution_enabled and _live_new_entries_paused()
    if not live_execution_enabled and PAPER["day"]!=today:
        PAPER["day"]=today; PAPER["day_start"]=PAPER["equity"]; PAPER["locked"]=False
        paper_event("daily_reset","سقف ضرر روزانه بازنشانی شد")
    if not PAPER["enabled"] and not live_execution_enabled:
        return
    data=await toobit_get("/quote/v1/contract/ticker/24hr")
    rows=data if isinstance(data,list) else data.get("data",[]) if isinstance(data,dict) else []
    # Deduplicate exchange aliases such as TBV_ETH... and ETH... to avoid
    # opening two paper positions on the same underlying contract.
    ranked_by_symbol = {}
    for r in rows:
        try:
            if isinstance(r, dict) and r.get("s") and float(r.get("qv") or 0) > 0 and float(r.get("c") or 0) > 0:
                symbol = str(r["s"])
                # This engine executes USDT-M futures only. Exclude USDC-M
                # contracts before liquidity ranking and candle/market scans.
                if not toobit_futures_symbol(symbol):
                    continue
                canonical = symbol.replace("TBV_", "")
                candidate = (float(r["qv"]), symbol, float(r["c"]))
                previous = ranked_by_symbol.get(canonical)
                if previous is None or (not symbol.startswith("TBV_") and previous[1].startswith("TBV_")):
                    ranked_by_symbol[canonical] = candidate
        except (TypeError, ValueError):
            pass
    ranked = paper_rank_candidates(ranked_by_symbol.values())
    if not ranked:
        raise RuntimeError("NO_VALID_TICKERS")
    PAPER["universe_count"] = len(ranked)
    prices = {symbol: price for _, symbol, price in ranked}
    closed_this_scan = set()
    if not live_execution_enabled:
        # Apply public historical funding settlements to open paper positions.
        open_symbols = list(PAPER["positions"])
        funding_symbols = [toobit_futures_symbol(symbol) for symbol in open_symbols]
        funding_results = await asyncio.gather(
            *(optional_toobit_get(f"/api/v1/futures/historyFundingRate?symbol={futures_symbol}&limit=1000") if futures_symbol else asyncio.sleep(0, result=None) for futures_symbol in funding_symbols),
            return_exceptions=True
        )
        now_funding_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        for symbol, rows in zip(open_symbols, funding_results):
            if isinstance(rows, list) and symbol in PAPER["positions"]:
                apply_paper_funding(PAPER["positions"][symbol], rows, now_funding_ms)
        # Close duplicate paper aliases before evaluating their positions.
        for symbol in list(PAPER["positions"]):
            canonical = symbol.replace("TBV_", "")
            if canonical != symbol and canonical in PAPER["positions"] and canonical in prices:
                paper_close(symbol, prices[canonical], "DUPLICATE_ALIAS_CLEANUP")
                closed_this_scan.add(symbol)
        for s,p in list(PAPER["positions"].items()):
            if s not in prices:continue
            price=prices[s]; direction=1 if p["side"]=="LONG" else -1
            estimated_exit=paper_execution_price(price,p["side"],False)
            estimated_exit_fee=abs(estimated_exit*p["quantity"])*float(p.get("fee_bps",5.0))/10000
            p["unrealized_pnl"]=round((estimated_exit-p["entry_price"])*p["quantity"]*direction-estimated_exit_fee,8)
            stop=price<=p["stop_loss"] if p["side"]=="LONG" else price>=p["stop_loss"]
            target=price>=p["take_profit"] if p["side"]=="LONG" else price<=p["take_profit"]
            if stop:
                paper_close(s,p["stop_loss"],"STOP_LOSS"); closed_this_scan.add(s)
            elif target:
                paper_close(s,p["take_profit"],"TAKE_PROFIT"); closed_this_scan.add(s)
        paper_equity()
        if PAPER["locked"]:
            PAPER["last_scan"]=datetime.now(timezone.utc).isoformat();return
    # Include open positions in candle analysis so confirmed reversals can close them.
    active_candidates=[] if live_execution_enabled else [
        (next((q for q,sym,px in ranked if sym==symbol),0.0),symbol,prices[symbol])
        for symbol in list(PAPER["positions"]) if symbol in prices and symbol not in closed_this_scan
    ]
    # Liquidity-ranked rotation prioritizes contracts with more executable
    # volume while still moving through the full universe over successive cycles.
    # Open positions are always checked first.
    free_candidates=[
        x for x in ranked
        if (live_execution_enabled or x[1] not in PAPER["positions"])
        and x[1] not in closed_this_scan
    ]
    scan_batch, oi_sample_batch, next_symbol = paper_select_market_and_oi_batches(
        free_candidates, PAPER.get("scan_after_symbol", "")
    )
    PAPER["scan_after_symbol"] = next_symbol
    PAPER["scan_cursor"] = (
        PAPER.get("scan_cursor", 0) + len(scan_batch) + len(oi_sample_batch)
    ) % max(1, len(free_candidates))
    candidates=active_candidates+scan_batch
    results=await asyncio.gather(*(fetch_closed_futures_mark_price_candles(s,"15m",limit=80) for _,s,_ in candidates),return_exceptions=True)
    scan_errors=[]
    scan_skipped=0
    successful_symbols=0
    pending_entries=[]
    strategy_metadata_by_symbol={}
    market_candidates=[]
    candidate_candles_by_symbol: dict[str, list[dict[str, Any]]] = {}
    market_returns_by_symbol: dict[str, list[float]] = {}
    market_last_candle_time_by_symbol: dict[str, int] = {}
    now_ms=int(datetime.now(timezone.utc).timestamp()*1000)
    for (_,symbol,price),candles in zip(candidates,results):
        if isinstance(candles,Exception):
            scan_errors.append({"symbol":symbol,"error":type(candles).__name__})
            continue
        if len(candles)<60:
            scan_skipped+=1
            logger.info("Skipping contract with insufficient closed candle history symbol=%s received=%s required=60", symbol, len(candles))
            continue
        sequence_quality = candle_sequence_quality(candles, 900_000, now_ms)
        if sequence_quality["status"] != "ok":
            scan_errors.append({
                "symbol": symbol,
                "error": "CANDLE_SEQUENCE_QUALITY_DEGRADED",
                "gap_count": sequence_quality["gap_count"],
                "misaligned_candle_count": sequence_quality["misaligned_candle_count"],
                "stale": sequence_quality["stale"],
                "future_candle": sequence_quality["future_candle"],
            })
            continue
        last=candles[-1]
        values=[last.get(k) for k in ("open","high","low","close","volume")]
        if any(not isinstance(v,(int,float)) or not math.isfinite(v) for v in values):
            scan_errors.append({"symbol":symbol,"error":"INVALID_CANDLE_VALUES"})
            continue
        if last["close"]<=0 or last["low"]<=0 or last["volume"]<0 or last["high"]<max(last["open"],last["close"],last["low"]) or last["low"]>min(last["open"],last["close"],last["high"]):
            scan_errors.append({"symbol":symbol,"error":"INVALID_OHLC"})
            continue
        candle_age_ms=now_ms-(int(last["time"])+900_000)
        if candle_age_ms < -60_000 or candle_age_ms > 20*60_000:
            scan_errors.append({"symbol":symbol,"error":"STALE_CLOSED_CANDLE","age_ms":candle_age_ms})
            continue
        successful_symbols+=1
        canonical_futures_symbol = toobit_futures_symbol(symbol)
        candidate_candles_by_symbol[canonical_futures_symbol] = candles
        market_returns_by_symbol[canonical_futures_symbol] = close_returns(candles)
        market_last_candle_time_by_symbol[canonical_futures_symbol] = int(candles[-1]["time"])
        market_candidates.append((symbol, price))
        try:
            strategy_decision = select_regime_aware_strategy(candles)
        except (ValueError, TypeError, OverflowError) as strategy_exc:
            scan_errors.append({"symbol": symbol, "error": "STRATEGY_INPUT_" + type(strategy_exc).__name__})
            continue
        side = strategy_decision["side"] if strategy_decision["side"] != "NEUTRAL" else None
        if side:
            try:
                objective = evaluate_15m_trade_objective(
                    candles, side=side, entry_price=price,
                    strategy_id=strategy_decision.get("strategy_id", "UNKNOWN"),
                    setup_score=strategy_decision.get("setup_score", 0.0),
                )
            except (ValueError, TypeError, OverflowError) as objective_exc:
                scan_errors.append({"symbol": symbol, "error": "15M_OBJECTIVE_" + type(objective_exc).__name__})
                side = None
            else:
                strategy_decision["trade_objective"] = objective
                if objective.get("status") != "15M_EDGE_PRESENT":
                    logger.info(
                        "15M_OBJECTIVE_REJECT symbol=%s side=%s reason=%s score=%s",
                        symbol, side, objective.get("status"), objective.get("directional_score"),
                    )
                    side = None
                else:
                    strategy_decision["take_profit"] = objective["target_price"]
        if side:
            strategy_metadata_by_symbol[symbol] = {
                **strategy_decision,
                "expected_horizon_minutes": 15,
                "event_id": uuid.uuid4().hex,
                "journal_persisted": False,
            }
        current=None if live_execution_enabled else PAPER["positions"].get(symbol)
        if current:
            # Adaptive management is confined to the Paper ledger. It consumes
            # validated closed candles and never calls an exchange mutation API.
            adaptive = manage_paper_position(
                current, mark_price=price, candles=candles, now_ms=now_ms,
            )
            if adaptive["action"] == "UPDATE_PROTECTION":
                next_stop = float(adaptive["stop_loss"])
                next_target = float(adaptive["take_profit"])
                current["stop_loss"] = next_stop
                current["take_profit"] = next_target
                current["adaptive_last_action"] = "UPDATE_PROTECTION"
                current["adaptive_last_reason"] = adaptive["reason"]
                paper_event(
                    "adaptive_protection_updated",
                    f"حفاظت آزمایشی {symbol} به‌صورت تطبیقی به‌روزرسانی شد",
                    symbol=symbol, stop_loss=next_stop, take_profit=next_target,
                    trend=adaptive.get("trend"),
                    trend_strength=adaptive.get("trend_strength"),
                    closed_candle_confirmations=adaptive.get("closed_candle_confirmations"),
                    exchange_mutations=0,
                )
            elif adaptive["action"] == "CLOSE_AND_REEVALUATE":
                # paper_close removes and realizes the complete simulated
                # position first. A reverse entry can only be considered by a
                # later scan after the position is absent from the ledger.
                paper_close(symbol,price,"ADAPTIVE_CONFIRMED_TREND_REVERSAL")
                closed_this_scan.add(symbol)
            else:
                current["adaptive_last_action"] = "HOLD"
                current["adaptive_last_reason"] = adaptive.get("reason")
            # Never fall through to the legacy one-signal reversal close.
            # Unverified adaptive inputs therefore fail closed to HOLD.
            continue
        if not side:continue
        ranges=[]
        for j in range(max(1,len(candles)-14),len(candles)):
            prev=candles[j-1]["close"]; c=candles[j]
            ranges.append(max(c["high"]-c["low"],abs(c["high"]-prev),abs(c["low"]-prev)))
        pending_entries.append((symbol,side,price,sum(ranges)/len(ranges) if ranges else 0))

    confirmation_results = await asyncio.gather(
        *(fetch_paper_market_confirmation(symbol) for symbol,_ in market_candidates),
        return_exceptions=True
    )
    contexts = {}
    confirmation_errors = 0
    oi_updated_symbols: set[str] = set()
    for (symbol, market_price), market_context in zip(market_candidates, confirmation_results):
        if isinstance(market_context, Exception):
            confirmation_errors += 1
            scan_errors.append({"symbol":symbol,"error":"MARKET_CONFIRMATION_"+type(market_context).__name__})
            continue
        oi_value = market_context.get("open_interest")
        oi_trend = update_oi_history(symbol, oi_value, market_price, now_ms)
        if oi_value is not None:
            oi_updated_symbols.add(symbol)
        market_context["oi_trend"] = oi_trend
        contexts[symbol] = market_context

    # Full market context covers the current 24-symbol strategy batch. In
    # parallel, collect only OI for the next 24 symbols, using the already
    # fetched live ticker prices. This halves OI-history rotation time without
    # multiplying depth, funding, ratio, and trade-flow requests.
    oi_sampling_candidates = [(symbol, price) for _, symbol, price in oi_sample_batch]
    # Retry OI-only for any full-context symbol whose OI field was unavailable,
    # including a transient context-fetch failure, so a failed candle/context
    # read does not create a hole in the independent OI rotation.
    for _, symbol, price in scan_batch:
        context = contexts.get(symbol)
        if context is None or context.get("open_interest") is None:
            oi_sampling_candidates.append((symbol, price))
    oi_only_results = await asyncio.gather(
        *(
            optional_toobit_get(
                f"/quote/v1/openInterest?symbol={toobit_futures_symbol(symbol)}"
            )
            for symbol, _ in oi_sampling_candidates
        ),
        return_exceptions=True,
    )
    oi_samples_valid = sum(
        1 for context in contexts.values() if context.get("open_interest") is not None
    )
    oi_samples_unavailable = 0
    oi_unavailable_symbols = []
    for (symbol, market_price), oi_payload in zip(oi_sampling_candidates, oi_only_results):
        if isinstance(oi_payload, Exception) or oi_payload is None:
            oi_samples_unavailable += 1
            oi_unavailable_symbols.append(symbol)
            continue
        futures_symbol = toobit_futures_symbol(symbol)
        open_interest = parse_open_interest_value(oi_payload, futures_symbol) if futures_symbol else None
        if open_interest is None:
            oi_samples_unavailable += 1
            oi_unavailable_symbols.append(symbol)
            continue
        update_oi_history(symbol, open_interest, market_price, now_ms)
        oi_updated_symbols.add(symbol)
        oi_samples_valid += 1
    PAPER["oi_scan_samples_last_cycle"] = oi_samples_valid
    PAPER["oi_scan_unavailable_last_cycle"] = oi_samples_unavailable
    PAPER["oi_scan_unavailable_symbols_last_cycle"] = oi_unavailable_symbols[:48]
    oi_refresh_minutes = paper_oi_refresh_rotation_minutes(
        len(free_candidates), oi_samples_valid
    )
    print(
        "OI_HISTORY_SAMPLER "
        f"full_context={len(contexts)} oi_only={len(oi_sample_batch)} "
        f"valid={oi_samples_valid} unavailable={oi_samples_unavailable} "
        f"universe={len(free_candidates)} refresh_rotation_minutes={oi_refresh_minutes} "
        f"unavailable_symbols={oi_unavailable_symbols[:12]}",
        flush=True,
    )

    live_selected_symbols: set[str] = set()
    live_selected_order: list[str] = []
    live_gate_eligible_count = 0
    live_gate_rejections: dict[str, int] = {}
    live_missing_context_count = 0
    live_existing_position_skipped = 0
    live_preflight_rejections: dict[str, int] = {}
    live_ranked_candidate_count = 0
    live_position_snapshot_error = None
    if live_execution_enabled:
        selector_candidates = []
        live_research_account: dict[str, Any] = {}
        internal_token = os.getenv("SAMER_INTERNAL_API_TOKEN", "")
        if internal_token_is_configured(internal_token):
            try:
                research_portfolio = await read_live_portfolio_analytics(
                    response=Response(), authorization=f"Bearer {internal_token}"
                )
                research_positions = research_portfolio.get("positions")
                if not isinstance(research_positions, list):
                    research_positions = None
                research_wallet = research_portfolio.get("wallet_balance_usdt")
                research_margin = research_portfolio.get("available_margin_usdt")
                try:
                    research_order_margin = float(research_portfolio.get("order_margin_usdt"))
                    if not math.isfinite(research_order_margin) or research_order_margin < 0:
                        research_order_margin = None
                except (TypeError, ValueError, OverflowError):
                    research_order_margin = None
                research_open_risk = (
                    0.0 if research_positions == [] and research_order_margin == 0.0
                    and research_portfolio.get("status") == "complete" else None
                )
                live_research_account = {
                    "equity_usdt": research_wallet,
                    "available_margin_usdt": research_margin,
                    "open_risk_usdt": research_open_risk,
                    "max_open_risk_pct": configured_risk_fraction(
                        os.getenv("SAMER_RESEARCH_MAX_OPEN_RISK_PCT")
                    ),
                    "per_trade_risk_pct": configured_risk_fraction(
                        os.getenv("SAMER_RESEARCH_PER_TRADE_RISK_PCT")
                    ),
                }
            except Exception as exc:
                logger.warning(
                    "LIVE_MULTI_AGENT_ACCOUNT_ADVISORY_UNAVAILABLE error=%s",
                    type(exc).__name__,
                )
        for candidate_symbol, candidate_side, candidate_price, candidate_atr in pending_entries:
            market_context = contexts.get(candidate_symbol)
            if market_context is None:
                live_missing_context_count += 1
                continue
            candidate_gate = market_confirmation_decision(
                candidate_side, market_context.get("orderbook_imbalance"),
                market_context.get("funding_rate"), market_context.get("long_account"),
                (market_context.get("oi_trend") or {}).get("oi_change_pct"),
                (market_context.get("oi_trend") or {}).get("price_change_pct"),
                market_context.get("trade_flow_imbalance"), market_context.get("news_risk"),
                market_context.get("orderbook_source", "DEPTH"),
                (market_context.get("oi_trend") or {}).get("oi_15m_change_pct"),
                (market_context.get("oi_trend") or {}).get("price_15m_change_pct"),
            )
            market_context["decision"] = candidate_gate
            if not candidate_gate.get("eligible"):
                reason = str(candidate_gate.get("reason") or "UNKNOWN")
                live_gate_rejections[reason] = live_gate_rejections.get(reason, 0) + 1
                if reason in ("FRESH_HIGH_IMPACT_NEWS", "NEWS_DATA_UNAVAILABLE"):
                    news_detail = market_context.get("news_risk") or {}
                    headlines = [
                        {
                            "title": str(item.get("title") or "")[:160],
                            "source": str(item.get("source") or "")[:80],
                            "age_minutes": item.get("age_minutes"),
                            "tags": item.get("tags") or [],
                        }
                        for item in (news_detail.get("matched_headlines") or [])[:3]
                        if isinstance(item, dict)
                    ]
                    logger.warning(
                        "LIVE_SCAN_REJECTION_DETAIL symbol=%s side=%s reason=%s "
                        "news_count=%s news_source_status=%s news_reason=%s headlines=%s",
                        candidate_symbol, candidate_side, reason,
                        news_detail.get("matched_count"),
                        news_detail.get("source_status"), news_detail.get("reason"), headlines,
                    )
                elif reason == "ORDERBOOK_UNAVAILABLE":
                    logger.warning(
                        "LIVE_SCAN_REJECTION_DETAIL symbol=%s side=%s reason=%s "
                        "orderbook_source=%s orderbook_age_ms=%s fallback_status=%s fallback_age_ms=%s imbalance=%s",
                        candidate_symbol, candidate_side, reason,
                        market_context.get("orderbook_source"),
                        market_context.get("orderbook_age_ms"),
                        market_context.get("orderbook_fallback_status"),
                        market_context.get("orderbook_fallback_age_ms"),
                        market_context.get("orderbook_imbalance"),
                    )
                elif reason == "INSUFFICIENT_CONFIRMATION":
                    oi_detail = market_context.get("oi_trend") or {}
                    logger.warning(
                        "LIVE_SCAN_CONFIRMATION_REJECTED symbol=%s side=%s score=%s "
                        "orderbook_confirmed=%s orderbook_imbalance=%s orderbook_source=%s "
                        "orderbook_age_ms=%s funding_rate=%s long_account=%s "
                        "trade_flow_imbalance=%s trade_flow_age_ms=%s "
                        "oi_change_pct=%s price_change_pct=%s oi_15m_change_pct=%s "
                        "price_15m_change_pct=%s oi_signal=%s oi_15m_signal=%s "
                        "trade_flow_signal=%s",
                        candidate_symbol, candidate_side,
                        candidate_gate.get("score"),
                        candidate_gate.get("orderbook_confirmed"),
                        market_context.get("orderbook_imbalance"),
                        market_context.get("orderbook_source"),
                        market_context.get("orderbook_age_ms"),
                        market_context.get("funding_rate"),
                        market_context.get("long_account"),
                        market_context.get("trade_flow_imbalance"),
                        market_context.get("trade_flow_age_ms"),
                        oi_detail.get("oi_change_pct"),
                        oi_detail.get("price_change_pct"),
                        oi_detail.get("oi_15m_change_pct"),
                        oi_detail.get("price_15m_change_pct"),
                        candidate_gate.get("oi_signal"),
                        candidate_gate.get("oi_15m_signal"),
                        candidate_gate.get("trade_flow_signal"),
                    )
                continue
            live_gate_eligible_count += 1
            futures_symbol = toobit_futures_symbol(candidate_symbol)
            if not futures_symbol:
                continue
            selector_candidates.append({
                "signal": {
                    "symbol": futures_symbol, "side": candidate_side,
                    "entry_price": candidate_price, "atr": candidate_atr,
                    "funding_rate": market_context.get("funding_rate"),
                    "funding_observed_at_ms": market_context.get("funding_observed_at_ms"),
                    "signal_time": datetime.now(timezone.utc).isoformat(),
                    "strategy_id": (strategy_metadata_by_symbol.get(candidate_symbol) or {}).get("strategy_id"),
                    "strategy_version": (strategy_metadata_by_symbol.get(candidate_symbol) or {}).get("strategy_version"),
                    "strategy_event_id": (strategy_metadata_by_symbol.get(candidate_symbol) or {}).get("event_id"),
                    "market_regime": (strategy_metadata_by_symbol.get(candidate_symbol) or {}).get("regime"),
                    "setup_score": (strategy_metadata_by_symbol.get(candidate_symbol) or {}).get("setup_score"),
                    "take_profit": (strategy_metadata_by_symbol.get(candidate_symbol) or {}).get("take_profit"),
                    "expected_horizon_minutes": 15,
                    "trade_objective": (strategy_metadata_by_symbol.get(candidate_symbol) or {}).get("trade_objective"),
                },
                "gate": candidate_gate,
                "market_context": market_context,
            })
        try:
            existing_live_positions = await get_live_open_positions_readonly()
            open_position_symbols = {
                str(getattr(position, "symbol", None) or (position.get("symbol") if isinstance(position, dict) else "")).upper()
                for position in existing_live_positions
            }
            # Re-evaluate every open live position against fresh, closed 15m
            # candles on each worker cycle. This is read-only: it never changes
            # exchange orders or closes a position because a clock elapsed.
            live_position_candles = {}
            live_position_monitor_rows = []
            position_symbols = sorted(symbol for symbol in open_position_symbols if symbol)
            position_candle_results = await asyncio.gather(
                *(fetch_closed_futures_mark_price_candles(symbol, "15m", limit=80)
                  for symbol in position_symbols),
                return_exceptions=True,
            ) if position_symbols else []
            positions_by_identity = {
                (str(getattr(position, "symbol", "")).upper(), str(getattr(position, "side", "")).upper()): position
                for position in existing_live_positions
            }
            for position_symbol, position_candles in zip(position_symbols, position_candle_results):
                if isinstance(position_candles, Exception):
                    live_position_monitor_rows.append({
                        "symbol": position_symbol, "status": "MARKET_DATA_UNAVAILABLE",
                        "error": type(position_candles).__name__,
                    })
                    continue
                position_quality = candle_sequence_quality(position_candles, 900_000, now_ms)
                if position_quality.get("status") != "ok" or len(position_candles) < 60:
                    live_position_monitor_rows.append({
                        "symbol": position_symbol, "status": "15M_CANDLE_QUALITY_DEGRADED",
                    })
                    continue
                live_position_candles[position_symbol] = position_candles
                market_returns_by_symbol[position_symbol] = close_returns(position_candles)
                market_last_candle_time_by_symbol[position_symbol] = int(position_candles[-1]["time"])
                for (held_symbol, held_side), held_position in positions_by_identity.items():
                    if held_symbol != position_symbol:
                        continue
                    try:
                        monitor_row = evaluate_open_position_15m_monitor(
                            position_candles, held_position,
                        )
                        live_position_monitor_rows.append(monitor_row)
                    except (ValueError, TypeError, OverflowError) as monitor_exc:
                        live_position_monitor_rows.append({
                            "symbol": held_symbol, "side": held_side,
                            "status": "15M_OBJECTIVE_UNAVAILABLE",
                            "error": type(monitor_exc).__name__,
                        })
            PAPER["live_15m_position_monitor"] = {
                "checked_at": datetime.now(timezone.utc).isoformat(),
                "positions_seen": len(existing_live_positions),
                "positions_evaluated": sum(1 for row in live_position_monitor_rows if row.get("status") in {"15M_EDGE_PRESENT", "WEAK_15M_DIRECTIONAL_EDGE"}),
                "positions_unavailable": sum(1 for row in live_position_monitor_rows if row.get("status") not in {"15M_EDGE_PRESENT", "WEAK_15M_DIRECTIONAL_EDGE"}),
                "rows": live_position_monitor_rows[:100],
                "read_only": True,
                "forced_time_exit": False,
            }
            logger.info(
                "LIVE_15M_POSITION_MONITOR positions=%s evaluated=%s unavailable=%s read_only=true forced_time_exit=false",
                len(existing_live_positions),
                PAPER["live_15m_position_monitor"]["positions_evaluated"],
                PAPER["live_15m_position_monitor"]["positions_unavailable"],
            )
            before_filter_count = len(selector_candidates)
            selector_candidates = exclude_candidates_with_open_positions(
                selector_candidates, existing_live_positions
            )
            for candidate in selector_candidates:
                candidate_signal = candidate.get("signal") or {}
                candidate_symbol = str(candidate_signal.get("symbol") or "").upper()
                candidate_side = str(candidate_signal.get("side") or "").upper()
                correlation = assess_candidate_correlation(
                    candidate_symbol=candidate_symbol,
                    candidate_side=candidate_side,
                    candidate_returns=market_returns_by_symbol.get(candidate_symbol, []),
                    open_positions=existing_live_positions,
                    returns_by_symbol=market_returns_by_symbol,
                    candidate_candle_time=market_last_candle_time_by_symbol.get(candidate_symbol),
                    candle_time_by_symbol=market_last_candle_time_by_symbol,
                )
                candidate_signal["correlation_risk_multiplier"] = correlation["multiplier"]
                candidate_signal["correlation_risk"] = correlation
                candidate["signal"] = candidate_signal
                candidate.setdefault("market_context", {})["correlation_risk"] = correlation
            skipped_existing = before_filter_count - len(selector_candidates)
            live_existing_position_skipped = skipped_existing
            if skipped_existing:
                logger.info(
                    "Live candidates skipped because the same symbol/side already has an open Toobit position count=%s",
                    skipped_existing,
                )
        except Exception as exc:
            # Never choose a live entry when the current account-position snapshot
            # cannot be verified. The final order route retains its own guard too.
            live_position_snapshot_error = type(exc).__name__
            logger.error(
                "Live candidate selection blocked: current Toobit positions unavailable error=%s",
                type(exc).__name__,
            )
            selector_candidates = []
        ranked_selector_candidates = rank_live_candidates(selector_candidates)
        live_ranked_candidate_count = len(ranked_selector_candidates)
        for candidate in ranked_selector_candidates:
            candidate_signal = candidate["signal"]
            try:
                await refresh_live_candidate_funding(candidate_signal)
                advisory = None
                try:
                    research_symbol = candidate_signal["symbol"]
                    research_market_context = candidate.get("market_context") or {}
                    research_candles = candidate_candles_by_symbol.get(research_symbol, [])
                    advisory = await _build_live_multi_agent_advisory(
                        research_symbol, research_candles,
                        research_market_context, live_research_account,
                    )
                    candidate["multi_agent_research"] = advisory
                    print(
                        "LIVE_MULTI_AGENT_ADVISORY symbol=%s direction=%s risk_status=%s "
                        "risk_concerns=%s main_authority=SAMER execution_authority=NONE" % (
                            research_symbol, advisory.get("decision"),
                            (advisory.get("risk_recommendation") or {}).get("status"),
                            len((advisory.get("risk_recommendation") or {}).get("concerns") or []),
                        ),
                        flush=True,
                    )
                except Exception as research_exc:
                    # Research is advisory only. Its outage cannot silently become
                    # an order veto or bypass any existing independent preflight.
                    candidate["multi_agent_research"] = {
                        "status": "UNAVAILABLE",
                        "reason": type(research_exc).__name__,
                        "advisory_only": True,
                        "execution_authority": "NONE",
                    }
                    logger.warning(
                        "LIVE_MULTI_AGENT_ADVISORY_UNAVAILABLE symbol=%s error=%s",
                        candidate_signal["symbol"], type(research_exc).__name__,
                    )
                sizing = await prepare_live_signal(candidate_signal)
                sizing["multi_agent_research_advisory"] = candidate.get("multi_agent_research")
            except LiveSignalPreflightError as exc:
                reason = str(exc)[:120]
                live_preflight_rejections[reason] = live_preflight_rejections.get(reason, 0) + 1
                logger.warning(
                    "Live candidate not executable symbol=%s reason=%s",
                    candidate_signal["symbol"], reason,
                )
                continue
            if not live_preflight_is_executable(sizing):
                live_preflight_rejections["INDEPENDENT_PREFLIGHT_REJECTED"] = (
                    live_preflight_rejections.get("INDEPENDENT_PREFLIGHT_REJECTED", 0) + 1
                )
                logger.warning(
                    "Live candidate failed independent preflight validation symbol=%s",
                    candidate_signal["symbol"],
                )
                continue
            selected_symbol = candidate_signal["symbol"]
            live_selected_symbols.add(selected_symbol)
            live_selected_order.append(selected_symbol)
            logger.info(
                "Live candidate approved symbol=%s side=%s quality_score=%s qty_contracts=%s risk_usdt=%s net_reward_usdt=%s net_reward_risk_ratio=%s",
                selected_symbol, candidate_signal["side"],
                str(candidate["gate"].get("score")),
                sizing["quantity_contracts"], sizing["risk_amount_usdt"],
                sizing.get("estimated_net_reward_usdt"), sizing.get("estimated_net_reward_risk_ratio"),
            )
            advice = sizing.get("financial_advice", {})
            logger.info(
                "LIVE_FINANCIAL_ADVICE symbol=%s verdict=%s quality_score=%s net_rr=%s cost_drag_pct=%s margin_headroom=%s execution_authority=%s",
                selected_symbol, advice.get("verdict", "UNAVAILABLE"),
                advice.get("financial_setup_quality_score", "UNAVAILABLE"),
                advice.get("net_reward_risk_ratio", "UNAVAILABLE"),
                advice.get("modeled_cost_drag_pct_of_gross_reward", "UNAVAILABLE"),
                advice.get("margin_headroom_multiple", "UNAVAILABLE"),
                advice.get("execution_authority", "NONE"),
            )
        logger.warning(
            "LIVE_SCAN_GATE_SUMMARY pending=%s market_contexts=%s gate_eligible=%s gate_rejections=%s",
            len(pending_entries), len(contexts), live_gate_eligible_count, live_gate_rejections,
        )
        if not live_selected_symbols:
            logger.warning(
                "LIVE_SCAN_NO_ENTRY pending=%s market_contexts=%s missing_context=%s "
                "gate_eligible=%s gate_rejections=%s existing_position_skips=%s "
                "ranked=%s preflight_rejections=%s position_snapshot_error=%s",
                len(pending_entries), len(contexts), live_missing_context_count,
                live_gate_eligible_count, live_gate_rejections,
                live_existing_position_skipped, live_ranked_candidate_count,
                live_preflight_rejections, live_position_snapshot_error,
            )
        else:
            logger.warning(
                "LIVE_SCAN_CANDIDATES_APPROVED count=%s symbols=%s gate_eligible=%s ranked=%s",
                len(live_selected_order), live_selected_order,
                live_gate_eligible_count, live_ranked_candidate_count,
            )

    rejected_signals = 0
    execution_entries = pending_entries
    if live_execution_enabled:
        entries_by_futures_symbol = {
            toobit_futures_symbol(entry[0]): entry
            for entry in pending_entries
            if toobit_futures_symbol(entry[0])
        }
        execution_entries = [
            entries_by_futures_symbol[symbol]
            for symbol in live_selected_order
            if symbol in entries_by_futures_symbol
        ]
        if live_entries_paused:
            logger.warning(
                "LIVE_NEW_ENTRIES_PAUSED candidates=%s selected=%s open_position_management=unchanged",
                len(execution_entries), len(live_selected_order),
            )
            execution_entries = []
    for symbol,side,price,atr in execution_entries:
        market_context = contexts.get(symbol)
        if market_context is None:
            rejected_signals += 1
            continue
        oi_trend = market_context.get("oi_trend") or {}
        gate = market_confirmation_decision(
            side, market_context.get("orderbook_imbalance"),
            market_context.get("funding_rate"), market_context.get("long_account"),
            oi_trend.get("oi_change_pct"), oi_trend.get("price_change_pct"),
            market_context.get("trade_flow_imbalance"), market_context.get("news_risk"),
            market_context.get("orderbook_source", "DEPTH"),
            oi_trend.get("oi_15m_change_pct"), oi_trend.get("price_15m_change_pct"),
        )
        market_context["decision"] = gate
        if not gate["eligible"]:
            rejected_signals += 1
            continue
        strategy_meta = strategy_metadata_by_symbol.get(symbol)
        if strategy_meta:
            market_context["strategy"] = strategy_meta
        if not live_execution_enabled:
            paper_open_positions = [
                {"symbol": toobit_futures_symbol(open_symbol) or open_symbol, "side": position.get("side")}
                for open_symbol, position in PAPER["positions"].items()
            ]
            correlation = assess_candidate_correlation(
                candidate_symbol=toobit_futures_symbol(symbol) or symbol,
                candidate_side=side,
                candidate_returns=market_returns_by_symbol.get(toobit_futures_symbol(symbol) or symbol, []),
                open_positions=paper_open_positions,
                returns_by_symbol=market_returns_by_symbol,
                candidate_candle_time=market_last_candle_time_by_symbol.get(toobit_futures_symbol(symbol) or symbol),
                candle_time_by_symbol=market_last_candle_time_by_symbol,
            )
            market_context["correlation_risk"] = correlation
        if live_execution_enabled:
            futures_symbol = toobit_futures_symbol(symbol)
            internal_token = os.getenv("SAMER_INTERNAL_API_TOKEN", "")
            journal_saved = False
            if strategy_meta:
                try:
                    journal_saved = record_strategy_signal(
                        event_id=strategy_meta["event_id"], symbol=futures_symbol or symbol,
                        side=side, strategy_id=strategy_meta["strategy_id"],
                        strategy_version=strategy_meta["strategy_version"],
                        regime=strategy_meta["regime"], setup_score=strategy_meta["setup_score"],
                        payload={
                            "execution_mode": "LIVE", "features": strategy_meta.get("features"),
                            "trade_objective": strategy_meta.get("trade_objective"),
                            "reasons": strategy_meta.get("reasons"), "market_gate": gate,
                            "orderbook_imbalance": market_context.get("orderbook_imbalance"),
                            "funding_rate": market_context.get("funding_rate"),
                            "oi_trend": oi_trend,
                            "trade_flow_imbalance": market_context.get("trade_flow_imbalance"),
                            "news_blocked": (market_context.get("news_risk") or {}).get("blocked"),
                        },
                    )
                    strategy_meta["journal_persisted"] = journal_saved
                except Exception as journal_exc:
                    logger.warning("STRATEGY_SIGNAL_JOURNAL_UNAVAILABLE symbol=%s error=%s", symbol, type(journal_exc).__name__)
            if not futures_symbol or not internal_token_is_configured(internal_token):
                if journal_saved:
                    mark_strategy_signal_status(event_id=strategy_meta["event_id"], status="NOT_EXECUTED")
                logger.error("Live strategy order blocked symbol=%s reason=invalid_symbol_or_internal_auth", symbol)
            else:
                live_intent = {
                    "category": "USDT",
                    "symbol": futures_symbol,
                    "side": "BUY" if side == "LONG" else "SELL",
                    "positionSide": side,
                    "type": "MARKET",
                    "newClientOrderId": uuid.uuid4().hex,
                    "signal": {
                        "symbol": futures_symbol,
                        "side": side,
                        "entry_price": price,
                        "atr": atr,
                        "funding_rate": market_context.get("funding_rate"),
                        "funding_observed_at_ms": market_context.get("funding_observed_at_ms"),
                        "signal_time": datetime.now(timezone.utc).isoformat(),
                        "strategy_id": (strategy_metadata_by_symbol.get(symbol) or {}).get("strategy_id"),
                        "strategy_version": (strategy_metadata_by_symbol.get(symbol) or {}).get("strategy_version"),
                        "strategy_event_id": (strategy_metadata_by_symbol.get(symbol) or {}).get("event_id"),
                        "market_regime": (strategy_metadata_by_symbol.get(symbol) or {}).get("regime"),
                        "setup_score": (strategy_metadata_by_symbol.get(symbol) or {}).get("setup_score"),
                        "take_profit": (strategy_metadata_by_symbol.get(symbol) or {}).get("take_profit"),
                        "expected_horizon_minutes": 15,
                        "trade_objective": (strategy_metadata_by_symbol.get(symbol) or {}).get("trade_objective"),
                        "correlation_risk_multiplier": (market_context.get("correlation_risk") or {}).get("multiplier", 1.0),
                        "correlation_risk": market_context.get("correlation_risk"),
                    },
                }
                try:
                    live_result = await submit_toobit_live_order(
                        Response(), live_intent, f"Bearer {internal_token}"
                    )
                    if not live_result.get("live_order_submitted"):
                        if journal_saved:
                            mark_strategy_signal_status(event_id=strategy_meta["event_id"], status="NOT_EXECUTED")
                        logger.warning(
                            "LIVE_ENTRY_NOT_SUBMITTED symbol=%s status=%s reason=%s",
                            futures_symbol, live_result.get("status"),
                            str(live_result.get("reason") or live_result.get("detail") or "unknown")[:160],
                        )
                    if live_result.get("live_order_submitted"):
                        if live_result.get("protection_status") == "VERIFIED" and live_result.get("protected") is True:
                            logger.info(
                                "Toobit live strategy order submitted and TP/SL verified symbol=%s side=%s client_order_id=%s stop=%s target=%s",
                                futures_symbol, side, live_result.get("client_order_id"),
                                live_result.get("stop_loss"), live_result.get("take_profit"),
                            )
                        else:
                            logger.error(
                                "LIVE POSITION PROTECTION REQUIRES ATTENTION symbol=%s side=%s client_order_id=%s protection_status=%s protection_error=%s entry_quality_status=%s",
                                futures_symbol, side, live_result.get("client_order_id"),
                                live_result.get("protection_status"),
                                str(live_result.get("protection_error") or "none")[:120],
                                live_result.get("entry_quality_status"),
                            )
                except HTTPException as exc:
                    if journal_saved:
                        mark_strategy_signal_status(event_id=strategy_meta["event_id"], status="NOT_EXECUTED")
                    logger.warning(
                        "Toobit live strategy order blocked symbol=%s client_order_id=%s status=%s reason=%s",
                        futures_symbol, live_intent["newClientOrderId"],
                        exc.status_code, str(exc.detail)[:160],
                    )
                except Exception as exc:
                    if journal_saved:
                        mark_strategy_signal_status(event_id=strategy_meta["event_id"], status="NOT_EXECUTED")
                    logger.exception(
                        "Toobit live strategy order failed symbol=%s error=%s",
                        futures_symbol, type(exc).__name__,
                    )
        elif os.getenv("SAMER_LIVE_SIGNAL_PREFLIGHT_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}:
            try:
                live_preflight = await prepare_live_signal({
                    "symbol": symbol,
                    "side": side,
                    "entry_price": price,
                    "atr": atr,
                    "funding_rate": market_context.get("funding_rate"),
                    "funding_observed_at_ms": market_context.get("funding_observed_at_ms"),
                    "signal_time": datetime.now(timezone.utc).isoformat(),
                    "take_profit": (strategy_meta or {}).get("take_profit"),
                    "expected_horizon_minutes": 15,
                    "trade_objective": (strategy_meta or {}).get("trade_objective"),
                })
                logger.info(
                    "Toobit live signal preflight prepared symbol=%s side=%s qty_contracts=%s notional_usdt=%s risk_usdt=%s",
                    symbol, side, live_preflight["quantity_contracts"],
                    live_preflight["notional_usdt"], live_preflight["risk_amount_usdt"],
                )
            except LiveSignalPreflightError as exc:
                logger.warning("Toobit live signal preflight blocked symbol=%s reason=%s", symbol, str(exc)[:160])
        if not live_execution_enabled:
            paper_open(symbol,side,price,atr,market_context)
            if strategy_meta and symbol in PAPER["positions"]:
                try:
                    strategy_meta["journal_persisted"] = record_strategy_signal(
                        event_id=strategy_meta["event_id"], symbol=toobit_futures_symbol(symbol) or symbol,
                        side=side, strategy_id=strategy_meta["strategy_id"],
                        strategy_version=strategy_meta["strategy_version"],
                        regime=strategy_meta["regime"], setup_score=strategy_meta["setup_score"],
                        payload={
                            "execution_mode": "PAPER", "features": strategy_meta.get("features"),
                            "trade_objective": strategy_meta.get("trade_objective"),
                            "reasons": strategy_meta.get("reasons"), "market_gate": gate,
                            "orderbook_imbalance": market_context.get("orderbook_imbalance"),
                            "funding_rate": market_context.get("funding_rate"),
                            "oi_trend": oi_trend,
                            "trade_flow_imbalance": market_context.get("trade_flow_imbalance"),
                            "news_blocked": (market_context.get("news_risk") or {}).get("blocked"),
                        },
                    )
                except Exception as journal_exc:
                    logger.warning("STRATEGY_SIGNAL_JOURNAL_UNAVAILABLE symbol=%s error=%s", symbol, type(journal_exc).__name__)
    PAPER["signals_considered"] = len(pending_entries)
    PAPER["signals_rejected"] = rejected_signals
    PAPER["confirmation_errors"] = confirmation_errors
    PAPER["news_blocked"] = sum(1 for symbol,side,price,atr in pending_entries if contexts.get(symbol,{}).get("news_risk",{}).get("blocked"))
    PAPER["flow_confirmed"] = sum(1 for symbol,side,price,atr in pending_entries if contexts.get(symbol,{}).get("trade_flow_imbalance") is not None and contexts[symbol].get("decision",{}).get("trade_flow_signal") == "CONFIRMS")
    PAPER["scanned"]=successful_symbols
    PAPER["scan_skipped"]=scan_skipped
    PAPER["scan_errors"]=scan_errors[:30]
    PAPER["scan_quality"]="degraded" if scan_errors else "ok"
    PAPER["last_scan"]=datetime.now(timezone.utc).isoformat()
    PAPER["last_error"]=f"MARKET_DATA_DEGRADED:{len(scan_errors)}" if scan_errors else None
    if live_execution_enabled:
        # Persist only public OI observations. Never persist or restore a paper
        # balance, simulated positions, or the live order ledger in LIVE_ONLY.
        # If startup could not read the durable history, do not overwrite it
        # with a partial in-memory set.
        if not PAPER.get("oi_history_persistence_ready", False):
            print("OI_HISTORY_PERSIST_SKIPPED reason=durable_restore_not_verified", flush=True)
            return
        try:
            persisted = persistence.save_oi_history(
                PAPER.get("oi_history", {}), symbols=sorted(oi_updated_symbols)
            )
            print(
                f"OI_HISTORY_PERSISTED symbols={persisted} "
                f"history_symbols={len(PAPER.get('oi_history', {}))}",
                flush=True,
            )
        except Exception as exc:
            print(f"OI_HISTORY_PERSIST_FAILED error={type(exc).__name__}", flush=True)
        return
    paper_equity()
    paper_persist()

async def wait_for_initial_intelligence_refresh(
    event: asyncio.Event, timeout_seconds: float = 90.0
) -> bool:
    """Wait for the first news/intelligence refresh before the live scan starts."""
    try:
        await asyncio.wait_for(event.wait(), timeout=timeout_seconds)
        return True
    except asyncio.TimeoutError:
        logger.warning(
            "Initial intelligence refresh timed out; live news gate remains fail-closed"
        )
        return False


LIVE_RISK_LEARNING_TASK = None
LIVE_15M_POSITION_MONITOR_TASK = None
MARKET_HISTORY_TASK = None
# Each process performs one historical backfill attempt per symbol, then only
# refreshes the recent overlap. This avoids repeatedly paging into the exchange
# retention boundary every 15 minutes.
MARKET_HISTORY_BACKFILL_ATTEMPTED: set[str] = set()
MARKET_HISTORY_HEALTH = {
    "worker_started_at": None,
    "last_sync_at": None,
    "last_error": None,
    "cycles_completed": 0,
    "symbols": [],
    "last_counts": {},
}
def _strategy_attribution_health(summary: Any) -> dict[str, Any]:
    """Summarize only closed outcomes already uniquely attributed by the adapter."""
    if not isinstance(summary, dict):
        summary = {}
    groups = summary.get("groups")
    if not isinstance(groups, list):
        groups = []
    valid_groups = [group for group in groups if isinstance(group, dict)]
    closed = 0
    statuses: set[str] = set()
    for group in valid_groups:
        try:
            count = int(group.get("closed_trades") or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if count > 0:
            closed += count
        status = group.get("sample_status")
        if isinstance(status, str) and status:
            statuses.add(status)
    try:
        legacy_unverified = max(0, int(summary.get("legacy_unverified_outcomes") or 0))
    except (TypeError, ValueError, OverflowError):
        legacy_unverified = 0
    return {
        "closed_trades": closed,
        "legacy_unverified_outcomes": legacy_unverified,
        "groups": len(valid_groups),
        "sample_statuses": sorted(statuses),
        "mode": summary.get("mode"),
        "learning_mode": summary.get("learning_mode"),
    }


LIVE_OUTCOME_FULL_HISTORY_SYNC_INTERVAL_CYCLES = 12
LIVE_OUTCOME_SYNC_TIMEOUT_SECONDS = 180.0


def _live_outcome_sync_days(cycles_completed: Any) -> int:
    """Use the full 89-day complete window; Toobit reserves a 60-second boundary cushion."""
    try:
        next_cycle = max(1, int(cycles_completed or 0) + 1)
    except (TypeError, ValueError, OverflowError):
        next_cycle = 1
    return 89 if (next_cycle - 1) % LIVE_OUTCOME_FULL_HISTORY_SYNC_INTERVAL_CYCLES == 0 else 1


LIVE_RISK_LEARNING_STATUS: dict[str, Any] = {
    "worker_started_at": None,
    "cycle_started_at": None,
    "last_cycle_completed_at": None,
    "last_cycle_error": None,
    "cycles_completed": 0,
    "cycle_in_progress": False,
    "last_equity_snapshot_at": None,
    "last_outcome_sync_at": None,
    "last_outcome_counts": None,
}


async def live_15m_position_monitor_background_worker():
    """Refresh open-position 15m directional state independently of full scans."""
    logger.info("LIVE_15M_POSITION_MONITOR_WORKER_STARTED interval_seconds=60")
    print("LIVE_15M_POSITION_MONITOR_WORKER_STARTED interval_seconds=60", flush=True)
    while True:
        if _live_strategy_execution_enabled():
            cycle_started_at = datetime.now(timezone.utc).isoformat()
            previous_snapshot = PAPER.get("live_15m_position_monitor")
            previous_success_at = (
                previous_snapshot.get("last_successful_checked_at")
                or previous_snapshot.get("checked_at")
                if isinstance(previous_snapshot, dict) else None
            )
            try:
                positions = await get_live_open_positions_readonly()
                if not isinstance(positions, (list, tuple)):
                    raise RuntimeError("live_positions_snapshot_invalid")
                symbols = sorted({
                    str(getattr(position, "symbol", "") or "").upper()
                    for position in positions
                    if str(getattr(position, "symbol", "") or "").strip()
                })
                candle_results = await asyncio.gather(
                    *(fetch_closed_futures_mark_price_candles(symbol, "15m", limit=80)
                      for symbol in symbols),
                    return_exceptions=True,
                ) if symbols else []
                candles_by_symbol = {}
                unavailable_symbols = set()
                now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
                for symbol, candles in zip(symbols, candle_results):
                    try:
                        if isinstance(candles, Exception):
                            raise RuntimeError(type(candles).__name__)
                        quality = candle_sequence_quality(candles, 900_000, now_ms)
                        if quality.get("status") != "ok" or len(candles) < 60:
                            raise ValueError("15m_candle_quality_degraded")
                        candles_by_symbol[symbol] = candles
                    except Exception as candle_exc:
                        unavailable_symbols.add(symbol)
                        logger.warning(
                            "LIVE_15M_POSITION_MONITOR_SYMBOL_UNAVAILABLE symbol=%s error=%s",
                            symbol, type(candle_exc).__name__,
                        )

                rows = []
                for position in positions:
                    symbol = str(getattr(position, "symbol", "") or "").upper()
                    side = str(getattr(position, "side", "") or "").upper()
                    if symbol not in candles_by_symbol:
                        rows.append({
                            "symbol": symbol, "side": side,
                            "status": "15M_MARKET_DATA_UNAVAILABLE",
                        })
                        continue
                    try:
                        rows.append(evaluate_open_position_15m_monitor(
                            candles_by_symbol[symbol], position,
                        ))
                    except Exception as exc:
                        # One malformed exchange position must not abort the
                        # whole portfolio monitor cycle or hide other positions.
                        rows.append({
                            "symbol": symbol, "side": side,
                            "status": "15M_OBJECTIVE_UNAVAILABLE",
                            "error": type(exc).__name__,
                        })
                unavailable_count = sum(
                    row.get("status") not in {"15M_EDGE_PRESENT", "WEAK_15M_DIRECTIONAL_EDGE"}
                    for row in rows
                )
                snapshot = {
                    "status": "DEGRADED" if unavailable_count else "OK",
                    "checked_at": datetime.now(timezone.utc).isoformat(),
                    "last_successful_checked_at": datetime.now(timezone.utc).isoformat(),
                    "positions_seen": len(positions),
                    "positions_evaluated": len(rows) - unavailable_count,
                    "positions_unavailable": unavailable_count,
                    "unavailable_symbols": sorted(unavailable_symbols)[:100],
                    "rows": rows[:100],
                    "read_only": True,
                    "forced_time_exit": False,
                    "independent_interval_seconds": 60,
                }
                PAPER["live_15m_position_monitor"] = snapshot
                logger.info(
                    "LIVE_15M_POSITION_MONITOR_INDEPENDENT status=%s positions=%s evaluated=%s unavailable=%s read_only=true forced_time_exit=false",
                    snapshot["status"], snapshot["positions_seen"],
                    snapshot["positions_evaluated"], snapshot["positions_unavailable"],
                )
                print(
                    "LIVE_15M_POSITION_MONITOR_INDEPENDENT "
                    f"status={snapshot['status']} positions={snapshot['positions_seen']} "
                    f"evaluated={snapshot['positions_evaluated']} "
                    f"unavailable={snapshot['positions_unavailable']} "
                    "read_only=true forced_time_exit=false",
                    flush=True,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Replace the visible snapshot with an explicit failed-cycle marker.
                # This prevents an old successful read from looking current after an outage.
                PAPER["live_15m_position_monitor"] = {
                    "status": "UNAVAILABLE",
                    "checked_at": datetime.now(timezone.utc).isoformat(),
                    "cycle_started_at": cycle_started_at,
                    "last_successful_checked_at": previous_success_at,
                    "positions_seen": None,
                    "positions_evaluated": 0,
                    "positions_unavailable": None,
                    "rows": [],
                    "read_only": True,
                    "forced_time_exit": False,
                    "independent_interval_seconds": 60,
                    "error": type(exc).__name__,
                }
                logger.warning(
                    "LIVE_15M_POSITION_MONITOR_UNAVAILABLE error=%s",
                    type(exc).__name__,
                )
                print(
                    "LIVE_15M_POSITION_MONITOR_UNAVAILABLE "
                    f"error={type(exc).__name__} read_only=true forced_time_exit=false",
                    flush=True,
                )
        await asyncio.sleep(60)

def _safe_toobit_symbol_conflict_samples(errors: Any) -> str:
    """Expose bounded symbol identity samples for diagnosing fail-closed conflicts."""
    if not isinstance(errors, (list, tuple)):
        return "none"
    samples = []
    marker = "balance_flow_page_symbol_conflict:"
    for raw in errors:
        if not isinstance(raw, str) or marker not in raw:
            continue
        detail = raw.split(marker, 1)[1]
        safe = re.sub(r"[^A-Za-z0-9_=-]", "_", detail)[:160]
        if safe:
            samples.append(safe)
    return "|".join(samples[:5]) or "none"


def _safe_toobit_error_categories(errors: Any) -> str:
    """Return bounded error codes without symbols, order IDs, or raw messages."""
    if not isinstance(errors, (list, tuple)):
        return "none"
    counts: dict[str, int] = {}
    for raw in errors:
        if not isinstance(raw, str) or not raw.strip():
            continue
        parts = raw.strip().split(":")
        if not parts[0].startswith((
            "funding_", "open_position_", "conflicting_duplicate_",
            "user_trade_", "toobit_",
        )):
            parts = parts[1:]
        if not parts:
            category = "unknown"
        elif parts[0] in {
            "toobit_balance_flow_transport",
            "toobit_funding_flow_transport",
            "toobit_user_trades_transport",
        } and len(parts) > 1:
            category = f"{parts[0]}_{parts[1]}"
        else:
            category = parts[0]
        counts[category] = counts.get(category, 0) + 1
    return ",".join(f"{key}:{counts[key]}" for key in sorted(counts)) or "none"


def _safe_toobit_history_http_detail(detail: Any) -> str:
    """Map known report HTTP details to safe codes; never log raw payloads or IDs."""
    value = str(detail or "").strip()
    exact = {
        "Toobit history pagination depth exceeded": "history_pagination_depth_exceeded",
        "Unexpected Toobit history-position response": "unexpected_history_position_response",
        "Unable to fetch complete Toobit position history": "history_fetch_failed",
        "Conflicting duplicate Toobit history position": "conflicting_duplicate_history_position",
        "Toobit history response contains a non-object row": "non_object_history_row",
        "Toobit history row is missing its stable position ID": "missing_position_id",
        "Toobit API credentials unavailable": "credentials_unavailable",
        "Toobit API credentials invalid": "credentials_invalid",
        "Unauthorized": "unauthorized",
        "Persisted Toobit trade-fill history unavailable": "trade_fill_storage_unavailable",
    }
    if value in exact:
        return exact[value]
    if value.startswith("days must be"):
        return "invalid_days"
    if value.startswith("limit must be"):
        return "invalid_limit"
    if value.startswith("Toobit history row is missing "):
        return "missing_history_field"
    if value.startswith("Toobit history row has invalid "):
        return "invalid_history_field"
    if value.startswith("Toobit history row has non-finite "):
        return "non_finite_history_field"
    return "unclassified_http_exception"


async def live_risk_learning_background_worker():
    """Refresh live equity drawdown and closed-trade attribution independently of market scanning."""
    started_at = datetime.now(timezone.utc).isoformat()
    LIVE_RISK_LEARNING_STATUS.update({
        "worker_started_at": started_at,
        "cycle_in_progress": False,
        "last_cycle_error": None,
    })
    logger.info("LIVE_RISK_LEARNING_WORKER_STARTED interval_seconds=300")
    print("LIVE_RISK_LEARNING_WORKER_STARTED interval_seconds=300", flush=True)
    while True:
        if _live_strategy_execution_enabled():
            cycle_started_at = datetime.now(timezone.utc).isoformat()
            LIVE_RISK_LEARNING_STATUS.update({
                "cycle_started_at": cycle_started_at,
                "cycle_in_progress": True,
                "last_cycle_error": None,
            })
            print("LIVE_RISK_LEARNING_CYCLE_START live_mode=true", flush=True)
            sync_days = _live_outcome_sync_days(
                LIVE_RISK_LEARNING_STATUS.get("cycles_completed")
            )
            sync_cycle = int(LIVE_RISK_LEARNING_STATUS.get("cycles_completed") or 0) + 1
            token = os.getenv("SAMER_INTERNAL_API_TOKEN", "")
            if not internal_token_is_configured(token):
                error = "internal_api_token_unavailable"
                LIVE_RISK_LEARNING_STATUS["last_cycle_error"] = error
                logger.warning("LIVE_RISK_AND_OUTCOME_SYNC_UNAVAILABLE reason=%s", error)
                print("LIVE_RISK_AND_OUTCOME_SYNC_UNAVAILABLE reason=%s" % error, flush=True)
            else:
                try:
                    print("LIVE_RISK_EQUITY_READ_START", flush=True)
                    portfolio_report = await asyncio.wait_for(
                        read_live_portfolio_analytics(
                            Response(), authorization=f"Bearer {token}"
                        ),
                        timeout=35.0,
                    )
                    equity = verified_equity_from_analytics(portfolio_report)
                    risk_snapshot = evaluate_and_record_adaptive_risk(
                        equity=equity, existing_open_risk="0",
                        candidate_risk_per_unit="1",
                    )
                    equity_checked_at = datetime.now(timezone.utc).isoformat()
                    LIVE_RISK_LEARNING_STATUS["last_equity_snapshot_at"] = equity_checked_at
                    logger.info(
                        "LIVE_ADAPTIVE_RISK_EQUITY_SNAPSHOT status=verified daily_drawdown_pct=%s peak_drawdown_pct=%s reason=%s",
                        format(risk_snapshot.daily_drawdown_pct, "f"),
                        format(risk_snapshot.peak_drawdown_pct, "f"),
                        risk_snapshot.reason,
                    )
                    print(
                        "LIVE_RISK_EQUITY_READ_OK daily_drawdown_pct=%s peak_drawdown_pct=%s" % (
                            format(risk_snapshot.daily_drawdown_pct, "f"),
                            format(risk_snapshot.peak_drawdown_pct, "f"),
                        ),
                        flush=True,
                    )
                except Exception as risk_snapshot_exc:
                    error = type(risk_snapshot_exc).__name__
                    LIVE_RISK_LEARNING_STATUS["last_cycle_error"] = "equity_snapshot:" + error
                    logger.warning(
                        "LIVE_ADAPTIVE_RISK_EQUITY_SNAPSHOT_UNAVAILABLE error=%s", error,
                    )
                    print("LIVE_RISK_EQUITY_READ_FAILED error=%s" % error, flush=True)
                try:
                    print(f"LIVE_STRATEGY_OUTCOME_SYNC_START history_days={sync_days} cycle={sync_cycle}", flush=True)
                    report = await asyncio.wait_for(
                        read_live_toobit_reports(
                            Response(), days=sync_days, limit=500,
                            authorization=f"Bearer {token}",
                        ),
                        timeout=LIVE_OUTCOME_SYNC_TIMEOUT_SECONDS,
                    )
                    outcome_checked_at = datetime.now(timezone.utc).isoformat()
                    # The Toobit history endpoint is account-wide. Only the
                    # adapter's exact pre-entry snapshot + symbol/side/time
                    # attribution may enter the strategy journal; never infer
                    # bot ownership from symbol or PnL alone.
                    journal_summary = strategy_performance_summary()
                    attribution = _strategy_attribution_health(journal_summary)
                    counts = {
                        "positions": report.get("returned_history_positions"),
                        "closed": report.get("returned_closed_positions"),
                        "partial": report.get("returned_partial_close_positions"),
                        "fills": report.get("user_trade_fill_count"),
                        "persistence_complete": report.get("persistence_complete"),
                        "strategy_attribution": attribution,
                    }
                    LIVE_RISK_LEARNING_STATUS["last_outcome_sync_at"] = outcome_checked_at
                    LIVE_RISK_LEARNING_STATUS["last_outcome_counts"] = counts
                    logger.info(
                        "LIVE_STRATEGY_OUTCOME_SYNC positions=%s closed=%s partial=%s fills=%s persistence_complete=%s strategy_attributed_closed=%s strategy_groups=%s",
                        counts["positions"], counts["closed"], counts["partial"],
                        counts["fills"], counts["persistence_complete"],
                        attribution["closed_trades"], attribution["groups"],
                    )
                    print(
                        "LIVE_STRATEGY_OUTCOME_SYNC_COMPLETE positions=%s closed=%s partial=%s fills=%s persistence_complete=%s strategy_attributed_closed=%s strategy_groups=%s" % (
                            counts["positions"], counts["closed"], counts["partial"],
                            counts["fills"], counts["persistence_complete"],
                            attribution["closed_trades"], attribution["groups"],
                        ),
                        flush=True,
                    )
                    quality = {
                        "history_days": sync_days,
                        "funding_complete": report.get("funding_fetch_complete"),
                        "funding_flows": report.get("funding_flow_count"),
                        "funding_full_lifecycle": report.get("funding_covers_full_lifecycle"),
                        "funding_error_count": len(report.get("funding_fetch_errors") or []),
                        "funding_error_categories": _safe_toobit_error_categories(
                            report.get("funding_fetch_errors")
                        ),
                        "funding_symbol_conflict_samples": _safe_toobit_symbol_conflict_samples(
                            report.get("funding_fetch_errors")
                        ),
                        "user_trade_fetch_complete": report.get("user_trade_fill_fetch_complete"),
                        "user_trade_data_complete": report.get("user_trade_fill_data_complete"),
                        "user_trade_fee_complete": report.get("user_trade_fill_fee_data_complete"),
                        "user_trade_full_lifecycle": report.get("user_trade_fills_cover_full_lifecycle"),
                        "user_trade_error_count": len(report.get("user_trade_fill_fetch_errors") or []),
                        "user_trade_error_categories": _safe_toobit_error_categories(
                            report.get("user_trade_fill_fetch_errors")
                        ),
                        "reported_fee_data_complete": report.get("fee_data_complete"),
                        "fee_missing_rows": report.get("fee_missing_rows"),
                        "gross_pnl_complete": report.get("gross_pnl_complete"),
                        "persistence_complete": report.get("persistence_complete"),
                    }
                    print(
                        "LIVE_TOOBIT_HISTORY_QUALITY "
                        + " ".join(f"{key}={value}" for key, value in quality.items()),
                        flush=True,
                    )
                except Exception as outcome_sync_exc:
                    error = type(outcome_sync_exc).__name__
                    if isinstance(outcome_sync_exc, HTTPException):
                        status_code = int(outcome_sync_exc.status_code)
                        detail_code = _safe_toobit_history_http_detail(outcome_sync_exc.detail)
                        LIVE_RISK_LEARNING_STATUS["last_cycle_error"] = (
                            f"outcome_sync:HTTPException:{status_code}:{detail_code}"
                        )
                        logger.warning(
                            "LIVE_STRATEGY_OUTCOME_SYNC_UNAVAILABLE error=HTTPException "
                            "status_code=%s detail_code=%s",
                            status_code, detail_code,
                        )
                        print(
                            "LIVE_STRATEGY_OUTCOME_SYNC_FAILED error=HTTPException "
                            "status_code=%s detail_code=%s" % (status_code, detail_code),
                            flush=True,
                        )
                    else:
                        LIVE_RISK_LEARNING_STATUS["last_cycle_error"] = "outcome_sync:" + error
                        logger.warning("LIVE_STRATEGY_OUTCOME_SYNC_UNAVAILABLE error=%s", error)
                        print("LIVE_STRATEGY_OUTCOME_SYNC_FAILED error=%s" % error, flush=True)
            LIVE_RISK_LEARNING_STATUS["cycle_in_progress"] = False
            LIVE_RISK_LEARNING_STATUS["last_cycle_completed_at"] = datetime.now(timezone.utc).isoformat()
            LIVE_RISK_LEARNING_STATUS["cycles_completed"] = int(
                LIVE_RISK_LEARNING_STATUS.get("cycles_completed") or 0
            ) + 1
            print(
                "LIVE_RISK_LEARNING_CYCLE_COMPLETE cycles_completed=%s error=%s" % (
                    LIVE_RISK_LEARNING_STATUS["cycles_completed"],
                    LIVE_RISK_LEARNING_STATUS["last_cycle_error"] or "NONE",
                ),
                flush=True,
            )
        await asyncio.sleep(300)


async def paper_worker():
    if _live_strategy_execution_enabled():
        # The first live scan waits for a complete news-source attempt. If that
        # attempt times out or providers are unavailable, the normal news gate
        # still rejects entries rather than treating startup as clean news.
        await wait_for_initial_intelligence_refresh(INTELLIGENCE_INITIAL_REFRESH_DONE)
    while True:
        try:
            await paper_scan_once()
        except Exception as exc:
            PAPER["last_error"] = type(exc).__name__
            logger.exception("Paper scan failed: %s", type(exc).__name__)
        if os.getenv("SAMER_TOOBIT_ADAPTIVE_PROFIT_PROTECTION_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}:
            print("ADAPTIVE_PROFIT_PROTECTION_CYCLE_START", flush=True)
            try:
                api_key = os.getenv("TOOBIT_LIVE_API_KEY", "")
                api_secret = os.getenv("TOOBIT_LIVE_API_SECRET", "")
                if not api_key or not api_secret:
                    raise RuntimeError("toobit_credentials_unavailable")
                adaptive_result = await run_adaptive_profit_protection_cycle(
                    audit_reader=lambda: toobit_adaptive_position_audit_readonly(
                        authorization=f"Bearer {os.getenv('SAMER_INTERNAL_API_TOKEN', '')}"
                    ),
                    positions_reader=get_live_open_positions_readonly,
                    protection_reader=lambda: audit_live_position_protection(
                        authorization=f"Bearer {os.getenv('SAMER_INTERNAL_API_TOKEN', '')}"
                    ),
                    contract_filters_reader=_contract_filters,
                    client_factory=lambda: ToobitV2OrderClient(
                        api_key, api_secret, mutations_enabled=True
                    ),
                    submit_lock=_SUBMIT_LOCK,
                    begin_intent=lambda key, detail: _begin_protection_intent(key),
                    finish_intent=_finish_protection_intent,
                )
                print(
                    "ADAPTIVE_PROFIT_PROTECTION "
                    f"candidates={adaptive_result.get('candidates')} "
                    f"verified={adaptive_result.get('verified')} "
                    f"skipped={adaptive_result.get('skipped')} "
                    f"skip_reasons={adaptive_result.get('skip_reasons')}",
                    flush=True,
                )
            except Exception as exc:
                print(
                    f"ADAPTIVE_PROFIT_PROTECTION_FAILED error={type(exc).__name__}",
                    flush=True,
                )
        staged_profit_enabled = os.getenv(
            "SAMER_TOOBIT_STAGED_PROFIT_TAKING_ENABLED", "false"
        ).strip().lower() in {"1", "true", "yes", "on"}
        staged_profit_armed = os.getenv(
            "SAMER_TOOBIT_STAGED_PROFIT_TAKING_ARMED", "false"
        ).strip().lower() in {"1", "true", "yes", "on"}
        staged_db_path = os.getenv("SAMER_SQLITE_PATH", "/data/samer.db")
        staged_ledger = SQLiteStagedProfitLedger(staged_db_path)
        staged_pending = staged_ledger.list_pending(limit=1)
        if should_run_staged_profit_executor(
            enabled=staged_profit_enabled,
            armed=staged_profit_armed,
            pending_intent=bool(staged_pending),
        ):
            print("STAGED_NET_PROFIT_TAKING_CYCLE_START", flush=True)
            try:
                api_key = os.getenv("TOOBIT_LIVE_API_KEY", "")
                api_secret = os.getenv("TOOBIT_LIVE_API_SECRET", "")
                if not api_key or not api_secret:
                    raise RuntimeError("toobit_credentials_unavailable")
                token = os.getenv("SAMER_INTERNAL_API_TOKEN", "")
                if not token:
                    raise RuntimeError("internal_api_token_unavailable")
                staged_result = await run_staged_profit_taking_cycle(
                    audit_reader=lambda: read_staged_profit_lifecycle_audit(
                        Response(), authorization=f"Bearer {token}"
                    ),
                    client_factory=lambda: ToobitV2OrderClient(
                        api_key, api_secret, mutations_enabled=True
                    ),
                    ledger=staged_ledger,
                    submit_lock=_SUBMIT_LOCK,
                    protection_metadata_writer=persist_staged_protection_metadata,
                    submission_allowed=lambda: (
                        staged_profit_enabled
                        and staged_profit_armed
                        and _live_strategy_execution_enabled()
                        and not live_execution_must_be_blocked()
                    ),
                )
                print(
                    "STAGED_NET_PROFIT_TAKING "
                    f"candidates={staged_result.get('candidates')} "
                    f"verified={staged_result.get('verified')} "
                    f"partial_fills={staged_result.get('partial_fills')} "
                    f"pending_protection={staged_result.get('pending_protection')} "
                    f"ambiguous={staged_result.get('ambiguous')}",
                    flush=True,
                )
            except Exception as exc:
                print(
                    f"STAGED_NET_PROFIT_TAKING_FAILED error={type(exc).__name__}",
                    flush=True,
                )
        else:
            # Keep lifecycle discovery running even while live staged execution
            # is disabled. This path is strictly read-only and never creates,
            # cancels, or amends exchange orders.
            print(
                "STAGED_PROFIT_READ_ONLY_AUDIT_START "
                f"enabled={staged_profit_enabled} armed={staged_profit_armed}",
                flush=True,
            )
            try:
                token = os.getenv("SAMER_INTERNAL_API_TOKEN", "")
                if not token:
                    raise RuntimeError("internal_api_token_unavailable")
                audit = await read_staged_profit_lifecycle_audit(
                    Response(), authorization=f"Bearer {token}"
                )
                print(
                    "STAGED_PROFIT_READ_ONLY_AUDIT "
                    f"positions_seen={audit.get('positions_seen')} "
                    f"mapped_positions={audit.get('mapped_positions')} "
                    f"unresolved_positions={audit.get('unresolved_positions')} "
                    "live_order_submission=False positions_closed=False",
                    flush=True,
                )
            except Exception as exc:
                print(
                    f"STAGED_PROFIT_READ_ONLY_AUDIT_FAILED error={type(exc).__name__}",
                    flush=True,
                )
        if _live_strategy_execution_enabled():
            try:
                protection_stats = await reconcile_live_protection_growth_once(limit=50)
                if protection_stats["growth_detected"]:
                    logger.info(
                        "Automatic TP/SL growth reconciliation scanned=%s growth=%s verified=%s attention=%s",
                        protection_stats["scanned"], protection_stats["growth_detected"],
                        protection_stats["verified"], protection_stats["attention"],
                    )
            except Exception as exc:
                logger.warning(
                    "Automatic TP/SL growth worker unavailable error=%s",
                    type(exc).__name__,
                )
        await asyncio.sleep(60)

async def market_candle_history_background_worker():
    """Read-only 15m benchmark candle collector; never touches exchange orders."""
    symbols_raw = os.getenv(
        "SAMER_BACKTEST_HISTORY_SYMBOLS",
        "BTC-SWAP-USDT,ETH-SWAP-USDT,SOL-SWAP-USDT,XRP-SWAP-USDT",
    )
    symbols = []
    for value in symbols_raw.split(","):
        symbol = value.strip().upper()
        if re.fullmatch(r"[A-Z0-9]{2,20}-SWAP-USDT", symbol) and symbol not in symbols:
            symbols.append(symbol)
    if not symbols:
        symbols = ["BTC-SWAP-USDT", "ETH-SWAP-USDT", "SOL-SWAP-USDT", "XRP-SWAP-USDT"]
    MARKET_HISTORY_HEALTH.update({
        "worker_started_at": datetime.now(timezone.utc).isoformat(),
        "symbols": list(symbols),
        "last_error": None,
    })
    print(
        "MARKET_CANDLE_HISTORY_WORKER_STARTED "
        f"symbols={len(symbols)} interval=15m retention_days=90 read_only=True",
        flush=True,
    )
    while True:
        async def sync_symbol(symbol: str):
            existing = await asyncio.to_thread(market_candle_history_count, symbol, "15m")
            fetch_limit = 8640 if symbol not in MARKET_HISTORY_BACKFILL_ATTEMPTED else 80
            candles = await asyncio.wait_for(
                fetch_closed_futures_mark_price_candles(symbol, "15m", limit=fetch_limit),
                timeout=45.0,
            )
            if not isinstance(candles, list) or len(candles) < 80:
                raise RuntimeError("insufficient_closed_mark_price_candles")
            quality = candle_sequence_quality(
                candles, 900_000, int(datetime.now(timezone.utc).timestamp() * 1000)
            )
            if quality.get("status") != "ok":
                raise RuntimeError(
                    "market_history_candle_quality_not_ok:"
                    f"gaps={quality.get('gap_count')} "
                    f"misaligned={quality.get('misaligned_candle_count')} "
                    f"stale={quality.get('stale')} "
                    f"candles={quality.get('candles')}"
                )
            persisted = await asyncio.to_thread(
                persist_market_candles, symbol, "15m", candles
            )
            # The requested full 90-day window is 8,640 15-minute candles.
            # A typo here previously prevented successful backfills from being
            # marked complete, causing repeated full-history exchange paging.
            mark_market_history_backfill_attempted(
                symbol, fetch_limit, MARKET_HISTORY_BACKFILL_ATTEMPTED
            )
            return {
                "upserted": persisted["upserted"],
                "stored_candles": persisted["stored_candles"],
                "fetch_limit": fetch_limit,
            }

        results = await asyncio.gather(
            *(sync_symbol(symbol) for symbol in symbols),
            return_exceptions=True,
        )
        counts = {}
        errors = []
        for symbol, result in zip(symbols, results):
            if isinstance(result, Exception):
                reason = str(result).strip().replace("\\n", " ")[:160]
                errors.append(f"{symbol}:{type(result).__name__}:{reason}")
                counts[symbol] = {
                    "error": type(result).__name__,
                    "reason": reason,
                }
                continue
            counts[symbol] = result
        MARKET_HISTORY_HEALTH["last_sync_at"] = datetime.now(timezone.utc).isoformat()
        MARKET_HISTORY_HEALTH["last_counts"] = counts
        MARKET_HISTORY_HEALTH["last_error"] = ";".join(errors) if errors else None
        MARKET_HISTORY_HEALTH["cycles_completed"] = int(
            MARKET_HISTORY_HEALTH.get("cycles_completed") or 0
        ) + 1
        print(
            "MARKET_CANDLE_HISTORY_SYNC_COMPLETE "
            f"symbols={len(symbols)} succeeded={len(symbols) - len(errors)} "
            f"failed={len(errors)} read_only=True",
            flush=True,
        )
        if errors:
            print(
                "MARKET_CANDLE_HISTORY_SYNC_PARTIAL "
                f"errors={'|'.join(errors[:4])}",
                flush=True,
            )
        await asyncio.sleep(900)


@app.on_event("startup")
async def start_paper_worker():
    global PAPER_TASK, LIVE_RISK_LEARNING_TASK, LIVE_15M_POSITION_MONITOR_TASK, MARKET_HISTORY_TASK
    adaptive_profit_protection_enabled = os.getenv(
        "SAMER_TOOBIT_ADAPTIVE_PROFIT_PROTECTION_ENABLED", "false"
    ).strip().lower() in {"1", "true", "yes", "on"}
    print(
        f"ADAPTIVE_PROFIT_PROTECTION_FLAG enabled={adaptive_profit_protection_enabled}",
        flush=True,
    )
    staged_profit_taking_enabled = os.getenv(
        "SAMER_TOOBIT_STAGED_PROFIT_TAKING_ENABLED", "false"
    ).strip().lower() in {"1", "true", "yes", "on"}
    staged_profit_taking_armed = os.getenv(
        "SAMER_TOOBIT_STAGED_PROFIT_TAKING_ARMED", "false"
    ).strip().lower() in {"1", "true", "yes", "on"}
    print(
        f"STAGED_NET_PROFIT_TAKING_FLAG enabled={staged_profit_taking_enabled} "
        f"armed={staged_profit_taking_armed}",
        flush=True,
    )
    if _live_strategy_execution_enabled():
        # Production live-only mode: never restore or resume virtual positions.
        # Restore only public OI observations from their isolated SQLite table.
        PAPER.update({
            "enabled": False, "positions": {}, "trades": [], "events": [],
            "balance": 0.0, "equity": 0.0, "initial_balance": 0.0,
            "day_start": 0.0, "locked": False,
        })
        PAPER["state_restored"] = False
        PAPER["storage_backend"] = "LIVE_ONLY_NO_PAPER_LEDGER"
        PAPER["oi_history_persistence_ready"] = False
        try:
            if not persistence.sqlite_enabled():
                raise RuntimeError("persistent_sqlite_storage_not_configured")
            PAPER["oi_history"] = persistence.load_oi_history()
            PAPER["oi_history_persistence_ready"] = True
            print(
                "OI_HISTORY_RESTORED "
                f"symbols={len(PAPER['oi_history'])} "
                f"samples={sum(len(items) for items in PAPER['oi_history'].values())}",
                flush=True,
            )
        except Exception as exc:
            PAPER["oi_history"] = {}
            print(f"OI_HISTORY_RESTORE_FAILED error={type(exc).__name__}", flush=True)
        logger.info("LIVE_ONLY mode: paper ledger restore and simulated trading are disabled")
    else:
        await paper_restore()
    if PAPER_TASK is None or PAPER_TASK.done():
        PAPER_TASK = asyncio.create_task(paper_worker())
    if LIVE_RISK_LEARNING_TASK is None or LIVE_RISK_LEARNING_TASK.done():
        LIVE_RISK_LEARNING_TASK = asyncio.create_task(live_risk_learning_background_worker())
        print(
            "LIVE_RISK_LEARNING_TASK_SCHEDULED "
            f"task_running={not LIVE_RISK_LEARNING_TASK.done()}",
            flush=True,
        )
    if LIVE_15M_POSITION_MONITOR_TASK is None or LIVE_15M_POSITION_MONITOR_TASK.done():
        LIVE_15M_POSITION_MONITOR_TASK = asyncio.create_task(
            live_15m_position_monitor_background_worker()
        )
    if MARKET_HISTORY_TASK is None or MARKET_HISTORY_TASK.done():
        MARKET_HISTORY_TASK = asyncio.create_task(market_candle_history_background_worker())
        print(
            "MARKET_CANDLE_HISTORY_TASK_SCHEDULED "
            f"task_running={not MARKET_HISTORY_TASK.done()}",
            flush=True,
        )

@app.on_event("shutdown")
async def stop_paper_worker():
    global PAPER_TASK, LIVE_RISK_LEARNING_TASK, LIVE_15M_POSITION_MONITOR_TASK, MARKET_HISTORY_TASK
    if PAPER_TASK:
        PAPER_TASK.cancel()
        try:await PAPER_TASK
        except asyncio.CancelledError:pass
        PAPER_TASK=None
    if LIVE_RISK_LEARNING_TASK:
        LIVE_RISK_LEARNING_TASK.cancel()
        try:
            await LIVE_RISK_LEARNING_TASK
        except asyncio.CancelledError:
            pass
        LIVE_RISK_LEARNING_TASK = None
    if LIVE_15M_POSITION_MONITOR_TASK:
        LIVE_15M_POSITION_MONITOR_TASK.cancel()
        try:
            await LIVE_15M_POSITION_MONITOR_TASK
        except asyncio.CancelledError:
            pass
        LIVE_15M_POSITION_MONITOR_TASK = None
    if MARKET_HISTORY_TASK:
        MARKET_HISTORY_TASK.cancel()
        try:
            await MARKET_HISTORY_TASK
        except asyncio.CancelledError:
            pass
        MARKET_HISTORY_TASK = None
    # LIVE_ONLY has a separate durable OI table; never write a paper ledger
    # snapshot on shutdown or overwrite an older paper-state record.
    if not _live_strategy_execution_enabled():
        paper_persist()

def _require_internal_admin(authorization: str | None) -> None:
    configured = os.getenv("SAMER_INTERNAL_API_TOKEN", "")
    if not valid_internal_bearer(configured, authorization):
        raise HTTPException(status_code=401, detail="Unauthorized")

@app.get("/api/private/strategy-performance")
async def private_strategy_performance(authorization: str | None = Header(default=None)):
    """Authenticated, aggregate strategy outcomes; no credentials or account secrets."""
    _require_internal_admin(authorization)
    try:
        return strategy_performance_summary()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"strategy_journal_unavailable:{type(exc).__name__}") from None


@app.get("/api/private/storage/paper-state-check")
async def private_paper_state_storage_check(authorization: str | None = Header(default=None)):
    """Report SQLite paper-ledger presence and runtime restore source without exposing ledger contents."""
    _require_internal_admin(authorization)
    persisted = persistence.inspect_paper_state_storage()
    live_mode = _live_strategy_execution_enabled()
    return {
        "mode": "LIVE_ONLY" if live_mode else "PAPER_ONLY",
        "live_trading_enabled": False,
        "runtime_restore_source": "LIVE_ONLY_NO_PAPER_LEDGER" if live_mode else PAPER.get("storage_backend", "UNKNOWN"),
        "runtime_snapshot_restored": False if live_mode else bool(PAPER.get("state_restored", False)),
        "sqlite": persisted,
    }


@app.post("/api/private/storage/volume-check")
async def private_storage_volume_check(authorization: str | None = Header(default=None)):
    """Run an isolated SQLite write/read/delete probe beside the configured database."""
    _require_internal_admin(authorization)
    result = persistence.verify_volume_round_trip()
    if not result["configured"] or not result["round_trip"] or not result["cleaned"]:
        raise HTTPException(status_code=503, detail="persistent_volume_check_failed")
    return result


@app.post("/api/private/storage/restart-marker")
async def private_storage_restart_marker(
    authorization: str | None = Header(default=None),
    action: str = Query(..., pattern="^(create|verify|cleanup)$"),
    marker_id: str | None = Query(default=None, pattern="^[a-f0-9]{32}$"),
):
    """Manage one fixed, authenticated marker file for a controlled volume restart test."""
    _require_internal_admin(authorization)
    if action == "create":
        if marker_id is not None:
            raise HTTPException(status_code=400, detail="marker_id_not_allowed_for_create")
        try:
            return {"status": "created", "marker_id": persistence.create_volume_restart_marker()}
        except FileExistsError as exc:
            raise HTTPException(status_code=409, detail="volume_restart_marker_already_exists") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail="persistent_storage_not_configured") from exc
        except OSError as exc:
            raise HTTPException(status_code=503, detail="volume_restart_marker_write_failed") from exc
    if action == "verify":
        if not persistence.verify_volume_restart_marker(marker_id):
            raise HTTPException(status_code=409, detail="volume_restart_marker_not_found")
        return {"status": "verified", "persisted": True}
    if not persistence.cleanup_volume_restart_marker(marker_id):
        raise HTTPException(status_code=409, detail="volume_restart_marker_cleanup_failed")
    return {"status": "cleaned", "cleaned": True}


@app.post("/api/private/live/kill-switch/start")
async def live_kill_switch_start(
    authorization: str | None = Header(default=None),
    reason: str = Query(default="OPERATOR_ARMED", max_length=120),
):
    _require_internal_admin(authorization)
    # The operator must be able to release a previously stopped kill switch
    # after explicit opt-in; full readiness is checked by the strategy loop
    # before it can leave Paper mode.
    if not live_trading_environment_enabled() or not live_release_gates_satisfied():
        raise HTTPException(status_code=409, detail="live_trading_environment_disabled")
    try:
        return {"status": "armed", **DurableLiveKillSwitch().start(reason)}
    except KillSwitchUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/api/private/live/kill-switch")
async def live_kill_switch_status(authorization: str | None = Header(default=None)):
    _require_internal_admin(authorization)
    try:
        return {"status": "ok", **DurableLiveKillSwitch().status()}
    except KillSwitchUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/api/private/live/kill-switch/stop")
async def live_kill_switch_stop(
    authorization: str | None = Header(default=None),
    reason: str = Query(default="MANUAL_EMERGENCY_STOP", max_length=120),
):
    _require_internal_admin(authorization)
    try:
        return {"status": "stopped", **DurableLiveKillSwitch().stop(reason)}
    except KillSwitchUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def live_trading_readiness_report():
    """Report concrete execution gates; never infer live readiness from route presence."""
    try:
        kill_switch_state = DurableLiveKillSwitch().status()
        kill_switch_available = True
        kill_switch_stopped = bool(kill_switch_state["stopped"])
    except KillSwitchUnavailable:
        kill_switch_available = False
        kill_switch_stopped = True

    checks = {
        "live_exchange_api_key_present": bool(os.getenv("TOOBIT_LIVE_API_KEY", "").strip()),
        "live_exchange_api_secret_present": bool(os.getenv("TOOBIT_LIVE_API_SECRET", "").strip()),
        "internal_api_token_present": internal_token_is_configured(os.getenv("SAMER_INTERNAL_API_TOKEN", "")),
        "persistent_order_storage_configured": persistence.sqlite_enabled(),
        "live_order_router_registered": any(
            route.path == "/api/private/toobit/order" and "POST" in (route.methods or set())
            for route in app.routes
        ),
        "live_order_reconciliation_registered": any(
            route.path == "/api/private/toobit/order/{client_order_id}" and "GET" in (route.methods or set())
            for route in app.routes
        ),
        "live_signal_account_sizing_wired": callable(prepare_live_signal),
        "live_strategy_loop_wired": callable(submit_toobit_live_order),
        "live_trading_environment_enabled": live_trading_environment_enabled(),
        "kill_switch_storage_available": kill_switch_available,
        "kill_switch_stopped": kill_switch_stopped,
        "live_submission_implemented": bool(LIVE_SUBMISSION_IMPLEMENTED),
        "live_risk_controls_enforced": bool(LIVE_RISK_CONTROLS_ENFORCED),
    }
    blockers = []
    for key in ("live_exchange_api_key_present", "live_exchange_api_secret_present",
                "internal_api_token_present", "persistent_order_storage_configured",
                "live_order_router_registered", "live_order_reconciliation_registered",
                "live_signal_account_sizing_wired", "live_strategy_loop_wired",
                "live_trading_environment_enabled", "kill_switch_storage_available",
                "live_submission_implemented", "live_risk_controls_enforced"):
        if not checks[key]:
            blockers.append({"code": key.upper(), "message": "پیش‌نیاز فنی این بخش هنوز برقرار نیست."})
    if not checks["live_exchange_api_key_present"] or not checks["live_exchange_api_secret_present"]:
        blockers.append({
            "code": "LIVE_TRADE_API_CREDENTIALS_REQUIRED",
            "message": "کلید مستقل توبیت با مجوز معامله برای اجرای زنده تنظیم نشده است؛ کلید فقط‌خواندنی برای سفارش‌گذاری کافی نیست."
        })
    if not checks["live_submission_implemented"]:
        blockers.append({
            "code": "LIVE_ORDER_SUBMISSION_NOT_ENABLED",
            "message": "ارسال سفارش زنده هنوز فعال نشده است."
        })
    if checks["kill_switch_stopped"]:
        blockers.append({
            "code": "LIVE_KILL_SWITCH_STOPPED",
            "message": "کلید توقف اضطراری فعال است؛ اجرای زنده متوقف می‌ماند."
        })
    ready = not blockers
    return {
        "status": "READY" if ready else "BLOCKED",
        "mode": "TOOBIT_V2_EXECUTION_PREFLIGHT",
        "ready_for_live_trading": ready,
        "live_trading_enabled": ready,
        "live_orders_supported": checks["live_order_router_registered"],
        "exchange": "TOOBIT",
        "market": "USDT_M_FUTURES",
        "checks": checks,
        "blockers": blockers,
        "secrets_returned": False,
        "testnet_available": False,
        "note": "Toobit محیط تست‌نت خارجی اختصاصی ارائه نمی‌کند؛ آمادگی بر اساس پیاده‌سازی واقعی مسیر سفارش و کنترل‌های عملیاتی سنجیده می‌شود. این گزارش هیچ سفارش واقعی ارسال نمی‌کند."
    }

@app.get("/api/live/readiness")
async def live_trading_readiness():
    return live_trading_readiness_report()


@app.get("/api/push/config")
async def push_config():
    enabled = persistence.push_is_configured()
    return {
        "enabled": enabled,
        "public_key": os.getenv("VAPID_PUBLIC_KEY", "").strip() if enabled else None,
        "requires_home_screen_install_on_ios": True,
        "reason": None if enabled else "برای اعلان پوش، دیتابیس SQLite روی Volume و کلیدهای VAPID لازم است.",
    }


@app.put("/api/push/subscriptions")
async def push_subscribe(subscription: dict[str, Any]):
    if not persistence.push_is_configured():
        raise HTTPException(status_code=503, detail="Web push is not configured; persistent storage and VAPID keys are required.")
    try:
        count = persistence.save_push_subscription(subscription)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"saved": True, "subscription_count": count}


@app.delete("/api/push/subscriptions")
async def push_unsubscribe(payload: dict[str, Any]):
    endpoint = payload.get("endpoint")
    if not isinstance(endpoint, str) or not endpoint.startswith("https://") or len(endpoint) > 2048:
        raise HTTPException(status_code=422, detail="invalid_push_endpoint")
    return {"removed": persistence.delete_push_subscription(endpoint)}


@app.get("/api/paper/status")
async def paper_status():
    live_mode_enabled = _live_strategy_execution_enabled()
    if not live_mode_enabled:
        paper_equity()
    last_scan = PAPER.get("last_scan")
    try:
        scan_age = max(0, int((datetime.now(timezone.utc) - datetime.fromisoformat(last_scan)).total_seconds())) if last_scan else None
    except (TypeError, ValueError):
        scan_age = None
    worker_running = PAPER_TASK is not None and not PAPER_TASK.done()
    open_risk_amount = 0.0 if live_mode_enabled else round(sum(float(p.get("risk_amount",0)) for p in PAPER["positions"].values()), 4)
    portfolio_risk_cap_amount = 0.0 if live_mode_enabled else round(PAPER["equity"] * PAPER_MAX_PORTFOLIO_RISK_PCT / 100, 4)
    portfolio_risk_over_cap = False if live_mode_enabled else open_risk_amount > portfolio_risk_cap_amount
    live_ready = bool(live_trading_readiness_report()["ready_for_live_trading"]) if live_mode_enabled else False
    return {"mode":"LIVE_ONLY" if live_mode_enabled else "AUTOMATED_PAPER_ONLY","enabled":PAPER["enabled"],"live_trading_enabled":bool(live_mode_enabled and live_ready),"live_execution_mode_enabled":live_mode_enabled,
            "live_15m_position_monitor":PAPER.get("live_15m_position_monitor") if live_mode_enabled else None,
            "balance":None if live_mode_enabled else PAPER["balance"],"equity":None if live_mode_enabled else PAPER["equity"],"initial_balance":None if live_mode_enabled else PAPER["initial_balance"],
            "open_positions":0 if live_mode_enabled else len(PAPER["positions"]),"closed_trades":0 if live_mode_enabled else len(PAPER["trades"]),"paper_trading_enabled":not live_mode_enabled,
            "scanned_last_cycle":PAPER["scanned"],"scan_skipped_insufficient_history":PAPER.get("scan_skipped",0),"last_scan":last_scan,"last_scan_age_seconds":scan_age,
            "worker_running":worker_running,"worker_stale":scan_age is None or scan_age > 180,
            "scan_quality":PAPER.get("scan_quality","unknown"),"scan_errors":PAPER.get("scan_errors",[]),
            "universe_count":PAPER.get("universe_count",0),"scan_cursor":PAPER.get("scan_cursor",0),"scan_after_symbol":PAPER.get("scan_after_symbol",""),
            "rotation_batch_size":PAPER_SCAN_LIMIT,"rotation_estimated_minutes":math.ceil(PAPER.get("universe_count",0)/PAPER_SCAN_LIMIT) if PAPER.get("universe_count",0) else None,"oi_scan_batch_size":OI_SCAN_LIMIT,"oi_history_refresh_rotation_estimated_minutes":paper_oi_refresh_rotation_minutes(PAPER.get("universe_count",0),PAPER.get("oi_scan_samples_last_cycle",0)),"oi_scan_samples_last_cycle":PAPER.get("oi_scan_samples_last_cycle",0),"oi_scan_unavailable_last_cycle":PAPER.get("oi_scan_unavailable_last_cycle",0),"oi_scan_unavailable_symbols_last_cycle":PAPER.get("oi_scan_unavailable_symbols_last_cycle",[]),"oi_history_persistence_ready":bool(PAPER.get("oi_history_persistence_ready",False)),"signals_considered":PAPER.get("signals_considered",0),"signals_rejected":PAPER.get("signals_rejected",0),"confirmation_errors":PAPER.get("confirmation_errors",0),"news_blocked":PAPER.get("news_blocked",0),"flow_confirmed":PAPER.get("flow_confirmed",0),"funding_settlements":PAPER.get("funding_settlements",0),"funding_pnl":PAPER.get("funding_pnl",0.0),"oi_history_symbols":len(PAPER.get("oi_history",{})),"oi_history_samples":sum(len(v) for v in PAPER.get("oi_history",{}).values()),
            "simulated_slippage_bps":PAPER_SLIPPAGE_BPS,"last_error":PAPER["last_error"],"risk_per_trade_pct":PAPER_RISK_PCT,
            "daily_loss_limit_pct":PAPER_DAILY_LOSS_PCT,"portfolio_open_risk_cap_pct":PAPER_MAX_PORTFOLIO_RISK_PCT,"open_risk_amount":open_risk_amount,"portfolio_open_risk_cap_amount":portfolio_risk_cap_amount,"portfolio_risk_over_cap":portfolio_risk_over_cap,"new_entries_blocked_by_portfolio_risk":portfolio_risk_over_cap,"daily_locked":PAPER["locked"],
            "max_leverage":PAPER_MAX_LEVERAGE,
            "state_storage":"LIVE_ONLY_NO_PAPER_LEDGER" if live_mode_enabled else ("SQLITE_PERSISTENT_VOLUME" if PAPER_SQLITE_PATH else (PAPER.get("storage_backend") or ("LOCAL_VOLUME_FILE" if PAPER_STATE_PATH else "GITHUB_ACTIONS_FREE_SNAPSHOT_PENDING"))),
            "snapshot_restored":False if live_mode_enabled else PAPER.get("state_restored",False),
            "state_restore_required":False if live_mode_enabled else not PAPER.get("state_restored",False),
            "warning":"Live-only mode: simulated trading and paper-ledger persistence are disabled." if live_mode_enabled else "Paper only; 2 bps adverse slippage and 5 bps fees per side are modeled. Available historical Funding settlements are applied once to open paper positions; gaps in the public history feed remain possible. Funding is also an entry input; historical order-book execution impact is not modeled. A 1.5% aggregate open-risk cap is active. No live orders."}

@app.get("/api/paper/state")
async def paper_state_export():
    if _live_strategy_execution_enabled():
        raise HTTPException(status_code=409, detail="paper_state_export_disabled_in_live_only_mode")
    if not PAPER.get("state_restored", False):
        raise HTTPException(status_code=503, detail="Refusing to overwrite the last good snapshot because state restoration failed.")
    paper_equity()
    return paper_state_payload()


def paper_performance_metrics():
    trades = sorted(
        [x for x in PAPER.get("trades", []) if isinstance(x, dict) and isinstance(x.get("net_pnl"), (int, float))],
        key=lambda x: x.get("exit_time") or ""
    )
    wins = [float(x["net_pnl"]) for x in trades if float(x["net_pnl"]) > 0]
    losses = [float(x["net_pnl"]) for x in trades if float(x["net_pnl"]) < 0]
    net_pnl = sum(float(x["net_pnl"]) for x in trades)
    gross_wins = sum(wins)
    gross_losses = abs(sum(losses))
    equity = peak = float(PAPER.get("initial_balance", 0.0))
    max_drawdown = 0.0
    for trade in trades:
        equity += float(trade["net_pnl"])
        peak = max(peak, equity)
        if peak > 0:
            max_drawdown = max(max_drawdown, (peak - equity) / peak * 100)
    return {
        "closed_trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round(len(wins) / len(trades) * 100, 2) if trades else 0.0,
        "realized_net_pnl": round(net_pnl, 6),
        "average_net_pnl_per_trade": round(net_pnl / len(trades), 6) if trades else 0.0,
        "profit_factor": round(gross_wins / gross_losses, 4) if gross_losses else None,
        "max_drawdown_pct_closed_trade_path": round(max_drawdown, 4),
        "fees_paid": round(sum(float(x.get("fees", 0.0)) for x in trades), 6),
        "funding_pnl": round(sum(float(x.get("funding_pnl", 0.0)) for x in trades), 6),
        "sample_limit": len(PAPER.get("trades", [])),
        "note": "Metrics use the retained closed-trade history only; max drawdown is closed-trade path, not intratrade drawdown.",
    }


@app.get("/api/paper/metrics")
async def paper_metrics():
    if _live_strategy_execution_enabled():
        return {"mode": "LIVE_ONLY", "paper_trading_enabled": False, "metrics_available": False}
    metrics = paper_performance_metrics()
    return {
        "mode": "PAPER_ONLY",
        **metrics,
        "sample_assessment": assess_paper_sample(metrics["closed_trades"]),
    }


def summarize_symbol_risk(trades, positions, equity):
    """Build read-only per-symbol realized performance and current exposure."""
    grouped = {}
    for trade in trades if isinstance(trades, list) else []:
        if not isinstance(trade, dict):
            continue
        symbol = trade.get("symbol")
        if not isinstance(symbol, str) or not re.fullmatch(r"[A-Za-z0-9_-]{3,80}", symbol):
            continue
        net = finite_report_number(trade.get("net_pnl"), default=float("nan"))
        if not math.isfinite(net):
            continue
        row = grouped.setdefault(symbol, {"closed_trades": 0, "wins": 0, "losses": 0,
            "realized_net_pnl": 0.0, "gross_wins": 0.0, "gross_losses": 0.0,
            "fees_paid": 0.0, "funding_pnl": 0.0})
        row["closed_trades"] += 1
        row["wins"] += int(net > 0)
        row["losses"] += int(net < 0)
        row["realized_net_pnl"] += net
        row["gross_wins"] += max(0.0, net)
        row["gross_losses"] += abs(min(0.0, net))
        row["fees_paid"] += finite_report_number(trade.get("fees", 0.0))
        row["funding_pnl"] += finite_report_number(trade.get("funding_pnl", 0.0))

    open_by_symbol = {}
    for symbol, position in (positions.items() if isinstance(positions, dict) else []):
        if not isinstance(symbol, str) or not isinstance(position, dict):
            continue
        row = open_by_symbol.setdefault(symbol, {"open_positions": 0, "open_risk_amount": 0.0,
            "open_notional": 0.0, "unrealized_pnl": 0.0})
        row["open_positions"] += 1
        row["open_risk_amount"] += max(0.0, finite_report_number(position.get("risk_amount", 0.0)))
        row["open_notional"] += max(0.0, finite_report_number(position.get("notional", 0.0)))
        row["unrealized_pnl"] += finite_report_number(position.get("unrealized_pnl", 0.0))

    symbols = set(grouped) | set(open_by_symbol)
    safe_equity = max(0.0, finite_report_number(equity))
    result = []
    for symbol in symbols:
        row = grouped.get(symbol, {"closed_trades": 0, "wins": 0, "losses": 0,
            "realized_net_pnl": 0.0, "gross_wins": 0.0, "gross_losses": 0.0,
            "fees_paid": 0.0, "funding_pnl": 0.0})
        exposure = open_by_symbol.get(symbol, {"open_positions": 0, "open_risk_amount": 0.0,
            "open_notional": 0.0, "unrealized_pnl": 0.0})
        count = row["closed_trades"]
        risk = exposure["open_risk_amount"]
        result.append({
            "symbol": symbol, "closed_trades": count, "wins": row["wins"], "losses": row["losses"],
            "win_rate_pct": round(row["wins"] / count * 100, 2) if count else 0.0,
            "realized_net_pnl": round(row["realized_net_pnl"], 6),
            "average_net_pnl_per_trade": round(row["realized_net_pnl"] / count, 6) if count else 0.0,
            "profit_factor": round(row["gross_wins"] / row["gross_losses"], 4) if row["gross_losses"] else None,
            "fees_paid": round(row["fees_paid"], 6), "funding_pnl": round(row["funding_pnl"], 6),
            "open_positions": exposure["open_positions"], "open_risk_amount": round(risk, 6),
            "open_risk_pct_equity": round(risk / safe_equity * 100, 4) if safe_equity else None,
            "open_notional": round(exposure["open_notional"], 6),
            "unrealized_pnl": round(exposure["unrealized_pnl"], 6),
        })
    return sorted(result, key=lambda item: (item["open_risk_amount"], abs(item["realized_net_pnl"])), reverse=True)


@app.get("/api/paper/risk-monitor")
async def paper_risk_monitor():
    """Read-only symbol-level exposure and realized-performance monitor."""
    if _live_strategy_execution_enabled():
        raise HTTPException(status_code=409, detail="paper_risk_monitor_disabled_in_live_only_mode")
    paper_equity()
    rows = summarize_symbol_risk(PAPER.get("trades", []), PAPER.get("positions", {}), PAPER.get("equity", 0.0))
    total_open_risk = sum(row["open_risk_amount"] for row in rows)
    cap = max(0.0, finite_report_number(PAPER.get("equity", 0.0))) * PAPER_MAX_PORTFOLIO_RISK_PCT / 100
    return {
        "status": "ok", "mode": "PAPER_ONLY", "live_trading_enabled": False,
        "equity": round(finite_report_number(PAPER.get("equity", 0.0)), 6),
        "portfolio_open_risk_amount": round(total_open_risk, 6),
        "portfolio_open_risk_cap_amount": round(cap, 6),
        "portfolio_risk_over_cap": total_open_risk > cap,
        "new_entries_blocked_by_portfolio_risk": total_open_risk > cap,
        "symbols": rows,
        "warning": "آمار عملکرد فقط معاملات بسته‌شده نگهداری‌شده را پوشش می‌دهد؛ سود/زیان تحقق‌نیافته موقعیت‌های باز جداگانه نمایش داده می‌شود. این پایش فقط آزمایشی است.",
    }


def finite_report_number(value, default=0.0):
    """Return a finite numeric report value; ignore malformed persisted legacy fields."""
    if isinstance(value, bool):
        return float(default)
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return float(default)
    return number if math.isfinite(number) else float(default)


def summarize_paper_period(trades, start, end):
    """Aggregate finite closed-trade results over a UTC half-open interval."""
    selected = []
    by_day = {}
    for trade in trades if isinstance(trades, list) else []:
        if not isinstance(trade, dict):
            continue
        try:
            stamp = datetime.fromisoformat(str(trade.get("exit_time")).replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            stamp = stamp.astimezone(timezone.utc)
        except (TypeError, ValueError):
            continue
        if not start <= stamp < end:
            continue
        raw = trade.get("net_pnl", 0.0)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            continue
        pnl = finite_report_number(raw, default=float("nan"))
        if not math.isfinite(pnl):
            continue
        selected.append((stamp, pnl, finite_report_number(trade.get("fees", 0.0)),
                         finite_report_number(trade.get("funding_pnl", 0.0))))
        key = stamp.date().isoformat()
        day = by_day.setdefault(key, {"closed_trades": 0, "wins": 0, "losses": 0,
            "realized_net_pnl": 0.0, "fees_paid": 0.0, "funding_pnl": 0.0})
        day["closed_trades"] += 1
        day["wins"] += int(pnl > 0)
        day["losses"] += int(pnl < 0)
        day["realized_net_pnl"] += pnl
        day["fees_paid"] += finite_report_number(trade.get("fees", 0.0))
        day["funding_pnl"] += finite_report_number(trade.get("funding_pnl", 0.0))
    values = [item[1] for item in selected]
    wins = sum(value > 0 for value in values)
    losses = sum(value < 0 for value in values)
    fees = sum(item[2] for item in selected)
    funding = sum(item[3] for item in selected)
    count = len(values)
    daily = []
    for key in sorted(by_day):
        item = by_day[key]
        item["realized_net_pnl"] = round(item["realized_net_pnl"], 6)
        item["fees_paid"] = round(item["fees_paid"], 6)
        item["funding_pnl"] = round(item["funding_pnl"], 6)
        item["win_rate_pct"] = round(item["wins"] / item["closed_trades"] * 100, 2)
        daily.append({"date_utc": key, **item})
    return {
        "closed_trades": count, "wins": wins, "losses": losses,
        "win_rate_pct": round(wins / count * 100, 2) if count else 0.0,
        "realized_net_pnl": round(sum(values), 6),
        "fees_paid": round(fees, 6), "funding_pnl": round(funding, 6),
        "average_net_pnl_per_trade": round(sum(values) / count, 6) if count else 0.0,
        "daily_breakdown": daily,
    }


@app.get("/api/paper/weekly-report")
async def paper_weekly_report(report_date: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$")):
    """Read-only rolling seven-day UTC paper performance report."""
    if _live_strategy_execution_enabled():
        raise HTTPException(status_code=409, detail="paper_weekly_report_disabled_in_live_only_mode")
    try:
        end_day = date.fromisoformat(report_date) if report_date else datetime.now(timezone.utc).date()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid report date") from exc
    if end_day > datetime.now(timezone.utc).date():
        raise HTTPException(status_code=400, detail="Future report dates are not available")
    end = datetime.combine(end_day + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
    start = end - timedelta(days=7)
    paper_equity()
    summary = summarize_paper_period(PAPER.get("trades", []), start, end)
    return {
        "status": "ok", "mode": "AUTOMATED_PAPER_ONLY",
        "period": {"start": start.isoformat(), "end_exclusive": end.isoformat(), "days": 7},
        "summary": summary,
        "account": {
            "balance": round(finite_report_number(PAPER.get("balance", 0.0)), 6),
            "equity": round(finite_report_number(PAPER.get("equity", 0.0)), 6),
            "open_positions": len(PAPER.get("positions", {})),
            "daily_loss_locked": bool(PAPER.get("locked", False)),
        },
        "live_trading_enabled": False,
        "warning": "گزارش بر اساس معاملات آزمایشی بسته‌شده و تاریخچه نگهداری‌شده است؛ سود تحقق‌نیافته موقعیت‌های باز در سود تحقق‌یافته محاسبه نمی‌شود.",
    }


@app.get("/api/paper/daily-report")
async def paper_daily_report(report_date: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$")):
    """Read-only UTC daily paper performance report; never places or changes orders."""
    if _live_strategy_execution_enabled():
        raise HTTPException(status_code=409, detail="paper_daily_report_disabled_in_live_only_mode")
    try:
        selected_day = date.fromisoformat(report_date) if report_date else datetime.now(timezone.utc).date()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid report date") from exc
    if selected_day > datetime.now(timezone.utc).date():
        raise HTTPException(status_code=400, detail="Future report dates are not available")
    day_start = datetime.combine(selected_day, datetime.min.time(), tzinfo=timezone.utc)
    next_day = day_start + timedelta(days=1)
    daily_trades = []
    for trade in PAPER.get("trades", []):
        if not isinstance(trade, dict):
            continue
        stamp = trade.get("exit_time")
        try:
            exited_at = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            if exited_at.tzinfo is None:
                exited_at = exited_at.replace(tzinfo=timezone.utc)
            exited_at = exited_at.astimezone(timezone.utc)
        except (TypeError, ValueError):
            continue
        if day_start <= exited_at < next_day:
            daily_trades.append(trade)
    pnl_values = [
        value for trade in daily_trades
        if isinstance(trade.get("net_pnl", 0.0), (int, float))
        and math.isfinite(value := finite_report_number(trade.get("net_pnl", 0.0), default=float("nan")))
    ]
    wins = sum(1 for value in pnl_values if value > 0)
    losses = sum(1 for value in pnl_values if value < 0)
    net_pnl = sum(pnl_values)
    fees = sum(finite_report_number(trade.get("fees", 0.0)) for trade in daily_trades)
    funding = sum(finite_report_number(trade.get("funding_pnl", 0.0)) for trade in daily_trades)
    paper_equity()
    return {
        "status": "ok",
        "mode": "AUTOMATED_PAPER_ONLY",
        "report_date_utc": selected_day.isoformat(),
        "period": {"start": day_start.isoformat(), "end_exclusive": next_day.isoformat()},
        "daily": {
            "closed_trades": len(pnl_values),
            "wins": wins,
            "losses": losses,
            "win_rate_pct": round(wins / len(pnl_values) * 100, 2) if pnl_values else 0.0,
            "realized_net_pnl": round(net_pnl, 6),
            "fees_paid": round(fees, 6),
            "funding_pnl": round(funding, 6),
            "average_net_pnl_per_trade": round(net_pnl / len(pnl_values), 6) if pnl_values else 0.0,
        },
        "account": {
            "balance": round(finite_report_number(PAPER.get("balance", 0.0)), 6),
            "equity": round(finite_report_number(PAPER.get("equity", 0.0)), 6),
            "open_positions": len(PAPER.get("positions", {})),
            "daily_loss_locked": bool(PAPER.get("locked", False)),
        },
        "live_trading_enabled": False,
        "warning": "گزارش فقط از معاملات آزمایشی بسته‌شده و تاریخچه نگهداری‌شده ساخته شده است؛ سود تحقق‌نیافته موقعیت‌های باز در PnL روزانه نیست.",
    }


@app.get("/api/paper/daily-report/ai")
async def paper_daily_report_ai(report_date: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$")):
    """Read-only Groq commentary over aggregate daily paper metrics; never places orders."""
    if _live_strategy_execution_enabled():
        raise HTTPException(status_code=409, detail="paper_daily_report_ai_disabled_in_live_only_mode")
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        raise HTTPException(status_code=503, detail="AI provider key is not configured")
    report = await paper_daily_report(report_date)
    safe_report = {
        "report_date_utc": report["report_date_utc"],
        "daily": report["daily"],
        "account": report["account"],
        "mode": report["mode"],
        "live_trading_enabled": False,
    }
    messages = [
        {
            "role": "system",
            "content": (
                "You are a cautious paper-trading performance analyst. Analyze only the supplied "
                "aggregate report. Do not invent trades, prices, causes, or missing metrics. "
                "If the sample is small or there are no closed trades, explicitly say evidence is "
                "insufficient. Distinguish realized PnL from open-position unrealized PnL. "
                "Do not recommend real-money execution or leverage. Respond in Persian using "
                "sections: خلاصه عملکرد، نکات مثبت، ریسک‌ها و محدودیت داده، اقدام آزمایشی بعدی. "
                "State that this is not financial advice."
            ),
        },
        {"role": "user", "content": json.dumps(safe_report, ensure_ascii=False, allow_nan=False)},
    ]
    model = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile").strip()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(25.0, connect=5.0)) as client:
            response = await client.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={"model": model, "messages": messages, "temperature": 0.2, "max_tokens": 700},
            )
            response.raise_for_status()
            payload = response.json()
            content = payload["choices"][0]["message"]["content"]
            if not isinstance(content, str) or not content.strip():
                raise ValueError("empty_ai_response")
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        error_excerpt = exc.response.text[:240].replace(api_key, "[redacted]")
        logger.warning("Groq daily report failed status=%s provider_error=%s", status_code, error_excerpt)
        raise HTTPException(status_code=502, detail="AI provider request failed") from exc
    except (httpx.RequestError, ValueError, KeyError, IndexError, TypeError) as exc:
        logger.warning("Groq daily report unavailable error=%s", type(exc).__name__)
        raise HTTPException(status_code=502, detail="AI provider response unavailable") from exc
    return {
        "status": "ok",
        "mode": "READ_ONLY_PAPER_REPORT_COMMENTARY",
        "provider": "Groq",
        "model": model,
        "report": safe_report,
        "analysis_fa": content.strip(),
        "live_trading_enabled": False,
        "warning": "تحلیل صرفاً توضیحی و مبتنی بر آمار معاملات آزمایشی است؛ سفارش واقعی ثبت نمی‌کند.",
    }


@app.get("/api/intelligence/news/risk/{symbol}")
async def news_risk_endpoint(symbol: str):
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,40}", symbol):
        raise HTTPException(status_code=400, detail="Invalid futures symbol")
    return {"symbol": symbol, **news_risk_for_symbol(symbol)}


@app.get("/api/paper/positions")
async def paper_positions():
    if _live_strategy_execution_enabled():
        return {"mode": "LIVE_ONLY", "paper_trading_enabled": False, "positions": []}
    paper_equity()
    return {"mode":"PAPER_ONLY","positions":list(PAPER["positions"].values())}

@app.get("/api/paper/trades")
async def paper_trades(limit:int=Query(50,ge=1,le=500)):
    if _live_strategy_execution_enabled():
        return {"mode": "LIVE_ONLY", "paper_trading_enabled": False, "trades": []}
    return {"mode":"PAPER_ONLY","trades":PAPER["trades"][:limit]}

@app.get("/api/paper/events")
async def paper_events(limit:int=Query(50,ge=1,le=200)):
    if _live_strategy_execution_enabled():
        return {"mode": "LIVE_ONLY", "paper_trading_enabled": False, "events": []}
    return {"events":PAPER["events"][:limit]}

@app.post("/api/paper/pause")
async def paper_pause():
    if _live_strategy_execution_enabled():
        return {"mode": "LIVE_ONLY", "paper_trading_enabled": False}
    PAPER["enabled"]=False; paper_event("paused","موتور معاملات آزمایشی متوقف شد")
    return {"enabled":False,"live_trading_enabled":bool(live_trading_readiness_report()["ready_for_live_trading"])}

@app.post("/api/paper/resume")
async def paper_resume():
    if _live_strategy_execution_enabled():
        raise HTTPException(status_code=409, detail="paper_trading_disabled_in_live_only_mode")
    if not PAPER.get("state_restored", False):
        raise HTTPException(status_code=503, detail="A valid paper-state snapshot must be restored before resuming.")
    PAPER["enabled"]=True
    paper_event("resumed","موتور معاملات آزمایشی فعال شد")
    return {"enabled":True,"live_trading_enabled":bool(live_trading_readiness_report()["ready_for_live_trading"])}
    """Return bounded error codes without symbols, order IDs, or raw messages."""
    if not isinstance(errors, (list, tuple)):
        return "none"
    counts: dict[str, int] = {}
    for raw in errors:
        if not isinstance(raw, str) or not raw.strip():
            continue
        parts = raw.strip().split(":")
        if not parts[0].startswith((
            "funding_", "open_position_", "conflicting_duplicate_",
            "user_trade_", "toobit_",
        )):
            parts = parts[1:]
        if not parts:
            category = "unknown"
        elif parts[0] in {
            "toobit_balance_flow_transport",
            "toobit_funding_flow_transport",
            "toobit_user_trades_transport",
        } and len(parts) > 1:
            category = f"{parts[0]}_{parts[1]}"
        else:
            category = parts[0]
        counts[category] = counts.get(category, 0) + 1
    return ",".join(f"{key}:{counts[key]}" for key in sorted(counts)) or "none"


def _safe_toobit_history_http_detail(detail: Any) -> str:
    """Map known report HTTP details to safe codes; never log raw payloads or IDs."""
    value = str(detail or "").strip()
    exact = {
        "Toobit history pagination depth exceeded": "history_pagination_depth_exceeded",
        "Unexpected Toobit history-position response": "unexpected_history_position_response",
        "Unable to fetch complete Toobit position history": "history_fetch_failed",
        "Conflicting duplicate Toobit history position": "conflicting_duplicate_history_position",
        "Toobit history response contains a non-object row": "non_object_history_row",
        "Toobit history row is missing its stable position ID": "missing_position_id",
        "Toobit API credentials unavailable": "credentials_unavailable",
        "Toobit API credentials invalid": "credentials_invalid",
        "Unauthorized": "unauthorized",
        "Persisted Toobit trade-fill history unavailable": "trade_fill_storage_unavailable",
    }
    if value in exact:
        return exact[value]
    if value.startswith("days must be"):
        return "invalid_days"
    if value.startswith("limit must be"):
        return "invalid_limit"
    if value.startswith("Toobit history row is missing "):
        return "missing_history_field"
    if value.startswith("Toobit history row has invalid "):
        return "invalid_history_field"
    if value.startswith("Toobit history row has non-finite "):
        return "non_finite_history_field"
    return "unclassified_http_exception"


async def live_risk_learning_background_worker():
    """Refresh live equity drawdown and closed-trade attribution independently of market scanning."""
    started_at = datetime.now(timezone.utc).isoformat()
    LIVE_RISK_LEARNING_STATUS.update({
        "worker_started_at": started_at,
        "cycle_in_progress": False,
        "last_cycle_error": None,
    })
    logger.info("LIVE_RISK_LEARNING_WORKER_STARTED interval_seconds=300")
    print("LIVE_RISK_LEARNING_WORKER_STARTED interval_seconds=300", flush=True)
    while True:
        if _live_strategy_execution_enabled():
            cycle_started_at = datetime.now(timezone.utc).isoformat()
            LIVE_RISK_LEARNING_STATUS.update({
                "cycle_started_at": cycle_started_at,
                "cycle_in_progress": True,
                "last_cycle_error": None,
            })
            print("LIVE_RISK_LEARNING_CYCLE_START live_mode=true", flush=True)
            sync_days = _live_outcome_sync_days(
                LIVE_RISK_LEARNING_STATUS.get("cycles_completed")
            )
            sync_cycle = int(LIVE_RISK_LEARNING_STATUS.get("cycles_completed") or 0) + 1
            token = os.getenv("SAMER_INTERNAL_API_TOKEN", "")
            if not internal_token_is_configured(token):
                error = "internal_api_token_unavailable"
                LIVE_RISK_LEARNING_STATUS["last_cycle_error"] = error
                logger.warning("LIVE_RISK_AND_OUTCOME_SYNC_UNAVAILABLE reason=%s", error)
                print("LIVE_RISK_AND_OUTCOME_SYNC_UNAVAILABLE reason=%s" % error, flush=True)
            else:
                try:
                    print("LIVE_RISK_EQUITY_READ_START", flush=True)
                    portfolio_report = await asyncio.wait_for(
                        read_live_portfolio_analytics(
                            Response(), authorization=f"Bearer {token}"
                        ),
                        timeout=35.0,
                    )
                    equity = verified_equity_from_analytics(portfolio_report)
                    risk_snapshot = evaluate_and_record_adaptive_risk(
                        equity=equity, existing_open_risk="0",
                        candidate_risk_per_unit="1",
                    )
                    equity_checked_at = datetime.now(timezone.utc).isoformat()
                    LIVE_RISK_LEARNING_STATUS["last_equity_snapshot_at"] = equity_checked_at
                    logger.info(
                        "LIVE_ADAPTIVE_RISK_EQUITY_SNAPSHOT status=verified daily_drawdown_pct=%s peak_drawdown_pct=%s reason=%s",
                        format(risk_snapshot.daily_drawdown_pct, "f"),
                        format(risk_snapshot.peak_drawdown_pct, "f"),
                        risk_snapshot.reason,
                    )
                    print(
                        "LIVE_RISK_EQUITY_READ_OK daily_drawdown_pct=%s peak_drawdown_pct=%s" % (
                            format(risk_snapshot.daily_drawdown_pct, "f"),
                            format(risk_snapshot.peak_drawdown_pct, "f"),
                        ),
                        flush=True,
                    )
                except Exception as risk_snapshot_exc:
                    error = type(risk_snapshot_exc).__name__
                    LIVE_RISK_LEARNING_STATUS["last_cycle_error"] = "equity_snapshot:" + error
                    logger.warning(
                        "LIVE_ADAPTIVE_RISK_EQUITY_SNAPSHOT_UNAVAILABLE error=%s", error,
                    )
                    print("LIVE_RISK_EQUITY_READ_FAILED error=%s" % error, flush=True)
                try:
                    print(f"LIVE_STRATEGY_OUTCOME_SYNC_START history_days={sync_days} cycle={sync_cycle}", flush=True)
                    report = await asyncio.wait_for(
                        read_live_toobit_reports(
                            Response(), days=sync_days, limit=500,
                            authorization=f"Bearer {token}",
                        ),
                        timeout=LIVE_OUTCOME_SYNC_TIMEOUT_SECONDS,
                    )
                    outcome_checked_at = datetime.now(timezone.utc).isoformat()
                    # The Toobit history endpoint is account-wide. Only the
                    # adapter's exact pre-entry snapshot + symbol/side/time
                    # attribution may enter the strategy journal; never infer
                    # bot ownership from symbol or PnL alone.
                    journal_summary = strategy_performance_summary()
                    attribution = _strategy_attribution_health(journal_summary)
                    counts = {
                        "positions": report.get("returned_history_positions"),
                        "closed": report.get("returned_closed_positions"),
                        "partial": report.get("returned_partial_close_positions"),
                        "fills": report.get("user_trade_fill_count"),
                        "persistence_complete": report.get("persistence_complete"),
                        "strategy_attribution": attribution,
                    }
                    LIVE_RISK_LEARNING_STATUS["last_outcome_sync_at"] = outcome_checked_at
                    LIVE_RISK_LEARNING_STATUS["last_outcome_counts"] = counts
                    logger.info(
                        "LIVE_STRATEGY_OUTCOME_SYNC positions=%s closed=%s partial=%s fills=%s persistence_complete=%s strategy_attributed_closed=%s strategy_groups=%s",
                        counts["positions"], counts["closed"], counts["partial"],
                        counts["fills"], counts["persistence_complete"],
                        attribution["closed_trades"], attribution["groups"],
                    )
                    print(
                        "LIVE_STRATEGY_OUTCOME_SYNC_COMPLETE positions=%s closed=%s partial=%s fills=%s persistence_complete=%s strategy_attributed_closed=%s strategy_groups=%s" % (
                            counts["positions"], counts["closed"], counts["partial"],
                            counts["fills"], counts["persistence_complete"],
                            attribution["closed_trades"], attribution["groups"],
                        ),
                        flush=True,
                    )
                    quality = {
                        "history_days": sync_days,
                        "funding_complete": report.get("funding_fetch_complete"),
                        "funding_flows": report.get("funding_flow_count"),
                        "funding_full_lifecycle": report.get("funding_covers_full_lifecycle"),
                        "funding_error_count": len(report.get("funding_fetch_errors") or []),
                        "funding_error_categories": _safe_toobit_error_categories(
                            report.get("funding_fetch_errors")
                        ),
                        "user_trade_fetch_complete": report.get("user_trade_fill_fetch_complete"),
                        "user_trade_data_complete": report.get("user_trade_fill_data_complete"),
                        "user_trade_fee_complete": report.get("user_trade_fill_fee_data_complete"),
                        "user_trade_full_lifecycle": report.get("user_trade_fills_cover_full_lifecycle"),
                        "user_trade_error_count": len(report.get("user_trade_fill_fetch_errors") or []),
                        "user_trade_error_categories": _safe_toobit_error_categories(
                            report.get("user_trade_fill_fetch_errors")
                        ),
                        "reported_fee_data_complete": report.get("fee_data_complete"),
                        "fee_missing_rows": report.get("fee_missing_rows"),
                        "gross_pnl_complete": report.get("gross_pnl_complete"),
                        "persistence_complete": report.get("persistence_complete"),
                    }
                    print(
                        "LIVE_TOOBIT_HISTORY_QUALITY "
                        + " ".join(f"{key}={value}" for key, value in quality.items()),
                        flush=True,
                    )
                except Exception as outcome_sync_exc:
                    error = type(outcome_sync_exc).__name__
                    if isinstance(outcome_sync_exc, HTTPException):
                        status_code = int(outcome_sync_exc.status_code)
                        detail_code = _safe_toobit_history_http_detail(outcome_sync_exc.detail)
                        LIVE_RISK_LEARNING_STATUS["last_cycle_error"] = (
                            f"outcome_sync:HTTPException:{status_code}:{detail_code}"
                        )
                        logger.warning(
                            "LIVE_STRATEGY_OUTCOME_SYNC_UNAVAILABLE error=HTTPException "
                            "status_code=%s detail_code=%s",
                            status_code, detail_code,
                        )
                        print(
                            "LIVE_STRATEGY_OUTCOME_SYNC_FAILED error=HTTPException "
                            "status_code=%s detail_code=%s" % (status_code, detail_code),
                            flush=True,
                        )
                    else:
                        LIVE_RISK_LEARNING_STATUS["last_cycle_error"] = "outcome_sync:" + error
                        logger.warning("LIVE_STRATEGY_OUTCOME_SYNC_UNAVAILABLE error=%s", error)
                        print("LIVE_STRATEGY_OUTCOME_SYNC_FAILED error=%s" % error, flush=True)
            LIVE_RISK_LEARNING_STATUS["cycle_in_progress"] = False
            LIVE_RISK_LEARNING_STATUS["last_cycle_completed_at"] = datetime.now(timezone.utc).isoformat()
            LIVE_RISK_LEARNING_STATUS["cycles_completed"] = int(
                LIVE_RISK_LEARNING_STATUS.get("cycles_completed") or 0
            ) + 1
            print(
                "LIVE_RISK_LEARNING_CYCLE_COMPLETE cycles_completed=%s error=%s" % (
                    LIVE_RISK_LEARNING_STATUS["cycles_completed"],
                    LIVE_RISK_LEARNING_STATUS["last_cycle_error"] or "NONE",
                ),
                flush=True,
            )
        await asyncio.sleep(300)


async def paper_worker():
    if _live_strategy_execution_enabled():
        # The first live scan waits for a complete news-source attempt. If that
        # attempt times out or providers are unavailable, the normal news gate
        # still rejects entries rather than treating startup as clean news.
        await wait_for_initial_intelligence_refresh(INTELLIGENCE_INITIAL_REFRESH_DONE)
    while True:
        try:
            await paper_scan_once()
        except Exception as exc:
            PAPER["last_error"] = type(exc).__name__
            logger.exception("Paper scan failed: %s", type(exc).__name__)
        if os.getenv("SAMER_TOOBIT_ADAPTIVE_PROFIT_PROTECTION_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}:
            print("ADAPTIVE_PROFIT_PROTECTION_CYCLE_START", flush=True)
            try:
                api_key = os.getenv("TOOBIT_LIVE_API_KEY", "")
                api_secret = os.getenv("TOOBIT_LIVE_API_SECRET", "")
                if not api_key or not api_secret:
                    raise RuntimeError("toobit_credentials_unavailable")
                adaptive_result = await run_adaptive_profit_protection_cycle(
                    audit_reader=lambda: toobit_adaptive_position_audit_readonly(
                        authorization=f"Bearer {os.getenv('SAMER_INTERNAL_API_TOKEN', '')}"
                    ),
                    positions_reader=get_live_open_positions_readonly,
                    protection_reader=lambda: audit_live_position_protection(
                        authorization=f"Bearer {os.getenv('SAMER_INTERNAL_API_TOKEN', '')}"
                    ),
                    contract_filters_reader=_contract_filters,
                    client_factory=lambda: ToobitV2OrderClient(
                        api_key, api_secret, mutations_enabled=True
                    ),
                    submit_lock=_SUBMIT_LOCK,
                    begin_intent=lambda key, detail: _begin_protection_intent(key),
                    finish_intent=_finish_protection_intent,
                )
                print(
                    "ADAPTIVE_PROFIT_PROTECTION "
                    f"candidates={adaptive_result.get('candidates')} "
                    f"verified={adaptive_result.get('verified')} "
                    f"skipped={adaptive_result.get('skipped')} "
                    f"skip_reasons={adaptive_result.get('skip_reasons')}",
                    flush=True,
                )
            except Exception as exc:
                print(
                    f"ADAPTIVE_PROFIT_PROTECTION_FAILED error={type(exc).__name__}",
                    flush=True,
                )
        staged_profit_enabled = os.getenv(
            "SAMER_TOOBIT_STAGED_PROFIT_TAKING_ENABLED", "false"
        ).strip().lower() in {"1", "true", "yes", "on"}
        staged_profit_armed = os.getenv(
            "SAMER_TOOBIT_STAGED_PROFIT_TAKING_ARMED", "false"
        ).strip().lower() in {"1", "true", "yes", "on"}
        staged_db_path = os.getenv("SAMER_SQLITE_PATH", "/data/samer.db")
        staged_ledger = SQLiteStagedProfitLedger(staged_db_path)
        staged_pending = staged_ledger.list_pending(limit=1)
        if should_run_staged_profit_executor(
            enabled=staged_profit_enabled,
            armed=staged_profit_armed,
            pending_intent=bool(staged_pending),
        ):
            print("STAGED_NET_PROFIT_TAKING_CYCLE_START", flush=True)
            try:
                api_key = os.getenv("TOOBIT_LIVE_API_KEY", "")
                api_secret = os.getenv("TOOBIT_LIVE_API_SECRET", "")
                if not api_key or not api_secret:
                    raise RuntimeError("toobit_credentials_unavailable")
                token = os.getenv("SAMER_INTERNAL_API_TOKEN", "")
                if not token:
                    raise RuntimeError("internal_api_token_unavailable")
                staged_result = await run_staged_profit_taking_cycle(
                    audit_reader=lambda: read_staged_profit_lifecycle_audit(
                        Response(), authorization=f"Bearer {token}"
                    ),
                    client_factory=lambda: ToobitV2OrderClient(
                        api_key, api_secret, mutations_enabled=True
                    ),
                    ledger=staged_ledger,
                    submit_lock=_SUBMIT_LOCK,
                    protection_metadata_writer=persist_staged_protection_metadata,
                    submission_allowed=lambda: (
                        staged_profit_enabled
                        and staged_profit_armed
                        and _live_strategy_execution_enabled()
                        and not live_execution_must_be_blocked()
                    ),
                )
                print(
                    "STAGED_NET_PROFIT_TAKING "
                    f"candidates={staged_result.get('candidates')} "
                    f"verified={staged_result.get('verified')} "
                    f"partial_fills={staged_result.get('partial_fills')} "
                    f"pending_protection={staged_result.get('pending_protection')} "
                    f"ambiguous={staged_result.get('ambiguous')}",
                    flush=True,
                )
            except Exception as exc:
                print(
                    f"STAGED_NET_PROFIT_TAKING_FAILED error={type(exc).__name__}",
                    flush=True,
                )
        else:
            # Keep lifecycle discovery running even while live staged execution
            # is disabled. This path is strictly read-only and never creates,
            # cancels, or amends exchange orders.
            print(
                "STAGED_PROFIT_READ_ONLY_AUDIT_START "
                f"enabled={staged_profit_enabled} armed={staged_profit_armed}",
                flush=True,
            )
            try:
                token = os.getenv("SAMER_INTERNAL_API_TOKEN", "")
                if not token:
                    raise RuntimeError("internal_api_token_unavailable")
                audit = await read_staged_profit_lifecycle_audit(
                    Response(), authorization=f"Bearer {token}"
                )
                print(
                    "STAGED_PROFIT_READ_ONLY_AUDIT "
                    f"positions_seen={audit.get('positions_seen')} "
                    f"mapped_positions={audit.get('mapped_positions')} "
                    f"unresolved_positions={audit.get('unresolved_positions')} "
                    "live_order_submission=False positions_closed=False",
                    flush=True,
                )
            except Exception as exc:
                print(
                    f"STAGED_PROFIT_READ_ONLY_AUDIT_FAILED error={type(exc).__name__}",
                    flush=True,
                )
        if _live_strategy_execution_enabled():
            try:
                protection_stats = await reconcile_live_protection_growth_once(limit=50)
                if protection_stats["growth_detected"]:
                    logger.info(
                        "Automatic TP/SL growth reconciliation scanned=%s growth=%s verified=%s attention=%s",
                        protection_stats["scanned"], protection_stats["growth_detected"],
                        protection_stats["verified"], protection_stats["attention"],
                    )
            except Exception as exc:
                logger.warning(
                    "Automatic TP/SL growth worker unavailable error=%s",
                    type(exc).__name__,
                )
        await asyncio.sleep(60)

async def market_candle_history_background_worker():
    """Read-only 15m benchmark candle collector; never touches exchange orders."""
    symbols_raw = os.getenv(
        "SAMER_BACKTEST_HISTORY_SYMBOLS",
        "BTC-SWAP-USDT,ETH-SWAP-USDT,SOL-SWAP-USDT,XRP-SWAP-USDT",
    )
    symbols = []
    for value in symbols_raw.split(","):
        symbol = value.strip().upper()
        if re.fullmatch(r"[A-Z0-9]{2,20}-SWAP-USDT", symbol) and symbol not in symbols:
            symbols.append(symbol)
    if not symbols:
        symbols = ["BTC-SWAP-USDT", "ETH-SWAP-USDT", "SOL-SWAP-USDT", "XRP-SWAP-USDT"]
    MARKET_HISTORY_HEALTH.update({
        "worker_started_at": datetime.now(timezone.utc).isoformat(),
        "symbols": list(symbols),
        "last_error": None,
    })
    print(
        "MARKET_CANDLE_HISTORY_WORKER_STARTED "
        f"symbols={len(symbols)} interval=15m retention_days=90 read_only=True",
        flush=True,
    )
    while True:
        async def sync_symbol(symbol: str):
            existing = await asyncio.to_thread(market_candle_history_count, symbol, "15m")
            fetch_limit = 8640 if symbol not in MARKET_HISTORY_BACKFILL_ATTEMPTED else 80
            candles = await asyncio.wait_for(
                fetch_closed_futures_mark_price_candles(symbol, "15m", limit=fetch_limit),
                timeout=45.0,
            )
            if not isinstance(candles, list) or len(candles) < 80:
                raise RuntimeError("insufficient_closed_mark_price_candles")
            quality = candle_sequence_quality(
                candles, 900_000, int(datetime.now(timezone.utc).timestamp() * 1000)
            )
            if quality.get("status") != "ok":
                raise RuntimeError(
                    "market_history_candle_quality_not_ok:"
                    f"gaps={quality.get('gap_count')} "
                    f"misaligned={quality.get('misaligned_candle_count')} "
                    f"stale={quality.get('stale')} "
                    f"candles={quality.get('candles')}"
                )
            persisted = await asyncio.to_thread(
                persist_market_candles, symbol, "15m", candles
            )
            # The requested full 90-day window is 8,640 15-minute candles.
            # A typo here previously prevented successful backfills from being
            # marked complete, causing repeated full-history exchange paging.
            mark_market_history_backfill_attempted(
                symbol, fetch_limit, MARKET_HISTORY_BACKFILL_ATTEMPTED
            )
            return {
                "upserted": persisted["upserted"],
                "stored_candles": persisted["stored_candles"],
                "fetch_limit": fetch_limit,
            }

        results = await asyncio.gather(
            *(sync_symbol(symbol) for symbol in symbols),
            return_exceptions=True,
        )
        counts = {}
        errors = []
        for symbol, result in zip(symbols, results):
            if isinstance(result, Exception):
                reason = str(result).strip().replace("\\n", " ")[:160]
                errors.append(f"{symbol}:{type(result).__name__}:{reason}")
                counts[symbol] = {
                    "error": type(result).__name__,
                    "reason": reason,
                }
                continue
            counts[symbol] = result
        MARKET_HISTORY_HEALTH["last_sync_at"] = datetime.now(timezone.utc).isoformat()
        MARKET_HISTORY_HEALTH["last_counts"] = counts
        MARKET_HISTORY_HEALTH["last_error"] = ";".join(errors) if errors else None
        MARKET_HISTORY_HEALTH["cycles_completed"] = int(
            MARKET_HISTORY_HEALTH.get("cycles_completed") or 0
        ) + 1
        print(
            "MARKET_CANDLE_HISTORY_SYNC_COMPLETE "
            f"symbols={len(symbols)} succeeded={len(symbols) - len(errors)} "
            f"failed={len(errors)} read_only=True",
            flush=True,
        )
        if errors:
            print(
                "MARKET_CANDLE_HISTORY_SYNC_PARTIAL "
                f"errors={'|'.join(errors[:4])}",
                flush=True,
            )
        await asyncio.sleep(900)


@app.on_event("startup")
async def start_paper_worker():
    global PAPER_TASK, LIVE_RISK_LEARNING_TASK, LIVE_15M_POSITION_MONITOR_TASK, MARKET_HISTORY_TASK
    adaptive_profit_protection_enabled = os.getenv(
        "SAMER_TOOBIT_ADAPTIVE_PROFIT_PROTECTION_ENABLED", "false"
    ).strip().lower() in {"1", "true", "yes", "on"}
    print(
        f"ADAPTIVE_PROFIT_PROTECTION_FLAG enabled={adaptive_profit_protection_enabled}",
        flush=True,
    )
    staged_profit_taking_enabled = os.getenv(
        "SAMER_TOOBIT_STAGED_PROFIT_TAKING_ENABLED", "false"
    ).strip().lower() in {"1", "true", "yes", "on"}
    staged_profit_taking_armed = os.getenv(
        "SAMER_TOOBIT_STAGED_PROFIT_TAKING_ARMED", "false"
    ).strip().lower() in {"1", "true", "yes", "on"}
    print(
        f"STAGED_NET_PROFIT_TAKING_FLAG enabled={staged_profit_taking_enabled} "
        f"armed={staged_profit_taking_armed}",
        flush=True,
    )
    if _live_strategy_execution_enabled():
        # Production live-only mode: never restore or resume virtual positions.
        # Restore only public OI observations from their isolated SQLite table.
        PAPER.update({
            "enabled": False, "positions": {}, "trades": [], "events": [],
            "balance": 0.0, "equity": 0.0, "initial_balance": 0.0,
            "day_start": 0.0, "locked": False,
        })
        PAPER["state_restored"] = False
        PAPER["storage_backend"] = "LIVE_ONLY_NO_PAPER_LEDGER"
        PAPER["oi_history_persistence_ready"] = False
        try:
            if not persistence.sqlite_enabled():
                raise RuntimeError("persistent_sqlite_storage_not_configured")
            PAPER["oi_history"] = persistence.load_oi_history()
            PAPER["oi_history_persistence_ready"] = True
            print(
                "OI_HISTORY_RESTORED "
                f"symbols={len(PAPER['oi_history'])} "
                f"samples={sum(len(items) for items in PAPER['oi_history'].values())}",
                flush=True,
            )
        except Exception as exc:
            PAPER["oi_history"] = {}
            print(f"OI_HISTORY_RESTORE_FAILED error={type(exc).__name__}", flush=True)
        logger.info("LIVE_ONLY mode: paper ledger restore and simulated trading are disabled")
    else:
        await paper_restore()
    if PAPER_TASK is None or PAPER_TASK.done():
        PAPER_TASK = asyncio.create_task(paper_worker())
    if LIVE_RISK_LEARNING_TASK is None or LIVE_RISK_LEARNING_TASK.done():
        LIVE_RISK_LEARNING_TASK = asyncio.create_task(live_risk_learning_background_worker())
        print(
            "LIVE_RISK_LEARNING_TASK_SCHEDULED "
            f"task_running={not LIVE_RISK_LEARNING_TASK.done()}",
            flush=True,
        )
    if LIVE_15M_POSITION_MONITOR_TASK is None or LIVE_15M_POSITION_MONITOR_TASK.done():
        LIVE_15M_POSITION_MONITOR_TASK = asyncio.create_task(
            live_15m_position_monitor_background_worker()
        )
    if MARKET_HISTORY_TASK is None or MARKET_HISTORY_TASK.done():
        MARKET_HISTORY_TASK = asyncio.create_task(market_candle_history_background_worker())
        print(
            "MARKET_CANDLE_HISTORY_TASK_SCHEDULED "
            f"task_running={not MARKET_HISTORY_TASK.done()}",
            flush=True,
        )

@app.on_event("shutdown")
async def stop_paper_worker():
    global PAPER_TASK, LIVE_RISK_LEARNING_TASK, LIVE_15M_POSITION_MONITOR_TASK, MARKET_HISTORY_TASK
    if PAPER_TASK:
        PAPER_TASK.cancel()
        try:await PAPER_TASK
        except asyncio.CancelledError:pass
        PAPER_TASK=None
    if LIVE_RISK_LEARNING_TASK:
        LIVE_RISK_LEARNING_TASK.cancel()
        try:
            await LIVE_RISK_LEARNING_TASK
        except asyncio.CancelledError:
            pass
        LIVE_RISK_LEARNING_TASK = None
    if LIVE_15M_POSITION_MONITOR_TASK:
        LIVE_15M_POSITION_MONITOR_TASK.cancel()
        try:
            await LIVE_15M_POSITION_MONITOR_TASK
        except asyncio.CancelledError:
            pass
        LIVE_15M_POSITION_MONITOR_TASK = None
    if MARKET_HISTORY_TASK:
        MARKET_HISTORY_TASK.cancel()
        try:
            await MARKET_HISTORY_TASK
        except asyncio.CancelledError:
            pass
        MARKET_HISTORY_TASK = None
    # LIVE_ONLY has a separate durable OI table; never write a paper ledger
    # snapshot on shutdown or overwrite an older paper-state record.
    if not _live_strategy_execution_enabled():
        paper_persist()

def _require_internal_admin(authorization: str | None) -> None:
    configured = os.getenv("SAMER_INTERNAL_API_TOKEN", "")
    if not valid_internal_bearer(configured, authorization):
        raise HTTPException(status_code=401, detail="Unauthorized")

@app.get("/api/private/strategy-performance")
async def private_strategy_performance(authorization: str | None = Header(default=None)):
    """Authenticated, aggregate strategy outcomes; no credentials or account secrets."""
    _require_internal_admin(authorization)
    try:
        return strategy_performance_summary()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"strategy_journal_unavailable:{type(exc).__name__}") from None


@app.get("/api/private/storage/paper-state-check")
async def private_paper_state_storage_check(authorization: str | None = Header(default=None)):
    """Report SQLite paper-ledger presence and runtime restore source without exposing ledger contents."""
    _require_internal_admin(authorization)
    persisted = persistence.inspect_paper_state_storage()
    live_mode = _live_strategy_execution_enabled()
    return {
        "mode": "LIVE_ONLY" if live_mode else "PAPER_ONLY",
        "live_trading_enabled": False,
        "runtime_restore_source": "LIVE_ONLY_NO_PAPER_LEDGER" if live_mode else PAPER.get("storage_backend", "UNKNOWN"),
        "runtime_snapshot_restored": False if live_mode else bool(PAPER.get("state_restored", False)),
        "sqlite": persisted,
    }


@app.post("/api/private/storage/volume-check")
async def private_storage_volume_check(authorization: str | None = Header(default=None)):
    """Run an isolated SQLite write/read/delete probe beside the configured database."""
    _require_internal_admin(authorization)
    result = persistence.verify_volume_round_trip()
    if not result["configured"] or not result["round_trip"] or not result["cleaned"]:
        raise HTTPException(status_code=503, detail="persistent_volume_check_failed")
    return result


@app.post("/api/private/storage/restart-marker")
async def private_storage_restart_marker(
    authorization: str | None = Header(default=None),
    action: str = Query(..., pattern="^(create|verify|cleanup)$"),
    marker_id: str | None = Query(default=None, pattern="^[a-f0-9]{32}$"),
):
    """Manage one fixed, authenticated marker file for a controlled volume restart test."""
    _require_internal_admin(authorization)
    if action == "create":
        if marker_id is not None:
            raise HTTPException(status_code=400, detail="marker_id_not_allowed_for_create")
        try:
            return {"status": "created", "marker_id": persistence.create_volume_restart_marker()}
        except FileExistsError as exc:
            raise HTTPException(status_code=409, detail="volume_restart_marker_already_exists") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail="persistent_storage_not_configured") from exc
        except OSError as exc:
            raise HTTPException(status_code=503, detail="volume_restart_marker_write_failed") from exc
    if action == "verify":
        if not persistence.verify_volume_restart_marker(marker_id):
            raise HTTPException(status_code=409, detail="volume_restart_marker_not_found")
        return {"status": "verified", "persisted": True}
    if not persistence.cleanup_volume_restart_marker(marker_id):
        raise HTTPException(status_code=409, detail="volume_restart_marker_cleanup_failed")
    return {"status": "cleaned", "cleaned": True}


@app.post("/api/private/live/kill-switch/start")
async def live_kill_switch_start(
    authorization: str | None = Header(default=None),
    reason: str = Query(default="OPERATOR_ARMED", max_length=120),
):
    _require_internal_admin(authorization)
    # The operator must be able to release a previously stopped kill switch
    # after explicit opt-in; full readiness is checked by the strategy loop
    # before it can leave Paper mode.
    if not live_trading_environment_enabled() or not live_release_gates_satisfied():
        raise HTTPException(status_code=409, detail="live_trading_environment_disabled")
    try:
        return {"status": "armed", **DurableLiveKillSwitch().start(reason)}
    except KillSwitchUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/api/private/live/kill-switch")
async def live_kill_switch_status(authorization: str | None = Header(default=None)):
    _require_internal_admin(authorization)
    try:
        return {"status": "ok", **DurableLiveKillSwitch().status()}
    except KillSwitchUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/api/private/live/kill-switch/stop")
async def live_kill_switch_stop(
    authorization: str | None = Header(default=None),
    reason: str = Query(default="MANUAL_EMERGENCY_STOP", max_length=120),
):
    _require_internal_admin(authorization)
    try:
        return {"status": "stopped", **DurableLiveKillSwitch().stop(reason)}
    except KillSwitchUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def live_trading_readiness_report():
    """Report concrete execution gates; never infer live readiness from route presence."""
    try:
        kill_switch_state = DurableLiveKillSwitch().status()
        kill_switch_available = True
        kill_switch_stopped = bool(kill_switch_state["stopped"])
    except KillSwitchUnavailable:
        kill_switch_available = False
        kill_switch_stopped = True

    checks = {
        "live_exchange_api_key_present": bool(os.getenv("TOOBIT_LIVE_API_KEY", "").strip()),
        "live_exchange_api_secret_present": bool(os.getenv("TOOBIT_LIVE_API_SECRET", "").strip()),
        "internal_api_token_present": internal_token_is_configured(os.getenv("SAMER_INTERNAL_API_TOKEN", "")),
        "persistent_order_storage_configured": persistence.sqlite_enabled(),
        "live_order_router_registered": any(
            route.path == "/api/private/toobit/order" and "POST" in (route.methods or set())
            for route in app.routes
        ),
        "live_order_reconciliation_registered": any(
            route.path == "/api/private/toobit/order/{client_order_id}" and "GET" in (route.methods or set())
            for route in app.routes
        ),
        "live_signal_account_sizing_wired": callable(prepare_live_signal),
        "live_strategy_loop_wired": callable(submit_toobit_live_order),
        "live_trading_environment_enabled": live_trading_environment_enabled(),
        "kill_switch_storage_available": kill_switch_available,
        "kill_switch_stopped": kill_switch_stopped,
        "live_submission_implemented": bool(LIVE_SUBMISSION_IMPLEMENTED),
        "live_risk_controls_enforced": bool(LIVE_RISK_CONTROLS_ENFORCED),
    }
    blockers = []
    for key in ("live_exchange_api_key_present", "live_exchange_api_secret_present",
                "internal_api_token_present", "persistent_order_storage_configured",
                "live_order_router_registered", "live_order_reconciliation_registered",
                "live_signal_account_sizing_wired", "live_strategy_loop_wired",
                "live_trading_environment_enabled", "kill_switch_storage_available",
                "live_submission_implemented", "live_risk_controls_enforced"):
        if not checks[key]:
            blockers.append({"code": key.upper(), "message": "پیش‌نیاز فنی این بخش هنوز برقرار نیست."})
    if not checks["live_exchange_api_key_present"] or not checks["live_exchange_api_secret_present"]:
        blockers.append({
            "code": "LIVE_TRADE_API_CREDENTIALS_REQUIRED",
            "message": "کلید مستقل توبیت با مجوز معامله برای اجرای زنده تنظیم نشده است؛ کلید فقط‌خواندنی برای سفارش‌گذاری کافی نیست."
        })
    if not checks["live_submission_implemented"]:
        blockers.append({
            "code": "LIVE_ORDER_SUBMISSION_NOT_ENABLED",
            "message": "ارسال سفارش زنده هنوز فعال نشده است."
        })
    if checks["kill_switch_stopped"]:
        blockers.append({
            "code": "LIVE_KILL_SWITCH_STOPPED",
            "message": "کلید توقف اضطراری فعال است؛ اجرای زنده متوقف می‌ماند."
        })
    ready = not blockers
    return {
        "status": "READY" if ready else "BLOCKED",
        "mode": "TOOBIT_V2_EXECUTION_PREFLIGHT",
        "ready_for_live_trading": ready,
        "live_trading_enabled": ready,
        "live_orders_supported": checks["live_order_router_registered"],
        "exchange": "TOOBIT",
        "market": "USDT_M_FUTURES",
        "checks": checks,
        "blockers": blockers,
        "secrets_returned": False,
        "testnet_available": False,
        "note": "Toobit محیط تست‌نت خارجی اختصاصی ارائه نمی‌کند؛ آمادگی بر اساس پیاده‌سازی واقعی مسیر سفارش و کنترل‌های عملیاتی سنجیده می‌شود. این گزارش هیچ سفارش واقعی ارسال نمی‌کند."
    }

@app.get("/api/live/readiness")
async def live_trading_readiness():
    return live_trading_readiness_report()


@app.get("/api/push/config")
async def push_config():
    enabled = persistence.push_is_configured()
    return {
        "enabled": enabled,
        "public_key": os.getenv("VAPID_PUBLIC_KEY", "").strip() if enabled else None,
        "requires_home_screen_install_on_ios": True,
        "reason": None if enabled else "برای اعلان پوش، دیتابیس SQLite روی Volume و کلیدهای VAPID لازم است.",
    }


@app.put("/api/push/subscriptions")
async def push_subscribe(subscription: dict[str, Any]):
    if not persistence.push_is_configured():
        raise HTTPException(status_code=503, detail="Web push is not configured; persistent storage and VAPID keys are required.")
    try:
        count = persistence.save_push_subscription(subscription)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"saved": True, "subscription_count": count}


@app.delete("/api/push/subscriptions")
async def push_unsubscribe(payload: dict[str, Any]):
    endpoint = payload.get("endpoint")
    if not isinstance(endpoint, str) or not endpoint.startswith("https://") or len(endpoint) > 2048:
        raise HTTPException(status_code=422, detail="invalid_push_endpoint")
    return {"removed": persistence.delete_push_subscription(endpoint)}


@app.get("/api/paper/status")
async def paper_status():
    live_mode_enabled = _live_strategy_execution_enabled()
    if not live_mode_enabled:
        paper_equity()
    last_scan = PAPER.get("last_scan")
    try:
        scan_age = max(0, int((datetime.now(timezone.utc) - datetime.fromisoformat(last_scan)).total_seconds())) if last_scan else None
    except (TypeError, ValueError):
        scan_age = None
    worker_running = PAPER_TASK is not None and not PAPER_TASK.done()
    open_risk_amount = 0.0 if live_mode_enabled else round(sum(float(p.get("risk_amount",0)) for p in PAPER["positions"].values()), 4)
    portfolio_risk_cap_amount = 0.0 if live_mode_enabled else round(PAPER["equity"] * PAPER_MAX_PORTFOLIO_RISK_PCT / 100, 4)
    portfolio_risk_over_cap = False if live_mode_enabled else open_risk_amount > portfolio_risk_cap_amount
    live_ready = bool(live_trading_readiness_report()["ready_for_live_trading"]) if live_mode_enabled else False
    return {"mode":"LIVE_ONLY" if live_mode_enabled else "AUTOMATED_PAPER_ONLY","enabled":PAPER["enabled"],"live_trading_enabled":bool(live_mode_enabled and live_ready),"live_execution_mode_enabled":live_mode_enabled,
            "live_15m_position_monitor":PAPER.get("live_15m_position_monitor") if live_mode_enabled else None,
            "balance":None if live_mode_enabled else PAPER["balance"],"equity":None if live_mode_enabled else PAPER["equity"],"initial_balance":None if live_mode_enabled else PAPER["initial_balance"],
            "open_positions":0 if live_mode_enabled else len(PAPER["positions"]),"closed_trades":0 if live_mode_enabled else len(PAPER["trades"]),"paper_trading_enabled":not live_mode_enabled,
            "scanned_last_cycle":PAPER["scanned"],"scan_skipped_insufficient_history":PAPER.get("scan_skipped",0),"last_scan":last_scan,"last_scan_age_seconds":scan_age,
            "worker_running":worker_running,"worker_stale":scan_age is None or scan_age > 180,
            "scan_quality":PAPER.get("scan_quality","unknown"),"scan_errors":PAPER.get("scan_errors",[]),
            "universe_count":PAPER.get("universe_count",0),"scan_cursor":PAPER.get("scan_cursor",0),"scan_after_symbol":PAPER.get("scan_after_symbol",""),
            "rotation_batch_size":PAPER_SCAN_LIMIT,"rotation_estimated_minutes":math.ceil(PAPER.get("universe_count",0)/PAPER_SCAN_LIMIT) if PAPER.get("universe_count",0) else None,"oi_scan_batch_size":OI_SCAN_LIMIT,"oi_history_refresh_rotation_estimated_minutes":paper_oi_refresh_rotation_minutes(PAPER.get("universe_count",0),PAPER.get("oi_scan_samples_last_cycle",0)),"oi_scan_samples_last_cycle":PAPER.get("oi_scan_samples_last_cycle",0),"oi_scan_unavailable_last_cycle":PAPER.get("oi_scan_unavailable_last_cycle",0),"oi_scan_unavailable_symbols_last_cycle":PAPER.get("oi_scan_unavailable_symbols_last_cycle",[]),"oi_history_persistence_ready":bool(PAPER.get("oi_history_persistence_ready",False)),"signals_considered":PAPER.get("signals_considered",0),"signals_rejected":PAPER.get("signals_rejected",0),"confirmation_errors":PAPER.get("confirmation_errors",0),"news_blocked":PAPER.get("news_blocked",0),"flow_confirmed":PAPER.get("flow_confirmed",0),"funding_settlements":PAPER.get("funding_settlements",0),"funding_pnl":PAPER.get("funding_pnl",0.0),"oi_history_symbols":len(PAPER.get("oi_history",{})),"oi_history_samples":sum(len(v) for v in PAPER.get("oi_history",{}).values()),
            "simulated_slippage_bps":PAPER_SLIPPAGE_BPS,"last_error":PAPER["last_error"],"risk_per_trade_pct":PAPER_RISK_PCT,
            "daily_loss_limit_pct":PAPER_DAILY_LOSS_PCT,"portfolio_open_risk_cap_pct":PAPER_MAX_PORTFOLIO_RISK_PCT,"open_risk_amount":open_risk_amount,"portfolio_open_risk_cap_amount":portfolio_risk_cap_amount,"portfolio_risk_over_cap":portfolio_risk_over_cap,"new_entries_blocked_by_portfolio_risk":portfolio_risk_over_cap,"daily_locked":PAPER["locked"],
            "max_leverage":PAPER_MAX_LEVERAGE,
            "state_storage":"LIVE_ONLY_NO_PAPER_LEDGER" if live_mode_enabled else ("SQLITE_PERSISTENT_VOLUME" if PAPER_SQLITE_PATH else (PAPER.get("storage_backend") or ("LOCAL_VOLUME_FILE" if PAPER_STATE_PATH else "GITHUB_ACTIONS_FREE_SNAPSHOT_PENDING"))),
            "snapshot_restored":False if live_mode_enabled else PAPER.get("state_restored",False),
            "state_restore_required":False if live_mode_enabled else not PAPER.get("state_restored",False),
            "warning":"Live-only mode: simulated trading and paper-ledger persistence are disabled." if live_mode_enabled else "Paper only; 2 bps adverse slippage and 5 bps fees per side are modeled. Available historical Funding settlements are applied once to open paper positions; gaps in the public history feed remain possible. Funding is also an entry input; historical order-book execution impact is not modeled. A 1.5% aggregate open-risk cap is active. No live orders."}

@app.get("/api/paper/state")
async def paper_state_export():
    if _live_strategy_execution_enabled():
        raise HTTPException(status_code=409, detail="paper_state_export_disabled_in_live_only_mode")
    if not PAPER.get("state_restored", False):
        raise HTTPException(status_code=503, detail="Refusing to overwrite the last good snapshot because state restoration failed.")
    paper_equity()
    return paper_state_payload()


def paper_performance_metrics():
    trades = sorted(
        [x for x in PAPER.get("trades", []) if isinstance(x, dict) and isinstance(x.get("net_pnl"), (int, float))],
        key=lambda x: x.get("exit_time") or ""
    )
    wins = [float(x["net_pnl"]) for x in trades if float(x["net_pnl"]) > 0]
    losses = [float(x["net_pnl"]) for x in trades if float(x["net_pnl"]) < 0]
    net_pnl = sum(float(x["net_pnl"]) for x in trades)
    gross_wins = sum(wins)
    gross_losses = abs(sum(losses))
    equity = peak = float(PAPER.get("initial_balance", 0.0))
    max_drawdown = 0.0
    for trade in trades:
        equity += float(trade["net_pnl"])
        peak = max(peak, equity)
        if peak > 0:
            max_drawdown = max(max_drawdown, (peak - equity) / peak * 100)
    return {
        "closed_trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round(len(wins) / len(trades) * 100, 2) if trades else 0.0,
        "realized_net_pnl": round(net_pnl, 6),
        "average_net_pnl_per_trade": round(net_pnl / len(trades), 6) if trades else 0.0,
        "profit_factor": round(gross_wins / gross_losses, 4) if gross_losses else None,
        "max_drawdown_pct_closed_trade_path": round(max_drawdown, 4),
        "fees_paid": round(sum(float(x.get("fees", 0.0)) for x in trades), 6),
        "funding_pnl": round(sum(float(x.get("funding_pnl", 0.0)) for x in trades), 6),
        "sample_limit": len(PAPER.get("trades", [])),
        "note": "Metrics use the retained closed-trade history only; max drawdown is closed-trade path, not intratrade drawdown.",
    }


@app.get("/api/paper/metrics")
async def paper_metrics():
    if _live_strategy_execution_enabled():
        return {"mode": "LIVE_ONLY", "paper_trading_enabled": False, "metrics_available": False}
    metrics = paper_performance_metrics()
    return {
        "mode": "PAPER_ONLY",
        **metrics,
        "sample_assessment": assess_paper_sample(metrics["closed_trades"]),
    }


def summarize_symbol_risk(trades, positions, equity):
    """Build read-only per-symbol realized performance and current exposure."""
    grouped = {}
    for trade in trades if isinstance(trades, list) else []:
        if not isinstance(trade, dict):
            continue
        symbol = trade.get("symbol")
        if not isinstance(symbol, str) or not re.fullmatch(r"[A-Za-z0-9_-]{3,80}", symbol):
            continue
        net = finite_report_number(trade.get("net_pnl"), default=float("nan"))
        if not math.isfinite(net):
            continue
        row = grouped.setdefault(symbol, {"closed_trades": 0, "wins": 0, "losses": 0,
            "realized_net_pnl": 0.0, "gross_wins": 0.0, "gross_losses": 0.0,
            "fees_paid": 0.0, "funding_pnl": 0.0})
        row["closed_trades"] += 1
        row["wins"] += int(net > 0)
        row["losses"] += int(net < 0)
        row["realized_net_pnl"] += net
        row["gross_wins"] += max(0.0, net)
        row["gross_losses"] += abs(min(0.0, net))
        row["fees_paid"] += finite_report_number(trade.get("fees", 0.0))
        row["funding_pnl"] += finite_report_number(trade.get("funding_pnl", 0.0))

    open_by_symbol = {}
    for symbol, position in (positions.items() if isinstance(positions, dict) else []):
        if not isinstance(symbol, str) or not isinstance(position, dict):
            continue
        row = open_by_symbol.setdefault(symbol, {"open_positions": 0, "open_risk_amount": 0.0,
            "open_notional": 0.0, "unrealized_pnl": 0.0})
        row["open_positions"] += 1
        row["open_risk_amount"] += max(0.0, finite_report_number(position.get("risk_amount", 0.0)))
        row["open_notional"] += max(0.0, finite_report_number(position.get("notional", 0.0)))
        row["unrealized_pnl"] += finite_report_number(position.get("unrealized_pnl", 0.0))

    symbols = set(grouped) | set(open_by_symbol)
    safe_equity = max(0.0, finite_report_number(equity))
    result = []
    for symbol in symbols:
        row = grouped.get(symbol, {"closed_trades": 0, "wins": 0, "losses": 0,
            "realized_net_pnl": 0.0, "gross_wins": 0.0, "gross_losses": 0.0,
            "fees_paid": 0.0, "funding_pnl": 0.0})
        exposure = open_by_symbol.get(symbol, {"open_positions": 0, "open_risk_amount": 0.0,
            "open_notional": 0.0, "unrealized_pnl": 0.0})
        count = row["closed_trades"]
        risk = exposure["open_risk_amount"]
        result.append({
            "symbol": symbol, "closed_trades": count, "wins": row["wins"], "losses": row["losses"],
            "win_rate_pct": round(row["wins"] / count * 100, 2) if count else 0.0,
            "realized_net_pnl": round(row["realized_net_pnl"], 6),
            "average_net_pnl_per_trade": round(row["realized_net_pnl"] / count, 6) if count else 0.0,
            "profit_factor": round(row["gross_wins"] / row["gross_losses"], 4) if row["gross_losses"] else None,
            "fees_paid": round(row["fees_paid"], 6), "funding_pnl": round(row["funding_pnl"], 6),
            "open_positions": exposure["open_positions"], "open_risk_amount": round(risk, 6),
            "open_risk_pct_equity": round(risk / safe_equity * 100, 4) if safe_equity else None,
            "open_notional": round(exposure["open_notional"], 6),
            "unrealized_pnl": round(exposure["unrealized_pnl"], 6),
        })
    return sorted(result, key=lambda item: (item["open_risk_amount"], abs(item["realized_net_pnl"])), reverse=True)


@app.get("/api/paper/risk-monitor")
async def paper_risk_monitor():
    """Read-only symbol-level exposure and realized-performance monitor."""
    if _live_strategy_execution_enabled():
        raise HTTPException(status_code=409, detail="paper_risk_monitor_disabled_in_live_only_mode")
    paper_equity()
    rows = summarize_symbol_risk(PAPER.get("trades", []), PAPER.get("positions", {}), PAPER.get("equity", 0.0))
    total_open_risk = sum(row["open_risk_amount"] for row in rows)
    cap = max(0.0, finite_report_number(PAPER.get("equity", 0.0))) * PAPER_MAX_PORTFOLIO_RISK_PCT / 100
    return {
        "status": "ok", "mode": "PAPER_ONLY", "live_trading_enabled": False,
        "equity": round(finite_report_number(PAPER.get("equity", 0.0)), 6),
        "portfolio_open_risk_amount": round(total_open_risk, 6),
        "portfolio_open_risk_cap_amount": round(cap, 6),
        "portfolio_risk_over_cap": total_open_risk > cap,
        "new_entries_blocked_by_portfolio_risk": total_open_risk > cap,
        "symbols": rows,
        "warning": "آمار عملکرد فقط معاملات بسته‌شده نگهداری‌شده را پوشش می‌دهد؛ سود/زیان تحقق‌نیافته موقعیت‌های باز جداگانه نمایش داده می‌شود. این پایش فقط آزمایشی است.",
    }


def finite_report_number(value, default=0.0):
    """Return a finite numeric report value; ignore malformed persisted legacy fields."""
    if isinstance(value, bool):
        return float(default)
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return float(default)
    return number if math.isfinite(number) else float(default)


def summarize_paper_period(trades, start, end):
    """Aggregate finite closed-trade results over a UTC half-open interval."""
    selected = []
    by_day = {}
    for trade in trades if isinstance(trades, list) else []:
        if not isinstance(trade, dict):
            continue
        try:
            stamp = datetime.fromisoformat(str(trade.get("exit_time")).replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            stamp = stamp.astimezone(timezone.utc)
        except (TypeError, ValueError):
            continue
        if not start <= stamp < end:
            continue
        raw = trade.get("net_pnl", 0.0)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            continue
        pnl = finite_report_number(raw, default=float("nan"))
        if not math.isfinite(pnl):
            continue
        selected.append((stamp, pnl, finite_report_number(trade.get("fees", 0.0)),
                         finite_report_number(trade.get("funding_pnl", 0.0))))
        key = stamp.date().isoformat()
        day = by_day.setdefault(key, {"closed_trades": 0, "wins": 0, "losses": 0,
            "realized_net_pnl": 0.0, "fees_paid": 0.0, "funding_pnl": 0.0})
        day["closed_trades"] += 1
        day["wins"] += int(pnl > 0)
        day["losses"] += int(pnl < 0)
        day["realized_net_pnl"] += pnl
        day["fees_paid"] += finite_report_number(trade.get("fees", 0.0))
        day["funding_pnl"] += finite_report_number(trade.get("funding_pnl", 0.0))
    values = [item[1] for item in selected]
    wins = sum(value > 0 for value in values)
    losses = sum(value < 0 for value in values)
    fees = sum(item[2] for item in selected)
    funding = sum(item[3] for item in selected)
    count = len(values)
    daily = []
    for key in sorted(by_day):
        item = by_day[key]
        item["realized_net_pnl"] = round(item["realized_net_pnl"], 6)
        item["fees_paid"] = round(item["fees_paid"], 6)
        item["funding_pnl"] = round(item["funding_pnl"], 6)
        item["win_rate_pct"] = round(item["wins"] / item["closed_trades"] * 100, 2)
        daily.append({"date_utc": key, **item})
    return {
        "closed_trades": count, "wins": wins, "losses": losses,
        "win_rate_pct": round(wins / count * 100, 2) if count else 0.0,
        "realized_net_pnl": round(sum(values), 6),
        "fees_paid": round(fees, 6), "funding_pnl": round(funding, 6),
        "average_net_pnl_per_trade": round(sum(values) / count, 6) if count else 0.0,
        "daily_breakdown": daily,
    }


@app.get("/api/paper/weekly-report")
async def paper_weekly_report(report_date: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$")):
    """Read-only rolling seven-day UTC paper performance report."""
    if _live_strategy_execution_enabled():
        raise HTTPException(status_code=409, detail="paper_weekly_report_disabled_in_live_only_mode")
    try:
        end_day = date.fromisoformat(report_date) if report_date else datetime.now(timezone.utc).date()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid report date") from exc
    if end_day > datetime.now(timezone.utc).date():
        raise HTTPException(status_code=400, detail="Future report dates are not available")
    end = datetime.combine(end_day + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
    start = end - timedelta(days=7)
    paper_equity()
    summary = summarize_paper_period(PAPER.get("trades", []), start, end)
    return {
        "status": "ok", "mode": "AUTOMATED_PAPER_ONLY",
        "period": {"start": start.isoformat(), "end_exclusive": end.isoformat(), "days": 7},
        "summary": summary,
        "account": {
            "balance": round(finite_report_number(PAPER.get("balance", 0.0)), 6),
            "equity": round(finite_report_number(PAPER.get("equity", 0.0)), 6),
            "open_positions": len(PAPER.get("positions", {})),
            "daily_loss_locked": bool(PAPER.get("locked", False)),
        },
        "live_trading_enabled": False,
        "warning": "گزارش بر اساس معاملات آزمایشی بسته‌شده و تاریخچه نگهداری‌شده است؛ سود تحقق‌نیافته موقعیت‌های باز در سود تحقق‌یافته محاسبه نمی‌شود.",
    }


@app.get("/api/paper/daily-report")
async def paper_daily_report(report_date: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$")):
    """Read-only UTC daily paper performance report; never places or changes orders."""
    if _live_strategy_execution_enabled():
        raise HTTPException(status_code=409, detail="paper_daily_report_disabled_in_live_only_mode")
    try:
        selected_day = date.fromisoformat(report_date) if report_date else datetime.now(timezone.utc).date()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid report date") from exc
    if selected_day > datetime.now(timezone.utc).date():
        raise HTTPException(status_code=400, detail="Future report dates are not available")
    day_start = datetime.combine(selected_day, datetime.min.time(), tzinfo=timezone.utc)
    next_day = day_start + timedelta(days=1)
    daily_trades = []
    for trade in PAPER.get("trades", []):
        if not isinstance(trade, dict):
            continue
        stamp = trade.get("exit_time")
        try:
            exited_at = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            if exited_at.tzinfo is None:
                exited_at = exited_at.replace(tzinfo=timezone.utc)
            exited_at = exited_at.astimezone(timezone.utc)
        except (TypeError, ValueError):
            continue
        if day_start <= exited_at < next_day:
            daily_trades.append(trade)
    pnl_values = [
        value for trade in daily_trades
        if isinstance(trade.get("net_pnl", 0.0), (int, float))
        and math.isfinite(value := finite_report_number(trade.get("net_pnl", 0.0), default=float("nan")))
    ]
    wins = sum(1 for value in pnl_values if value > 0)
    losses = sum(1 for value in pnl_values if value < 0)
    net_pnl = sum(pnl_values)
    fees = sum(finite_report_number(trade.get("fees", 0.0)) for trade in daily_trades)
    funding = sum(finite_report_number(trade.get("funding_pnl", 0.0)) for trade in daily_trades)
    paper_equity()
    return {
        "status": "ok",
        "mode": "AUTOMATED_PAPER_ONLY",
        "report_date_utc": selected_day.isoformat(),
        "period": {"start": day_start.isoformat(), "end_exclusive": next_day.isoformat()},
        "daily": {
            "closed_trades": len(pnl_values),
            "wins": wins,
            "losses": losses,
            "win_rate_pct": round(wins / len(pnl_values) * 100, 2) if pnl_values else 0.0,
            "realized_net_pnl": round(net_pnl, 6),
            "fees_paid": round(fees, 6),
            "funding_pnl": round(funding, 6),
            "average_net_pnl_per_trade": round(net_pnl / len(pnl_values), 6) if pnl_values else 0.0,
        },
        "account": {
            "balance": round(finite_report_number(PAPER.get("balance", 0.0)), 6),
            "equity": round(finite_report_number(PAPER.get("equity", 0.0)), 6),
            "open_positions": len(PAPER.get("positions", {})),
            "daily_loss_locked": bool(PAPER.get("locked", False)),
        },
        "live_trading_enabled": False,
        "warning": "گزارش فقط از معاملات آزمایشی بسته‌شده و تاریخچه نگهداری‌شده ساخته شده است؛ سود تحقق‌نیافته موقعیت‌های باز در PnL روزانه نیست.",
    }


@app.get("/api/paper/daily-report/ai")
async def paper_daily_report_ai(report_date: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$")):
    """Read-only Groq commentary over aggregate daily paper metrics; never places orders."""
    if _live_strategy_execution_enabled():
        raise HTTPException(status_code=409, detail="paper_daily_report_ai_disabled_in_live_only_mode")
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        raise HTTPException(status_code=503, detail="AI provider key is not configured")
    report = await paper_daily_report(report_date)
    safe_report = {
        "report_date_utc": report["report_date_utc"],
        "daily": report["daily"],
        "account": report["account"],
        "mode": report["mode"],
        "live_trading_enabled": False,
    }
    messages = [
        {
            "role": "system",
            "content": (
                "You are a cautious paper-trading performance analyst. Analyze only the supplied "
                "aggregate report. Do not invent trades, prices, causes, or missing metrics. "
                "If the sample is small or there are no closed trades, explicitly say evidence is "
                "insufficient. Distinguish realized PnL from open-position unrealized PnL. "
                "Do not recommend real-money execution or leverage. Respond in Persian using "
                "sections: خلاصه عملکرد، نکات مثبت، ریسک‌ها و محدودیت داده، اقدام آزمایشی بعدی. "
                "State that this is not financial advice."
            ),
        },
        {"role": "user", "content": json.dumps(safe_report, ensure_ascii=False, allow_nan=False)},
    ]
    model = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile").strip()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(25.0, connect=5.0)) as client:
            response = await client.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={"model": model, "messages": messages, "temperature": 0.2, "max_tokens": 700},
            )
            response.raise_for_status()
            payload = response.json()
            content = payload["choices"][0]["message"]["content"]
            if not isinstance(content, str) or not content.strip():
                raise ValueError("empty_ai_response")
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        error_excerpt = exc.response.text[:240].replace(api_key, "[redacted]")
        logger.warning("Groq daily report failed status=%s provider_error=%s", status_code, error_excerpt)
        raise HTTPException(status_code=502, detail="AI provider request failed") from exc
    except (httpx.RequestError, ValueError, KeyError, IndexError, TypeError) as exc:
        logger.warning("Groq daily report unavailable error=%s", type(exc).__name__)
        raise HTTPException(status_code=502, detail="AI provider response unavailable") from exc
    return {
        "status": "ok",
        "mode": "READ_ONLY_PAPER_REPORT_COMMENTARY",
        "provider": "Groq",
        "model": model,
        "report": safe_report,
        "analysis_fa": content.strip(),
        "live_trading_enabled": False,
        "warning": "تحلیل صرفاً توضیحی و مبتنی بر آمار معاملات آزمایشی است؛ سفارش واقعی ثبت نمی‌کند.",
    }


@app.get("/api/intelligence/news/risk/{symbol}")
async def news_risk_endpoint(symbol: str):
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,40}", symbol):
        raise HTTPException(status_code=400, detail="Invalid futures symbol")
    return {"symbol": symbol, **news_risk_for_symbol(symbol)}


@app.get("/api/paper/positions")
async def paper_positions():
    if _live_strategy_execution_enabled():
        return {"mode": "LIVE_ONLY", "paper_trading_enabled": False, "positions": []}
    paper_equity()
    return {"mode":"PAPER_ONLY","positions":list(PAPER["positions"].values())}

@app.get("/api/paper/trades")
async def paper_trades(limit:int=Query(50,ge=1,le=500)):
    if _live_strategy_execution_enabled():
        return {"mode": "LIVE_ONLY", "paper_trading_enabled": False, "trades": []}
    return {"mode":"PAPER_ONLY","trades":PAPER["trades"][:limit]}

@app.get("/api/paper/events")
async def paper_events(limit:int=Query(50,ge=1,le=200)):
    if _live_strategy_execution_enabled():
        return {"mode": "LIVE_ONLY", "paper_trading_enabled": False, "events": []}
    return {"events":PAPER["events"][:limit]}

@app.post("/api/paper/pause")
async def paper_pause():
    if _live_strategy_execution_enabled():
        return {"mode": "LIVE_ONLY", "paper_trading_enabled": False}
    PAPER["enabled"]=False; paper_event("paused","موتور معاملات آزمایشی متوقف شد")
    return {"enabled":False,"live_trading_enabled":bool(live_trading_readiness_report()["ready_for_live_trading"])}

@app.post("/api/paper/resume")
async def paper_resume():
    if _live_strategy_execution_enabled():
        raise HTTPException(status_code=409, detail="paper_trading_disabled_in_live_only_mode")
    if not PAPER.get("state_restored", False):
        raise HTTPException(status_code=503, detail="A valid paper-state snapshot must be restored before resuming.")
    PAPER["enabled"]=True
    paper_event("resumed","موتور معاملات آزمایشی فعال شد")
    return {"enabled":True,"live_trading_enabled":bool(live_trading_readiness_report()["ready_for_live_trading"])}