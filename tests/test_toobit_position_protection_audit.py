import unittest
from decimal import Decimal
from types import SimpleNamespace

from app.toobit_live_adapter import _audit_one_position_protection


def position(*, side="LONG", quantity="2", available="2"):
    return SimpleNamespace(
        symbol="BTC-SWAP-USDT", side=side,
        contracts=Decimal(quantity),
        available_contracts=Decimal(available),
    )


def order(leg, *, qty="2", side="SELL", position_side="LONG", symbol="BTC-SWAP-USDT"):
    return {
        "symbol": symbol, "positionSide": position_side, "side": side,
        "status": "ORDER_NEW", "stopOrderType": leg,
        "stopType": "FIXED_STOP", "type": "STOP_PROFIT_LOSS",
        "triggerBy": "MARK_PRICE", "origQty": qty, "stopPrice": "100",
    }


class ReadOnlyPositionProtectionAuditTests(unittest.TestCase):
    def test_exact_sl_and_tp_are_fully_protected(self):
        result = _audit_one_position_protection(
            position(), {"code": 200, "data": [
                order("STOP_LOSS"), order("TAKE_PROFIT", qty="2", side="SELL"),
            ]},
        )
        self.assertEqual(result["status"], "FULLY_PROTECTED")
        self.assertEqual(result["stop_loss_active_count"], 1)
        self.assertEqual(result["take_profit_active_count"], 1)

    def test_one_missing_leg_is_reported_without_mutation(self):
        result = _audit_one_position_protection(
            position(), {"code": 200, "data": [order("STOP_LOSS")]},
        )
        self.assertEqual(result["status"], "MISSING_TAKE_PROFIT")

    def test_both_missing_are_reported(self):
        result = _audit_one_position_protection(position(), {"code": 200, "data": []})
        self.assertEqual(result["status"], "BOTH_MISSING")

    def test_duplicate_active_leg_is_ambiguous(self):
        result = _audit_one_position_protection(
            position(), {"code": 200, "data": [
                order("STOP_LOSS"), order("STOP_LOSS"), order("TAKE_PROFIT"),
            ]},
        )
        self.assertEqual(result["status"], "AMBIGUOUS")

    def test_zero_quantity_close_all_is_full_only_when_all_contracts_available(self):
        result = _audit_one_position_protection(
            position(), {"code": 200, "data": [
                order("STOP_LOSS", qty="0"),
                order("TAKE_PROFIT", qty="0"),
            ]},
        )
        self.assertEqual(result["status"], "FULLY_PROTECTED")

    def test_partial_position_availability_is_not_full_protection(self):
        result = _audit_one_position_protection(
            position(available="1.5"), {"code": 200, "data": [
                order("STOP_LOSS"), order("TAKE_PROFIT"),
            ]},
        )
        self.assertEqual(result["status"], "POSITION_NOT_FULLY_AVAILABLE")

    def test_other_position_side_does_not_count(self):
        result = _audit_one_position_protection(
            position(), {"code": 200, "data": [
                order("STOP_LOSS", position_side="SHORT"),
                order("TAKE_PROFIT"),
            ]},
        )
        self.assertEqual(result["status"], "MISSING_STOP_LOSS")

    def test_partial_quantity_does_not_count_as_full_coverage(self):
        result = _audit_one_position_protection(
            position(), {"code": 200, "data": [
                order("STOP_LOSS", qty="1"),
                order("TAKE_PROFIT", qty="2"),
            ]},
        )
        self.assertEqual(result["status"], "MISSING_STOP_LOSS")
        self.assertEqual(result["stop_loss_partial_count"], 1)


if __name__ == "__main__":
    unittest.main()
