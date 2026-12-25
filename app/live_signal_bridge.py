"""Read-only live-signal account sizing preflight for Toobit USDT-M Futures.

This module connects approved strategy signals to current authenticated account
and exchange contract data. It never submits, cancels, or amends exchange orders.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_DOWN
import hashlib
import hmac
import os
import time
from typing import Any
from urllib.parse import urlencode

import httpx

from app.live_execution import ContractFilters, InvalidOrderIntent, prepare_order_intent
from app.position_sync import parse_futures_positions, PositionSnapshotError
from app.toobit_contracts_readonly import ContractSpecError, parse_contract_spec
from app.toobit_v2_order_client import ToobitV2OrderClient, ToobitV2OrderError
from app.live_risk_snapshot import (
    LiveRiskSnapshotError, calculate_verified_open_risk,
    validate_existing_position_leverage, require_no_open_regular_orders,
)
from app.risk_guard import RiskPolicy, RiskSnapshot, RiskRejected, require_risk_approval
from app.live_kill_switch import DurableLiveKillSwitch, KillSwitchUnavailable
from app.financial_advisor import build_financial_advice
from app.adaptive_risk_policy import (
    evaluate_and_record_adaptive_risk, risk_policy_report, AdaptiveRiskError,
    PER_TRADE_RISK_PCT, PORTFOLIO_OPEN_RISK_SOFT_TARGET_PCT,
    PORTFOLIO_OPEN_RISK_EMERGENCY_LOCK_PCT,
)


def _build_financial_advice_safely(**inputs: Any) -> dict[str, Any]:
    """Best-effort advisory only: advisor errors must never affect trading flow."""
    try:
        result = build_financial_advice(**inputs)
        return result if isinstance(result, dict) else {}
    except Exception as exc:
        logger.warning("LIVE_FINANCIAL_ADVICE_UNAVAILABLE error=%s", type(exc).__name__)
        return {}


logger = logging.getLogger("samer.toobit")


def _emit_financial_advice_log(message: str) -> None:
    """Emit advisory observations to stdout so Railway captures them at INFO."""
    print(message, flush=True)

BASE_URL = "https://api.toobit.com"
MAX_ACCOUNT_SNAPSHOT_FETCH_SECONDS = Decimal("15")
MAX_FUNDING_OBSERVATION_AGE_SECONDS = Decimal("30")
LIVE_MARGIN_HEADROOM_MULTIPLE = Decimal("1.20")
MIN_NET_REWARD_RISK_RATIO = Decimal("2.0")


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

def _available_margin(value: Any) -> Decimal:
    """Parse Toobit's signed free-margin field without treating debt as malformed data.

    Negative available margin is a valid risk state on leveraged accounts. It is
    normalized to zero so the existing no-margin gate blocks new entries safely.
    """
    parsed = _d(value, "available_balance", allow_negative=True)
    return max(parsed, Decimal("0"))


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


async def _fetch_open_tpsl_snapshot_for_positions(
    algo_client: ToobitV2OrderClient, positions_payload: Any
) -> dict[str, Any]:
    """Build the live risk snapshot from the same symbol-scoped TP/SL reads used by protection audit.

    Account-wide algo-order pagination can omit or misrepresent a position's
    active protection. Read each currently-open symbol independently, then
    aggregate the verified rows. This is read-only and preserves fail-closed
    behavior when any symbol snapshot is unavailable or inconsistent.
    """
    position_rows = _rows(positions_payload, "futures_positions")
    symbols: set[str] = set()
    for row in position_rows:
        quantity = _d(row.get("position"), "position_quantity")
        if quantity == 0:
            continue
        symbol = str(row.get("symbol") or "").strip().upper()
        if not __import__("re").fullmatch(r"[A-Z0-9]+-SWAP-USDT", symbol):
            raise LiveSignalPreflightError("invalid_open_position_symbol")
        symbols.add(symbol)

    if not symbols:
        return {
            "code": 200,
            "data": [],
            "source": "V2_SYMBOL_SCOPED_OPEN_ALGO_ORDERS",
        }

    ordered_symbols = sorted(symbols)
    snapshots = await asyncio.gather(*(
        algo_client.list_open_algo_orders_all(
            symbol=symbol, page_size=20, max_pages=20
        )
        for symbol in ordered_symbols
    ))
    combined_rows: list[dict[str, Any]] = []
    for symbol, payload in zip(ordered_symbols, snapshots):
        _require_exchange_success(payload, "open_tpsl")
        rows = _rows(payload, "open_tpsl")
        if any(str(row.get("symbol") or "").strip().upper() != symbol for row in rows):
            raise LiveSignalPreflightError("open_tpsl_symbol_mismatch")
        combined_rows.extend(rows)
    return {
        "code": 200,
        "data": combined_rows,
        "source": "V2_SYMBOL_SCOPED_OPEN_ALGO_ORDERS",
    }


def _require_exchange_success(payload: Any, field: str) -> None:
    if isinstance(payload, dict) and "code" in payload and payload.get("code") not in (
        None, 0, "0", "SUCCESS", 200, "200"
    ):
        raise LiveSignalPreflightError(f"{field}_exchange_rejected")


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
    return leverage


def _commission_rates(payload: Any) -> tuple[Decimal, Decimal]:
    """Read the authenticated account's actual market-order commission rates."""
    if not isinstance(payload, dict) or payload.get("code") not in (None, 0, "0", "SUCCESS", 200, "200"):
        raise LiveSignalPreflightError("toobit_commission_rate_unavailable")
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    open_rate = _d(data.get("openTakerFee"), "open_taker_fee")
    close_rate = _d(data.get("closeTakerFee"), "close_taker_fee")
    if open_rate >= 1 or close_rate >= 1:
        raise LiveSignalPreflightError("invalid_toobit_commission_rate")
    return open_rate, close_rate


def _signal_take_profit(signal: dict[str, Any], *, side: str, entry: Decimal, distance: Decimal) -> Decimal:
    """Require the central 15m objective; no legacy multi-hour target fallback."""
    if signal.get("expected_horizon_minutes") != 15:
        raise LiveSignalPreflightError("invalid_trade_objective_horizon")
    objective = signal.get("trade_objective")
    if not isinstance(objective, dict) or objective.get("status") != "15M_EDGE_PRESENT":
        raise LiveSignalPreflightError("15m_trade_objective_not_favorable")
    if (
        objective.get("policy_version") != "samer-15m-net-objective-v1"
        or objective.get("side") != side
        or objective.get("horizon_minutes") != 15
    ):
        raise LiveSignalPreflightError("15m_trade_objective_mismatch")
    raw_target = signal.get("take_profit")
    if raw_target is None:
        raise LiveSignalPreflightError("15m_take_profit_target_required")
    target = _d(raw_target, "take_profit")
    objective_target = _d(objective.get("target_price"), "objective_target_price")
    if target != objective_target:
        raise LiveSignalPreflightError("15m_take_profit_objective_target_mismatch")
    if (side == "LONG" and target <= entry) or (side == "SHORT" and target >= entry):
        raise LiveSignalPreflightError("invalid_15m_take_profit_direction")
    move_atr = _d(objective.get("expected_move_atr"), "expected_move_atr")
    if move_atr < Decimal("0.30") or move_atr > Decimal("0.75"):
        raise LiveSignalPreflightError("invalid_15m_expected_move")
    return target




