from decimal import Decimal
import pytest

from app.net_position_exit import evaluate_net_exit_plan


BASE = dict(
    side="LONG", entry_price="100", mark_price="110", remaining_quantity="2",
    entry_fee_rate="0.0006", exit_fee_rate="0.0006",
    accrued_funding_usdt="0.1", projected_funding_usdt="0.02",
    extra_costs_usdt="0.03", exit_slippage_rate="0.0005",
    minimum_net_profit_usdt="1", partial_fraction="0.5",
)


def test_net_exit_accounts_for_all_costs_and_two_staged_fills():
    result = evaluate_net_exit_plan(**BASE, continuation_score="0.4", reversal_score="0.5")
    assert result["mode"] == "STAGED_PROFIT_TAKE"
    assert Decimal(result["net_if_full_exit_usdt"]) < Decimal(result["gross_unrealized_pnl_usdt"])
    assert Decimal(result["total_estimated_costs_usdt"]) > 0
    assert Decimal(result["first_exit_fee_usdt"]) + Decimal(result["residual_exit_fee_usdt"]) == Decimal(result["estimated_exit_fee_usdt"])


def test_strong_continuation_can_choose_aggressive_hold_only_above_net_floor():
    result = evaluate_net_exit_plan(**BASE, continuation_score="0.9", reversal_score="0.2")
    assert result["mode"] == "AGGRESSIVE_TRAILING_HOLD"
    blocked = evaluate_net_exit_plan(**{**BASE, "minimum_net_profit_usdt": "100"}, continuation_score="0.9", reversal_score="0.2")
    assert blocked["mode"] == "STAGED_PROFIT_TAKE"
    assert not blocked["profit_floor_met"]


def test_short_and_funding_credit_are_handled():
    result = evaluate_net_exit_plan(
        **{**BASE, "side": "SHORT", "entry_price": "110", "mark_price": "100",
           "accrued_funding_usdt": "-0.2", "projected_funding_usdt": "0"},
        continuation_score="0.8", reversal_score="0.1",
    )
    assert Decimal(result["accrued_funding_usdt"]) < 0
    assert Decimal(result["net_if_full_exit_usdt"]) > 0


@pytest.mark.parametrize("field,value", [
    ("entry_fee_rate", "-0.1"), ("exit_slippage_rate", "1"),
    ("partial_fraction", "1"), ("continuation_score", "1.1"),
    ("remaining_quantity", "0"),
])
def test_invalid_inputs_rejected(field, value):
    kwargs = {**BASE, field: value}
    with pytest.raises(ValueError):
        evaluate_net_exit_plan(**kwargs, continuation_score="0.5", reversal_score="0.5") if field != "continuation_score" else evaluate_net_exit_plan(**kwargs, reversal_score="0.5")
