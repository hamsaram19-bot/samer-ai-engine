import unittest
from decimal import Decimal

from app.live_risk_snapshot import (
    LiveRiskSnapshotError,
    calculate_daily_realized_pnl,
    calculate_verified_open_risk,
    require_no_open_regular_orders,
    validate_existing_position_leverage,
)
from app.position_sync import FuturesPosition


def exchange_info():
    return {"contracts": [{
        "symbol": "BTC-SWAP-USDT",
        "status": "TRADING",
        "underlying": "BTC",
        "quoteAsset": "USDT",
        "contractMultiplier": "0.001",
        "minTradePrecision": "0.1",
        "inverse": False,
        "categories": ["Crypto"],
        "filters": [
            {"filterType": "LOT_SIZE", "minQty": "0.001", "maxQty": "100", "stepSize": "0.001"},
            {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
            {"filterType": "MIN_NOTIONAL", "minNotional": "0"},
        ],
    }]}


def position(**overrides):
    values = dict(
        symbol="BTC-SWAP-USDT",
        side="LONG",
        contracts=Decimal("10"),
        available_contracts=Decimal("10"),
        average_price=Decimal("100"),
        mark_price=Decimal("102"),
        unrealized_pnl=Decimal("-1"),
        leverage=Decimal("2"),
        margin_type="ISOLATED",
    )
    values.update(overrides)
    return FuturesPosition(**values)


def stop_payload(**overrides):
    row = {
        "orderId": "12345",
        "clientOrderId": "stop-12345",
        "stopOrderType": "STOP_LOSS",
        "status": "ORDER_NEW",
        "symbol": "BTC-SWAP-USDT",
        "positionSide": "LONG",
        "side": "SELL",
        "triggerBy": "MARK_PRICE",
        "origQty": "10",
        "stopPrice": "90",
    }
    row.update(overrides)
    return {"code": 200, "data": [row]}


class LiveRiskSnapshotTests(unittest.TestCase):
    def test_open_risk_uses_verified_stop_and_contract_multiplier(self):
        risk = calculate_verified_open_risk(
            positions=[position()],
            open_tpsl_payload=stop_payload(),
            exchange_info=exchange_info(),
        )
        self.assertEqual(risk, Decimal("0.120"))

    def test_missing_or_duplicate_stop_blocks_snapshot(self):
        with self.assertRaisesRegex(LiveRiskSnapshotError, "missing_or_ambiguous"):
            calculate_verified_open_risk(
                positions=[position()],
                open_tpsl_payload={"code": 200, "data": []},
                exchange_info=exchange_info(),
            )
        payload = stop_payload()
        payload["data"].append(dict(payload["data"][0], orderId="12346"))
        with self.assertRaisesRegex(LiveRiskSnapshotError, "missing_or_ambiguous"):
            calculate_verified_open_risk(
                positions=[position()],
                open_tpsl_payload=payload,
                exchange_info=exchange_info(),
            )

    def test_partial_position_availability_blocks_risk_snapshot(self):
        with self.assertRaisesRegex(LiveRiskSnapshotError, "not_fully_available"):
            calculate_verified_open_risk(
                positions=[position(available_contracts=Decimal("9"))],
                open_tpsl_payload=stop_payload(),
                exchange_info=exchange_info(),
            )

    def test_stop_already_triggered_or_wrong_side_blocks_risk_snapshot(self):
        with self.assertRaisesRegex(LiveRiskSnapshotError, "long_position_stop_not_below_mark"):
            calculate_verified_open_risk(
                positions=[position()],
                open_tpsl_payload=stop_payload(stopPrice="103"),
                exchange_info=exchange_info(),
            )

    def test_contract_that_cannot_close_blocks_open_risk_snapshot(self):
        payload = exchange_info()
        payload["contracts"][0]["status"] = "CLOSE_FORBIDDEN"
        with self.assertRaisesRegex(LiveRiskSnapshotError, "open_position_close_not_allowed"):
            calculate_verified_open_risk(
                positions=[position()],
                open_tpsl_payload=stop_payload(),
                exchange_info=payload,
            )

    def test_any_account_wide_open_regular_order_blocks_new_entry(self):
        with self.assertRaisesRegex(LiveRiskSnapshotError, "account_has_open_regular_orders"):
            require_no_open_regular_orders({"code": 200, "data": [{
                "symbol": "ETH-SWAP-USDT", "side": "BUY", "positionSide": "LONG",
                "status": "NEW", "origQty": "1",
            }]})

    def test_empty_account_wide_open_order_snapshot_passes(self):
        require_no_open_regular_orders({"code": 200, "data": []})

    def test_daily_realized_pnl_sums_closed_positions_only(self):
        result = calculate_daily_realized_pnl({
            "code": 200,
            "data": [
                {"status": "CLOSED", "realizedPnL": "-10.5"},
                {"status": "CLOSED", "realizedPnL": "2"},
                {"status": "OPEN", "realizedPnL": "-999"},
            ],
        })
        self.assertEqual(result, Decimal("-8.5"))

    def test_truncated_daily_history_blocks_snapshot(self):
        with self.assertRaisesRegex(LiveRiskSnapshotError, "may_be_truncated"):
            calculate_daily_realized_pnl({"data": [{}] * 1000})

    def test_exchange_reported_existing_position_leverage_above_old_global_default_passes(self):
        validate_existing_position_leverage([position(leverage=Decimal("119"))])

    def test_existing_position_leverage_can_be_checked_against_explicit_exchange_limit(self):
        with self.assertRaisesRegex(LiveRiskSnapshotError, "leverage_limit_exceeded"):
            validate_existing_position_leverage(
                [position(leverage=Decimal("121"))],
                maximum_leverage=Decimal("120"),
            )

    def test_non_positive_existing_position_leverage_fails_closed(self):
        with self.assertRaisesRegex(LiveRiskSnapshotError, "invalid_existing_position_leverage"):
            validate_existing_position_leverage([position(leverage=Decimal("0"))])


if __name__ == "__main__":
    unittest.main()
