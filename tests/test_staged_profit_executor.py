import asyncio
import os
import tempfile
import unittest
from decimal import Decimal

from app.staged_profit_executor import run_staged_profit_taking_cycle
from app.staged_profit_ledger import SQLiteStagedProfitLedger
from app.toobit_live_adapter import (
    _save_meta, _save_verified_protection_ids,
    persist_staged_protection_metadata,
)


def tpsl_rows(quantity="0"):
    return [
        {
            "symbol": "BTC-SWAP-USDT", "positionSide": "LONG", "side": "SELL",
            "status": "ORDER_NEW", "stopOrderType": "STOP_LOSS",
            "stopType": "FIXED_STOP", "stopPrice": "90", "triggerBy": "MARK_PRICE",
            "origQty": quantity, "orderId": "sl-1", "clientOrderId": "sl-client-1",
        },
        {
            "symbol": "BTC-SWAP-USDT", "positionSide": "LONG", "side": "SELL",
            "status": "ORDER_NEW", "stopOrderType": "TAKE_PROFIT",
            "stopType": "FIXED_STOP", "stopPrice": "120", "triggerBy": "CONTRACT_PRICE",
            "origQty": quantity, "orderId": "tp-1", "clientOrderId": "tp-client-1",
        },
    ]


def audit_candidate():
    return {
        "symbol": "BTC-SWAP-USDT",
        "position_side": "LONG",
        "status": "MAPPED",
        "position_key": "toobit-entry:entry-123:exchange-456",
        "protection": {
            "stop_loss_order_id": "sl-1",
            "stop_loss_client_order_id": "sl-client-1",
            "take_profit_order_id": "tp-1",
            "take_profit_client_order_id": "tp-client-1",
        },
        "exchange_contracts": "1",
        "available_contracts": "1",
        "available_quantity_matches": True,
        "trade_history_verified": True,
        "funding_attribution_verified": True,
        "net_profit_accounting_verified": True,
        "profit_stage_plan": {
            "action": "PARTIAL_CLOSE", "stage": "P1",
            "close_quantity": "0.25",
            "expected_remaining_quantity": "0.75",
            "net_r": "1.1",
        },
    }


class FakeStagedProfitClient:
    def __init__(self, *, submit_error=False, protection_error=False):
        self.submit_error = submit_error
        self.protection_error = protection_error
        self.close_calls = 0
        self.resize_calls = 0
        self.cancel_calls = 0
        self.position_calls = 0
        self.algo_calls = 0
        self.resized = False

    async def get_positions(self, *, symbol, side):
        self.position_calls += 1
        qty = "1" if self.position_calls == 1 else "0.75"
        return {"code": 200, "data": [{
            "symbol": symbol, "side": side,
            "position": qty, "available": qty, "markPrice": "100",
        }]}

    async def list_open_algo_orders(self, *, symbol):
        self.algo_calls += 1
        return {"code": 200, "data": tpsl_rows("0.75" if self.resized else "0")}

    async def list_open_orders(self, *, symbol):
        return {"code": 200, "data": []}

    async def create_close_order_v1(self, **kwargs):
        self.close_calls += 1
        if self.submit_error:
            raise TimeoutError("simulated timeout")
        return {"code": 200, "data": {
            "orderId": "close-1",
            "clientOrderId": kwargs["new_client_order_id"],
        }}

    async def get_close_order_v1(self, *, symbol, orig_client_order_id):
        return {"code": 200, "data": {
            "symbol": symbol, "orderId": "close-1", "clientOrderId": orig_client_order_id,
            "status": "FILLED", "executedQty": "0.25",
        }}

    async def cancel_close_order_v1(self, *, symbol, orig_client_order_id):
        self.cancel_calls += 1
        if hasattr(self, "order_status"):
            self.order_status = "CANCELED"
        return {"code": 200, "data": {"status": "CANCELED"}}

    async def set_trading_stop(self, **kwargs):
        self.resize_calls += 1
        self.assert_sizes = (kwargs["sl_size"], kwargs["tp_size"])
        if self.protection_error:
            raise TimeoutError("protection timeout")
        self.resized = True
        return {"code": 200, "data": {}}

    async def aclose(self):
        return None


class StagedProfitExecutorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.temp.name, "staged.db")
        self.ledger = SQLiteStagedProfitLedger(self.path)

    def tearDown(self):
        self.temp.cleanup()

    async def _run(self, client):
        async def audit_reader():
            return {
                "mode": "READ_ONLY_STAGED_PROFIT_LIFECYCLE_AUDIT",
                "live_order_submission": False,
                "positions_closed": False,
                "results": [audit_candidate()],
            }
        self.persisted_protection = []
        return await run_staged_profit_taking_cycle(
            audit_reader=audit_reader,
            client_factory=lambda: client,
            ledger=self.ledger,
            submit_lock=asyncio.Lock(),
            protection_metadata_writer=lambda record, stop, target, quantity: self.persisted_protection.append(
                (dict(record), dict(stop), dict(target), quantity)
            ),
        )

    async def test_exact_filled_close_resizes_both_protection_legs_and_verifies(self):
        client = FakeStagedProfitClient()
        result = await self._run(client)
        self.assertEqual(result["verified"], 1, msg=str(result))
        self.assertEqual(client.close_calls, 1)
        self.assertEqual(client.resize_calls, 1)
        self.assertEqual(client.assert_sizes, ("0.75", "0.75"))
        self.assertEqual(len(self.persisted_protection), 1)
        _, persisted_stop, persisted_target, persisted_quantity = self.persisted_protection[0]
        self.assertEqual(persisted_stop["orderId"], "sl-1")
        self.assertEqual(persisted_target["orderId"], "tp-1")
        self.assertEqual(persisted_quantity, Decimal("0.75"))
        record = self.ledger.get("toobit-entry:entry-123:exchange-456", "P1")
        self.assertEqual(record["state"], "VERIFIED")
        self.assertEqual(record["position_verified_quantity"], "0.75")
        self.assertEqual(record["stop_protection_verified_quantity"], "0.75")
        self.assertEqual(record["take_profit_protection_verified_quantity"], "0.75")

    async def test_ambiguous_close_submission_is_fenced_without_retry(self):
        client = FakeStagedProfitClient(submit_error=True)
        result = await self._run(client)
        self.assertEqual(result["ambiguous"], 1, msg=str(result))
        self.assertEqual(client.close_calls, 1)
        self.assertEqual(self.ledger.get("toobit-entry:entry-123:exchange-456", "P1")["state"], "AMBIGUOUS")
        await self._run(client)
        self.assertEqual(client.close_calls, 1)

    async def test_ambiguous_protection_resize_is_never_blindly_retried(self):
        client = FakeStagedProfitClient(protection_error=True)
        result = await self._run(client)
        self.assertEqual(result["pending_protection"], 1, msg=str(result))
        self.assertEqual(client.resize_calls, 1)
        record = self.ledger.get("toobit-entry:entry-123:exchange-456", "P1")
        self.assertEqual(record["state"], "PROTECTION_RESIZE_PENDING_READBACK")
        await self._run(client)
        self.assertEqual(client.resize_calls, 1)

    async def test_metadata_persistence_failure_keeps_stage_pending_without_repeating_resize(self):
        client = FakeStagedProfitClient()
        async def audit_reader():
            candidate = audit_candidate()
            candidate["position_key"] = "toobit-entry:entry-123:exchange-456"
            return {
                "mode": "READ_ONLY_STAGED_PROFIT_LIFECYCLE_AUDIT",
                "live_order_submission": False,
                "positions_closed": False,
                "results": [candidate],
            }
        def fail_metadata(*args):
            raise RuntimeError("metadata persistence unavailable")
        async def run_once():
            return await run_staged_profit_taking_cycle(
                audit_reader=audit_reader, client_factory=lambda: client,
                ledger=self.ledger, submit_lock=asyncio.Lock(),
                protection_metadata_writer=fail_metadata,
            )
        first = await run_once()
        self.assertEqual(first["pending_protection"], 1)
        self.assertEqual(client.resize_calls, 1)
        self.assertEqual(
            self.ledger.get("toobit-entry:entry-123:exchange-456", "P1")["state"],
            "PROTECTION_RESIZE_PENDING_READBACK",
        )
        second = await run_once()
        self.assertEqual(second["pending_protection"], 1)
        self.assertEqual(client.resize_calls, 1)
        self.assertEqual(client.close_calls, 1)

    async def test_terminal_partial_fill_resizes_both_legs_and_never_retries_stage(self):
        class PartialFillClient(FakeStagedProfitClient):
            def __init__(self):
                super().__init__()
                self.order_status = "PARTIALLY_FILLED"
            async def get_positions(self, *, symbol, side):
                self.position_calls += 1
                qty = "1" if self.position_calls == 1 else "0.9"
                return {"code": 200, "data": [{
                    "symbol": symbol, "side": side,
                    "position": qty, "available": qty, "markPrice": "100",
                }]}
            async def list_open_algo_orders(self, *, symbol):
                self.algo_calls += 1
                return {"code": 200, "data": tpsl_rows("0.9" if self.resized else "0")}
            async def get_close_order_v1(self, *, symbol, orig_client_order_id):
                return {"code": 200, "data": {
                    "symbol": symbol, "orderId": "close-1", "clientOrderId": orig_client_order_id,
                    "status": self.order_status, "executedQty": "0.1",
                }}
        client = PartialFillClient()
        first = await self._run(client)
        self.assertEqual(first["partial_fills"], 1, msg=str(first))
        self.assertEqual(client.cancel_calls, 1)
        self.assertEqual(client.resize_calls, 1)
        record = self.ledger.get("toobit-entry:entry-123:exchange-456", "P1")
        self.assertEqual(record["state"], "PARTIALLY_FILLED")
        self.assertTrue(record["detail"].startswith("partial_protection_resize_attempted"), msg=str(first))
        await self._run(client)
        self.assertEqual(client.resize_calls, 1)
        self.assertEqual(client.close_calls, 1)

    async def test_fresh_net_profit_audit_must_still_authorize_stage_under_lock(self):
        calls = 0
        async def audit_reader():
            nonlocal calls
            calls += 1
            candidate = audit_candidate()
            if calls > 1:
                candidate["profit_stage_plan"] = {
                    "action": "HOLD", "reason": "no_new_net_profit_stage_reached",
                }
            return {
                "mode": "READ_ONLY_STAGED_PROFIT_LIFECYCLE_AUDIT",
                "live_order_submission": False,
                "positions_closed": False,
                "results": [candidate],
            }
        client = FakeStagedProfitClient()
        result = await run_staged_profit_taking_cycle(
            audit_reader=audit_reader,
            client_factory=lambda: client,
            ledger=self.ledger,
            submit_lock=asyncio.Lock(),
        )
        self.assertEqual(calls, 2)
        self.assertEqual(client.close_calls, 0)
        self.assertIsNone(self.ledger.get("toobit-entry:entry-123:exchange-456", "P1"))
        self.assertEqual(result["verified"], 0)

    async def test_pending_intent_reconciles_even_when_fresh_audit_fails(self):
        self.ledger.register_submission(
            position_key="toobit-entry:entry-123:exchange-456", stage="P1",
            symbol="BTC-SWAP-USDT", position_side="LONG",
            client_order_id="samer-stage-p1-123",
            requested_quantity="0.25", expected_remaining_quantity="0.75",
            pre_close_stop_order_id="sl-1",
            pre_close_stop_client_order_id="sl-client-1",
            pre_close_take_profit_order_id="tp-1",
            pre_close_take_profit_client_order_id="tp-client-1",
        )
        self.ledger.mark_acknowledged(
            position_key="toobit-entry:entry-123:exchange-456", stage="P1",
            exchange_order_id="close-1",
        )
        client = FakeStagedProfitClient()
        client.position_calls = 1
        async def broken_audit():
            raise RuntimeError("fresh audit unavailable")
        result = await run_staged_profit_taking_cycle(
            audit_reader=broken_audit, client_factory=lambda: client,
            ledger=self.ledger, submit_lock=asyncio.Lock(),
        )
        self.assertTrue(result["audit_unavailable"])
        self.assertEqual(result["audit_error"], "RuntimeError")
        self.assertEqual(result["verified"], 1, msg=str(result))
        self.assertEqual(
            self.ledger.get("toobit-entry:entry-123:exchange-456", "P1")["state"],
            "VERIFIED",
        )
        self.assertEqual(client.close_calls, 0)
        self.assertEqual(client.resize_calls, 1)

    async def test_closed_submission_gate_prevents_new_order_without_claiming_stage(self):
        client = FakeStagedProfitClient()
        async def audit_reader():
            return {
                "mode": "READ_ONLY_STAGED_PROFIT_LIFECYCLE_AUDIT",
                "live_order_submission": False,
                "positions_closed": False,
                "results": [audit_candidate()],
            }
        result = await run_staged_profit_taking_cycle(
            audit_reader=audit_reader, client_factory=lambda: client,
            ledger=self.ledger, submit_lock=asyncio.Lock(),
            submission_allowed=lambda: False,
        )
        self.assertEqual(client.close_calls, 0)
        self.assertIsNone(self.ledger.get("toobit-entry:entry-123:exchange-456", "P1"))
        self.assertEqual(result["live_close_submissions"], 0)

    async def test_gate_closing_after_durable_claim_releases_unsubmitted_intent(self):
        calls = 0
        def gate():
            nonlocal calls
            calls += 1
            return calls == 1
        async def audit_reader():
            return {
                "mode": "READ_ONLY_STAGED_PROFIT_LIFECYCLE_AUDIT",
                "live_order_submission": False,
                "positions_closed": False,
                "results": [audit_candidate()],
            }
        client = FakeStagedProfitClient()
        result = await run_staged_profit_taking_cycle(
            audit_reader=audit_reader, client_factory=lambda: client,
            ledger=self.ledger, submit_lock=asyncio.Lock(),
            protection_metadata_writer=lambda *args: None,
            submission_allowed=gate,
        )
        self.assertEqual(calls, 2)
        self.assertEqual(client.close_calls, 0)
        self.assertIsNone(self.ledger.get("toobit-entry:entry-123:exchange-456", "P1"))
        self.assertEqual(result["live_close_submissions"], 0)

    async def test_any_pending_regular_order_on_symbol_blocks_stage_close(self):
        class PendingOppositeOrderClient(FakeStagedProfitClient):
            async def list_open_orders(self, *, symbol):
                return {"code": 200, "data": [{
                    "symbol": symbol, "side": "BUY", "positionSide": "SHORT",
                    "orderId": "manual-opposite-order",
                }]}
        client = PendingOppositeOrderClient()
        result = await self._run(client)
        self.assertEqual(client.close_calls, 0)
        self.assertEqual(result["live_close_submissions"], 0)
        self.assertIsNone(self.ledger.get("toobit-entry:entry-123:exchange-456", "P1"))

    async def test_restart_recovers_replaced_protection_ids_without_second_resize(self):
        class ReplacementIdsClient(FakeStagedProfitClient):
            async def list_open_algo_orders(self, *, symbol):
                self.algo_calls += 1
                rows = tpsl_rows("0.75" if self.resized else "0")
                if self.resized:
                    rows[0]["orderId"] = "sl-2"
                    rows[0]["clientOrderId"] = "sl-client-2"
                    rows[1]["orderId"] = "tp-2"
                    rows[1]["clientOrderId"] = "tp-client-2"
                return {"code": 200, "data": rows}
        _save_meta(
            self.path, "entry-123", "LONG", "90", "MARK_PRICE",
            "SELL", "120", "CONTRACT_PRICE",
        )
        _save_verified_protection_ids(
            self.path, "entry-123",
            stop={"order_id": "sl-1", "stop_client_order_id": "sl-client-1"},
            take_profit={"order_id": "tp-1", "take_profit_client_order_id": "tp-client-1"},
            protected_quantity=Decimal("1"),
        )
        client = ReplacementIdsClient()
        async def audit_reader():
            return {
                "mode": "READ_ONLY_STAGED_PROFIT_LIFECYCLE_AUDIT",
                "live_order_submission": False,
                "positions_closed": False,
                "results": [audit_candidate()],
            }
        def fail_first_metadata(*args):
            raise RuntimeError("simulated metadata persistence crash")
        first = await run_staged_profit_taking_cycle(
            audit_reader=audit_reader, client_factory=lambda: client,
            ledger=self.ledger, submit_lock=asyncio.Lock(),
            protection_metadata_writer=fail_first_metadata,
        )
        self.assertEqual(first["pending_protection"], 1)
        self.assertEqual(client.resize_calls, 1)
        pending = self.ledger.get("toobit-entry:entry-123:exchange-456", "P1")
        self.assertEqual(pending["state"], "PROTECTION_RESIZE_PENDING_READBACK")
        self.assertEqual(pending["pre_close_stop_order_id"], "sl-1")

        second = await run_staged_profit_taking_cycle(
            audit_reader=audit_reader, client_factory=lambda: client,
            ledger=self.ledger, submit_lock=asyncio.Lock(),
            protection_metadata_writer=lambda record, stop, target, qty:
                persist_staged_protection_metadata(record, stop, target, qty, path=self.path),
        )
        verified = self.ledger.get("toobit-entry:entry-123:exchange-456", "P1")
        self.assertEqual(second["verified"], 1)
        self.assertEqual(client.close_calls, 1)
        self.assertEqual(client.resize_calls, 1)
        self.assertEqual(verified["state"], "VERIFIED")
        self.assertEqual(verified["pre_close_stop_order_id"], "sl-2")
        self.assertEqual(verified["pre_close_take_profit_order_id"], "tp-2")
        self.assertEqual(_save_verified_protection_ids.__name__, "_save_verified_protection_ids")

    async def test_unfilled_new_market_order_is_cancelled_and_never_resubmitted(self):
        class NewOrderClient(FakeStagedProfitClient):
            def __init__(self):
                super().__init__()
                self.order_status = "NEW"
            async def get_close_order_v1(self, *, symbol, orig_client_order_id):
                return {"code": 200, "data": {
                    "symbol": symbol, "orderId": "close-1",
                    "clientOrderId": orig_client_order_id,
                    "status": self.order_status, "executedQty": "0",
                }}
        client = NewOrderClient()
        result = await self._run(client)
        self.assertEqual(client.close_calls, 1)
        self.assertEqual(client.cancel_calls, 1)
        self.assertEqual(client.resize_calls, 0)
        record = self.ledger.get("toobit-entry:entry-123:exchange-456", "P1")
        self.assertEqual(record["state"], "CANCELLED")
        self.assertEqual(result["live_close_submissions"], 0)

    async def test_preexisting_fixed_quantity_protection_blocks_close_submission(self):
        class FixedQuantityClient(FakeStagedProfitClient):
            async def list_open_algo_orders(self, *, symbol):
                self.algo_calls += 1
                return {"code": 200, "data": tpsl_rows("1")}
        client = FixedQuantityClient()
        result = await self._run(client)
        self.assertEqual(result["verified"], 0)
        self.assertEqual(client.close_calls, 0)
        self.assertIsNone(self.ledger.get("toobit-entry:entry-123:exchange-456", "P1"))


if __name__ == "__main__":
    unittest.main()
