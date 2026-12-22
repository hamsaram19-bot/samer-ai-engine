from __future__ import annotations

import pytest

from app.adaptive_profit_protection import (
    AdaptiveProtectionError,
    amend_and_verify_adaptive_stop,
)


class FakeClient:
    def __init__(self, *, fail_readback=False):
        self.amend_calls = []
        self.fail_readback = fail_readback

    async def amend_fixed_tpsl_order(self, **kwargs):
        self.amend_calls.append(kwargs)
        return {"data": {"orderId": "202", "clientOrderId": "new-stop-client"}}

    async def get_positions(self, *, symbol, side):
        return {"data": [{
            "symbol": symbol, "side": side,
            "position": "2", "available": "2", "markPrice": "102",
        }]}

    async def list_open_algo_orders(self, *, symbol):
        if self.fail_readback:
            return {"code": 200, "data": []}
        return {"code": 200, "data": [
            {
                "orderId": "202", "clientOrderId": "new-stop-client",
                "symbol": symbol, "side": "SELL", "positionSide": "LONG",
                "stopOrderType": "STOP_LOSS", "stopType": "FIXED_STOP",
                "status": "ORDER_NEW", "origQty": "2",
                "stopPrice": "100.5", "triggerBy": "MARK_PRICE",
            },
            {
                "orderId": "303", "clientOrderId": "tp-client",
                "symbol": symbol, "side": "SELL", "positionSide": "LONG",
                "stopOrderType": "TAKE_PROFIT", "stopType": "FIXED_STOP",
                "status": "ORDER_NEW", "origQty": "2",
                "stopPrice": "110", "triggerBy": "CONTRACT_PRICE",
            },
        ]}


def callbacks():
    states = []
    def begin(key, detail):
        states.append(("SUBMITTING", key, detail))
        return True
    def finish(key, state, detail):
        states.append((state, key, detail))
    return states, begin, finish


@pytest.mark.asyncio
async def test_amendment_verifies_replacement_stop_and_preserves_tp():
    client = FakeClient()
    states, begin, finish = callbacks()
    result = await amend_and_verify_adaptive_stop(
        client=client, symbol="BTC-SWAP-USDT", position_side="LONG",
        quantity="2", available_quantity="2", mark_price="102",
        current_stop_price="98", proposed_stop_price="100.5",
        take_profit_price="110", trigger_by="MARK_PRICE",
        take_profit_trigger_by="CONTRACT_PRICE",
        stop_order={
            "orderId": "101", "symbol": "BTC-SWAP-USDT", "side": "SELL",
            "positionSide": "LONG", "stopOrderType": "STOP_LOSS",
            "stopType": "FIXED_STOP", "status": "ORDER_NEW",
            "stopPrice": "98", "triggerBy": "MARK_PRICE",
        },
        intent_key="BTC-SWAP-USDT|LONG|2",
        begin_intent=begin, finish_intent=finish,
    )
    assert result["status"] == "VERIFIED"
    assert result["exchange_readback_verified"] is True
    assert result["stop_order_id"] == "202"
    assert result["take_profit_order_id"] == "303"
    assert len(client.amend_calls) == 1
    assert client.amend_calls[0]["stop_order_type"] == "STOP_LOSS"
    assert states[-1][0] == "VERIFIED"


@pytest.mark.asyncio
async def test_bad_geometry_does_not_start_intent_or_call_exchange():
    client = FakeClient()
    states, begin, finish = callbacks()
    with pytest.raises(AdaptiveProtectionError):
        await amend_and_verify_adaptive_stop(
            client=client, symbol="BTC-SWAP-USDT", position_side="LONG",
            quantity="2", available_quantity="2", mark_price="102",
            current_stop_price="98", proposed_stop_price="103",
            take_profit_price="110", trigger_by="MARK_PRICE",
            take_profit_trigger_by="CONTRACT_PRICE",
            stop_order={
                "orderId": "101", "symbol": "BTC-SWAP-USDT", "side": "SELL",
                "positionSide": "LONG", "stopOrderType": "STOP_LOSS",
                "stopType": "FIXED_STOP", "status": "ORDER_NEW",
                "stopPrice": "98", "triggerBy": "MARK_PRICE",
            },
            intent_key="BTC-SWAP-USDT|LONG|2",
            begin_intent=begin, finish_intent=finish,
        )
    assert client.amend_calls == []
    assert states == []


@pytest.mark.asyncio
async def test_failed_exchange_readback_marks_intent_ambiguous():
    client = FakeClient(fail_readback=True)
    states, begin, finish = callbacks()
    with pytest.raises(AdaptiveProtectionError):
        await amend_and_verify_adaptive_stop(
            client=client, symbol="BTC-SWAP-USDT", position_side="LONG",
            quantity="2", available_quantity="2", mark_price="102",
            current_stop_price="98", proposed_stop_price="100.5",
            take_profit_price="110", trigger_by="MARK_PRICE",
            take_profit_trigger_by="CONTRACT_PRICE",
            stop_order={
                "orderId": "101", "symbol": "BTC-SWAP-USDT", "side": "SELL",
                "positionSide": "LONG", "stopOrderType": "STOP_LOSS",
                "stopType": "FIXED_STOP", "status": "ORDER_NEW",
                "stopPrice": "98", "triggerBy": "MARK_PRICE",
            },
            intent_key="BTC-SWAP-USDT|LONG|2",
            begin_intent=begin, finish_intent=finish,
        )
    assert len(client.amend_calls) == 1
    assert states[-1][0] == "AMBIGUOUS"


@pytest.mark.asyncio
async def test_quantity_mismatch_blocks_before_intent():
    client = FakeClient()
    states, begin, finish = callbacks()
    with pytest.raises(AdaptiveProtectionError, match="position_not_fully_available"):
        await amend_and_verify_adaptive_stop(
            client=client, symbol="BTC-SWAP-USDT", position_side="LONG",
            quantity="2", available_quantity="1", mark_price="102",
            current_stop_price="98", proposed_stop_price="100.5",
            take_profit_price="110", trigger_by="MARK_PRICE",
            take_profit_trigger_by="CONTRACT_PRICE",
            stop_order={}, intent_key="BTC-SWAP-USDT|LONG|2",
            begin_intent=begin, finish_intent=finish,
        )
    assert client.amend_calls == []
    assert states == []
