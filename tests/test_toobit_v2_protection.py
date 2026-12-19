from app.toobit_v2_protection import (
    ToobitV2ValidationError,
    attached_stop_loss_is_effective,
    build_open_order_body,
    sign_v2_json_request,
)


def test_build_long_market_order_with_exchange_attached_stop():
    body = build_open_order_body(
        symbol="BTC-SWAP-USDT", side="BUY", position_side="LONG",
        quantity="2", stop_loss="64000", client_order_id="samer-001",
    )
    assert body["category"] == "USDT"
    assert body["slOrderType"] == "MARKET"
    assert body["slTriggerBy"] == "MARK_PRICE"
    assert body["stopLoss"] == "64000"


def test_rejects_mismatched_opening_side_and_position():
    try:
        build_open_order_body(
            symbol="BTC-SWAP-USDT", side="SELL", position_side="LONG",
            quantity="1", stop_loss="70000", client_order_id="samer-002",
        )
    except ToobitV2ValidationError as exc:
        assert str(exc) == "opening_side_position_mismatch"
    else:
        raise AssertionError("mismatch was accepted")


def test_signs_exact_compact_json_body():
    signed = sign_v2_json_request(
        api_key="key", api_secret="secret",
        body={"symbol": "BTC-SWAP-USDT", "quantity": "1"},
        timestamp_ms=1700000000000,
    )
    assert signed["body"] == '{"symbol":"BTC-SWAP-USDT","quantity":"1"}'
    assert signed["X-BB-APIKEY"] == "key"
    assert len(signed["query_string"].split("signature=")[1]) == 64


def test_stop_loss_requires_matching_active_order_and_exact_quantity():
    row = {
        "symbol": "BTC-SWAP-USDT", "side": "SELL", "positionSide": "LONG",
        "status": "ORDER_NEW", "stopOrderType": "STOP_LOSS",
        "origQty": "2", "stopPrice": "64000",
    }
    assert attached_stop_loss_is_effective(
        [row], symbol="BTC-SWAP-USDT", closing_side="SELL",
        position_side="LONG", quantity="2", stop_price="64000",
    )
    assert not attached_stop_loss_is_effective(
        [{**row, "status": "ORDER_NOT_EFFECTIVE"}],
        symbol="BTC-SWAP-USDT", closing_side="SELL",
        position_side="LONG", quantity="2", stop_price="64000",
    )
    assert not attached_stop_loss_is_effective(
        [row], symbol="BTC-SWAP-USDT", closing_side="SELL",
        position_side="LONG", quantity="3", stop_price="64000",
    )
