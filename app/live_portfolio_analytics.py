"""Read-only portfolio analytics for authenticated Toobit USDT-M positions."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Sequence


class PortfolioAnalyticsError(ValueError):
    pass


def _d(value: Any, field: str, *, signed: bool = False) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise PortfolioAnalyticsError(f"invalid_{field}")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise PortfolioAnalyticsError(f"invalid_{field}") from None
    if not result.is_finite() or (not signed and result < 0):
        raise PortfolioAnalyticsError(f"invalid_{field}")
    return result


def build_live_portfolio_analytics(
    *,
    usdt_balance: Mapping[str, Any],
    positions: Sequence[Any],
    contract_multipliers: Mapping[str, Any],
    checked_at: str,
) -> dict[str, Any]:
    """Summarize exchange-wide exposure; never infer stop risk or mutate orders."""
    wallet = _d(usdt_balance.get("balance"), "wallet_balance")
    available = _d(usdt_balance.get("availableBalance"), "available_margin")
    cross_upnl = _d(usdt_balance.get("crossUnRealizedPnl", "0"), "cross_unrealized_pnl", signed=True)

    rows = []
    unknown = []
    long_notional = Decimal("0")
    short_notional = Decimal("0")
    unrealized = Decimal("0")
    estimated_margin = Decimal("0")
    for position in positions:
        symbol = str(getattr(position, "symbol", "")).upper()
        side = str(getattr(position, "side", "")).upper()
        contracts = _d(getattr(position, "contracts", None), "contracts")
        mark = _d(getattr(position, "mark_price", None), "mark_price")
        leverage = _d(getattr(position, "leverage", None), "leverage")
        pnl = _d(getattr(position, "unrealized_pnl", None), "unrealized_pnl", signed=True)
        multiplier_raw = contract_multipliers.get(symbol)
        if multiplier_raw is None:
            unknown.append(symbol)
            continue
        multiplier = _d(multiplier_raw, "contract_multiplier")
        if multiplier <= 0 or leverage <= 0 or contracts <= 0 or mark <= 0:
            unknown.append(symbol)
            continue
        notional = contracts * multiplier * mark
        margin = notional / leverage
        unrealized += pnl
        estimated_margin += margin
        if side == "LONG":
            long_notional += notional
        elif side == "SHORT":
            short_notional += notional
        else:
            unknown.append(symbol)
            continue
        rows.append({
            "symbol": symbol,
            "side": side,
            "contracts": format(contracts, "f"),
            "contract_multiplier": format(multiplier, "f"),
            "mark_price": format(mark, "f"),
            "notional_usdt": format(notional, "f"),
            "leverage": format(leverage, "f"),
            "estimated_initial_margin_usdt": format(margin, "f"),
            "unrealized_pnl_usdt": format(pnl, "f"),
            "margin_type": str(getattr(position, "margin_type", "UNKNOWN")),
        })

    complete = not unknown
    # Account-wide totals must never look complete when even one position
    # cannot be priced or validated. Keep exact exchange balance fields and
    # per-position rows, but suppress aggregate estimates for partial snapshots.
    equity_estimate = wallet + unrealized if complete else None
    gross = long_notional + short_notional if complete else None
    net = long_notional - short_notional if complete else None
    total_unrealized = unrealized if complete else None
    total_margin = estimated_margin if complete else None
    margin_utilization = None
    gross_leverage = None
    if complete and equity_estimate is not None and equity_estimate > 0:
        gross_leverage = gross / equity_estimate
        if available <= equity_estimate:
            margin_utilization = (equity_estimate - available) / equity_estimate * Decimal("100")

    rows.sort(key=lambda row: Decimal(row["notional_usdt"]), reverse=True)
    return {
        "status": "complete" if not unknown else "partial",
        "mode": "READ_ONLY_LIVE_PORTFOLIO_ANALYTICS",
        "checked_at": checked_at,
        "position_count": len(positions),
        "priced_position_count": len(rows),
        "unpriced_or_unverified_symbols": sorted(set(unknown)),
        "wallet_balance_usdt": format(wallet, "f"),
        "available_margin_usdt": format(available, "f"),
        "estimated_equity_usdt": format(equity_estimate, "f") if equity_estimate is not None else None,
        "position_unrealized_pnl_usdt": format(total_unrealized, "f") if total_unrealized is not None else None,
        "exchange_cross_unrealized_pnl_usdt": format(cross_upnl, "f"),
        "long_notional_usdt": format(long_notional, "f") if complete else None,
        "short_notional_usdt": format(short_notional, "f") if complete else None,
        "gross_notional_usdt": format(gross, "f") if gross is not None else None,
        "net_directional_notional_usdt": format(net, "f") if net is not None else None,
        "estimated_initial_margin_usdt": format(total_margin, "f") if total_margin is not None else None,
        "estimated_gross_leverage": format(gross_leverage, "f") if gross_leverage is not None else None,
        "estimated_margin_utilization_pct": format(margin_utilization, "f") if margin_utilization is not None else None,
        "stop_loss_risk_usdt": None,
        "stop_loss_risk_status": "UNKNOWN_UNTIL_EACH_EXCHANGE_STOP_LINK_IS_VERIFIED",
        "positions": rows,
        "limitations": [
            "Notional uses Toobit contract multipliers and current mark prices.",
            "Estimated equity is wallet balance plus parsed open-position unrealized PnL; it is not a substitute for the exchange account equity field.",
            "Initial margin is estimated as notional divided by position leverage; cross/isolated margin and open orders can differ.",
            "Stop-loss risk is intentionally unknown until each protective order is uniquely linked and verified.",
            "This endpoint is read-only and does not change risk settings, leverage, orders, or positions."
        ],
    }
