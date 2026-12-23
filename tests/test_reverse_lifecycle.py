"""Mock-only tests for reverse recovery, reconciliation and replacement TP/SL."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import reverse_lifecycle
from app.reverse_execution_ledger import (
    ReverseExecutionLifecycleError, SQLiteReverseExecutionLedger,
)
from app.toobit_position_mode import verify_toobit_position_mode
from app.toobit_v2_order_client import ToobitV2OrderError

SYMBOL = "BTC-SWAP-USDT"


def leg(kind, price, *, order_id, side="SHORT", quantity="0"):
    return {
        "symbol": SYMBOL, "positionSide": side, "stopOrderType": kind,
        "side": "BUY" if side == "SHORT" else "SELL", "status": "ORDER_NEW",
        "stopPrice": price, "origQty": quantity, "triggerBy": "MARK_PRICE",
        "orderId": order_id, "clientOrderId": "c" + order_id,
    }


class FakeExchange:
    """In-memory Toobit double; records every write."""

    def __init__(self):
        self.positions = {"LONG": "0", "SHORT": "2"}
        self.order = {"orderId": "900", "symbol": SYMBOL, "side": "SELL_OPEN",
                      "status": "FILLED", "executedQty": "2"}
        self.algo = []
        self.open_orders = []
        self.leverage = [{"symbolId": SYMBOL, "positionMode": "ONE_WAY"}]
        self.reversals = []
        self.installs = []
        self.install_effect = "apply"
        self.reverse_error = None

    async def get_positions(self, *, symbol, side):
        quantity = self.positions[side]
        return {"code": 200, "data": [{
            "symbol": symbol, "side": side, "position": quantity,
            "available": quantity, "markPrice": "100",
        }]}

    async def get_order_by_exchange_id(self, *, exchange_order_id):
        return dict(self.order)

    async def list_open_algo_orders_all(self, *, symbol):
        return {"code": 200, "data": list(self.algo)}

    async def list_open_orders(self, *, symbol):
        return {"code": 200, "data": list(self.open_orders)}

    async def get_account_leverage(self):
        return self.leverage

    async def set_trading_stop(self, *, symbol, side, stop_loss=None, take_profit=None,
                               sl_trigger_by=None, tp_trigger_by=None):
        self.installs.append((side, stop_loss, take_profit))
        if self.install_effect == "lost":
            raise ToobitV2OrderError("toobit_trading_stop_state_unknown:ReadTimeout")
        if stop_loss:
            self.algo.append(leg("STOP_LOSS", stop_loss, order_id="11"))
        if take_profit:
            self.algo.append(leg("TAKE_PROFIT", take_profit, order_id="12"))
        if self.install_effect == "applied_then_timeout":
            raise ToobitV2OrderError("toobit_trading_stop_state_unknown:ReadTimeout")

    async def reverse_position_v1(self, *, ledger, intent_id, **kwargs):
        ledger.claim_exchange_submission(intent_id, execution_approved=True)
        self.reversals.append(kwargs)
        if self.reverse_error:
            ledger.mark_ambiguous(intent_id, reason="transport:ReadTimeout")
            raise ToobitV2OrderError(self.reverse_error)
        ledger.transition(intent_id, "ACKNOWLEDGED", exchange_order_id="900")
        self.positions = {"LONG": "0", "SHORT": "2"}
        self.algo = []


class LifecycleTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.temp.name) / "samer.db")
        self.ledger = SQLiteReverseExecutionLedger(self.path)
        self.exchange = FakeExchange()

    def tearDown(self):
        self.temp.cleanup()

    def submitted(self, *, order_id="900", plan=True):
        self.ledger.create_intent(
            intent_id="r1", symbol=SYMBOL, old_side="LONG", new_side="SHORT",
            quantity="2", account_mode="ONE_WAY", evidence_fingerprint="f",
        )
        if plan:
            self.ledger.set_protection_plan("r1", stop_price="105", take_profit_price="90")
        self.ledger.approve_execution("r1", confirmation=self.ledger.approval_phrase("r1"))
        self.ledger.claim_exchange_submission("r1", execution_approved=True)
        if order_id:
            self.ledger.transition("r1", "ACKNOWLEDGED", exchange_order_id=order_id)

    async def reconcile(self, *, allowed=True):
        # A new ledger object per call models a process restart.
        return await reverse_lifecycle.reconcile_intent(
            SQLiteReverseExecutionLedger(self.path), self.exchange, "r1",
            mutations_allowed=allowed,
        )


class ReconcileTests(LifecycleTestCase):
    async def test_filled_reversal_installs_and_verifies_protection_once(self):
        self.submitted()
        record = await self.reconcile()
        self.assertEqual(record["state"], "PROTECTION_VERIFIED")
        self.assertEqual(record["protected_quantity"], "2")
        self.assertEqual(self.exchange.installs, [("SHORT", "105", "90")])
        await self.reconcile()
        self.assertEqual(len(self.exchange.installs), 1)
        self.assertFalse(self.ledger.has_blocking_intent(SYMBOL))

    async def test_partial_open_is_protected_and_stays_pending_until_terminal(self):
        self.submitted()
        self.exchange.positions["SHORT"] = "0.5"
        self.exchange.order.update(status="PARTIALLY_FILLED", executedQty="0.5")
        record = await self.reconcile()
        self.assertEqual(record["state"], "PROTECTION_PENDING")
        self.assertEqual(record["last_reason"], "partial_open_protected_waiting_for_terminal_order")
        self.exchange.positions["SHORT"] = "1.5"
        self.exchange.order.update(status="CANCELED", executedQty="1.5")
        record = await self.reconcile()
        self.assertEqual(record["state"], "PROTECTION_VERIFIED")
        self.assertEqual(record["protected_quantity"], "1.5")
        self.assertEqual(len(self.exchange.installs), 1)

    async def test_lost_install_is_never_resent(self):
        self.submitted()
        self.exchange.install_effect = "lost"
        await self.reconcile()
        record = await self.reconcile()
        self.assertEqual(len(self.exchange.installs), 1)
        self.assertEqual(record["last_reason"], "protection_missing_after_single_install_attempt")
        self.assertTrue(self.ledger.has_blocking_intent(SYMBOL))

    async def test_install_timeout_is_resolved_by_readback(self):
        self.submitted()
        self.exchange.install_effect = "applied_then_timeout"
        self.assertEqual((await self.reconcile())["state"], "PROTECTION_VERIFIED")

    async def test_only_the_missing_leg_is_installed(self):
        self.submitted()
        self.exchange.algo = [leg("STOP_LOSS", "105", order_id="7")]
        self.assertEqual((await self.reconcile())["state"], "PROTECTION_VERIFIED")
        self.assertEqual(self.exchange.installs, [("SHORT", None, "90")])

    async def test_unsafe_evidence_never_writes(self):
        cases = {
            "old_position_still_open": lambda e: e.positions.update(LONG="2"),
            "reverse_order_identity_mismatch": lambda e: e.order.update(side="BUY_OPEN"),
            "unknown_order_status": lambda e: e.order.update(status="??"),
            "fill_and_position_quantity_mismatch": lambda e: e.positions.update(SHORT="1"),
            "protection_unverified:effective_stop_loss_missing":
                lambda e: e.algo.append(leg("STOP_LOSS", "104", order_id="7")),
            "replacement_protection_price_invalid_for_mark": None,
        }
        for reason, change in cases.items():
            with self.subTest(reason=reason):
                self.tearDown()
                self.setUp()
                self.submitted()
                if change:
                    change(self.exchange)
                else:
                    with sqlite3.connect(self.path) as db:
                        db.execute("UPDATE samer_reverse_execution_intents SET stop_price='99'")
                record = await self.reconcile()
                self.assertEqual(record["last_reason"], reason)
                self.assertEqual(self.exchange.installs, [])
                self.assertTrue(self.ledger.has_blocking_intent(SYMBOL))

    async def test_closed_gates_keep_reconciliation_read_only(self):
        self.submitted()
        record = await self.reconcile(allowed=False)
        self.assertEqual(record["last_reason"], "protection_install_blocked_by_safety_gates")
        self.assertEqual(self.exchange.installs, [])

    async def test_missing_order_id_after_restart_stays_blocked(self):
        self.submitted(order_id=None)
        record = await self.reconcile()
        self.assertEqual(record["state"], "AMBIGUOUS")
        self.assertEqual(record["last_reason"], "missing_order_id_manual_review")
        self.assertEqual(record["attempt_count"], 1)
        self.assertEqual(self.exchange.reversals, [])
        with self.assertRaisesRegex(ReverseExecutionLifecycleError, "unresolved_reverse_intent"):
            self.ledger.create_intent(
                intent_id="r2", symbol=SYMBOL, old_side="LONG", new_side="SHORT",
                quantity="2", account_mode="ONE_WAY", evidence_fingerprint="g",
            )

    async def test_old_closed_without_new_position_fails_closed_then_releases_flat_symbol(self):
        self.submitted()
        self.exchange.positions = {"LONG": "0", "SHORT": "0"}
        self.exchange.order.update(status="REJECTED", executedQty="0")
        record = await self.reconcile()
        self.assertEqual(record["state"], "FAILED_CLOSED")
        self.assertFalse(self.ledger.has_blocking_intent(SYMBOL))

    async def test_stale_unsubmitted_intent_is_cancelled(self):
        self.ledger.create_intent(
            intent_id="r1", symbol=SYMBOL, old_side="LONG", new_side="SHORT",
            quantity="2", account_mode="ONE_WAY", evidence_fingerprint="f",
        )
        self.assertEqual((await self.reconcile())["state"], "INTENT_RECORDED")
        with patch.object(reverse_lifecycle, "STALE_INTENT_SECONDS", -1):
            self.assertEqual((await self.reconcile())["state"], "CANCELLED")

    async def test_fresh_operator_approval_extends_unsubmitted_intent_window(self):
        self.ledger.create_intent(
            intent_id="r1", symbol=SYMBOL, old_side="LONG", new_side="SHORT",
            quantity="2", account_mode="ONE_WAY", evidence_fingerprint="f",
        )
        self.ledger.set_protection_plan("r1", stop_price="105", take_profit_price="90")
        self.ledger.approve_execution("r1", confirmation=self.ledger.approval_phrase("r1"))
        with patch.object(reverse_lifecycle, "STALE_INTENT_SECONDS", -1):
            record = await self.reconcile()
        self.assertEqual(record["state"], "INTENT_RECORDED")
        self.assertTrue(record["execution_authorized"])

    async def test_recovery_cycle_reads_no_credentials_without_intents(self):
        with patch.dict(os.environ, {"SAMER_SQLITE_PATH": self.path}), \
                patch.object(reverse_lifecycle, "_credentials", side_effect=AssertionError):
            self.assertEqual(await reverse_lifecycle.run_reverse_recovery_cycle(), 0)


class ExecuteTests(LifecycleTestCase):
    def setUp(self):
        super().setUp()
        self.exchange.positions = {"LONG": "2", "SHORT": "0"}
        self.exchange.algo = [
            leg("STOP_LOSS", "95", order_id="1", side="LONG"),
            leg("TAKE_PROFIT", "110", order_id="2", side="LONG"),
        ]

    async def execute(self, *, gates=True, **changes):
        if changes.get("execution_approved", True) is True and self.ledger.get("r1") is None:
            self.ledger.create_intent(
                intent_id="r1", symbol=SYMBOL, old_side="LONG", new_side="SHORT",
                quantity="2", account_mode="ONE_WAY", evidence_fingerprint="f",
            )
            self.ledger.set_protection_plan("r1", stop_price="105", take_profit_price="90")
            self.ledger.approve_execution("r1", confirmation=self.ledger.approval_phrase("r1"))
        arguments = dict(
            ledger=self.ledger, client=self.exchange, intent_id="r1",
            evidence_fingerprint="f", symbol=SYMBOL, position_side="LONG",
            quantity="2", stop_price="105", take_profit_price="90",
            confirmed_trend="SHORT", closed_candle_confirmations=2,
            trend_strength="0.8", market_data_fresh=True,
            staged_profit_state="NONE", margin_preflight_passed=True,
            execution_approved=True,
        )
        arguments.update(changes)
        with patch.object(reverse_lifecycle, "reverse_mutations_allowed", return_value=gates):
            return await reverse_lifecycle.execute_reverse_position(**arguments)

    async def test_approved_reversal_submits_once_and_protects(self):
        self.assertEqual((await self.execute())["status"], "PROTECTION_VERIFIED")
        replay = await self.execute()
        self.assertEqual(replay["status"], "PROTECTION_VERIFIED")
        self.assertFalse(replay["exchange_mutation_performed"])
        self.assertEqual(len(self.exchange.reversals), 1)

    async def test_blocked_cases_never_write(self):
        cases = [
            {"execution_approved": False}, {"gates": False},
            {"margin_preflight_passed": False}, {"market_data_fresh": False},
            {"stop_price": "95"}, {"quantity": "1"},
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                self.assertEqual((await self.execute(**changes))["status"], "BLOCKED")
        self.exchange.leverage = [{"symbolId": SYMBOL, "marginType": "CROSS"}]
        result = await self.execute()
        self.assertTrue(result["reason"].startswith("position_mode_not_verified"))
        self.assertEqual((self.exchange.reversals, self.exchange.installs), ([], []))

    async def test_ambiguous_submission_is_not_retried(self):
        self.exchange.reverse_error = "toobit_reverse_submission_state_unknown:ReadTimeout"
        self.assertEqual((await self.execute())["status"], "AMBIGUOUS")
        await self.execute()
        self.assertEqual((await self.execute(intent_id="r2"))["status"], "BLOCKED")
        self.assertEqual(len(self.exchange.reversals), 1)

    async def test_default_environment_keeps_mutations_disabled(self):
        with patch.dict(os.environ, {"SAMER_TOOBIT_REVERSE_LIFECYCLE_ENABLED": "false"}):
            self.assertFalse(reverse_lifecycle.reverse_mutations_allowed())


class EntryBlockTests(LifecycleTestCase):
    async def test_new_entry_is_refused_while_reversal_is_unresolved(self):
        from fastapi import HTTPException
        from app import toobit_live_adapter as adapter

        self.submitted(order_id=None)

        async def sized(signal):
            return {"symbol": SYMBOL, "position_side": "LONG", "quantity_contracts": "1"}

        async def filters(symbol):
            return {}

        async def must_not_read(*args):
            raise AssertionError("exchange must not be read")

        prepared = type("Prepared", (), {"quantity": "1", "price": None})()
        with patch.dict(os.environ, {"SAMER_SQLITE_PATH": self.path}), \
                patch.object(adapter, "_authorize"), \
                patch.object(adapter, "live_trading_environment_enabled", return_value=True), \
                patch.object(adapter, "adaptive_profit_protection_enabled", return_value=True), \
                patch.object(adapter, "live_execution_must_be_blocked", return_value=False), \
                patch.object(adapter, "live_release_gates_satisfied", return_value=True), \
                patch.object(adapter, "_credentials", return_value=("k", "s")), \
                patch.object(adapter, "prepare_live_signal", sized), \
                patch.object(adapter, "_contract_filters", filters), \
                patch.object(adapter, "prepare_order_intent", return_value=prepared), \
                patch.object(adapter, "_positions", must_not_read):
            with self.assertRaises(HTTPException) as caught:
                await adapter.submit_toobit_live_order(None, {
                    "symbol": SYMBOL, "side": "BUY", "positionSide": "LONG",
                    "type": "MARKET", "newClientOrderId": "entry-1",
                    "signal": {"symbol": SYMBOL, "side": "LONG",
                               "entry_price": "100", "atr": "1"},
                }, "Bearer x")
        self.assertEqual(caught.exception.status_code, 409)
        self.assertIn("unresolved_reverse_intent", caught.exception.detail)


class AdaptiveMarketReaderTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_reversal_evidence_keeps_the_mark_price_snapshot(self):
        from app import main

        captured = {}

        async def fake_audit(**kwargs):
            captured.update(kwargs)
            return {"results": []}

        async def mark_candles(*args, **kwargs):
            return []

        async def unavailable(*args, **kwargs):
            raise RuntimeError("contract candles unavailable")

        with patch.object(main, "_require_internal_admin"), \
                patch.object(main, "run_read_only_adaptive_position_audit", fake_audit), \
                patch.object(main, "fetch_closed_futures_mark_price_candles", mark_candles), \
                patch.object(main, "fetch_closed_candles", unavailable), \
                patch.object(main, "build_adaptive_market_snapshot", return_value={"atr": 1}), \
                patch.dict(os.environ, {"TOOBIT_LIVE_API_KEY": "", "TOOBIT_LIVE_API_SECRET": ""}):
            await main.toobit_adaptive_position_audit_readonly(authorization="x")
            market = await captured["market_reader"]("BTC-SWAP-USDT")
        self.assertEqual(market, {"atr": 1})


class PositionModeTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_an_explicit_field_on_the_symbol_row_confirms_mode(self):
        exchange = FakeExchange()
        self.assertEqual((await verify_toobit_position_mode(exchange, SYMBOL))["mode"], "ONE_WAY")
        exchange.leverage = [{"symbolId": "ETH-SWAP-USDT", "positionMode": "ONE_WAY"}]
        self.assertEqual((await verify_toobit_position_mode(exchange, SYMBOL))["mode"], "UNKNOWN")
        exchange.leverage = [{"symbolId": SYMBOL, "positionMode": "ONE_WAY"}]
        exchange.positions = {"LONG": "1", "SHORT": "1"}
        self.assertEqual((await verify_toobit_position_mode(exchange, SYMBOL))["mode"], "UNKNOWN")


if __name__ == "__main__":
    unittest.main()
