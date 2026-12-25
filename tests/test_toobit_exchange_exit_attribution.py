import unittest

from app.toobit_live_adapter import (
    _verified_exchange_exit_order_types,
    _verified_close_reason_from_fills,
    _merge_verified_close_reasons,
    _verified_saved_tpsl_execution_history,
    _strategy_history_order_fill_windows,
)


class ToobitExchangeExitAttributionTests(unittest.TestCase):
    def setUp(self):
        self.position = {
            "id": "p-1", "symbol": "BTC-SWAP-USDT", "side": "LONG",
            "status": "CLOSED", "openTime": "1700000000000",
            "closeTime": "1700000060000",
        }
        self.fills = [{
            "symbol": "BTC-SWAP-USDT", "side": "SELL_CLOSE",
            "orderId": "12345", "time": "1700000030000",
        }]
        self.orders = [{
            "symbol": "BTC-SWAP-USDT", "side": "SELL",
            "orderId": "12345", "time": "1700000030000",
            "orderType": "MARKET", "status": "FILLED",
        }]

    def test_history_order_windows_include_only_verified_samer_symbols(self):
        fills = [
            {"symbol": "BTC-SWAP-USDT", "time": "1700000030000"},
            {"symbol": "BTC-SWAP-USDT", "time": "1700000040000"},
            {"symbol": "ETH-SWAP-USDT", "time": "1700000050000"},
            {"symbol": "BTC-SWAP-USDT", "time": "invalid"},
        ]
        self.assertEqual(
            _strategy_history_order_fill_windows(fills, {"BTC-SWAP-USDT"}),
            {"BTC-SWAP-USDT": [1700000030000, 1700000040000]},
        )

    def test_no_strategy_symbols_produces_no_history_order_windows(self):
        self.assertEqual(
            _strategy_history_order_fill_windows(
                [{"symbol": "ETH-SWAP-USDT", "time": "1700000030000"}],
                set(),
            ),
            {},
        )

    def test_bulk_algo_history_maps_only_exact_saved_protection_ids(self):
        saved = [{
            "order_id": "700",
            "symbol": "BTC-SWAP-USDT",
            "position_side": "LONG",
            "stop_order_type": "STOP_LOSS",
        }]
        valid = [{
            "orderId": "700",
            "executedOrderId": "900",
            "symbol": "BTC-SWAP-USDT",
            "positionSide": "LONG",
            "side": "SELL",
            "status": "FILLED",
            "type": "STOP_PROFIT_LOSS",
            "stopOrderType": "STOP_LONG_LOSS",
        }]
        rows, errors = _verified_saved_tpsl_execution_history(saved, valid)
        self.assertEqual(errors, [])
        self.assertEqual(rows[0]["executedOrderId"], "900")
        self.assertEqual(rows[0]["stopOrderType"], "STOP_LOSS")

    def test_bulk_algo_history_rejects_mismatched_identity_and_unrelated_orders(self):
        saved = [{
            "order_id": "700",
            "symbol": "BTC-SWAP-USDT",
            "position_side": "LONG",
            "stop_order_type": "STOP_LOSS",
        }]
        wrong = [{
            "orderId": "700",
            "executedOrderId": "900",
            "symbol": "ETH-SWAP-USDT",
            "positionSide": "LONG",
            "side": "SELL",
            "status": "FILLED",
            "type": "STOP_PROFIT_LOSS",
            "stopOrderType": "STOP_LONG_LOSS",
        }, {
            "orderId": "701",
            "executedOrderId": "901",
            "symbol": "BTC-SWAP-USDT",
            "positionSide": "LONG",
            "side": "SELL",
            "status": "FILLED",
            "type": "STOP_PROFIT_LOSS",
            "stopOrderType": "STOP_LONG_LOSS",
        }]
        rows, errors = _verified_saved_tpsl_execution_history(saved, wrong)
        self.assertEqual(rows, [])
        self.assertEqual(errors, ["history_algo_execution_identity_mismatch"])

    def test_exact_exchange_order_match_classifies_market_exit_without_claiming_samer(self):
        mapped = _verified_exchange_exit_order_types(
            self.position, self.fills, self.orders, end_ms=1700000100000,
        )
        self.assertEqual(mapped, {"12345": "MARKET"})
        reason = _verified_close_reason_from_fills(
            self.position, self.fills, stop_loss_order_ids=set(),
            take_profit_order_ids=set(), staged_profit_order_ids=set(),
            exchange_exit_order_types=mapped, end_ms=1700000100000,
        )
        self.assertEqual(reason, "EXCHANGE_MARKET_EXIT")

    def test_exchange_order_requires_exact_symbol_side_and_fill_order_id(self):
        wrong_symbol = [{**self.orders[0], "symbol": "ETH-SWAP-USDT"}]
        wrong_side = [{**self.orders[0], "side": "BUY"}]
        wrong_id = [{**self.orders[0], "orderId": "999"}]
        for rows in (wrong_symbol, wrong_side, wrong_id):
            with self.subTest(rows=rows):
                self.assertEqual(
                    _verified_exchange_exit_order_types(
                        self.position, self.fills, rows, end_ms=1700000100000,
                    ),
                    {},
                )

    def test_exchange_order_must_be_filled_and_inside_position_window(self):
        not_filled = [{**self.orders[0], "status": "CANCELED"}]
        outside_window = [{**self.orders[0], "time": "1700000100001"}]
        for rows in (not_filled, outside_window):
            with self.subTest(rows=rows):
                self.assertEqual(
                    _verified_exchange_exit_order_types(
                        self.position, self.fills, rows, end_ms=1700000200000,
                    ),
                    {},
                )

    def test_report_prefers_exact_saved_protection_reason_over_generic_exchange_exit(self):
        merged = _merge_verified_close_reasons(
            {"p-1": "EXCHANGE_MARKET_EXIT", "p-2": "EXCHANGE_LIMIT_EXIT"},
            {"p-1": "STOP_LOSS"},
        )
        self.assertEqual(merged, {
            "p-1": "STOP_LOSS",
            "p-2": "EXCHANGE_LIMIT_EXIT",
        })

    def test_limit_exit_is_distinguished_from_samer_managed_exit(self):
        mapped = _verified_exchange_exit_order_types(
            self.position, self.fills,
            [{**self.orders[0], "orderType": "LIMIT"}],
            end_ms=1700000100000,
        )
        self.assertEqual(mapped, {"12345": "LIMIT"})
        reason = _verified_close_reason_from_fills(
            self.position, self.fills, stop_loss_order_ids=set(),
            take_profit_order_ids=set(), staged_profit_order_ids=set(),
            exchange_exit_order_types=mapped, end_ms=1700000100000,
        )
        self.assertEqual(reason, "EXCHANGE_LIMIT_EXIT")


if __name__ == "__main__":
    unittest.main()
