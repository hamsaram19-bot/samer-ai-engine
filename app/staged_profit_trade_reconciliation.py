"""Strict trade-history reconciliation for a current Toobit position lifecycle.

The caller must prove that the queried trade-history pages cover the complete
available interval. This module is pure: no HTTP, persistence, or mutations.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Mapping


class TradeLifecycleReconciliationError(ValueError):
    """Trade history cannot prove one current, bot-owned position lifecycle."""


def _decimal(value: Any, field: str, *, allow_zero: bool = False) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise TradeLifecycleReconciliationError(f"invalid_{field}")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise TradeLifecycleReconciliationError(f"invalid_{field}") from None
    if not result.is_finite() or result < 0 or (not allow_zero and result == 0):
        raise TradeLifecycleReconciliationError(f"invalid_{field}")
    return result


def _signed_decimal(value: Any, field: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise TradeLifecycleReconciliationError(f"invalid_{field}")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise TradeLifecycleReconciliationError(f"invalid_{field}") from None
    if not result.is_finite():
        raise TradeLifecycleReconciliationError(f"invalid_{field}")
    return result


def reconcile_current_position_trade_lifecycle(
    *,
    symbol: str,
    position_side: str,
    exchange_contracts: Any,
    exchange_average_price: Any,
    price_tick: Any,
    entry_exchange_order_id: str,
    trades: Iterable[Mapping[str, Any]],
    history_complete: bool,
    authorized_close_order_ids: Iterable[str] = (),
) -> dict[str, Any]:
    """Prove the current non-flat position run begins with the SAMER entry order.

    V1 trade side values are explicit: BUY_OPEN/SELL_OPEN add LONG/SHORT;
    BUY_CLOSE/SELL_CLOSE reduce SHORT/LONG. Every close fill in the active
    lifecycle must belong to a caller-authorized protection/staged-close order.
    Quantity and weighted average opening price must match the exchange snapshot.
    """
    normalized_symbol = str(symbol or "").strip().upper()
    normalized_side = str(position_side or "").strip().upper()
    entry_order_id = str(entry_exchange_order_id or "").strip()
    if not normalized_symbol or normalized_side not in {"LONG", "SHORT"} or not entry_order_id:
        raise TradeLifecycleReconciliationError("invalid_position_lifecycle_identity")
    if history_complete is not True:
        raise TradeLifecycleReconciliationError("trade_history_coverage_incomplete")

    target_qty = _decimal(exchange_contracts, "exchange_contracts")
    target_avg = _decimal(exchange_average_price, "exchange_average_price")
    tick = _decimal(price_tick, "price_tick")
    allowed_close_ids = {str(item).strip() for item in authorized_close_order_ids if str(item).strip()}

    by_id: dict[str, dict[str, Any]] = {}
    for raw in trades:
        if not isinstance(raw, Mapping):
            raise TradeLifecycleReconciliationError("invalid_trade_record")
        trade_symbol = str(raw.get("symbol") or "").strip().upper()
        if trade_symbol != normalized_symbol:
            continue
        side = str(raw.get("side") or "").strip().upper()
        if side not in {"BUY_OPEN", "SELL_OPEN", "BUY_CLOSE", "SELL_CLOSE"}:
            raise TradeLifecycleReconciliationError("unsupported_trade_side")
        trade_position_side = (
            "LONG" if side in {"BUY_OPEN", "SELL_CLOSE"} else "SHORT"
        )
        if trade_position_side != normalized_side:
            continue

        trade_id = str(raw.get("id") or "").strip()
        order_id = str(raw.get("orderId") or "").strip()
        if not trade_id.isdigit() or int(trade_id) <= 0 or not order_id:
            raise TradeLifecycleReconciliationError("trade_identity_missing")
        try:
            timestamp = int(str(raw.get("time")))
        except (TypeError, ValueError):
            raise TradeLifecycleReconciliationError("invalid_trade_timestamp") from None
        if timestamp <= 0:
            raise TradeLifecycleReconciliationError("invalid_trade_timestamp")
        qty = _decimal(raw.get("qty"), "trade_quantity")
        price = _decimal(raw.get("price"), "trade_price")
        asset = str(raw.get("commissionAsset") or "").strip().upper()
        if asset != "USDT":
            raise TradeLifecycleReconciliationError("unsupported_trade_fee_asset")
        commission = _decimal(raw.get("commission"), "trade_commission", allow_zero=True)
        rebate = _decimal(raw.get("makerRebate", "0"), "trade_maker_rebate", allow_zero=True)
        if rebate > commission:
            raise TradeLifecycleReconciliationError("maker_rebate_exceeds_commission")
        realized = _signed_decimal(raw.get("realizedPnl", "0"), "trade_realized_pnl")
        item = {
            "id": trade_id, "order_id": order_id, "time": timestamp,
            "side": side, "qty": qty, "price": price,
            "commission": commission, "maker_rebate": rebate,
            "net_commission": commission - rebate, "realized_pnl": realized,
        }
        previous = by_id.get(trade_id)
        if previous is not None and previous != item:
            raise TradeLifecycleReconciliationError("conflicting_duplicate_trade_id")
        by_id[trade_id] = item

    # Toobit IDs are numeric and trades sharing a millisecond must be
    # replayed in exchange ID order, not lexicographic string order ("10" < "9").
    ordered = sorted(by_id.values(), key=lambda row: (row["time"], int(row["id"])))
    if not ordered:
        raise TradeLifecycleReconciliationError("trade_history_empty")

    quantity = Decimal("0")
    average = Decimal("0")
    active: dict[str, Any] | None = None
    for trade in ordered:
        is_open = trade["side"] in {"BUY_OPEN", "SELL_OPEN"}
        if is_open:
            if quantity == 0:
                active = {
                    "first_open_time_ms": trade["time"],
                    "opening_order_ids": set(),
                    "close_order_ids": set(),
                    "initial_open_quantity": Decimal("0"),
                    "trade_count": 0,
                    "opening_fee": Decimal("0"),
                    "closing_fee": Decimal("0"),
                    "maker_rebate": Decimal("0"),
                    "realized_pnl": Decimal("0"),
                }
                average = Decimal("0")
            if active is None:
                raise TradeLifecycleReconciliationError("position_lifecycle_state_corrupt")
            average = ((quantity * average) + (trade["qty"] * trade["price"])) / (quantity + trade["qty"])
            quantity += trade["qty"]
            active["initial_open_quantity"] += trade["qty"]
            active["opening_order_ids"].add(trade["order_id"])
            active["opening_fee"] += trade["net_commission"]
        else:
            if active is None or quantity <= 0 or trade["qty"] > quantity:
                raise TradeLifecycleReconciliationError("close_fill_exceeds_open_position")
            quantity -= trade["qty"]
            active["close_order_ids"].add(trade["order_id"])
            active["closing_fee"] += trade["net_commission"]
            active["realized_pnl"] += trade["realized_pnl"]
            if quantity == 0:
                active = None
                average = Decimal("0")
        if active is not None:
            active["trade_count"] += 1
            active["maker_rebate"] += trade["maker_rebate"]

    if quantity <= 0 or active is None:
        raise TradeLifecycleReconciliationError("no_current_open_trade_lifecycle")
    if active["opening_order_ids"] != {entry_order_id}:
        raise TradeLifecycleReconciliationError("current_lifecycle_not_owned_by_entry_order")
    if not active["close_order_ids"].issubset(allowed_close_ids):
        raise TradeLifecycleReconciliationError("unrecognized_close_order_in_active_lifecycle")
    if quantity != target_qty:
        raise TradeLifecycleReconciliationError("trade_quantity_differs_from_exchange_position")
    if abs(average - target_avg) > tick:
        raise TradeLifecycleReconciliationError("trade_average_price_differs_from_exchange_position")

    return {
        "verified": True,
        "symbol": normalized_symbol,
        "position_side": normalized_side,
        "entry_exchange_order_id": entry_order_id,
        "first_open_time_ms": active["first_open_time_ms"],
        "current_contracts": str(quantity),
        "initial_open_quantity": str(active["initial_open_quantity"]),
        "weighted_average_open_price": str(average),
        "exchange_average_price": str(target_avg),
        "opening_order_ids": sorted(active["opening_order_ids"]),
        "authorized_close_order_ids": sorted(active["close_order_ids"]),
        "trade_count": active["trade_count"],
        "opening_net_commission_usdt": str(active["opening_fee"]),
        "closing_net_commission_usdt": str(active["closing_fee"]),
        "maker_rebate_usdt": str(active["maker_rebate"]),
        "realized_pnl_from_close_trades": str(active["realized_pnl"]),
        "net_profit_calculation_ready": False,
        "net_profit_block_reason": "funding_attribution_and_exchange_pnl_fee_semantics_not_yet_verified",
    }
