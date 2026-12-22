"""Deterministic, read-only financial advisory engine for live trade preflight.

The advisor evaluates verified economics and account headroom, explains trade-offs,
and returns advice only. It never submits orders, changes risk limits, or overrides
the execution engine's independent exchange/risk gates.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Mapping


class FinancialAdvisorInputError(ValueError):
    """Required financial inputs are absent, malformed, or non-finite."""


def _decimal(value: Any, field: str, *, signed: bool = False) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise FinancialAdvisorInputError(f"invalid_{field}")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise FinancialAdvisorInputError(f"invalid_{field}") from None
    if not number.is_finite() or (not signed and number < 0):
        raise FinancialAdvisorInputError(f"invalid_{field}")
    return number


def _fmt(value: Decimal) -> str:
    return format(value.normalize(), "f")


def build_financial_advice(
    *,
    gross_reward_usdt: Any,
    net_reward_usdt: Any,
    net_loss_usdt: Any,
    entry_fee_usdt: Any,
    target_exit_fee_usdt: Any,
    funding_cost_usdt: Any,
    slippage_rate_each_side: Any,
    available_margin_usdt: Any,
    required_margin_usdt: Any,
    equity_usdt: Any,
    per_trade_risk_budget_usdt: Any | None,
    existing_open_risk_usdt: Any,
    portfolio_open_risk_limit_pct: Any | None,
    minimum_net_reward_risk_ratio: Any | None = "2.0",
    notional_usdt: Any | None = None,
    single_position_notional_limit_usdt: Any | None = None,
) -> dict[str, Any]:
    """Return a transparent financial opinion for a preflighted candidate.

    The score is a financial-setup quality score, not a probability of winning.
    No expected-value claim is made because a calibrated win probability is not
    supplied. This function is advisory-only and must not be used as an order gate.
    """
    gross_reward = _decimal(gross_reward_usdt, "gross_reward_usdt")
    net_reward = _decimal(net_reward_usdt, "net_reward_usdt", signed=True)
    net_loss = _decimal(net_loss_usdt, "net_loss_usdt")
    entry_fee = _decimal(entry_fee_usdt, "entry_fee_usdt")
    exit_fee = _decimal(target_exit_fee_usdt, "target_exit_fee_usdt")
    funding = _decimal(funding_cost_usdt, "funding_cost_usdt", signed=True)
    slippage = _decimal(slippage_rate_each_side, "slippage_rate_each_side")
    available = _decimal(available_margin_usdt, "available_margin_usdt", signed=True)
    required = _decimal(required_margin_usdt, "required_margin_usdt")
    equity = _decimal(equity_usdt, "equity_usdt")
    risk_budget = _decimal(per_trade_risk_budget_usdt, "per_trade_risk_budget_usdt") if per_trade_risk_budget_usdt is not None else None
    open_risk = _decimal(existing_open_risk_usdt, "existing_open_risk_usdt")
    portfolio_limit_pct = _decimal(portfolio_open_risk_limit_pct, "portfolio_open_risk_limit_pct") if portfolio_open_risk_limit_pct is not None else None
    minimum_rr = _decimal(minimum_net_reward_risk_ratio, "minimum_net_reward_risk_ratio") if minimum_net_reward_risk_ratio is not None else None
    if (notional_usdt is None) != (single_position_notional_limit_usdt is None):
        raise FinancialAdvisorInputError("incomplete_single_position_notional_inputs")
    notional = _decimal(notional_usdt, "notional_usdt") if notional_usdt is not None else None
    notional_limit = (
        _decimal(single_position_notional_limit_usdt, "single_position_notional_limit_usdt")
        if single_position_notional_limit_usdt is not None else None
    )
    notional_headroom = notional_limit - notional if notional is not None and notional_limit is not None else None

    if net_loss <= 0 or equity <= 0 or required <= 0 or (minimum_rr is not None and minimum_rr <= 0):
        raise FinancialAdvisorInputError("non_positive_financial_denominator")
    if slippage >= 1 or (portfolio_limit_pct is not None and portfolio_limit_pct > 1):
        raise FinancialAdvisorInputError("invalid_advisor_rate")
    net_rr = net_reward / net_loss
    cost_drag = gross_reward - net_reward
    cost_drag_pct = (cost_drag / gross_reward * 100) if gross_reward > 0 else Decimal("100")
    funding_burden_pct = (max(funding, Decimal("0")) / gross_reward * 100) if gross_reward > 0 else Decimal("100")
    margin_headroom = available / required
    projected_open_risk = open_risk + net_loss
    portfolio_risk_limit = equity * portfolio_limit_pct if portfolio_limit_pct is not None else None
    risk_headroom = portfolio_risk_limit - projected_open_risk if portfolio_risk_limit is not None else None
    budget_headroom = risk_budget - net_loss if risk_budget is not None else None

    score = Decimal("50")
    if minimum_rr is not None:
        score += min(Decimal("25"), max(Decimal("-35"), (net_rr - minimum_rr) * Decimal("12")))
    score += min(Decimal("12"), max(Decimal("-20"), (margin_headroom - Decimal("1")) * Decimal("12")))
    score -= min(Decimal("18"), max(Decimal("0"), cost_drag_pct - Decimal("5")) * Decimal("0.35"))
    score -= min(Decimal("12"), max(Decimal("0"), funding_burden_pct - Decimal("5")) * Decimal("0.25"))
    if notional_headroom is not None and notional_headroom < 0:
        score -= Decimal("15")
    score = max(Decimal("0"), min(Decimal("100"), score))

    concerns: list[str] = []
    recommendations: list[str] = [
        "Use net PnL after entry/exit fees, slippage and funding as the only profit measure.",
        "Recalculate costs and margin headroom from fresh exchange data before submission.",
        "After entry, monitor net unrealized PnL and protect gains with exchange-confirmed exits.",
    ]
    if net_reward <= 0:
        verdict = "UNFAVORABLE"
        concerns.append("modeled_net_reward_not_positive")
    elif (minimum_rr is not None and net_rr < minimum_rr) or (budget_headroom is not None and budget_headroom < 0) or (risk_headroom is not None and risk_headroom < 0) or (notional_headroom is not None and notional_headroom < 0):
        verdict = "CAUTION"
        if minimum_rr is not None and net_rr < minimum_rr:
            concerns.append("net_reward_risk_below_advisory_reference")
        if (budget_headroom is not None and budget_headroom < 0) or (risk_headroom is not None and risk_headroom < 0):
            concerns.append("risk_budget_headroom_insufficient")
        if notional_headroom is not None and notional_headroom < 0:
            concerns.append("single_position_notional_limit_exceeded")
    elif margin_headroom < Decimal("1.20"):
        verdict = "CAUTION"
        concerns.append("limited_available_margin_headroom")
    elif funding > 0 and funding_burden_pct >= Decimal("20"):
        verdict = "CAUTION"
        concerns.append("adverse_funding_consumes_material_reward")
    else:
        verdict = "FAVORABLE"
        concerns.append("modeled_economics_and_headroom_are_supportive")

    if funding < 0:
        recommendations.append("Funding is modeled as a credit; recheck its sign and settlement horizon before execution.")
    elif funding > 0:
        recommendations.append("Funding is a modeled cost; shorten holding time or reassess if the rate worsens.")
    if cost_drag_pct >= Decimal("20"):
        recommendations.append("Costs consume a material share of gross reward; compare execution quality and target distance.")
    if margin_headroom < Decimal("1.50"):
        recommendations.append("Avoid adding correlated exposure while margin headroom remains limited.")
    if notional_headroom is not None and notional_headroom < 0:
        recommendations.append("Do not increase size to satisfy an exchange minimum; retain the independent single-position notional ceiling.")
    if risk_headroom is not None and risk_budget is not None and risk_headroom < risk_budget * Decimal("0.25"):
        recommendations.append("Preserve remaining portfolio risk capacity; do not stack similar directional positions.")

    return {
        "engine": "SAMER_DETERMINISTIC_FINANCIAL_ADVISOR",
        "version": "1.0",
        "advisory_only": True,
        "execution_authority": "NONE",
        "verdict": verdict,
        "financial_setup_quality_score": _fmt(score),
        "score_is_win_probability": False,
        "net_reward_usdt": _fmt(net_reward),
        "net_loss_usdt": _fmt(net_loss),
        "net_reward_risk_ratio": _fmt(net_rr),
        "minimum_net_reward_risk_ratio": _fmt(minimum_rr) if minimum_rr is not None else None,
        "gross_reward_usdt": _fmt(gross_reward),
        "modeled_cost_drag_usdt": _fmt(cost_drag),
        "modeled_cost_drag_pct_of_gross_reward": _fmt(cost_drag_pct),
        "entry_fee_usdt": _fmt(entry_fee),
        "target_exit_fee_usdt": _fmt(exit_fee),
        "funding_cost_usdt": _fmt(funding),
        "funding_burden_pct_of_gross_reward": _fmt(funding_burden_pct),
        "slippage_rate_each_side": _fmt(slippage),
        "margin_headroom_multiple": _fmt(margin_headroom),
        "risk_budget_headroom_usdt": _fmt(budget_headroom) if budget_headroom is not None else None,
        "portfolio_risk_headroom_usdt": _fmt(risk_headroom) if risk_headroom is not None else None,
        "single_position_notional_usdt": _fmt(notional) if notional is not None else None,
        "single_position_notional_limit_usdt": _fmt(notional_limit) if notional_limit is not None else None,
        "single_position_notional_headroom_usdt": _fmt(notional_headroom) if notional_headroom is not None else None,
        "concerns": concerns,
        "recommendations": recommendations,
        "limitations": [
            "This is deterministic financial decision support, not a licensed human adviser.",
            "No win probability or guaranteed return is inferred from reward/risk.",
            "Actual fills, market impact, funding settlements and outages can differ from estimates.",
            "The trading engine retains final authority and all independent exchange/risk controls.",
        ],
    }
