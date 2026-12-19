from app.toobit_v2_readonly import parse_open_tpsl_payload, signed_v2_query


def test_v2_query_signature_is_appended_to_exact_encoded_query():
    result = signed_v2_query("secret", {"symbol": "BTC-SWAP-USDT", "timestamp": 123})
    assert result.startswith("symbol=BTC-SWAP-USDT&timestamp=123&signature=")
    assert len(result.rsplit("=", 1)[1]) == 64


def test_open_tpsl_parser_returns_only_effective_stop_and_tp_fields():
    payload = {
        "code": 200,
        "msg": "success",
        "data": [
            {
                "orderId": "123", "clientOrderId": "cid", "symbol": "BTC-SWAP-USDT",
                "type": "STOP_PROFIT_LOSS_MARKET", "side": "SELL", "positionSide": "LONG",
                "status": "ORDER_NEW", "stopPrice": "64000", "triggerBy": "MARK_PRICE",
                "stopOrderType": "STOP_LOSS", "stopType": "FIXED_STOP", "origQty": "2",
                "accountId": "must-not-leak",
            },
            {"status": "ORDER_NOT_EFFECTIVE", "stopOrderType": "STOP_LOSS"},
        ],
    }
    rows = parse_open_tpsl_payload(payload)
    assert len(rows) == 1
    assert rows[0]["orderId"] == "123"
    assert rows[0]["origQty"] == "2"
    assert "accountId" not in rows[0]


def test_parser_rejects_non_success_payload():
    try:
        parse_open_tpsl_payload({"code": -1, "data": []})
    except ValueError as exc:
        assert str(exc) == "unexpected_exchange_response"
    else:
        raise AssertionError("invalid response accepted")