def _research_15m_stop_geometry(
    signal: dict[str, Any], *, side: str, entry: Decimal,
    atr: Decimal, tick_size: Decimal,
) -> tuple[Decimal, Decimal]:
    """Return a diagnostic-only 15m stop sized at one third of the target move.

    This is deliberately not the execution stop. It lets production preflight
    compare the current 1.5-ATR stop with a reward-aligned candidate using the
    same live fee, funding and slippage observations, without changing orders.
    """
    if side not in {"LONG", "SHORT"} or entry <= 0 or atr <= 0 or tick_size <= 0:
        raise LiveSignalPreflightError("invalid_research_15m_stop_inputs")
    objective = signal.get("trade_objective")
    if not isinstance(objective, dict) or objective.get("status") != "15M_EDGE_PRESENT":
        raise LiveSignalPreflightError("research_15m_objective_unavailable")
    if objective.get("policy_version") != "samer-15m-net-objective-v1":
        raise LiveSignalPreflightError("research_15m_objective_mismatch")
    move_atr = _d(objective.get("expected_move_atr"), "research_expected_move_atr")
    if move_atr < Decimal("0.30") or move_atr > Decimal("0.75"):
        raise LiveSignalPreflightError("invalid_research_15m_expected_move")
    distance = max(atr * move_atr / Decimal("3"), entry * Decimal("0.001"))
    raw_stop = entry - distance if side == "LONG" else entry + distance
    stop = _ceil_step(raw_stop, tick_size) if side == "LONG" else _floor_step(raw_stop, tick_size)
    if stop <= 0 or (side == "LONG" and stop >= entry) or (side == "SHORT" and stop <= entry):
        raise LiveSignalPreflightError("invalid_research_15m_stop_after_tick_alignment")
    return stop, abs(entry - stop) / atr

def _net_trade_cost_estimates(
    *,
    side: str,
    entry: Decimal,
    stop: Decimal,
    target: Decimal,
    quantity: Decimal,
    open_fee_rate: Decimal,
    close_fee_rate: Decimal,
    funding_rate: Decimal,
    funding_periods: int,
    slippage_rate: Decimal,
) -> dict[str, Decimal]:
    """Estimate net TP/SL economics with adverse two-sided slippage and funding.

    Positive funding is paid by LONG and received by SHORT. Funding is
    approximated on entry notional for each configured settlement period.
    """
    if side not in {"LONG", "SHORT"}:
        raise LiveSignalPreflightError("invalid_signal_side")
    if min(entry, stop, target, quantity) <= 0:
        raise LiveSignalPreflightError("invalid_net_trade_price_or_quantity")
    if funding_periods < 0 or int(funding_periods) != funding_periods:
        raise LiveSignalPreflightError("invalid_funding_periods")
    for name, rate in (
        ("open_fee_rate", open_fee_rate), ("close_fee_rate", close_fee_rate),
        ("slippage_rate", slippage_rate),
    ):
        if not rate.is_finite() or rate < 0 or rate >= 1:
            raise LiveSignalPreflightError(f"invalid_{name}")
    if not funding_rate.is_finite() or abs(funding_rate) >= 1:
        raise LiveSignalPreflightError("invalid_funding_rate")
    direction = Decimal("1") if side == "LONG" else Decimal("-1")
    effective_entry = entry * (Decimal("1") + direction * slippage_rate)
    effective_stop = stop * (Decimal("1") - direction * slippage_rate)
    effective_target = target * (Decimal("1") - direction * slippage_rate)
    entry_fee = effective_entry * quantity * open_fee_rate
    stop_fee = effective_stop * quantity * close_fee_rate
    target_fee = effective_target * quantity * close_fee_rate
    # Current funding is a variable market observation, not guaranteed income.
    # Charge adverse funding conservatively, but never book a favorable funding
    # rate as expected profit: the position may close before settlement and the
    # rate may change before the next settlement.
    signed_funding_cashflow = (
        effective_entry * quantity * funding_rate * Decimal(funding_periods) * direction
    )
    funding_cost = max(signed_funding_cashflow, Decimal("0"))
    gross_loss = abs(effective_entry - effective_stop) * quantity
    gross_reward = abs(effective_target - effective_entry) * quantity
    net_loss = gross_loss + entry_fee + stop_fee + funding_cost
    net_reward = gross_reward - entry_fee - target_fee - funding_cost
    return {
        "effective_entry_price": effective_entry,
        "effective_stop_price": effective_stop,
        "effective_target_price": effective_target,
        "entry_fee_usdt": entry_fee,
        "stop_exit_fee_usdt": stop_fee,
        "target_exit_fee_usdt": target_fee,
        "funding_cost_usdt": funding_cost,
        "funding_cashflow_signed_usdt": signed_funding_cashflow,
        "gross_loss_usdt": gross_loss,
        "gross_reward_usdt": gross_reward,
        "net_loss_usdt": net_loss,
        "net_reward_usdt": net_reward,
        "risk_per_underlying": (
            abs(effective_entry - effective_stop)
            + effective_entry * open_fee_rate
            + effective_stop * close_fee_rate
            + max(funding_cost / quantity, Decimal("0"))
        ),
    }


def _require_min_net_reward_risk_ratio(value: Any) -> Decimal:
    """Reject live setups whose modeled net reward does not clear the configured risk floor."""
    ratio = _d(value, "net_reward_risk_ratio")
    if ratio < MIN_NET_REWARD_RISK_RATIO:
        raise LiveSignalPreflightError("net_reward_risk_ratio_below_minimum")
    return ratio


def _validate_unit_net_trade_economics(economics: dict[str, Decimal]) -> Decimal:
    """Reject economically invalid setups before exchange-minimum sizing or risk exceptions.

    Reward and loss scale linearly with quantity in the cost model, so their ratio
    is invariant between one unit and the final exchange-compliant quantity.
    """
    if not isinstance(economics, dict):
        raise LiveSignalPreflightError("invalid_unit_net_trade_economics")
    net_reward = _d(economics.get("net_reward_usdt"), "unit_net_reward", allow_negative=True)
    net_loss = _d(economics.get("net_loss_usdt"), "unit_net_loss", allow_negative=True)
    if net_reward <= 0 or net_loss <= 0:
        raise LiveSignalPreflightError("expected_net_profit_not_positive_after_all_modeled_costs")
    return _require_min_net_reward_risk_ratio(net_reward / net_loss)


