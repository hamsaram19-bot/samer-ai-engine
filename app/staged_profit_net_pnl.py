"""Strict net-profit accounting for staged exits.

All PnL/fee inputs are USDT values. This module verifies the exchange's
unrealized PnL against contract geometry and reconciles realized-PnL fee
semantics against complete trade fills before returning net profit.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_DOWN
from typing import Any


class NetProfitAccountingError(ValueError):
    """Net profit cannot be calculated from complete, consistent evidence."""


def _decimal(value: Any, field: str, *, signed: bool = False, zero_ok: bool = True) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise NetProfitAccountingError(f"invalid_{field}")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise NetProfitAccountingError(f"invalid_{field}") from None
    if not result.is_finite() or (not signed and result < 0) or (not zero_ok and result == 0):
        raise NetProfitAccountingError(f"invalid_{field}")
    return result


def _matches_reported_precision(reported: Decimal, expected: Decimal) -> bool:
    """Match Toobit's truncation toward zero at the precision it reports."""
    exponent = reported.as_tuple().exponent
    if reported == 0 and exponent >= 0 and expected != 0:
        return False
    quantum = Decimal(1).scaleb(exponent)
    return expected.quantize(quantum, rounding=ROUND_DOWN) == reported


def calculate_verified_net_profit_after_costs(
    *,
    position_side: str,
    position_contracts: Any,
    average_entry_price: Any,
    mark_price: Any,
    contract_multiplier: Any,
    exchange_unrealized_pnl: Any,
    exchange_realized_pnl: Any,
    trade_realized_pnl: Any,
    opening_net_commission: Any,
    closing_net_commission: Any,
    funding_cashflow: Any,
    estimated_exit_fee: Any,
    estimated_exit_slippage_cost: Any,
    trade_history_complete: bool,
    funding_attribution_verified: bool,
    pnl_tolerance: Any = "0.000001",
) -> dict[str, Any]:
    """Return net PnL only when all source and accounting invariants reconcile.

    Toobit position realizedPnL is accepted only if it matches either the
    trade-fill realized PnL before fees or that same PnL net of all recorded
    opening/closing commissions and rebates. Both realized and unrealized
    exchange PnL are checked at the decimal scale actually reported by Toobit,
    which truncates toward zero. A small explicit tolerance remains for
    documented serialization noise; it is not widened to hide mismatches.
    Estimated remaining exit fee and slippage are mandatory.
    """
    side = str(position_side or "").strip().upper()
    if side not in {"LONG", "SHORT"}:
        raise NetProfitAccountingError("invalid_position_side")
    if trade_history_complete is not True:
        raise NetProfitAccountingError("trade_history_incomplete")
    if funding_attribution_verified is not True:
        raise NetProfitAccountingError("funding_attribution_unverified")

    qty = _decimal(position_contracts, "position_contracts", zero_ok=False)
    avg = _decimal(average_entry_price, "average_entry_price", zero_ok=False)
    mark = _decimal(mark_price, "mark_price", zero_ok=False)
    multiplier = _decimal(contract_multiplier, "contract_multiplier", zero_ok=False)
    exchange_unrealized = _decimal(exchange_unrealized_pnl, "exchange_unrealized_pnl", signed=True)
    exchange_realized = _decimal(exchange_realized_pnl, "exchange_realized_pnl", signed=True)
    trade_realized = _decimal(trade_realized_pnl, "trade_realized_pnl", signed=True)
    opening_fee = _decimal(opening_net_commission, "opening_net_commission")
    closing_fee = _decimal(closing_net_commission, "closing_net_commission")
    funding = _decimal(funding_cashflow, "funding_cashflow", signed=True)
    exit_fee = _decimal(estimated_exit_fee, "estimated_exit_fee")
    exit_slippage = _decimal(estimated_exit_slippage_cost, "estimated_exit_slippage_cost")
    tolerance = _decimal(pnl_tolerance, "pnl_tolerance", zero_ok=False)

    price_delta = mark - avg if side == "LONG" else avg - mark
    expected_unrealized = qty * multiplier * price_delta
    if not _matches_reported_precision(exchange_unrealized, expected_unrealized):
        exponent = exchange_unrealized.as_tuple().exponent
        expected_truncated = expected_unrealized.quantize(
            Decimal(1).scaleb(exponent), rounding=ROUND_DOWN
        )
        raise NetProfitAccountingError(
            "exchange_unrealized_pnl_geometry_mismatch:"
            f"reported={exchange_unrealized};expected={expected_unrealized};"
            f"expected_truncated={expected_truncated};"
            f"qty={qty};multiplier={multiplier};avg={avg};mark={mark}"
        )

    historical_net_commission = opening_fee + closing_fee
    realized_if_net = trade_realized - historical_net_commission
    matches_gross = (
        _matches_reported_precision(exchange_realized, trade_realized)
        or abs(exchange_realized - trade_realized) <= tolerance
    )
    matches_net = (
        _matches_reported_precision(exchange_realized, realized_if_net)
        or abs(exchange_realized - realized_if_net) <= tolerance
    )
    if matches_gross and matches_net:
        if historical_net_commission > tolerance:
            raise NetProfitAccountingError("realized_pnl_fee_basis_ambiguous")
        realized_basis = "GROSS_EQ_NET_ZERO_FEES"
        historical_fee_deduction = Decimal("0")
    elif matches_net:
        realized_basis = "NET_OF_RECORDED_TRADING_FEES"
        historical_fee_deduction = Decimal("0")
    elif matches_gross:
        realized_basis = "BEFORE_RECORDED_TRADING_FEES"
        historical_fee_deduction = historical_net_commission
    else:
        raise NetProfitAccountingError(
            "exchange_realized_pnl_trade_history_mismatch:"
            f"exchange={exchange_realized};trade={trade_realized};"
            f"fees={historical_net_commission};funding={funding}"
        )

    net = (
        exchange_realized + exchange_unrealized + funding
        - historical_fee_deduction - exit_fee - exit_slippage
    )
    return {
        "verified": True,
        "position_side": side,
        "exchange_realized_pnl": str(exchange_realized),
        "exchange_unrealized_pnl": str(exchange_unrealized),
        "expected_unrealized_pnl": str(expected_unrealized),
        "realized_pnl_fee_basis": realized_basis,
        "historical_fee_deduction": str(historical_fee_deduction),
        "funding_cashflow": str(funding),
        "estimated_exit_fee": str(exit_fee),
        "estimated_exit_slippage_cost": str(exit_slippage),
        "net_profit_after_costs": str(net),
    }
