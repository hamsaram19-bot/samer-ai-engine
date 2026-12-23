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
    available = _d(usdt_balance.get("availableBalance"), "available_margin", signed=True)
    position_margin = _d(usdt_balance.get("positionMargin"), "position_margin")
    order_margin = _d(usdt_balance.get("orderMargin"), "order_margin")
    cross_upnl = _d(usdt_balance.get("crossUnRealizedPnl"), "cross_unrealized_pnl", signed=True)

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
        margin_type = str(getattr(position, "margin_type", "")).upper()
        if not getattr(position, "unrealized_pnl_reported", False) or margin_type not in {"CROSS", "CROSSED", "ISOLATED"}:
            unknown.append(symbol)
            continue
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
    # Suppress account-wide exposure totals if any open position is unpriced.
    # Toobit V1 futures balance does not expose a canonical equity field.
    gross = long_notional + short_notional if complete else None
    net = long_notional - short_notional if complete else None
    total_unrealized = unrealized if complete else None
    committed_margin = position_margin + order_margin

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
        "equity_usdt": None,
        "equity_status": "NOT_EXPOSED_BY_TOOBIT_V1_FUTURES_BALANCE",
        "position_unrealized_pnl_usdt": format(total_unrealized, "f") if total_unrealized is not None else None,
        "exchange_cross_unrealized_pnl_usdt": format(cross_upnl, "f"),
        "long_notional_usdt": format(long_notional, "f") if complete else None,
        "short_notional_usdt": format(short_notional, "f") if complete else None,
        "gross_notional_usdt": format(gross, "f") if gross is not None else None,
        "net_directional_notional_usdt": format(net, "f") if net is not None else None,
        "position_margin_usdt": format(position_margin, "f"),
        "order_margin_usdt": format(order_margin, "f"),
        "total_committed_margin_usdt": format(committed_margin, "f"),
        "estimated_initial_margin_usdt": format(estimated_margin, "f") if complete else None,
        "estimated_gross_leverage": None,
        "estimated_margin_utilization_pct": None,
        "stop_loss_risk_usdt": None,
        "stop_loss_risk_status": "UNKNOWN_UNTIL_EACH_EXCHANGE_STOP_LINK_IS_VERIFIED",
        "positions": rows,
        "limitations": [
            "Notional uses Toobit contract multipliers and current mark prices.",
            "Toobit V1 futures balance does not expose a canonical equity field; equity is intentionally unavailable rather than synthesized.",
            "Wallet balance, available balance, position margin, order margin and cross unrealized PnL are read directly from the authenticated exchange balance response.",
            "Per-position margin is estimated as notional divided by position leverage; exchange-reported aggregate position/order margin is shown separately.",
            "Stop-loss risk is intentionally unknown until each protective order is uniquely linked and verified.",
            "This endpoint is read-only and does not change risk settings, leverage, orders, or positions."
        ],
    }

def verified_equity_from_analytics(report: Mapping[str, Any]) -> Decimal:
    """Verify wallet plus all position uPnL; reconcile cross PnL before risk snapshots."""
    if not isinstance(report, Mapping) or report.get("status") != "complete":
        raise PortfolioAnalyticsError("portfolio_snapshot_incomplete")
    wallet = _d(report.get("wallet_balance_usdt"), "wallet_balance")
    cross_balance = _d(report.get("exchange_cross_unrealized_pnl_usdt"), "cross_unrealized_pnl", signed=True)
    rows = report.get("positions")
    if not isinstance(rows, list):
        raise PortfolioAnalyticsError("portfolio_position_rows_invalid")
    total_unrealized = Decimal("0")
    cross_unrealized = Decimal("0")
    for row in rows:
        if not isinstance(row, Mapping):
            raise PortfolioAnalyticsError("portfolio_position_row_invalid")
        pnl = _d(row.get("unrealized_pnl_usdt"), "position_unrealized_pnl", signed=True)
        margin_type = str(row.get("margin_type") or "").upper()
        if margin_type not in {"CROSS", "CROSSED", "ISOLATED"}:
            raise PortfolioAnalyticsError("position_margin_type_unverified")
        total_unrealized += pnl
        if margin_type in {"CROSS", "CROSSED"}:
            cross_unrealized += pnl
    tolerance = max(Decimal("0.01"), abs(cross_balance) * Decimal("0.01"))
    if abs(cross_unrealized - cross_balance) > tolerance:
        raise PortfolioAnalyticsError("cross_unrealized_pnl_mismatch")
    equity = wallet + total_unrealized
    if equity <= 0:
        raise PortfolioAnalyticsError("non_positive_verified_equity")
    return equity
