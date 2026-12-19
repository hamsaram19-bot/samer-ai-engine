import pytest

from app.order_preflight import validate_futures_order_intent


def test_valid_market_intent_is_validation_only():
    result = validate_futures_order_intent("BTC-SWAP-USDT", "buy", "market", "0.01")
    assert result["validated"] is True
    assert result["execution_allowed"] is False
    assert result["live_order_submitted"] is False
    assert result["quantity"] == "0.01"
    assert result["price"] is None


def test_valid_limit_intent_normalizes_fields():
    result = validate_futures_order_intent(" eth-swap-usdt ", "sell", "limit", "2.5", "3200.00")
    assert result["symbol"] == "ETH-SWAP-USDT"
    assert result["side"] == "SELL"
    assert result["type"] == "LIMIT"
    assert result["price"] == "3200.00"
    assert result["execution_allowed"] is False


@pytest.mark.parametrize("symbol", ["BTCUSDT", "BTC-USDT", "BTC-SWAP-USDC", "../BTC-SWAP-USDT", ""])
def test_rejects_noncanonical_symbols(symbol):
    with pytest.raises(ValueError):
        validate_futures_order_intent(symbol, "BUY", "MARKET", "1")


@pytest.mark.parametrize("side", ["", "HOLD", "BUY/SELL", "SHORT"])
def test_rejects_invalid_sides(side):
    with pytest.raises(ValueError):
        validate_futures_order_intent("BTC-SWAP-USDT", side, "MARKET", "1")


@pytest.mark.parametrize("order_type", ["", "STOP", "STOP_MARKET", "UNKNOWN"])
def test_rejects_unsupported_order_types(order_type):
    with pytest.raises(ValueError):
        validate_futures_order_intent("BTC-SWAP-USDT", "BUY", order_type, "1")


@pytest.mark.parametrize("quantity", [None, 0, -1, "NaN", "Infinity", "abc", True])
def test_rejects_invalid_quantities(quantity):
    with pytest.raises(ValueError):
        validate_futures_order_intent("BTC-SWAP-USDT", "BUY", "MARKET", quantity)


@pytest.mark.parametrize("price", [None, 0, -1, "NaN", "Infinity", "bad"])
def test_limit_requires_positive_finite_price(price):
    with pytest.raises(ValueError):
        validate_futures_order_intent("BTC-SWAP-USDT", "BUY", "LIMIT", "1", price)


def test_market_rejects_price():
    with pytest.raises(ValueError):
        validate_futures_order_intent("BTC-SWAP-USDT", "BUY", "MARKET", "1", "100")


def test_no_input_can_enable_execution():
    for order_type, price in (("MARKET", None), ("LIMIT", "100")):
        result = validate_futures_order_intent("BTC-SWAP-USDT", "BUY", order_type, "0.1", price)
        assert result["execution_allowed"] is False
        assert result["live_order_submitted"] is False
