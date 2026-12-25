"""Spot-only long engine reusing SAMER's validated regime-aware multi-model signals.

This module never submits orders. It converts a shared multi-model signal into
Spot-specific sizing and protection levels using quote inventory, stop distance,
fees, slippage, spread and portfolio risk headroom.
"""
from __future__ import annotations
from decimal import Decimal, InvalidOperation, ROUND_DOWN
import math
from typing import Any

from app.adaptive_market_analysis import validate_closed_candle_sequence
from app.adaptive_strategy_engine import select_regime_aware_strategy

INTERVAL_MS=900_000


class SpotStrategyError(ValueError): pass


def _d(value:Any,field:str,allow_zero:bool=False)->Decimal:
    try: number=Decimal(str(value))
    except (InvalidOperation,TypeError,ValueError): raise SpotStrategyError("invalid_"+field) from None
    if not number.is_finite() or (number<0 if allow_zero else number<=0):
        raise SpotStrategyError("invalid_"+field)
    return number


def _floor_step(value:Decimal,step:Decimal)->Decimal:
    return (value/step).to_integral_value(rounding=ROUND_DOWN)*step


def evaluate_spot_candidate(*,candles:list[dict[str,Any]],now_ms:int,
    quote_balance:Any,equity:Any,existing_open_risk:Any,
    orderbook_imbalance:Any=None,trade_flow_imbalance:Any=None,
    spread_bps:Any=0,fee_bps_per_side:Any=5,slippage_bps_per_side:Any=2,
    per_trade_risk_pct:Any="0.5",max_portfolio_risk_pct:Any="5",
    max_quote_allocation_pct:Any="10",min_notional:Any="5",
    quantity_step:Any="0.0001",price_tick:Any="0.01",
    stop_atr_multiple:Any="1.5",reward_risk_ratio:Any="2")->dict[str,Any]:
    eq=_d(equity,"equity"); quote=_d(quote_balance,"quote_balance",True)
    open_risk=_d(existing_open_risk,"existing_open_risk",True)
    risk_pct=_d(per_trade_risk_pct,"per_trade_risk_pct")
    portfolio_cap=_d(max_portfolio_risk_pct,"max_portfolio_risk_pct")
    allocation_pct=_d(max_quote_allocation_pct,"max_quote_allocation_pct")
    fee=_d(fee_bps_per_side,"fee_bps_per_side",True)
    slip=_d(slippage_bps_per_side,"slippage_bps_per_side",True)
    spread=_d(spread_bps,"spread_bps",True)
    min_value=_d(min_notional,"min_notional")
    step=_d(quantity_step,"quantity_step"); tick=_d(price_tick,"price_tick")
    atr_mult=_d(stop_atr_multiple,"stop_atr_multiple")
    rr=_d(reward_risk_ratio,"reward_risk_ratio")
    if risk_pct>2 or portfolio_cap>20 or allocation_pct>100 or fee>100 or slip>100 or spread>500:
        raise SpotStrategyError("spot_risk_parameter_out_of_bounds")
    if now_ms<=0: raise SpotStrategyError("invalid_now_ms")
    try:
        quality=validate_closed_candle_sequence(candles,interval_ms=INTERVAL_MS,now_ms=now_ms,max_age_intervals=2)
        signal=select_regime_aware_strategy(candles)
    except ValueError as exc:
        raise SpotStrategyError(str(exc)) from None
    side=signal.get("side")
    base_result={"strategy_version":signal.get("strategy_version"),
        "strategy_id":signal.get("strategy_id"),"regime":signal.get("regime"),
        "setup_score":signal.get("setup_score"),"score_is_probability":False,
        "candle_quality":quality,"signal_features":signal.get("features",{})}
    if side=="SHORT":
        return {**base_result,"eligible":False,"side":"NEUTRAL",
            "reason":"SPOT_LONG_ONLY_SHORT_SIGNAL_IGNORED","quantity":"0"}
    if side!="LONG":
        return {**base_result,"eligible":False,"side":"NEUTRAL",
            "reason":"NO_ACTIONABLE_SPOT_SIGNAL","quantity":"0"}
    if spread>30:
        return {**base_result,"eligible":False,"side":"NEUTRAL",
            "reason":"SPREAD_TOO_WIDE","quantity":"0"}
    confirmations=[]
    size_multiplier=Decimal("1")
    if orderbook_imbalance is None:
        confirmations.append("ORDERBOOK_MISSING_SIZE_REDUCED")
        size_multiplier=min(size_multiplier,Decimal("0.75"))
    else:
        try:
            book=Decimal(str(orderbook_imbalance))
        except (InvalidOperation,TypeError,ValueError):
            raise SpotStrategyError("invalid_orderbook_imbalance") from None
        if not book.is_finite() or book < -1 or book > 1: raise SpotStrategyError("invalid_orderbook_imbalance")
        if book<=Decimal("-0.15"):
            return {**base_result,"eligible":False,"side":"NEUTRAL",
                "reason":"ORDERBOOK_OPPOSES_LONG","quantity":"0"}
        if book<Decimal("0.10"):
            confirmations.append("ORDERBOOK_WEAK_SIZE_REDUCED")
            size_multiplier=min(size_multiplier,Decimal("0.75"))
        else: confirmations.append("ORDERBOOK_CONFIRMS_LONG")
    if trade_flow_imbalance is None:
        confirmations.append("TRADE_FLOW_MISSING_SIZE_REDUCED")
        size_multiplier=min(size_multiplier,Decimal("0.75"))
    else:
        try: flow=Decimal(str(trade_flow_imbalance))
        except (InvalidOperation,TypeError,ValueError): raise SpotStrategyError("invalid_trade_flow_imbalance") from None
        if not flow.is_finite() or flow < -1 or flow > 1: raise SpotStrategyError("invalid_trade_flow_imbalance")
        if flow<=Decimal("-0.15"):
            return {**base_result,"eligible":False,"side":"NEUTRAL",
                "reason":"TRADE_FLOW_OPPOSES_LONG","quantity":"0"}
        if flow<Decimal("0.10"):
            confirmations.append("TRADE_FLOW_WEAK_SIZE_REDUCED")
            size_multiplier=min(size_multiplier,Decimal("0.75"))
        else: confirmations.append("TRADE_FLOW_CONFIRMS_LONG")
    last=candles[-1]
    entry=_d(last["close"],"entry_price")
    atr=_d(signal.get("atr"),"atr")
    stop_distance=atr*atr_mult
    raw_stop=entry-stop_distance
    if raw_stop<=0: return {**base_result,"eligible":False,"side":"NEUTRAL","reason":"INVALID_STOP_GEOMETRY","quantity":"0"}
    stop=_floor_step(raw_stop,tick)
    target=_floor_step(entry+stop_distance*rr,tick)
    if stop<=0 or stop>=entry or target<=entry:
        return {**base_result,"eligible":False,"side":"NEUTRAL","reason":"INVALID_PROTECTION_GEOMETRY","quantity":"0"}
    # Round-trip fees, spread and slippage are included in per-unit risk.
    cost_bps=fee*2+slip*2+spread
    cost_per_unit=entry*cost_bps/Decimal("10000")
    unit_risk=stop_distance+cost_per_unit
    aggregate_pct=open_risk/eq*Decimal("100")
    headroom=max(Decimal("0"),eq*portfolio_cap/Decimal("100")-open_risk)
    if aggregate_pct>=portfolio_cap or headroom<=0:
        return {**base_result,"eligible":False,"side":"NEUTRAL","reason":"PORTFOLIO_RISK_CAP_REACHED","quantity":"0"}
    risk_budget=min(eq*risk_pct/Decimal("100")*size_multiplier,headroom)
    max_quote= min(quote,eq*allocation_pct/Decimal("100"))
    raw_qty=min(risk_budget/unit_risk,max_quote/entry)
    qty=_floor_step(raw_qty,step)
    notional=qty*entry
    if qty<=0 or notional<min_value:
        return {**base_result,"eligible":False,"side":"NEUTRAL",
            "reason":"MIN_NOTIONAL_EXCEEDS_SAFE_RISK_BUDGET","quantity":"0",
            "risk_budget_quote":str(risk_budget),"minimum_notional":str(min_value)}
    estimated_entry_cost=notional*(fee+slip+spread/2)/Decimal("10000")
    estimated_exit_cost=qty*target*(fee+slip+spread/2)/Decimal("10000")
    gross_target=qty*(target-entry)
    net_target=gross_target-estimated_entry_cost-estimated_exit_cost
    if net_target<=0:
        return {**base_result,"eligible":False,"side":"NEUTRAL",
            "reason":"TARGET_NOT_PROFITABLE_AFTER_ESTIMATED_COSTS","quantity":"0"}
    return {**base_result,"eligible":True,"side":"BUY","order_type":"LIMIT",
        "symbol_side":"LONG_ONLY_SPOT","reason":"REGIME_MODEL_AND_SPOT_RISK_CONFIRMED",
        "entry_reference":str(entry),"stop_loss_price":str(stop),"take_profit_price":str(target),
        "quantity":str(qty),"quote_notional":str(notional),"risk_budget_quote":str(risk_budget),
        "estimated_round_trip_cost_quote":str(estimated_entry_cost+estimated_exit_cost),
        "estimated_net_target_profit_quote":str(net_target),"unit_risk_quote":str(unit_risk),
        "aggregate_open_risk_pct":str(aggregate_pct),"size_multiplier":str(size_multiplier),
        "confirmations":confirmations,"exchange_order_submitted":False}