def _validated_funding_observation_age(observed_at_ms: Any, now_ms: Any) -> Decimal:
    """Require a funding quote observed recently by this service; not exchange publish time."""
    observed = _d(observed_at_ms, "funding_observed_at_ms")
    now = _d(now_ms, "funding_validation_time_ms")
    if observed <= 0 or now <= 0 or observed > now + Decimal("5000"):
        raise LiveSignalPreflightError("invalid_funding_observation_timestamp")
    age_seconds = (now - observed) / Decimal("1000")
    if age_seconds > MAX_FUNDING_OBSERVATION_AGE_SECONDS:
        raise LiveSignalPreflightError("stale_funding_observation")
    return age_seconds


def _funding_periods_from_exchange(
    period_value: Any,
    next_funding_time_ms: Any,
    *,
    now_ms: Any,
    minimum_periods: int,
    horizon_hours: Any = "24",
) -> tuple[int, Decimal, int]:
    """Estimate adverse funding settlements using Toobit's live period and next-settlement time.

    The configured minimum remains a conservative floor. Shorter settlement
    intervals increase the modeled count over the configured horizon.
    """
    raw_period = str(period_value or "").strip().upper()
    if raw_period.endswith("H"):
        raw_period = raw_period[:-1].strip()
    period_hours = _d(raw_period, "funding_period_hours")
    if period_hours <= 0 or period_hours > Decimal("168"):
        raise LiveSignalPreflightError("invalid_funding_period_hours")
    if isinstance(minimum_periods, bool) or int(minimum_periods) != minimum_periods or minimum_periods < 0:
        raise LiveSignalPreflightError("invalid_funding_periods")
    now = _d(now_ms, "funding_validation_time_ms")
    next_time = _d(next_funding_time_ms, "funding_next_time_ms")
    if now <= 0 or next_time <= now or next_time != next_time.to_integral_value():
        raise LiveSignalPreflightError("invalid_funding_next_settlement_time")
    horizon = _d(horizon_hours, "funding_horizon_hours")
    if horizon <= 0 or horizon > Decimal("168"):
        raise LiveSignalPreflightError("invalid_funding_horizon_hours")
    horizon_end = now + horizon * Decimal("3600000")
    period_ms = period_hours * Decimal("3600000")
    scheduled = 0
    if next_time <= horizon_end:
        scheduled = int(((horizon_end - next_time) / period_ms).to_integral_value(rounding=ROUND_DOWN)) + 1
    return max(int(minimum_periods), scheduled), period_hours, int(next_time)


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


def _minimum_order_fits_risk_budget(
    *, minimum_underlying: Decimal, net_loss_per_underlying: Decimal,
    quantity_risk_budget_usdt: Decimal,
) -> bool:
    """Return whether the exchange minimum fits the normal adaptive trade budget."""
    values = (minimum_underlying, net_loss_per_underlying, quantity_risk_budget_usdt)
    if any(not value.is_finite() for value in values):
        raise LiveSignalPreflightError("invalid_minimum_order_risk_inputs")
    if minimum_underlying <= 0 or net_loss_per_underlying <= 0 or quantity_risk_budget_usdt < 0:
        raise LiveSignalPreflightError("invalid_minimum_order_risk_inputs")
    return minimum_underlying * net_loss_per_underlying <= quantity_risk_budget_usdt


def _risk_budget_with_exchange_minimum(
    *,
    minimum_compliant_underlying: Decimal,
    net_loss_per_underlying: Decimal,
    adaptive_risk_budget_usdt: Decimal,
    equity_usdt: Decimal,
    existing_open_risk_usdt: Decimal,
    portfolio_risk_per_unit: Decimal | None = None,
    portfolio_emergency_limit_pct: Decimal = PORTFOLIO_OPEN_RISK_EMERGENCY_LOCK_PCT,
) -> tuple[Decimal, bool]:
    """Size against net trade risk and the same gross stop-risk basis as the portfolio ledger.

    The live position snapshot measures existing exposure as mark-to-stop loss
    before fees/funding. Candidate sizing must therefore reserve hard portfolio
    headroom on at least that gross stop-loss basis, even when funding credits
    make modeled net loss look smaller. The exchange minimum must fit the normal
    adaptive per-trade budget as well as aggregate headroom and margin.
    """
    portfolio_unit_risk = (
        portfolio_risk_per_unit
        if portfolio_risk_per_unit is not None else net_loss_per_underlying
    )
    values = (
        minimum_compliant_underlying, net_loss_per_underlying,
        adaptive_risk_budget_usdt, equity_usdt, existing_open_risk_usdt,
        portfolio_unit_risk, portfolio_emergency_limit_pct,
    )
    if any(not value.is_finite() for value in values):
        raise LiveSignalPreflightError("invalid_minimum_order_risk_inputs")
    if (
        minimum_compliant_underlying <= 0 or net_loss_per_underlying <= 0
        or adaptive_risk_budget_usdt < 0 or equity_usdt <= 0
        or existing_open_risk_usdt < 0 or portfolio_unit_risk <= 0
        or portfolio_emergency_limit_pct <= 0
    ):
        raise LiveSignalPreflightError("invalid_minimum_order_risk_inputs")
    minimum_net_risk = minimum_compliant_underlying * net_loss_per_underlying
    minimum_portfolio_risk = minimum_compliant_underlying * portfolio_unit_risk
    hard_headroom = max(
        Decimal("0"),
        equity_usdt * portfolio_emergency_limit_pct / Decimal("100") - existing_open_risk_usdt,
    )
    if minimum_portfolio_risk > hard_headroom:
        raise LiveSignalPreflightError("exchange_minimum_exceeds_portfolio_risk_headroom")
    # Convert gross portfolio headroom back to a net-risk budget so the later
    # quantity division cannot round into a position that breaches the 5% cap.
    portfolio_adjusted_budget = hard_headroom * net_loss_per_underlying / portfolio_unit_risk
    effective_budget = min(adaptive_risk_budget_usdt, portfolio_adjusted_budget)
    if minimum_net_risk <= effective_budget:
        return effective_budget, False
    # Exchange minimum is a quantity floor, never permission to exceed the
    # adaptive per-trade risk budget. If the floor cannot fit, this symbol is
    # skipped and the selector may evaluate another contract with a smaller
    # exchange minimum or tighter stop.
    if minimum_net_risk > effective_budget:
        raise LiveSignalPreflightError("exchange_minimum_exceeds_per_trade_risk_budget")
    return effective_budget, False


