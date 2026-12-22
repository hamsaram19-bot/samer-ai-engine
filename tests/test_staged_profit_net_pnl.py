import unittest

from app.staged_profit_net_pnl import (
    NetProfitAccountingError,
    calculate_verified_net_profit_after_costs,
)


class VerifiedNetProfitAccountingTests(unittest.TestCase):
    def base(self, **overrides):
        args = {
            "position_side": "LONG",
            "position_contracts": "2",
            "average_entry_price": "100",
            "mark_price": "110",
            "contract_multiplier": "0.01",
            "exchange_unrealized_pnl": "0.2",
            "exchange_realized_pnl": "0.1000",
            "trade_realized_pnl": "0.12",
            "opening_net_commission": "0.01",
            "closing_net_commission": "0.01",
            "funding_cashflow": "-0.005",
            "estimated_exit_fee": "0.008",
            "estimated_exit_slippage_cost": "0.003",
            "trade_history_complete": True,
            "funding_attribution_verified": True,
        }
        args.update(overrides)
        return calculate_verified_net_profit_after_costs(**args)

    def test_calculates_net_profit_when_exchange_realized_pnl_is_net_of_fees(self):
        result = self.base()
        self.assertEqual(result["realized_pnl_fee_basis"], "NET_OF_RECORDED_TRADING_FEES")
        self.assertEqual(result["net_profit_after_costs"], "0.2840")

    def test_subtracts_historical_fees_when_exchange_realized_pnl_is_gross(self):
        result = self.base(exchange_realized_pnl="0.12")
        self.assertEqual(result["realized_pnl_fee_basis"], "BEFORE_RECORDED_TRADING_FEES")
        self.assertEqual(result["historical_fee_deduction"], "0.02")
        self.assertEqual(result["net_profit_after_costs"], "0.284")

    def test_short_unrealized_geometry_is_supported(self):
        result = self.base(
            position_side="SHORT", average_entry_price="110", mark_price="100",
            exchange_unrealized_pnl="0.2",
        )
        self.assertEqual(result["expected_unrealized_pnl"], "0.20")

    def test_exchange_unrealized_pnl_must_match_contract_geometry(self):
        with self.assertRaisesRegex(NetProfitAccountingError, "geometry_mismatch") as raised:
            self.base(exchange_unrealized_pnl="1")
        self.assertIn("reported=1", str(raised.exception))
        self.assertIn("expected=0.20", str(raised.exception))
        self.assertIn("multiplier=0.01", str(raised.exception))

    def test_accepts_negative_exchange_truncation_at_reported_precision(self):
        result = self.base(
            position_contracts="7341", average_entry_price="0.000818",
            mark_price="0.000802", contract_multiplier="1",
            exchange_unrealized_pnl="-0.1174",
        )
        self.assertEqual(result["expected_unrealized_pnl"], "-0.117456")

    def test_accepts_positive_exchange_truncation_toward_zero(self):
        result = self.base(
            position_side="SHORT", position_contracts="24",
            average_entry_price="0.02943", mark_price="0.02937",
            contract_multiplier="1", exchange_unrealized_pnl="0.0014",
        )
        self.assertEqual(result["expected_unrealized_pnl"], "0.00144")

    def test_rejects_geometry_value_that_does_not_truncate_to_exchange_value(self):
        with self.assertRaisesRegex(NetProfitAccountingError, "geometry_mismatch") as raised:
            self.base(
                position_contracts="7341", average_entry_price="0.000818",
                mark_price="0.000802", contract_multiplier="1",
                exchange_unrealized_pnl="-0.1173",
            )
        self.assertIn("expected_truncated=-0.1174", str(raised.exception))

    def test_rejects_zero_pnl_without_reported_decimal_precision(self):
        with self.assertRaisesRegex(NetProfitAccountingError, "geometry_mismatch"):
            self.base(
                position_contracts="7341", average_entry_price="0.000818",
                mark_price="0.000802", contract_multiplier="1",
                exchange_unrealized_pnl="0",
            )

    def test_realized_pnl_fee_basis_must_reconcile(self):
        with self.assertRaisesRegex(NetProfitAccountingError, "trade_history_mismatch") as raised:
            self.base(exchange_realized_pnl="0.5")
        self.assertIn("exchange=0.5", str(raised.exception))
        self.assertIn("trade=0.12", str(raised.exception))
        self.assertIn("fees=0.02", str(raised.exception))
        self.assertIn("funding=-0.005", str(raised.exception))

    def test_nonzero_fee_basis_ambiguity_is_rejected(self):
        with self.assertRaisesRegex(NetProfitAccountingError, "fee_basis_ambiguous"):
            self.base(
                exchange_realized_pnl="0.11", trade_realized_pnl="0.12",
                pnl_tolerance="0.01",
            )

    def test_accepts_positive_realized_net_pnl_truncation(self):
        result = self.base(
            exchange_realized_pnl="0.0005", trade_realized_pnl="0.0010541",
            opening_net_commission="0.0005541", closing_net_commission="0",
        )
        self.assertEqual(result["realized_pnl_fee_basis"], "NET_OF_RECORDED_TRADING_FEES")

    def test_accepts_negative_realized_net_pnl_truncation_toward_zero(self):
        result = self.base(
            exchange_realized_pnl="-0.0005", trade_realized_pnl="0",
            opening_net_commission="0.0005541", closing_net_commission="0",
        )
        self.assertEqual(result["realized_pnl_fee_basis"], "NET_OF_RECORDED_TRADING_FEES")

    def test_rejects_realized_pnl_mismatch_at_reported_precision(self):
        with self.assertRaisesRegex(NetProfitAccountingError, "trade_history_mismatch"):
            self.base(
                exchange_realized_pnl="-0.0004", trade_realized_pnl="0",
                opening_net_commission="0.0005541", closing_net_commission="0",
            )

    def test_rejects_zero_realized_pnl_without_reported_precision_when_expected_nonzero(self):
        with self.assertRaisesRegex(NetProfitAccountingError, "trade_history_mismatch"):
            self.base(
                exchange_realized_pnl="0", trade_realized_pnl="0.001",
                opening_net_commission="0.0005541", closing_net_commission="0",
            )

    def test_incomplete_trade_history_blocks_net_profit(self):
        with self.assertRaisesRegex(NetProfitAccountingError, "trade_history_incomplete"):
            self.base(trade_history_complete=False)

    def test_unverified_funding_blocks_net_profit(self):
        with self.assertRaisesRegex(NetProfitAccountingError, "funding_attribution_unverified"):
            self.base(funding_attribution_verified=False)

    def test_exit_costs_are_mandatory_and_non_negative(self):
        with self.assertRaisesRegex(NetProfitAccountingError, "invalid_estimated_exit_fee"):
            self.base(estimated_exit_fee=None)
        with self.assertRaisesRegex(NetProfitAccountingError, "invalid_estimated_exit_slippage_cost"):
            self.base(estimated_exit_slippage_cost="-0.1")

    def test_negative_net_profit_is_returned_without_becoming_a_trigger(self):
        result = self.base(
            exchange_realized_pnl="-0.5", trade_realized_pnl="-0.48",
            exchange_unrealized_pnl="-0.2", mark_price="90",
            estimated_exit_fee="0.1", estimated_exit_slippage_cost="0.1",
        )
        self.assertLess(float(result["net_profit_after_costs"]), 0)


if __name__ == "__main__":
    unittest.main()
