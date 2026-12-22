import unittest

from app.staged_profit_funding_attribution import (
    FundingAttributionError,
    attribute_symbol_funding_to_position,
)


def trade(tid, side, qty, timestamp):
    return {
        "id": str(tid), "symbol": "BTC-SWAP-USDT",
        "side": side, "qty": str(qty), "time": str(timestamp),
    }


def flow(fid, change, timestamp):
    return {
        "id": str(fid), "symbol": "BTC-SWAP-USDT", "coin": "USDT",
        "flowType": "FUNDING_SETTLEMENT", "change": str(change),
        "created": str(timestamp),
    }


class FundingAttributionTests(unittest.TestCase):
    def resolve(self, **overrides):
        args = {
            "symbol": "BTC-SWAP-USDT", "position_side": "LONG",
            "start_time_ms": 1000, "end_time_ms": 5000,
            "pre_entry_target_contracts": "0",
            "pre_entry_opposite_contracts": "0",
            "current_target_contracts": "1",
            "current_opposite_contracts": "0",
            "trades": [trade(1, "BUY_OPEN", "1", 1500)],
            "funding_flows": [flow(10, "-0.25", 3000)],
            "trade_history_complete": True,
            "funding_history_complete": True,
            "trade_flow_ambiguity_window_ms": 10,
        }
        args.update(overrides)
        return attribute_symbol_funding_to_position(**args)

    def test_same_millisecond_trades_use_numeric_exchange_id_order(self):
        result = self.resolve(
            trades=[
                trade(10, "SELL_CLOSE", "0.25", 2990),
                trade(9, "BUY_OPEN", "1.25", 2990),
            ],
            current_target_contracts="1",
            funding_flows=[flow(10, "-0.25", 4000)],
            trade_flow_ambiguity_window_ms=0,
        )
        self.assertEqual(result["funding_cashflow_usdt"], "-0.25")

    def test_non_numeric_trade_id_is_rejected(self):
        with self.assertRaisesRegex(FundingAttributionError, "trade_id_missing_or_invalid"):
            self.resolve(trades=[trade("not-numeric", "BUY_OPEN", "1", 1500)])

    def test_non_numeric_funding_flow_id_is_rejected(self):
        bad = flow("not-numeric", "-0.25", 3000)
        with self.assertRaisesRegex(FundingAttributionError, "funding_flow_id_missing_or_invalid"):
            self.resolve(funding_flows=[bad])

    def test_attributes_funding_when_only_target_side_is_open(self):
        result = self.resolve()
        self.assertEqual(result["funding_cashflow_usdt"], "-0.25")
        self.assertTrue(result["verified"])

    def test_funding_on_opposite_only_side_is_not_attributed_to_target(self):
        result = self.resolve(
            trades=[trade(1, "SELL_OPEN", "1", 1500),
                    trade(2, "BUY_CLOSE", "1", 4000)],
            current_target_contracts="0", current_opposite_contracts="0",
        )
        self.assertEqual(result["funding_cashflow_usdt"], "-0.25")

    def test_both_sides_open_at_funding_time_is_ambiguous(self):
        with self.assertRaisesRegex(FundingAttributionError, "ambiguous_position_side"):
            self.resolve(
                trades=[trade(1, "BUY_OPEN", "1", 1500),
                        trade(2, "SELL_OPEN", "1", 2000)],
                current_target_contracts="1", current_opposite_contracts="1",
            )

    def test_neither_side_open_at_funding_time_is_ambiguous(self):
        with self.assertRaisesRegex(FundingAttributionError, "ambiguous_position_side"):
            self.resolve(
                trades=[trade(1, "BUY_OPEN", "1", 1500),
                        trade(2, "SELL_CLOSE", "1", 2000)],
                current_target_contracts="0", current_opposite_contracts="0",
            )

    def test_trade_near_funding_time_blocks_attribution(self):
        with self.assertRaisesRegex(FundingAttributionError, "trade_near_funding"):
            self.resolve(trades=[trade(1, "BUY_OPEN", "1", 2995)])

    def test_incomplete_flow_history_blocks_attribution(self):
        with self.assertRaisesRegex(FundingAttributionError, "history_incomplete"):
            self.resolve(funding_history_complete=False)

    def test_opposite_side_snapshot_is_carried_until_trade_closes_it(self):
        result = self.resolve(
            pre_entry_opposite_contracts="1",
            trades=[
                trade(1, "BUY_CLOSE", "1", 2000),
                trade(2, "BUY_OPEN", "1", 2500),
            ],
            funding_flows=[flow(10, "-0.25", 3000)],
        )
        self.assertEqual(result["funding_cashflow_usdt"], "-0.25")

    def test_target_side_must_be_flat_at_entry_snapshot(self):
        with self.assertRaisesRegex(
            FundingAttributionError, "target_position_not_flat"
        ):
            self.resolve(pre_entry_target_contracts="0.1")

    def test_reconstructed_balances_must_match_both_exchange_sides(self):
        with self.assertRaisesRegex(FundingAttributionError, "balances_do_not_match"):
            self.resolve(current_opposite_contracts="0.1")

    def test_non_funding_flows_are_ignored(self):
        other = {"id": "11", "symbol": "BTC-SWAP-USDT", "coin": "USDT",
                 "flowType": "TRADE", "change": "50", "created": "3000"}
        result = self.resolve(funding_flows=[other, flow(10, "-0.25", 3000)])
        self.assertEqual(result["funding_cashflow_usdt"], "-0.25")


if __name__ == "__main__":
    unittest.main()
