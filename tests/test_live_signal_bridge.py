from decimal import Decimal

import pytest

from app.live_signal_bridge import (
    LiveSignalPreflightError,
    _d,
    _floor_step,
    prepare_live_signal,
)


def test_floor_step_uses_decimal_rounding_down():
    assert _floor_step(Decimal("1.239"), Decimal("0.01")) == Decimal("1.23")


def test_floor_step_rejects_non_positive_step():
    with pytest.raises(LiveSignalPreflightError, match="invalid_exchange_quantity_step"):
        _floor_step(Decimal("1"), Decimal("0"))


def test_decimal_parser_rejects_nan_and_boolean():
    with pytest.raises(LiveSignalPreflightError):
        _d("NaN", "value")
    with pytest.raises(LiveSignalPreflightError):
        _d(True, "value")


@pytest.mark.asyncio
async def test_invalid_signal_fails_before_credentials_or_network():
    with pytest.raises(LiveSignalPreflightError, match="invalid_futures_symbol"):
        await prepare_live_signal({
            "symbol": "not-a-contract",
            "side": "LONG",
            "entry_price": "100",
            "atr": "2",
        })
