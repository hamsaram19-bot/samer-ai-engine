from __future__ import annotations

import asyncio
import unittest
from decimal import Decimal
from types import SimpleNamespace

from app.adaptive_profit_protection_worker import run_adaptive_profit_protection_cycle


class FakeClient:
    def __init__(self):
        self.amendments = []

    async def list_open_algo_orders(self, *, symbol):
        stop_id = "12" if self.amendments else "11"
        stop_client_id = "new-stop" if self.amendments else "old-stop"
        stop_price = "100.5" if self.amendments else "98"
        return {"code": 200, "data": [
            {
                "orderId": stop_id, "clientOrderId": stop_client_id,
                "symbol": symbol, "side": "SELL", "positionSide": "LONG",
                "stopOrderType": "STOP_LOSS", "stopType": "FIXED_STOP",
                "status": "ORDER_NEW", "stopPrice": stop_price,
                "origQty": "2", "triggerBy": "MARK_PRICE",
            },
            {
                "orderId": "22", "clientOrderId": "tp",
                "symbol": symbol, "side": "SELL", "positionSide": "LONG",
                "stopOrderType": "TAKE_PROFIT", "stopType": "FIXED_STOP",
                "status": "ORDER_NEW", "stopPrice": "110",
                "origQty": "2", "triggerBy": "CONTRACT_PRICE",
            },
        ]}

    async def amend_fixed_tpsl_order(self, **kwargs):
        self.amendments.append(kwargs)
        return {"data": {"orderId": "12", "clientOrderId": "new-stop"}}

    async def get_positions(self, *, symbol, side):
        return {"data": [{
            "symbol": symbol, "side": side, "position": "2",
            "available": "2", "markPrice": "102",
        }]}

    async def aclose(self):
        pass


async def async_value(value):
    return value


class AdaptiveProfitWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_worker_applies_only_verified_stop_tightening(self):
        client = FakeClient()
        states = []
        audit = {
            "mode": "READ_ONLY_ADAPTIVE_AUDIT",
            "exchange_mutations": 0,
            "results": [{
                "symbol": "BTC-SWAP-USDT", "side": "LONG",
                "action": "UPDATE_PROTECTION", "mark_price": "102",
                "proposed_stop_loss": "100.5", "proposed_take_profit": "111",
            }],
        }
        positions = [SimpleNamespace(
            symbol="BTC-SWAP-USDT", side="LONG",
            contracts=Decimal("2"), available_contracts=Decimal("2"),
        )]
        protection = {"results": [{
            "symbol": "BTC-SWAP-USDT", "side": "LONG",
            "contracts": "2", "available_contracts": "2",
            "status": "FULLY_PROTECTED",
            "stop_loss_full_coverage_count": 1,
            "take_profit_full_coverage_count": 1,
            "stop_loss_price": "98", "take_profit_price": "110",
        }]}
        result = await run_adaptive_profit_protection_cycle(
            audit_reader=lambda: async_value(audit),
            positions_reader=lambda: async_value(positions),
            protection_reader=lambda: async_value(protection),
            contract_filters_reader=lambda symbol: async_value(SimpleNamespace(tick_size=Decimal("0.1"))),
            client_factory=lambda: client, submit_lock=asyncio.Lock(),
            begin_intent=lambda key, detail: states.append(("SUBMITTING", key)) or True,
            finish_intent=lambda key, state, detail: states.append((state, key)),
        )
        self.assertEqual(result["verified"], 1)
        self.assertEqual(result["new_positions_opened"], 0)
        self.assertEqual(len(client.amendments), 1)
        self.assertEqual(client.amendments[0]["stop_price"], "100.5")
        self.assertEqual(result["results"][0]["take_profit_price"], "110")
        self.assertEqual(states[-1][0], "VERIFIED")

    async def test_worker_refuses_to_mutate_when_audit_is_not_read_only(self):
        client = FakeClient()
        with self.assertRaisesRegex(Exception, "adaptive_audit_not_read_only"):
            await run_adaptive_profit_protection_cycle(
                audit_reader=lambda: async_value({
                    "mode": "READ_ONLY_ADAPTIVE_AUDIT",
                    "exchange_mutations": 1, "results": [],
                }),
                positions_reader=lambda: async_value([]),
                protection_reader=lambda: async_value({"results": []}),
                contract_filters_reader=lambda symbol: async_value(SimpleNamespace(tick_size=Decimal("0.1"))),
                client_factory=lambda: client, submit_lock=asyncio.Lock(),
                begin_intent=lambda key, detail: True,
                finish_intent=lambda key, state, detail: None,
            )
        self.assertEqual(client.amendments, [])


    async def test_malformed_position_isolated_and_valid_candidate_still_processed(self):
        client = FakeClient()
        audit = {
            "mode": "READ_ONLY_ADAPTIVE_AUDIT", "exchange_mutations": 0,
            "results": [
                {"symbol": "ETH-SWAP-USDT", "side": "LONG",
                 "action": "UPDATE_PROTECTION", "mark_price": "102",
                 "proposed_stop_loss": "100.5"},
                {"symbol": "BTC-SWAP-USDT", "side": "LONG",
                 "action": "UPDATE_PROTECTION", "mark_price": "102",
                 "proposed_stop_loss": "100.5"},
            ],
        }
        positions = [
            SimpleNamespace(symbol="ETH-SWAP-USDT", side="LONG",
                            contracts="not-a-number", available_contracts="2"),
            SimpleNamespace(symbol="BTC-SWAP-USDT", side="LONG",
                            contracts=Decimal("2"), available_contracts=Decimal("2")),
        ]
        protection = {"results": [
            {"symbol": symbol, "side": "LONG", "contracts": "2",
             "status": "FULLY_PROTECTED", "stop_loss_full_coverage_count": 1,
             "take_profit_full_coverage_count": 1,
             "stop_loss_price": "98", "take_profit_price": "110"}
            for symbol in ("ETH-SWAP-USDT", "BTC-SWAP-USDT")
        ]}
        result = await run_adaptive_profit_protection_cycle(
            audit_reader=lambda: async_value(audit),
            positions_reader=lambda: async_value(positions),
            protection_reader=lambda: async_value(protection),
            contract_filters_reader=lambda symbol: async_value(SimpleNamespace(tick_size=Decimal("0.1"))),
            client_factory=lambda: client, submit_lock=asyncio.Lock(),
            begin_intent=lambda key, detail: True,
            finish_intent=lambda key, state, detail: None,
        )
        self.assertEqual(result["verified"], 1)
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(result["results"][0]["reason"], "invalid_position_or_protection_quantity")
        self.assertEqual(len(client.amendments), 1)


if __name__ == "__main__":
    unittest.main()
