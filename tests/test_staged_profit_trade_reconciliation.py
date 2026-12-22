import unittest

from app.staged_profit_trade_reconciliation import (
    TradeLifecycleReconciliationError,
    reconcile_current_position_trade_lifecycle,
)


def trade(tid, oid, side, qty, price, time, commission="0.01", rebate="0", pnl="0"):
    return {
        "id": str(tid), "orderId": str(oid), "symbol": "BTC-SWAP-USDT",
        "side": side, "qty": str(qty), "price": str(price), "time": str(time),
        "commissionAsset": "USDT", "commission": str(commission),
        "makerRebate": str(rebate), "realizedPnl": str(pnl),
    }


class StagedProfitTradeReconciliationTests(unittest.TestCase):
    def resolve(self, trades, **kwargs):
        args = {
            "symbol": "BTC-SWAP-USDT", "position_side": "LONG",
            "exchange_contracts": "0.75", "exchange_average_price": "100",
            "price_tick": "0.1", "entry_exchange_order_id": "entry-1",
            "trades": trades, "history_complete": True,
            "authorized_close_order_ids": {"stage-close-1", "sl-1", "tp-1"},
        }
        args.update(kwargs)
        return reconcile_current_position_trade_lifecycle(**args)

    def test_verifies_entry_and_authorized_partial_close_against_exchange(self):
        rows = [
            trade("1", "entry-1", "BUY_OPEN", "1", "100", 1000),
            trade("2", "stage-close-1", "SELL_CLOSE", "0.25", "110", 2000, pnl="2.5"),
        ]
        result = self.resolve(rows)
        self.assertTrue(result["verified"])
        self.assertEqual(result["current_contracts"], "0.75")
        self.assertEqual(result["initial_open_quantity"], "1")
        self.assertEqual(result["authorized_close_order_ids"], ["stage-close-1"])
        self.assertFalse(result["net_profit_calculation_ready"])

    def test_same_millisecond_fills_follow_numeric_exchange_trade_id_order(self):
        rows = [
            trade("10", "stage-close-1", "SELL_CLOSE", "0.25", "110", 1000, pnl="2.5"),
            trade("9", "entry-1", "BUY_OPEN", "1", "100", 1000),
        ]
        result = self.resolve(rows)
        self.assertEqual(result["current_contracts"], "0.75")
        self.assertEqual(result["authorized_close_order_ids"], ["stage-close-1"])

    def test_historical_closed_manual_lifecycle_does_not_poison_current_bot_lifecycle(self):
        rows = [
            trade("1", "old-manual-open", "BUY_OPEN", "0.5", "95", 500),
            trade("2", "old-manual-close", "SELL_CLOSE", "0.5", "98", 750),
            trade("3", "entry-1", "BUY_OPEN", "0.75", "100", 1000),
        ]
        result = self.resolve(rows)
        self.assertEqual(result["current_contracts"], "0.75")
        self.assertEqual(result["entry_exchange_order_id"], "entry-1")

    def test_manual_close_is_rejected(self):
        rows = [
            trade("1", "entry-1", "BUY_OPEN", "1", "100", 1000),
            trade("2", "manual-close", "SELL_CLOSE", "0.25", "110", 2000),
        ]
        with self.assertRaisesRegex(
            TradeLifecycleReconciliationError, "unrecognized_close_order"
        ):
            self.resolve(rows)

    def test_manual_reopen_after_flat_is_not_owned_by_old_entry(self):
        rows = [
            trade("1", "entry-1", "BUY_OPEN", "1", "100", 1000),
            trade("2", "sl-1", "SELL_CLOSE", "1", "90", 2000),
            trade("3", "manual-open", "BUY_OPEN", "0.75", "100", 3000),
        ]
        with self.assertRaisesRegex(
            TradeLifecycleReconciliationError, "current_lifecycle_not_owned"
        ):
            self.resolve(rows)

    def test_manual_scale_in_is_rejected(self):
        rows = [
            trade("1", "entry-1", "BUY_OPEN", "0.5", "100", 1000),
            trade("2", "manual-open", "BUY_OPEN", "0.5", "100", 1500),
        ]
        with self.assertRaisesRegex(
            TradeLifecycleReconciliationError, "current_lifecycle_not_owned"
        ):
            self.resolve(rows, exchange_contracts="1")

    def test_unverified_history_coverage_is_rejected(self):
        with self.assertRaisesRegex(
            TradeLifecycleReconciliationError, "coverage_incomplete"
        ):
            self.resolve([trade("1", "entry-1", "BUY_OPEN", "1", "100", 1000)],
                         exchange_contracts="1", history_complete=False)

    def test_average_price_must_match_exchange(self):
        rows = [trade("1", "entry-1", "BUY_OPEN", "1", "100", 1000)]
        with self.assertRaisesRegex(
            TradeLifecycleReconciliationError, "average_price_differs"
        ):
            self.resolve(rows, exchange_contracts="1", exchange_average_price="105")

    def test_contract_quantity_must_match_exchange(self):
        rows = [trade("1", "entry-1", "BUY_OPEN", "1", "100", 1000)]
        with self.assertRaisesRegex(
            TradeLifecycleReconciliationError, "quantity_differs"
        ):
            self.resolve(rows, exchange_contracts="0.9")

    def test_duplicate_trade_id_conflict_is_rejected(self):
        first = trade("1", "entry-1", "BUY_OPEN", "1", "100", 1000)
        second = trade("1", "different-order", "BUY_OPEN", "1", "100", 1000)
        with self.assertRaisesRegex(
            TradeLifecycleReconciliationError, "conflicting_duplicate"
        ):
            self.resolve([first, second], exchange_contracts="1")

    def test_fee_asset_must_be_usdt(self):
        row = trade("1", "entry-1", "BUY_OPEN", "1", "100", 1000)
        row["commissionAsset"] = "BTC"
        with self.assertRaisesRegex(
            TradeLifecycleReconciliationError, "unsupported_trade_fee_asset"
        ):
            self.resolve([row], exchange_contracts="1")


if __name__ == "__main__":
    unittest.main()
