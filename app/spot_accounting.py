"""Fee-aware FIFO Spot realized-PnL accounting.

No exchange rates are inferred. Fees paid in a third asset require an explicit
asset-to-quote conversion rate supplied by a trusted, timestamped market-data
caller. Results remain incomplete if any required rate or fill is unavailable.
"""
from __future__ import annotations

from collections import deque
from decimal import Decimal, InvalidOperation
from typing import Any


class SpotAccountingError(RuntimeError):
    pass


def _d(value: Any, field: str, *, allow_zero: bool = False) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise SpotAccountingError(f"invalid_{field}") from None
    if not number.is_finite() or (number < 0 if allow_zero else number <= 0):
        raise SpotAccountingError(f"invalid_{field}")
    return number


def fifo_net_realized_pnl(fills: list[dict[str, Any]], *, base_asset: str,
                          quote_asset: str,
                          fee_to_quote_rates: dict[str, Any] | None = None) -> dict[str, Any]:
    base, quote = base_asset.upper(), quote_asset.upper()
    if not base or not quote or base == quote:
        raise SpotAccountingError("distinct_base_and_quote_assets_required")
    rates = {str(k).upper(): _d(v, "fee_conversion_rate")
             for k, v in (fee_to_quote_rates or {}).items()}
    rates[quote] = Decimal("1")
    ordered = sorted(fills, key=lambda row: (str(row.get("trade_time") or ""),
                                             str(row.get("exchange_trade_id") or "")))
    lots: deque[list[Decimal]] = deque()  # [remaining base quantity, quote cost]
    realized = Decimal("0")
    gross_buy_quote = Decimal("0")
    gross_sell_quote = Decimal("0")
    total_fee_quote = Decimal("0")
    buy_qty = Decimal("0")
    sell_qty = Decimal("0")
    fees_by_asset: dict[str, Decimal] = {}
    for fill in ordered:
        if not isinstance(fill, dict):
            raise SpotAccountingError("invalid_fill_record")
        side = str(fill.get("side", "")).upper()
        if side not in {"BUY", "SELL"}:
            raise SpotAccountingError("invalid_fill_side")
        qty = _d(fill.get("quantity"), "fill_quantity")
        price = _d(fill.get("price"), "fill_price")
        quote_qty = _d(fill.get("quote_quantity"), "fill_quote_quantity")
        fee = _d(fill.get("commission", "0"), "commission", allow_zero=True)
        fee_asset = str(fill.get("commission_asset", "")).upper()
        if not fee_asset:
            raise SpotAccountingError("commission_asset_missing")
        if abs(quote_qty - qty * price) > max(Decimal("1e-18"), quote_qty * Decimal("1e-12")):
            raise SpotAccountingError("fill_quote_value_inconsistent")
        if fee_asset == base:
            fee_value = fee * price
        else:
            rate = rates.get(fee_asset)
            if rate is None:
                return {
                    "complete": False, "reason": "missing_fee_asset_conversion_rate",
                    "missing_fee_asset": fee_asset, "realized_pnl_quote": None,
                    "open_base_quantity": str(sum((lot[0] for lot in lots), Decimal("0"))),
                }
            fee_value = fee * rate
        total_fee_quote += fee_value
        fees_by_asset[fee_asset] = fees_by_asset.get(fee_asset, Decimal("0")) + fee
        if side == "BUY":
            net_base = qty - (fee if fee_asset == base else Decimal("0"))
            if net_base <= 0:
                raise SpotAccountingError("base_fee_consumes_entire_buy_fill")
            quote_cost = quote_qty + (fee_value if fee_asset != base else Decimal("0"))
            lots.append([net_base, quote_cost])
            gross_buy_quote += quote_qty
            buy_qty += net_base
            continue
        consumed_base = qty + (fee if fee_asset == base else Decimal("0"))
        remaining = consumed_base
        cost_basis = Decimal("0")
        while remaining > 0 and lots:
            lot_qty, lot_cost = lots[0]
            take = min(remaining, lot_qty)
            allocated_cost = lot_cost * take / lot_qty
            cost_basis += allocated_cost
            lot_qty -= take
            lot_cost -= allocated_cost
            remaining -= take
            if lot_qty == 0:
                lots.popleft()
            else:
                lots[0] = [lot_qty, lot_cost]
        if remaining > 0:
            raise SpotAccountingError("sell_exceeds_fifo_inventory")
        net_proceeds = quote_qty - (fee_value if fee_asset != base else Decimal("0"))
        # Base-asset sell fees consume extra inventory; their quote value is an
        # economic cost even though they are not paid from quote proceeds.
        if fee_asset == base:
            net_proceeds -= fee_value
        realized += net_proceeds - cost_basis
        gross_sell_quote += quote_qty
        sell_qty += consumed_base
    open_qty = sum((lot[0] for lot in lots), Decimal("0"))
    open_cost = sum((lot[1] for lot in lots), Decimal("0"))
    return {
        "complete": True,
        "base_asset": base,
        "quote_asset": quote,
        "realized_pnl_quote": str(realized),
        "gross_buy_quote": str(gross_buy_quote),
        "gross_sell_quote": str(gross_sell_quote),
        "fees_quote_equivalent": str(total_fee_quote),
        "fees_by_asset": {asset: str(amount) for asset, amount in fees_by_asset.items()},
        "net_bought_base": str(buy_qty),
        "net_sold_base_including_base_fees": str(sell_qty),
        "open_base_quantity": str(open_qty),
        "open_fifo_cost_quote": str(open_cost),
        "method": "FIFO",
    }
