"""Exact-match Toobit Spot order/trade reconciliation."""
from decimal import Decimal, InvalidOperation
from typing import Any
from app.toobit_spot_ledger import SQLiteSpotOrderLedger, SpotLedgerError
class SpotReconciliationError(RuntimeError): pass
_STATUS={"NEW":"OPEN","PARTIALLY_FILLED":"PARTIALLY_FILLED","FILLED":"FILLED","CANCELED":"CANCELED","REJECTED":"REJECTED","EXPIRED":"EXPIRED"}
def _decimal(value,field):
    try: d=Decimal(str(value))
    except (InvalidOperation,TypeError,ValueError): raise SpotReconciliationError("invalid_exchange_"+field) from None
    if not d.is_finite() or d<0: raise SpotReconciliationError("invalid_exchange_"+field)
    return d
def reconcile_exact_order(ledger:SQLiteSpotOrderLedger,idempotency_key:str,order:dict[str,Any],trades:list[dict[str,Any]]):
    local=ledger.get_order(idempotency_key)
    if local is None: raise SpotReconciliationError("local_spot_order_not_found")
    if not isinstance(order,dict) or not isinstance(trades,list): raise SpotReconciliationError("invalid_exchange_snapshot")
    if str(order.get("clientOrderId",""))!=local.client_order_id: raise SpotReconciliationError("exchange_client_order_id_mismatch")
    oid=str(order.get("orderId",""))
    if not oid: raise SpotReconciliationError("exchange_order_id_missing")
    if str(order.get("symbol","")).upper()!=local.symbol: raise SpotReconciliationError("exchange_symbol_mismatch")
    if str(order.get("side","")).upper()!=local.side: raise SpotReconciliationError("exchange_side_mismatch")
    state=_STATUS.get(str(order.get("status","")).upper())
    if state is None: raise SpotReconciliationError("unsupported_exchange_order_status")
    executed=_decimal(order.get("executedQty","0"),"executed_quantity")
    if executed>Decimal(local.quantity): raise SpotReconciliationError("exchange_cumulative_quantity_exceeds_order")
    # First persist exact order identity; fill insertion depends on this link.
    try: updated=ledger.record_exchange_update(idempotency_key=idempotency_key,state=state,exchange_order_id=oid,executed_quantity=executed)
    except SpotLedgerError as e: raise SpotReconciliationError(str(e)) from None
    accepted=ignored=0
    for t in trades:
        if not isinstance(t,dict): ignored+=1; continue
        side="BUY" if t.get("isBuyer") is True else "SELL" if t.get("isBuyer") is False else ""
        if str(t.get("orderId",""))!=oid or str(t.get("symbol","")).upper()!=local.symbol or side!=local.side:
            ignored+=1; continue
        qty=_decimal(t.get("qty"),"trade_quantity"); price=_decimal(t.get("price"),"trade_price")
        fee=_decimal(t.get("commission","0"),"trade_commission"); tid=str(t.get("id","")); asset=str(t.get("commissionAsset","")).upper()
        if not tid or not asset or qty<=0 or price<=0: raise SpotReconciliationError("incomplete_exact_trade_record")
        try: inserted=ledger.record_fill(exchange_trade_id=tid,exchange_order_id=oid,client_order_id=local.client_order_id,symbol=local.symbol,side=local.side,quantity=qty,price=price,quote_quantity=qty*price,commission=fee,commission_asset=asset,trade_time=str(t.get("time","")) or None)
        except SpotLedgerError as e: raise SpotReconciliationError(str(e)) from None
        accepted+=int(inserted)
    fills=ledger.list_fills(oid); total=sum((_decimal(x["quantity"],"stored_fill_quantity") for x in fills),Decimal("0"))
    return {"state":updated.state,"exchange_order_id":oid,"executed_quantity":str(executed),"new_fills_recorded":accepted,"unmatched_trade_rows":ignored,"recorded_fill_quantity":str(total),"fills_complete":total==executed,"accounting_complete":False,"accounting_note":"commission_asset_conversion_and_fifo_cost_basis_not_yet_integrated"}