def _minimum_risk_to_budget_multiple(
    *, minimum_underlying: Decimal, net_loss_per_underlying: Decimal,
    quantity_risk_budget_usdt: Decimal,
) -> Decimal | None:
    """Expose a safe diagnostic ratio without logging account amounts."""
    if quantity_risk_budget_usdt <= 0:
        return None
    return minimum_underlying * net_loss_per_underlying / quantity_risk_budget_usdt


def _validate_exchange_minimum(quantity: Decimal, minimum: Decimal) -> None:
    """Reject undersized orders with the exchange-minimum reason, never upscale."""
    if quantity < minimum:
        raise LiveSignalPreflightError("quantity_below_exchange_minimum")


def _require_openable_contract(spec: dict[str, Any]) -> None:
    """Require both entry and exit permission for a protected live position."""
    # CLOSE_FORBIDDEN contracts may accept entries but cannot reliably execute
    # attached TP/SL exits. Never open a new position unless both permissions
    # are explicitly true in the fresh exchange contract snapshot.
    if spec.get("can_open") is not True or spec.get("can_close") is not True:
        status = str(spec.get("status") or "UNKNOWN").upper()
        raise LiveSignalPreflightError(f"toobit_contract_not_fully_tradable:{status}")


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


def _margin_compliant_quantity(
    *,
    max_underlying: Decimal,
    minimum_underlying: Decimal,
    exchange_max_underlying: Decimal,
    underlying_step: Decimal,
    contract_multiplier: Decimal,
    contract_precision: Decimal,
) -> tuple[Decimal, Decimal]:
    """Round the available-margin ceiling down to valid exchange quantity grids."""
    if min(
        max_underlying, minimum_underlying, exchange_max_underlying,
        underlying_step, contract_multiplier, contract_precision,
    ) <= 0:
        raise LiveSignalPreflightError("invalid_exchange_quantity_step")
    ceiling = min(max_underlying, exchange_max_underlying)
    underlying_ceiling = _floor_step(ceiling, underlying_step)
    contracts = _floor_step(underlying_ceiling / contract_multiplier, contract_precision)
    underlying = contracts * contract_multiplier
    # Some Toobit contracts express LOT_SIZE in underlying units and contract
    # precision in contracts. Walk down until both exchange grids agree.
    for _ in range(10000):
        if contracts <= 0 or underlying <= 0:
            break
        if underlying / underlying_step == (underlying / underlying_step).to_integral_value():
            break
        contracts -= contract_precision
        underlying = contracts * contract_multiplier
    if contracts <= 0 or underlying < minimum_underlying:
        raise LiveSignalPreflightError("available_margin_below_exchange_minimum")
    if underlying > ceiling or underlying > exchange_max_underlying:
        raise LiveSignalPreflightError("margin_sized_quantity_exceeds_ceiling")
    if underlying / underlying_step != (underlying / underlying_step).to_integral_value():
        raise LiveSignalPreflightError("margin_sized_quantity_not_representable")
    return underlying, contracts




def _build_exchange_minimum_advice(
    *,
    symbol: str,
    side: str,
    minimum_underlying: Decimal,
    entry: Decimal,
    stop: Decimal,
    target: Decimal,
    open_fee_rate: Decimal,
    close_fee_rate: Decimal,
    funding_rate: Decimal,
    funding_periods: int,
    slippage_rate: Decimal,
    available_margin: Decimal,
    configured_leverage: Decimal,
    equity: Decimal,
    per_trade_budget: Decimal,
    existing_open_risk: Decimal,
    portfolio_open_risk_pct: Decimal,
    single_position_notional_pct: Decimal,
) -> dict[str, Any]:
    """Advise on the exchange minimum as a hypothetical only; never alter sizing."""
    try:
        economics = _net_trade_cost_estimates(
            side=side, entry=entry, stop=stop, target=target,
            quantity=minimum_underlying,
            open_fee_rate=open_fee_rate, close_fee_rate=close_fee_rate,
            funding_rate=funding_rate, funding_periods=funding_periods,
            slippage_rate=slippage_rate,
        )
        notional = minimum_underlying * entry
        required_margin = notional / configured_leverage
        advice = _build_financial_advice_safely(
            gross_reward_usdt=economics["gross_reward_usdt"],
            net_reward_usdt=economics["net_reward_usdt"],
            net_loss_usdt=economics["net_loss_usdt"],
            entry_fee_usdt=economics["entry_fee_usdt"],
            target_exit_fee_usdt=economics["target_exit_fee_usdt"],
            funding_cost_usdt=economics["funding_cost_usdt"],
            slippage_rate_each_side=slippage_rate,
            available_margin_usdt=available_margin,
            required_margin_usdt=required_margin,
            equity_usdt=equity,
            per_trade_risk_budget_usdt=per_trade_budget,
            existing_open_risk_usdt=existing_open_risk,
            portfolio_open_risk_limit_pct=portfolio_open_risk_pct,
            minimum_net_reward_risk_ratio=None,
            notional_usdt=notional,
            single_position_notional_limit_usdt=equity * single_position_notional_pct,
        )
        if not advice:
            return {}
        return {
            **advice,
            "advisory_context": "HYPOTHETICAL_EXCHANGE_MINIMUM",
            "executable": False,
            "execution_authority": "NONE",
            "sizing_block_reason": "available_margin_below_exchange_minimum",
            "hypothetical_minimum_quantity_underlying": format(minimum_underlying, "f"),
            "hypothetical_minimum_notional_usdt": format(notional, "f"),
            "hypothetical_minimum_risk_usdt": format(economics["net_loss_usdt"], "f"),
        }
    except Exception as exc:
        logger.warning(
            "LIVE_FINANCIAL_ADVICE_HYPOTHETICAL_UNAVAILABLE symbol=%s error=%s",
            symbol, type(exc).__name__,
        )
        return {}

def _verified_account_equity(
    wallet_balance: Decimal,
    cross_unrealized: Decimal | None,
    positions: tuple[Any, ...],
) -> Decimal:
    """Build equity from wallet balance plus each open position's reported uPnL."""
    if any(not getattr(position, "unrealized_pnl_reported", False) for position in positions):
        raise LiveSignalPreflightError("position_unrealized_pnl_unreported")
    if any(
        str(getattr(position, "margin_type", "")).upper() not in {"CROSS", "CROSSED", "ISOLATED"}
        for position in positions
    ):
        raise LiveSignalPreflightError("position_margin_type_unverified")
    position_unrealized = sum(
        (position.unrealized_pnl for position in positions), Decimal("0")
    )
    cross_position_unrealized = sum(
        (position.unrealized_pnl for position in positions
         if position.margin_type in {"CROSS", "CROSSED"}), Decimal("0")
    )
    if cross_unrealized is not None:
        mismatch_tolerance = max(Decimal("0.01"), abs(cross_unrealized) * Decimal("0.01"))
        if abs(cross_position_unrealized - cross_unrealized) > mismatch_tolerance:
            raise LiveSignalPreflightError("cross_unrealized_pnl_snapshot_mismatch")
    equity = wallet_balance + position_unrealized
    if equity <= 0:
        raise LiveSignalPreflightError("non_positive_futures_equity")
    return equity


