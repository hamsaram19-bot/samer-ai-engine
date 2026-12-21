from decimal import Decimal

import pytest

from app.adaptive_position_management import build_adaptive_position_decision


def test_stale_market_data_never_changes_position():
    result = build_adaptive_position_decision(
        side="LONG", entry_price="100", mark_price="103", atr="2",
        current_stop_loss="98", current_take_profit="106",
        confirmed_trend="SHORT", closed_candle_confirmations=3,
        trend_strength="0.9", market_data_fresh=False,
    )
    assert result["action"] == "HOLD"
    assert result["reason"] == "market_data_stale_or_unverified"


def test_opposite_trend_requires_two_closed_candles_and_strength():
    args = dict(
        side="LONG", entry_price="100", mark_price="99", atr="2",
        current_stop_loss="97", current_take_profit="104",
        confirmed_trend="SHORT", trend_strength="0.8",
        market_data_fresh=True,
    )
    assert build_adaptive_position_decision(
        **args, closed_candle_confirmations=1
    )["action"] == "HOLD"
    result = build_adaptive_position_decision(
        **args, closed_candle_confirmations=2
    )
    assert result["action"] == "CLOSE_AND_REEVALUATE"
    assert result["allow_reverse_entry"] is False


def test_long_stop_only_tightens_and_never_moves_backwards():
    result = build_adaptive_position_decision(
        side="LONG", entry_price="100", mark_price="104", atr="2",
        current_stop_loss="101", current_take_profit="110",
        confirmed_trend="NEUTRAL", closed_candle_confirmations=0,
        market_data_fresh=True,
    )
    assert result["action"] == "UPDATE_PROTECTION"
    assert Decimal(result["stop_loss"]) >= Decimal("101")
    assert result["stop_loss"] == "101"


def test_short_trailing_stop_tightens_in_favorable_direction():
    result = build_adaptive_position_decision(
        side="SHORT", entry_price="100", mark_price="95", atr="2",
        current_stop_loss="104", current_take_profit="90",
        market_data_fresh=True,
    )
    assert result["action"] == "UPDATE_PROTECTION"
    assert Decimal(result["stop_loss"]) <= Decimal("97")
    assert result["must_verify_exchange_readback"] is True


def test_invalid_side_and_prices_fail_closed():
    with pytest.raises(ValueError):
        build_adaptive_position_decision(
            side="BUY", entry_price="100", mark_price="99", atr="2"
        )
    with pytest.raises(ValueError):
        build_adaptive_position_decision(
            side="LONG", entry_price="100", mark_price="-1", atr="2"
        )


def test_confirmed_same_direction_trend_can_extend_tp_only_favorably():
    result = build_adaptive_position_decision(
        side="LONG", entry_price="100", mark_price="104", atr="1",
        current_stop_loss="102", current_take_profit="105",
        confirmed_trend="LONG", closed_candle_confirmations=2,
        trend_strength="0.8", market_data_fresh=True,
    )
    assert result["action"] == "UPDATE_PROTECTION"
    assert Decimal(result["take_profit"]) >= Decimal("105")
