"""Regression coverage for adaptive break-even and trailing profit protection."""
from decimal import Decimal

import pytest

from app.adaptive_position_management import build_adaptive_position_decision


def decide(**overrides):
    values = {
        "side": "LONG",
        "entry_price": "100",
        "mark_price": "102",
        "atr": "1",
        "current_stop_loss": "98",
        "current_take_profit": "110",
        "confirmed_trend": "NEUTRAL",
        "closed_candle_confirmations": 0,
        "trend_strength": "0",
        "market_data_fresh": True,
    }
    values.update(overrides)
    return build_adaptive_position_decision(**values)


def test_long_trailing_stop_locks_profit_and_requires_exchange_readback():
    result = decide()
    assert result["action"] == "UPDATE_PROTECTION"
    assert Decimal(result["stop_loss"]) == Decimal("100.5")
    assert result["must_verify_exchange_readback"] is True
    assert result["preserve_existing_leg_until_replacement_verified"] is True


def test_short_trailing_stop_locks_profit():
    result = decide(
        side="SHORT",
        entry_price="100",
        mark_price="98",
        current_stop_loss="102",
        current_take_profit="90",
    )
    assert result["action"] == "UPDATE_PROTECTION"
    assert Decimal(result["stop_loss"]) == Decimal("99.5")


def test_long_stop_never_moves_backwards():
    result = decide(current_stop_loss="100.8")
    assert result["action"] == "HOLD"
    assert Decimal(result["stop_loss"]) == Decimal("100.8")


def test_short_stop_never_moves_backwards():
    result = decide(
        side="SHORT",
        entry_price="100",
        mark_price="98",
        current_stop_loss="99.2",
        current_take_profit="90",
    )
    assert result["action"] == "HOLD"
    assert Decimal(result["stop_loss"]) == Decimal("99.2")


def test_stale_market_data_never_changes_protection():
    result = decide(market_data_fresh=False)
    assert result["action"] == "HOLD"
    assert result["reason"] == "market_data_stale_or_unverified"


@pytest.mark.parametrize(
    "side,mark,stop,target",
    [
        ("LONG", "102", "102", "110"),
        ("LONG", "102", "98", "101"),
        ("SHORT", "98", "98", "90"),
        ("SHORT", "98", "102", "99"),
    ],
)
def test_invalid_existing_protection_geometry_fails_closed(side, mark, stop, target):
    result = decide(
        side=side,
        mark_price=mark,
        current_stop_loss=stop,
        current_take_profit=target,
    )
    assert result["action"] == "HOLD"
    assert result["reason"] == "existing_protection_not_bracketing_live_mark"


def test_confirmed_opposite_trend_requests_exit_without_reverse_entry():
    result = decide(
        confirmed_trend="SHORT",
        closed_candle_confirmations=2,
        trend_strength="0.70",
    )
    assert result["action"] == "CLOSE_AND_REEVALUATE"
    assert result["allow_reverse_entry"] is False


def test_same_direction_confirmed_trend_only_extends_target():
    result = decide(
        confirmed_trend="LONG",
        closed_candle_confirmations=2,
        trend_strength="0.75",
    )
    assert result["action"] == "UPDATE_PROTECTION"
    assert Decimal(result["take_profit"]) > Decimal("110")