async def prepare_live_signal(signal: dict[str, Any]) -> dict[str, Any]:
    """Read fresh Toobit account settings and size within margin and exchange rules.

    A successful result is only a preflight, not an order acknowledgement.
    Leverage and position protection remain under the account owner's control.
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
    # Reject missing/stale funding before objective evaluation and before any
    # authenticated account reads. Revalidate later because the account snapshot
    # itself may take time.
    _validated_funding_observation_age(
        signal.get("funding_observed_at_ms"),
        int(datetime.now(timezone.utc).timestamp() * 1000),
    )

    target = _signal_take_profit(signal, side=side, entry=entry, distance=distance)
    if stop <= 0 or target <= 0:
        raise LiveSignalPreflightError("invalid_signal_protection_prices")

    key, secret = _credentials()
    headers = {"X-BB-APIKEY": key}
    started = time.monotonic()
    timeout = httpx.Timeout(12.0, connect=5.0)
    now = datetime.now(timezone.utc)
    try:
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=timeout, follow_redirects=False) as client:
            balance_response, leverage_response, exchange_response, commission_response, positions_response = await __import__("asyncio").gather(
                client.get(_signed_path("/api/v1/futures/balance", secret), headers=headers),
                client.get(_signed_path("/api/v1/futures/accountLeverage", secret, {"symbol": symbol}), headers=headers),
                client.get("/api/v1/exchangeInfo"),
                client.get(_signed_path("/api/v1/futures/commissionRate", secret, {"symbol": symbol}), headers=headers),
                client.get(_signed_path("/api/v1/futures/positions", secret), headers=headers),
            )
            named_responses = (
                ("futures_balance", balance_response),
                ("futures_account_leverage", leverage_response),
                ("futures_exchange_info", exchange_response),
                ("futures_commission_rate", commission_response),
                ("futures_positions", positions_response),
            )
            for endpoint, response in named_responses:
                if response.is_error:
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
            leverage_payload = leverage_response.json()
            exchange_payload = exchange_response.json()
            commission_payload = commission_response.json()
            positions_payload = positions_response.json()
            algo_client = ToobitV2OrderClient(
                key, secret, http_client=client, mutations_enabled=False, timeout=12.0
            )
            open_tpsl_payload = await _fetch_open_tpsl_snapshot_for_positions(
                algo_client, positions_payload
            )
            open_orders_payload = await algo_client.list_open_orders_all()
            for payload, field in (
                (balance_payload, "futures_balance"),
                (leverage_payload, "futures_account_leverage"),
                (positions_payload, "futures_positions"),
                (open_tpsl_payload, "open_tpsl"),
                (open_orders_payload, "open_orders"),
            ):
                _require_exchange_success(payload, field)
    except LiveSignalPreflightError:
        raise
    except (httpx.RequestError, httpx.HTTPStatusError, ValueError, ToobitV2OrderError) as exc:
        raise LiveSignalPreflightError(f"toobit_account_snapshot_unavailable:{type(exc).__name__}") from None

    # This measures the complete fresh account, positions, orders and TP/SL read.
    fetch_duration = _validated_snapshot_fetch_duration(started, time.monotonic())
    balances = _rows(balance_payload, "futures_balance")
    usdt = [row for row in balances if str(row.get("coin", "")).upper() == "USDT"]
    if len(usdt) != 1:
        raise LiveSignalPreflightError("usdt_futures_balance_missing_or_ambiguous")
    balance = usdt[0]
    wallet_balance = _d(balance.get("balance"), "wallet_balance")
    try:
        available_margin = _available_margin(balance.get("availableBalance"))
    except LiveSignalPreflightError:
        # Diagnostic only: never log account amounts or credentials. This distinguishes
        # a missing/renamed field from an invalid numeric value without weakening the gate.
        print(
            "TOOBIT_BALANCE_SCHEMA_MISMATCH "
            f"row_keys={','.join(sorted(str(key) for key in balance.keys()))[:300]} "
            f"availableBalance_present={'availableBalance' in balance} "
            f"availableBalance_type={type(balance.get('availableBalance')).__name__}",
            flush=True,
        )
        raise
    cross_unrealized_raw = balance.get("crossUnRealizedPnl")
    cross_unrealized = (
        _d(cross_unrealized_raw, "cross_unrealized_pnl", allow_negative=True)
        if cross_unrealized_raw is not None else None
    )
    if available_margin <= 0:
        raise LiveSignalPreflightError("no_available_futures_margin")

    configured_leverage = _validate_symbol_leverage(leverage_payload, symbol)
    open_taker_fee_rate, close_taker_fee_rate = _commission_rates(commission_payload)
    if "funding_rate" not in signal or signal.get("funding_rate") is None:
        raise LiveSignalPreflightError("funding_rate_unavailable")
    funding_rate = _d(signal.get("funding_rate"), "funding_rate", allow_negative=True)
    _validated_funding_observation_age(
        signal.get("funding_observed_at_ms"),
        int(datetime.now(timezone.utc).timestamp() * 1000),
    )
    funding_periods_raw = os.getenv("SAMER_PREFLIGHT_FUNDING_PERIODS", "3")
    try:
        minimum_funding_periods = int(funding_periods_raw)
    except (TypeError, ValueError):
        raise LiveSignalPreflightError("invalid_funding_periods_configuration") from None
    if minimum_funding_periods < 0 or str(minimum_funding_periods) != str(funding_periods_raw).strip():
        raise LiveSignalPreflightError("invalid_funding_periods_configuration")
    funding_periods, funding_period_hours, funding_next_time_ms = _funding_periods_from_exchange(
        signal.get("funding_period"),
        signal.get("funding_next_time_ms"),
        now_ms=int(datetime.now(timezone.utc).timestamp() * 1000),
        minimum_periods=minimum_funding_periods,
        horizon_hours=os.getenv("SAMER_PREFLIGHT_FUNDING_HORIZON_HOURS", "24"),
    )
    slippage_rate = _d(os.getenv("SAMER_PREFLIGHT_SLIPPAGE_RATE", "0.001"), "estimated_slippage_rate")
    if slippage_rate >= 1:
        raise LiveSignalPreflightError("invalid_estimated_slippage_rate")
    try:
        position_rows = _rows(positions_payload, "futures_positions")
        positions = parse_futures_positions(position_rows)
        equity = _verified_account_equity(wallet_balance, cross_unrealized, positions)
        require_no_open_regular_orders(open_orders_payload)
        existing_open_risk = calculate_verified_open_risk(
            positions=positions,
            open_tpsl_payload=open_tpsl_payload,
            exchange_info=exchange_payload,
        )
        # Toobit accountLeverage is the account owner's exchange-accepted setting
        # for this exact symbol. Use it as the per-symbol leverage ceiling for
        # this candidate; never impose the unrelated global 3x default on other
        # already-open positions. Existing position leverage is validated as a
        # positive exchange-reported value, without mutating those positions.
        validate_existing_position_leverage(positions)
        policy = RiskPolicy(
            # Adaptive SAMER limits complement, and never replace, Toobit's
            # exact contract/leverage/margin filters. Drawdown scaling is applied
            # separately from the verified account equity high-water ledger.
            per_trade_risk_pct=PER_TRADE_RISK_PCT,
            portfolio_open_risk_pct=PORTFOLIO_OPEN_RISK_EMERGENCY_LOCK_PCT / Decimal("100"),
            daily_loss_limit_pct=None,
            max_leverage=configured_leverage,
            max_single_position_notional_pct=None,
            max_snapshot_age_seconds=MAX_ACCOUNT_SNAPSHOT_FETCH_SECONDS,
        )
        # Daily drawdown is measured from durable equity snapshots, not fabricated
        # from a missing daily realized-PnL field.
        daily_pnl = Decimal("0")
        kill_state = DurableLiveKillSwitch().status()
        kill_verified = isinstance(kill_state, dict) and isinstance(
            kill_state.get("stopped"), bool
        )
        kill_active = bool(kill_state["stopped"]) if kill_verified else True
        risk_snapshot = RiskSnapshot(
            equity=equity,
            available_margin=available_margin,
            daily_realized_pnl=daily_pnl,
            portfolio_open_risk=existing_open_risk,
            snapshot_age_seconds=fetch_duration,
            kill_switch_state_verified=kill_verified,
            kill_switch_active=kill_active,
        )
    except LiveSignalPreflightError:
        raise
    except (LiveRiskSnapshotError, PositionSnapshotError, KillSwitchUnavailable) as exc:
        raise LiveSignalPreflightError(
            f"live_risk_snapshot_unverified:{str(exc)[:120]}"
        ) from None
    except Exception:
        # Unknown account/kill-switch schema or persistence failures are never
        # converted into an approval.
        raise LiveSignalPreflightError("live_risk_snapshot_unverified:unexpected_error") from None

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
    precision = _d(spec.get("quantity_precision_step"), "quantity_precision_step")
    underlying_step = _d(spec.get("step_size_underlying"), "step_size_underlying")
    exchange_minimum = _d(spec.get("min_qty_underlying"), "min_qty_underlying")
    # This route sends contract quantity, not valueQuantity. Toobit MIN_NOTIONAL
    # applies to valueQuantity; quantity-based orders use LOT_SIZE filters.
    minimum_for_filters = exchange_minimum
    # Position size is bounded only by actual available margin, exchange
    # maximum and quantity grids. Reserve the estimated opening taker fee and
    # entry slippage so the order does not overrun free margin.
    margin_cost_per_underlying = (
        entry / configured_leverage
        + entry * open_taker_fee_rate
        + entry * slippage_rate
    )
    if margin_cost_per_underlying <= 0:
        raise LiveSignalPreflightError("invalid_margin_cost_per_underlying")
    max_underlying_by_margin = (
        available_margin
        / (margin_cost_per_underlying * LIVE_MARGIN_HEADROOM_MULTIPLE)
    )
    exchange_max_underlying = _d(spec.get("max_qty_underlying"), "max_qty_underlying")
    # Exchange minimum is a floor only when it fits adaptive per-trade risk,
    # aggregate portfolio headroom, and available margin. It never authorizes
    # exceeding the per-trade risk budget.
    unit_economics = _net_trade_cost_estimates(
        side=side, entry=entry, stop=stop, target=target, quantity=Decimal("1"),
        open_fee_rate=open_taker_fee_rate, close_fee_rate=close_taker_fee_rate,
        funding_rate=funding_rate, funding_periods=funding_periods,
        slippage_rate=slippage_rate,
    )
    # Read-only diagnostic: compare a reward-aligned 15m stop with the
    # current execution stop using identical live fees, funding and slippage.
    # The candidate is never used for sizing or order submission.
    try:
        research_stop, research_stop_atr = _research_15m_stop_geometry(
            signal, side=side, entry=entry, atr=atr,
            tick_size=tick_size,
        )
        research_economics = _net_trade_cost_estimates(
            side=side, entry=entry, stop=research_stop, target=target,
            quantity=Decimal("1"), open_fee_rate=open_taker_fee_rate,
            close_fee_rate=close_taker_fee_rate, funding_rate=funding_rate,
            funding_periods=funding_periods, slippage_rate=slippage_rate,
        )
        research_net_reward = research_economics["net_reward_usdt"]
        research_net_loss = research_economics["net_loss_usdt"]
        research_net_rr = (
            research_net_reward / research_net_loss if research_net_loss > 0 else Decimal("0")
        )
        logger.warning(
            "LIVE_STOP_GEOMETRY_RESEARCH symbol=%s side=%s mode=DIAGNOSTIC_ONLY "
            "current_stop_distance_atr=%s candidate_stop_distance_atr=%s "
            "target_move_atr=%s current_net_rr=%s candidate_net_reward=%s "
            "candidate_net_loss=%s candidate_net_rr=%s candidate_clears_min_net_rr=%s "
            "execution_stop_unchanged=true",
            symbol, side, format(distance / atr, "f"),
            format(research_stop_atr, "f"),
            format(_d(signal["trade_objective"].get("expected_move_atr"), "research_expected_move_atr"), "f"),
            format(unit_economics["net_reward_usdt"] / unit_economics["net_loss_usdt"], "f")
            if unit_economics["net_loss_usdt"] > 0 else "0",
            format(research_net_reward, "f"), format(research_net_loss, "f"),
            format(research_net_rr, "f"),
            str(research_net_reward > 0 and research_net_rr >= MIN_NET_REWARD_RISK_RATIO).lower(),
        )
    except (LiveSignalPreflightError, ArithmeticError, KeyError, TypeError, ValueError) as research_exc:
        logger.warning(
            "LIVE_STOP_GEOMETRY_RESEARCH symbol=%s side=%s mode=DIAGNOSTIC_ONLY "
            "status=UNAVAILABLE reason=%s execution_stop_unchanged=true",
            symbol, side, str(research_exc)[:100],
        )
    # Economics are quantity-invariant in this linear fee/funding/slippage model.
    # Log derived per-unit components on rejection without exposing account data.
    try:
        _validate_unit_net_trade_economics(unit_economics)
    except LiveSignalPreflightError as exc:
        net_reward_unit = unit_economics["net_reward_usdt"]
        net_loss_unit = unit_economics["net_loss_usdt"]
        net_rr_unit = net_reward_unit / net_loss_unit if net_loss_unit > 0 else Decimal("0")
        logger.warning(
            "LIVE_NET_ECONOMICS_REJECT symbol=%s side=%s reason=%s "
            "net_reward_per_unit=%s net_loss_per_unit=%s net_rr=%s "
            "gross_reward_per_unit=%s gross_loss_per_unit=%s "
            "entry_fee_per_unit=%s stop_exit_fee_per_unit=%s "
            "target_exit_fee_per_unit=%s funding_cost_per_unit=%s "
            "slippage_rate_each_side=%s min_net_rr=%s",
            symbol, side, str(exc),
            format(net_reward_unit, "f"), format(net_loss_unit, "f"),
            format(net_rr_unit, "f"),
            format(unit_economics["gross_reward_usdt"], "f"),
            format(unit_economics["gross_loss_usdt"], "f"),
            format(unit_economics["entry_fee_usdt"], "f"),
            format(unit_economics["stop_exit_fee_usdt"], "f"),
            format(unit_economics["target_exit_fee_usdt"], "f"),
            format(unit_economics["funding_cost_usdt"], "f"),
            format(slippage_rate, "f"), format(MIN_NET_REWARD_RISK_RATIO, "f"),
        )
        raise
    net_loss_per_underlying = unit_economics["net_loss_usdt"]
    if net_loss_per_underlying <= 0:
        raise LiveSignalPreflightError("invalid_net_loss_per_underlying")
    try:
        adaptive_risk = evaluate_and_record_adaptive_risk(
            equity=equity,
            existing_open_risk=existing_open_risk,
            candidate_risk_per_unit=net_loss_per_underlying,
            correlation_risk_multiplier=signal.get("correlation_risk_multiplier", "1"),
        )
    except AdaptiveRiskError as exc:
        raise LiveSignalPreflightError(f"adaptive_risk_state_unverified:{str(exc)[:100]}") from None
    if not adaptive_risk.allowed:
        raise LiveSignalPreflightError(f"adaptive_risk_entry_limited:{adaptive_risk.reason}")
    minimum_underlying_compliant, _minimum_contracts = _minimum_compliant_quantity(
        max_underlying=exchange_max_underlying,
        minimum_underlying=minimum_for_filters,
        underlying_step=underlying_step,
        contract_multiplier=multiplier,
        contract_precision=precision,
    )
    effective_risk_budget, _ = _risk_budget_with_exchange_minimum(
        minimum_compliant_underlying=minimum_underlying_compliant,
        net_loss_per_underlying=net_loss_per_underlying,
        adaptive_risk_budget_usdt=adaptive_risk.quantity_risk_budget_usdt,
        equity_usdt=equity,
        existing_open_risk_usdt=existing_open_risk,
        portfolio_risk_per_unit=unit_economics["gross_loss_usdt"],
    )
    max_underlying_by_risk = effective_risk_budget / net_loss_per_underlying
    quantity_ceiling = min(
        max_underlying_by_margin, exchange_max_underlying, max_underlying_by_risk
    )
    try:
        underlying_quantity, contract_quantity = _margin_compliant_quantity(
            max_underlying=quantity_ceiling,
            minimum_underlying=minimum_for_filters,
            exchange_max_underlying=exchange_max_underlying,
            underlying_step=underlying_step,
            contract_multiplier=multiplier,
            contract_precision=precision,
        )
    except LiveSignalPreflightError as exc:
        # Emit only derived diagnostics. Never log account balances, margin,
        # position sizes, API credentials, or raw authenticated payloads.
        if str(exc) == "available_margin_below_exchange_minimum":
            print(
                "TOOBIT_MARGIN_SIZING_REJECT "
                f"symbol={symbol} "
                f"margin_ceiling_reaches_exchange_minimum={quantity_ceiling >= minimum_for_filters} "
                f"margin_ceiling_reaches_step={_floor_step(quantity_ceiling, underlying_step) >= minimum_for_filters} "
                f"contract_grid_can_represent_minimum="
                f"{(_ceil_step(_ceil_step(minimum_for_filters, underlying_step) / multiplier, precision) * multiplier) >= minimum_for_filters} "
                f"exchange_max_reaches_minimum={exchange_max_underlying >= minimum_for_filters} "
                "reason=available_margin_below_exchange_minimum",
                flush=True,
            )
        raise
    notional = underlying_quantity * entry
    risk_amount = underlying_quantity * distance
    final_economics = _net_trade_cost_estimates(
        side=side, entry=entry, stop=stop, target=target, quantity=underlying_quantity,
        open_fee_rate=open_taker_fee_rate, close_fee_rate=close_taker_fee_rate,
        funding_rate=funding_rate, funding_periods=funding_periods,
        slippage_rate=slippage_rate,
    )
    effective_entry = final_economics["effective_entry_price"]
    effective_stop = final_economics["effective_stop_price"]
    effective_target = final_economics["effective_target_price"]
    gross_reward = final_economics["gross_reward_usdt"]
    entry_fee_estimate = final_economics["entry_fee_usdt"]
    stop_exit_fee_estimate = final_economics["stop_exit_fee_usdt"]
    target_exit_fee_estimate = final_economics["target_exit_fee_usdt"]
    funding_cost_estimate = final_economics["funding_cost_usdt"]
    risk_amount = final_economics["gross_loss_usdt"]
    net_loss_estimate = final_economics["net_loss_usdt"]
    net_reward_estimate = final_economics["net_reward_usdt"]
    required_margin = notional / configured_leverage
    # Advisory runs before the remaining independent preflight checks, so it can
    # comment on marginal economics. It is best-effort and has no authority:
    # malformed inputs or advisor failures are logged and cannot alter execution.
    financial_advice = _build_financial_advice_safely(
        gross_reward_usdt=gross_reward,
        net_reward_usdt=net_reward_estimate,
        net_loss_usdt=net_loss_estimate,
        entry_fee_usdt=entry_fee_estimate,
        target_exit_fee_usdt=target_exit_fee_estimate,
        funding_cost_usdt=funding_cost_estimate,
        slippage_rate_each_side=slippage_rate,
        available_margin_usdt=available_margin,
        required_margin_usdt=required_margin,
        equity_usdt=equity,
        per_trade_risk_budget_usdt=adaptive_risk.quantity_risk_budget_usdt,
        existing_open_risk_usdt=existing_open_risk,
        portfolio_open_risk_limit_pct=PORTFOLIO_OPEN_RISK_SOFT_TARGET_PCT / Decimal("100"),
        minimum_net_reward_risk_ratio=None,
    )
    _emit_financial_advice_log(
        "LIVE_FINANCIAL_ADVICE symbol=%s side=%s verdict=%s quality_score=%s net_rr=%s "
        "cost_drag_pct=%s margin_headroom=%s execution_authority=%s" % (
            symbol, side, financial_advice.get("verdict", "UNAVAILABLE"),
            financial_advice.get("financial_setup_quality_score", "UNAVAILABLE"),
            financial_advice.get("net_reward_risk_ratio", "UNAVAILABLE"),
            financial_advice.get("modeled_cost_drag_pct_of_gross_reward", "UNAVAILABLE"),
            financial_advice.get("margin_headroom_multiple", "UNAVAILABLE"),
            financial_advice.get("execution_authority", "NONE"),
        )
    )
    if net_reward_estimate <= 0 or net_loss_estimate <= 0:
        raise LiveSignalPreflightError("expected_net_profit_not_positive_after_all_modeled_costs")
    net_reward_risk_ratio = _require_min_net_reward_risk_ratio(net_reward_estimate / net_loss_estimate)
    if required_margin > available_margin:
        raise LiveSignalPreflightError("minimum_exchange_quantity_exceeds_available_margin")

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
    try:
        risk_decision = require_risk_approval(
            side=side_order,
            quantity=intent.quantity,
            entry_price=entry,
            stop_price=stop,
            leverage=configured_leverage,
            snapshot=risk_snapshot,
            contract_multiplier=multiplier,
            policy=policy,
        )
    except RiskRejected as exc:
        raise LiveSignalPreflightError(f"live_risk_rejected:{str(exc)[:120]}") from None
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
        "expected_horizon_minutes": signal.get("expected_horizon_minutes", 15),
        "trade_objective": signal.get("trade_objective"),
        "net_profit_validation": "POSITIVE_AFTER_AUTHENTICATED_TOOBIT_FEES_FUNDING_AND_SLIPPAGE",
        "quantity_contracts": intent.quantity,
        "contract_multiplier": format(multiplier, "f"),
        "equity_usdt": format(equity, "f"),
        "available_margin_usdt": format(available_margin, "f"),
        "configured_symbol_leverage": format(configured_leverage, "f"),
        "risk_amount_usdt": format(risk_amount, "f"),
        "gross_reward_usdt": format(gross_reward, "f"),
        "estimated_entry_taker_fee_usdt": format(entry_fee_estimate, "f"),
        "estimated_stop_exit_taker_fee_usdt": format(stop_exit_fee_estimate, "f"),
        "estimated_target_exit_taker_fee_usdt": format(target_exit_fee_estimate, "f"),
        "estimated_funding_cost_usdt": format(funding_cost_estimate, "f"),
        "funding_rate": format(funding_rate, "f"),
        "funding_period_hours": format(funding_period_hours, "f"),
        "funding_next_time_ms": funding_next_time_ms,
        "funding_horizon_hours": os.getenv("SAMER_PREFLIGHT_FUNDING_HORIZON_HOURS", "24"),
        "funding_periods_assumed": funding_periods,
        "estimated_slippage_rate_each_side": format(slippage_rate, "f"),
        "effective_entry_price_estimate": format(effective_entry, "f"),
        "effective_stop_price_estimate": format(effective_stop, "f"),
        "effective_target_price_estimate": format(effective_target, "f"),
        "estimated_net_loss_usdt": format(net_loss_estimate, "f"),
        "estimated_net_reward_usdt": format(net_reward_estimate, "f"),
        "estimated_net_reward_risk_ratio": format(net_reward_risk_ratio, "f"),
        "minimum_net_reward_risk_ratio": format(MIN_NET_REWARD_RISK_RATIO, "f"),
        "open_taker_fee_rate": format(open_taker_fee_rate, "f"),
        "close_taker_fee_rate": format(close_taker_fee_rate, "f"),
        "existing_open_risk_usdt": format(existing_open_risk, "f"),
        "daily_pnl_basis": "DISABLED",
        "daily_pnl_usdt": "DISABLED",
        "financial_advice": financial_advice,
        "risk_decision": {
            "approved": risk_decision.approved,
            "reasons": list(risk_decision.reasons),
            "risk_amount_usdt": risk_decision.risk_amount,
            "notional_usdt": risk_decision.notional,
            "required_margin_usdt": risk_decision.required_margin,
        },
        "notional_usdt": format(notional, "f"),
        "required_margin_at_configured_leverage_usdt": format(required_margin, "f"),
        "risk_limits": {
            **risk_policy_report(),
            "automatic_limits": "adaptive_per_trade_and_aggregate_risk_plus_durable_equity_drawdown",
            "daily_drawdown_pct": format(adaptive_risk.daily_drawdown_pct, "f"),
            "peak_drawdown_pct": format(adaptive_risk.peak_drawdown_pct, "f"),
            "aggregate_open_risk_pct": format(adaptive_risk.aggregate_risk_pct, "f"),
            "adaptive_size_multiplier": format(adaptive_risk.size_multiplier, "f"),
            "aggregate_size_multiplier": format(adaptive_risk.aggregate_size_multiplier, "f"),
            "drawdown_size_multiplier": format(adaptive_risk.drawdown_size_multiplier, "f"),
            "correlation_risk_multiplier": format(adaptive_risk.correlation_risk_multiplier, "f"),
            "correlation_risk": signal.get("correlation_risk"),
            "risk_reason": adaptive_risk.reason,
            "max_leverage": format(policy.max_leverage, "f"),
            "max_single_position_notional_pct": None,
            "quantity_policy": "minimum_exchange_quantity_must_fit_adaptive_per_trade_risk_and_remaining_5pct_portfolio_headroom_and_margin",
            "minimum_sizing_exception_used": False,
            "minimum_compliant_quantity_underlying": format(minimum_underlying_compliant, "f"),
            "effective_candidate_risk_budget_usdt": format(effective_risk_budget, "f"),
            "margin_headroom_reserve_multiple": format(LIVE_MARGIN_HEADROOM_MULTIPLE, "f"),
        },
        "snapshot_age_seconds": format(fetch_duration, "f"),
        "snapshot_fetch_duration_seconds": format(fetch_duration, "f"),
        "snapshot_freshness_basis": "fresh_exchange_reads_completed_on_this_request",
        "live_order_submitted": False,
        "note": "Sizing and account preflight only; no exchange order was submitted.",
    }
