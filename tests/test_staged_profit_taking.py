from decimal import Decimal
import unittest

from app.staged_profit_taking import plan_staged_profit_take
from app.live_execution import ContractFilters
from app.toobit_live_adapter import _staged_close_quantity_rules


class StagedProfitTakingTests(unittest.TestCase):
    def _plan(self, **overrides):
        args = {
            "side": "LONG",
            "initial_quantity": "100",
            "remaining_quantity": "100",
            "net_profit_after_costs": "100",
            "initial_risk_amount": "100",
            "quantity_step": "1",
            "minimum_quantity": "1",
        }
        args.update(overrides)
        return plan_staged_profit_take(**args)

    def test_first_stage_closes_quarter_only_after_net_one_r(self):
        result = self._plan(net_profit_after_costs="99.99")
        self.assertEqual(result["action"], "HOLD")
        result = self._plan()
        self.assertEqual(result["action"], "PARTIAL_CLOSE")
        self.assertEqual(result["stage"], "P1")
        self.assertEqual(result["close_quantity"], "25")
        self.assertEqual(result["expected_remaining_quantity"], "75")

    def test_stages_advance_in_order_and_leave_runner(self):
        result = self._plan(
            remaining_quantity="75", net_profit_after_costs="150",
            completed_stages={"P1"},
        )
        self.assertEqual(result["stage"], "P2")
        self.assertEqual(result["close_quantity"], "25")
        result = self._plan(
            remaining_quantity="50", net_profit_after_costs="200",
            completed_stages={"P1", "P2"},
        )
        self.assertEqual(result["stage"], "P3")
        self.assertEqual(result["expected_remaining_quantity"], "25")

    def test_short_uses_buy_close_side(self):
        result = self._plan(side="SHORT")
        self.assertEqual(result["close_side"], "BUY")
        self.assertEqual(result["position_side"], "SHORT")

    def test_costs_must_already_be_subtracted(self):
        result = self._plan(net_profit_after_costs="90")
        self.assertEqual(result["action"], "HOLD")
        self.assertEqual(Decimal(result["net_r"]), Decimal("0.9"))

    def test_exchange_step_rounding_and_minimum(self):
        result = self._plan(
            initial_quantity="10", remaining_quantity="10",
            net_profit_after_costs="100", initial_risk_amount="100",
            quantity_step="0.3", minimum_quantity="0.3",
        )
        self.assertEqual(result["close_quantity"], "2.4")
        result = self._plan(
            initial_quantity="1", remaining_quantity="1",
            net_profit_after_costs="100", initial_risk_amount="100",
            quantity_step="0.1", minimum_quantity="0.3",
        )
        self.assertEqual(result["action"], "HOLD")
        self.assertEqual(result["reason"], "stage_quantity_below_exchange_minimum")

    def test_dust_and_changed_position_fail_closed(self):
        result = self._plan(
            initial_quantity="100", remaining_quantity="26",
            net_profit_after_costs="100", minimum_quantity="2",
        )
        self.assertEqual(result["action"], "HOLD")
        self.assertEqual(result["reason"], "stage_would_leave_untradeable_dust")
        with self.assertRaises(ValueError):
            self._plan(initial_quantity="10", remaining_quantity="11")

    def test_negative_net_profit_after_costs_returns_hold(self):
        result = self._plan(net_profit_after_costs="-0.1")
        self.assertEqual(result["action"], "HOLD")
        self.assertEqual(result["reason"], "net_profit_not_positive_after_costs")
        self.assertLess(Decimal(result["net_r"]), 0)

    def test_contract_quantity_step_satisfies_precision_and_underlying_lot_step(self):
        filters = ContractFilters(
            tick_size=Decimal("0.1"),
            step_size=Decimal("0.002"),
            min_qty=Decimal("0.003"),
            max_qty=Decimal("1000"),
            min_notional=Decimal("0"),
            contract_multiplier=Decimal("0.001"),
            min_qty_underlying=Decimal("0.003"),
            max_qty_underlying=Decimal("1000"),
            step_size_underlying=Decimal("0.002"),
            quantity_precision=Decimal("0.1"),
        )
        step, minimum = _staged_close_quantity_rules(filters)
        self.assertEqual(step, Decimal("2.0"))
        self.assertEqual(minimum, Decimal("4.0"))

    def test_contract_quantity_rules_reject_missing_precision(self):
        filters = ContractFilters(
            tick_size=Decimal("0.1"),
            step_size=Decimal("0.001"),
            min_qty=Decimal("0.001"),
            max_qty=Decimal("1000"),
            contract_multiplier=Decimal("0.001"),
            min_qty_underlying=Decimal("0.001"),
            step_size_underlying=Decimal("0.001"),
            quantity_precision=None,
        )
        with self.assertRaisesRegex(ValueError, "quantity_rules_missing"):
            _staged_close_quantity_rules(filters)

    def test_unknown_stage_and_invalid_values_fail_closed(self):
        with self.assertRaises(ValueError):
            self._plan(completed_stages={"P4"})
        with self.assertRaises(ValueError):
            self._plan(net_profit_after_costs="NaN")


if __name__ == "__main__":
    unittest.main()
