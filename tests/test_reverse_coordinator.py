"""Mock-only tests for the main-coordinator reversal step and its gates."""
from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import HTTPException, Response

from app import main, reverse_coordinator, reverse_lifecycle
from app.reverse_execution_ledger import SQLiteReverseExecutionLedger
from app.staged_profit_ledger import SQLiteStagedProfitLedger
from tests.test_reverse_lifecycle import SYMBOL, LifecycleTestCase, leg

TOKEN = "t" * 40
NOW_MS = 1_800_000_000_000
GATES_ON = {
    "SAMER_TOOBIT_REVERSE_COORDINATOR_ENABLED": "true",
    "SAMER_TOOBIT_REVERSE_EXECUTION_ENABLED": "true",
    "SAMER_TOOBIT_REVERSE_LIFECYCLE_ENABLED": "true",
    "SAMER_TOOBIT_ADAPTIVE_PROFIT_PROTECTION_ENABLED": "true",
    "SAMER_LIVE_TRADING_ENABLED": "true",
    "SAMER_INTERNAL_API_TOKEN": TOKEN,
}


def evidence(direction="SHORT"):
    closes = [102, 101, 100] if direction == "SHORT" else [100, 101, 102]
    fast, slow = (99, 101) if direction == "SHORT" else (101, 99)
    row = {"fast_ema": fast, "slow_ema": slow, "adx": 40, "volume_ratio": 1.5,
           "closed_closes": closes, "age_seconds": 10}
    return {"reversal_timeframes": {tf: dict(row) for tf in ("5m", "15m", "1h")},
            "spread_pct": 0.01, "funding_rate_pct": 0.01}


def sizing(**changes):
    result = {
        "status": "PREPARED", "live_order_submitted": False, "symbol": SYMBOL,
        "position_side": "SHORT", "quantity_contracts": "5", "equity_usdt": "1000",
        "available_margin_usdt": "500", "configured_symbol_leverage": "3",
        "notional_usdt": "100", "required_margin_at_configured_leverage_usdt": "34",
        "stop_loss": "105", "take_profit": "90",
    }
    result.update(changes)
    return result


class CoordinatorTestCase(LifecycleTestCase):
    def setUp(self):
        super().setUp()
        self.exchange.positions = {"LONG": "2", "SHORT": "0"}
        self.exchange.algo = [
            leg("STOP_LOSS", "95", order_id="1", side="LONG"),
            leg("TAKE_PROFIT", "110", order_id="2", side="LONG"),
        ]
        self.env = patch.dict(os.environ, {**GATES_ON, "SAMER_SQLITE_PATH": self.path})
        self.env.start()
        self.addCleanup(self.env.stop)
        # Release certification and the kill switch are patched open here and
        # closed individually in the gate tests.
        for name, value in (("live_release_gates_satisfied", True),
                            ("live_execution_must_be_blocked", False)):
            patcher = patch.object(reverse_lifecycle, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.evidence = evidence()
        self.sizing = sizing()
        self.clients = []

    async def coordinate(self, *, authorization=f"Bearer {TOKEN}", gate=None, side="SHORT"):
        async def read_evidence(symbol):
            if isinstance(self.evidence, Exception):
                raise self.evidence
            return self.evidence

        async def refresh(signal):
            signal["funding_rate"] = 0.0

        async def preflight(signal):
            if isinstance(self.sizing, Exception):
                raise self.sizing
            return self.sizing

        def factory(mutations_enabled):
            self.clients.append(mutations_enabled)
            return self.exchange

        return await reverse_coordinator.coordinate_reverse_candidates(
            [{"signal": {"symbol": SYMBOL, "side": side},
              "gate": gate or {"eligible": True}}],
            [SimpleNamespace(symbol=SYMBOL, side="LONG", contracts="2")],
            authorization=authorization, evidence_reader=read_evidence,
            funding_refresher=refresh, preflight=preflight,
            client_factory=factory, now_ms=NOW_MS,
        )

    def assert_no_writes(self):
        self.assertEqual((self.exchange.reversals, self.exchange.installs), ([], []))
        self.assertNotIn(True, self.clients)
        self.assertEqual(SQLiteReverseExecutionLedger(self.path).list_blocking(), [])


    async def approve_and_coordinate(self):
        [pending] = await self.coordinate()
        self.assertEqual(pending["status"], "AWAITING_OPERATOR_APPROVAL")
        self.assertEqual(self.exchange.reversals, [])
        intent_id = pending["intent"]["intent_id"]
        with self.assertRaises(HTTPException) as caught:
            await main.approve_toobit_reverse_intent(
                intent_id, confirmation="APPROVE", authorization=f"Bearer {TOKEN}"
            )
        self.assertEqual(caught.exception.status_code, 409)
        approved = await main.approve_toobit_reverse_intent(
            intent_id, confirmation=pending["approval_phrase"],
            authorization=f"Bearer {TOKEN}",
        )
        self.assertTrue(approved["execution_authorized"])
        self.assertEqual(self.exchange.reversals, [])
        [result] = await self.coordinate()
        return result


class GateTests(CoordinatorTestCase):
    async def test_coordinator_gate_off_is_a_complete_no_op(self):
        for value in (None, "false", "", "enabled"):
            with self.subTest(value=value), patch.dict(os.environ):
                os.environ.pop("SAMER_TOOBIT_REVERSE_COORDINATOR_ENABLED")
                if value is not None:
                    os.environ["SAMER_TOOBIT_REVERSE_COORDINATOR_ENABLED"] = value
                self.evidence = AssertionError("must not read")
                self.assertEqual(await self.coordinate(), [])
                self.assertEqual(self.clients, [])
        self.assert_no_writes()

    async def test_missing_or_wrong_internal_authorization_reads_nothing(self):
        for authorization in (None, "Bearer wrong", TOKEN):
            with self.subTest(authorization=authorization):
                self.assertEqual(await self.coordinate(authorization=authorization), [])
        self.assertEqual(self.clients, [])
        self.assert_no_writes()

    async def test_each_execution_gate_alone_keeps_the_plan_advisory(self):
        for name in (
            "SAMER_TOOBIT_REVERSE_EXECUTION_ENABLED",
            "SAMER_TOOBIT_REVERSE_LIFECYCLE_ENABLED",
            "SAMER_TOOBIT_ADAPTIVE_PROFIT_PROTECTION_ENABLED",
            "SAMER_LIVE_TRADING_ENABLED",
        ):
            with self.subTest(gate=name), patch.dict(os.environ, {name: "false"}):
                [result] = await self.coordinate()
                self.assertEqual(result["status"], "PLANNED_ONLY")
                self.assertEqual(result["plan"]["quantity_contracts"], "2")
        for name, value in (("live_execution_must_be_blocked", True),
                            ("live_release_gates_satisfied", False)):
            with self.subTest(gate=name), patch.object(reverse_lifecycle, name, return_value=value):
                [result] = await self.coordinate()
                self.assertEqual(result["status"], "PLANNED_ONLY")
        self.assert_no_writes()

    async def test_kill_switch_pressed_during_execution_reads_stops_the_write(self):
        [pending] = await self.coordinate()
        self.assertEqual(pending["status"], "AWAITING_OPERATOR_APPROVAL")
        await main.approve_toobit_reverse_intent(
            pending["intent"]["intent_id"], confirmation=pending["approval_phrase"],
            authorization=f"Bearer {TOKEN}",
        )
        # First gate check and pre-read check pass; the final pre-submit check fails.
        answers = iter([False, False, True])
        with patch.object(reverse_lifecycle, "live_execution_must_be_blocked",
                          side_effect=lambda: next(answers, True)):
            [result] = await self.coordinate()
        self.assertEqual(result["reason"], "reverse_safety_gates_closed")
        self.assertEqual(self.exchange.reversals, [])

    async def test_unknown_position_mode_never_writes(self):
        self.exchange.leverage = [{"symbolId": SYMBOL, "leverage": "3", "marginType": "CROSS"}]
        [result] = await self.coordinate()
        self.assertEqual(result["status"], "BLOCKED")
        self.assertTrue(result["reason"].startswith("position_mode_not_verified"))
        self.assert_no_writes()

    async def test_unsafe_inputs_never_write(self):
        async def expect(reason):
            [result] = await self.coordinate()
            self.assertTrue(result["reason"].startswith(reason), result["reason"])
            self.assert_no_writes()

        cases = (
            ("reversal_evidence_unavailable:stale_5m_candles",
             "evidence", ValueError("stale_5m_candles")),
            ("reversal_not_confirmed", "evidence", evidence("LONG")),
            ("reverse_margin_preflight_not_passed", "sizing", RuntimeError("no_margin")),
            ("reverse_margin_preflight_not_passed", "sizing", sizing(quantity_contracts="1")),
            ("reverse_margin_preflight_not_passed", "sizing", sizing(status="BLOCKED")),
            ("replacement_tp_sl_plan_not_verified", "sizing", sizing(stop_loss="99")),
        )
        for reason, attribute, value in cases:
            with self.subTest(reason=reason):
                original = getattr(self, attribute)
                setattr(self, attribute, value)
                await expect(reason)
                setattr(self, attribute, original)

    async def test_stale_position_snapshot_never_writes(self):
        self.exchange.positions["LONG"] = "1"
        [result] = await self.coordinate()
        self.assertEqual(result["reason"], "position_snapshot_mismatch")
        self.assert_no_writes()

    async def test_pending_orders_and_staged_lifecycle_block(self):
        self.exchange.open_orders = [{"orderId": "5"}]
        [result] = await self.coordinate()
        self.assertEqual(result["reason"], "pending_orders_must_be_reconciled")
        self.exchange.open_orders = []
        with patch.object(SQLiteStagedProfitLedger, "list_pending",
                          return_value=[{"symbol": SYMBOL}]):
            [result] = await self.coordinate()
        self.assertEqual(result["reason"], "staged_profit_lifecycle_not_clear")
        self.assert_no_writes()

    async def test_signal_rejected_by_the_main_gate_is_ignored(self):
        for gate in ({"eligible": False}, {"eligible": True, "news_blocked": True}):
            self.assertEqual(await self.coordinate(gate=gate), [])
        self.assertEqual(await self.coordinate(side="LONG"), [])
        self.assertEqual(self.clients, [])


class ExecutionTests(CoordinatorTestCase):
    async def test_all_gates_open_submits_once_and_verifies_replacement_readback(self):
        result = await self.approve_and_coordinate()
        self.assertEqual(result["status"], "PROTECTION_VERIFIED")
        self.assertTrue(result["exchange_mutation_performed"])
        self.assertEqual(self.exchange.installs, [("SHORT", "105", "90")])
        [again] = await self.coordinate()
        self.assertFalse(again["exchange_mutation_performed"])
        self.assertEqual(len(self.exchange.reversals), 1)

    async def test_missing_replacement_readback_stays_blocked(self):
        self.exchange.install_effect = "lost"
        result = await self.approve_and_coordinate()
        self.assertEqual(result["intent"]["last_reason"], "protection_readback_incomplete")
        await self.coordinate()
        self.assertEqual((len(self.exchange.reversals), len(self.exchange.installs)), (1, 1))
        self.assertTrue(self.ledger.has_blocking_intent(SYMBOL))

    async def test_partial_fill_is_protected_and_stays_pending(self):
        reverse = self.exchange.reverse_position_v1

        async def partial(**kwargs):
            await reverse(**kwargs)
            self.exchange.positions = {"LONG": "0", "SHORT": "0.5"}
            self.exchange.order.update(status="PARTIALLY_FILLED", executedQty="0.5")

        self.exchange.reverse_position_v1 = partial
        result = await self.approve_and_coordinate()
        self.assertEqual(result["status"], "PROTECTION_PENDING")
        self.assertEqual(result["intent"]["new_position_quantity"], "0.5")
        self.assertEqual(self.exchange.installs, [("SHORT", "105", "90")])
        self.assertTrue(self.ledger.has_blocking_intent(SYMBOL))

    async def test_ambiguous_timeout_is_never_retried_or_released(self):
        self.exchange.reverse_error = "toobit_reverse_submission_state_unknown:ReadTimeout"
        result = await self.approve_and_coordinate()
        self.assertEqual(result["status"], "AMBIGUOUS")
        for _ in range(3):
            await self.coordinate()
            await reverse_lifecycle.reconcile_intent(
                self.ledger, self.exchange, result["intent"]["intent_id"],
                mutations_allowed=True,
            )
        self.assertEqual(len(self.exchange.reversals), 1)
        self.assertEqual(self.exchange.installs, [])
        self.assertTrue(self.ledger.has_blocking_intent(SYMBOL))

    async def test_operator_view_is_authenticated_and_read_only(self):
        self.submitted(order_id=None)
        with self.assertRaises(HTTPException) as caught:
            await main.toobit_reverse_unresolved_intents(Response(), authorization=None)
        self.assertEqual(caught.exception.status_code, 401)
        view = await main.toobit_reverse_unresolved_intents(
            Response(), authorization=f"Bearer {TOKEN}"
        )
        self.assertEqual([row["intent_id"] for row in view["intents"]], ["r1"])
        self.assertNotIn("evidence_fingerprint", view["intents"][0])
        self.assertTrue(self.ledger.has_blocking_intent(SYMBOL))
        methods = {
            method for route in main.app.routes
            if "/toobit/reverse" in getattr(route, "path", "")
            for method in route.methods
        }
        self.assertEqual(methods, {"GET", "POST"})


class MainScanWiringTests(unittest.IsolatedAsyncioTestCase):
    """The real paper_scan_once must hand gate-approved candidates to the coordinator."""

    async def test_live_scan_calls_coordinator_with_approved_opposite_signal(self):
        seen, entries = [], []
        candles = [
            {"time": i * 900_000, "open": 100 + i, "high": 101.5 + i,
             "low": 99.5 + i, "close": 101 + i, "volume": 10}
            for i in range(80)
        ]
        positions = [SimpleNamespace(symbol=SYMBOL, side="SHORT", contracts="2")]

        async def returns(value):
            return value

        async def coordinate(candidates, open_positions, **kwargs):
            seen.append((candidates, open_positions, kwargs))
            return [{"symbol": SYMBOL, "exchange_mutation_performed": written}]

        async def preflight(signal):
            entries.append(signal["symbol"])
            raise main.LiveSignalPreflightError("stop_here")

        fakes = {
            "_live_strategy_execution_enabled": lambda: True,
            "toobit_get": lambda path: returns([{"s": SYMBOL, "qv": "1000", "c": "180"}]),
            "fetch_closed_futures_mark_price_candles": lambda *a, **k: returns(candles),
            "candle_sequence_quality": lambda *a: {"status": "ok"},
            "fetch_paper_market_confirmation": lambda symbol: returns({}),
            "optional_toobit_get": lambda path: returns(None),
            "market_confirmation_decision": lambda *a: {"eligible": True, "score": 3},
            "get_live_open_positions_readonly": lambda: returns(positions),
            "rank_live_candidates": lambda items: items,
            "refresh_live_candidate_funding": lambda signal: returns(None),
            "_build_live_multi_agent_advisory": lambda *a: returns({}),
            "prepare_live_signal": preflight,
            "coordinate_reverse_candidates": coordinate,
        }
        # The newest candle must be the recently closed one.
        offset = (int(__import__("time").time() * 1000) // 900_000 - 80) * 900_000
        for row in candles:
            row["time"] += offset
        for written in (False, True):
            with self.subTest(written=written), patch.multiple(main, **fakes), \
                    patch.dict(main.PAPER, {"scan_after_symbol": "", "oi_history_persistence_ready": False}), \
                    patch.dict(os.environ, {"SAMER_INTERNAL_API_TOKEN": TOKEN}), \
                    patch.object(main, "read_live_portfolio_analytics", lambda **k: returns({})):
                seen.clear()
                entries.clear()
                await main.paper_scan_once()
                [(candidates, open_positions, kwargs)] = seen
                self.assertEqual(candidates[0]["signal"]["side"], "LONG")
                self.assertTrue(candidates[0]["gate"]["eligible"])
                self.assertEqual(open_positions, positions)
                self.assertEqual(kwargs["authorization"], f"Bearer {TOKEN}")
                self.assertIs(kwargs["evidence_reader"], main.read_reversal_evidence)
                # Any open position blocks ordinary entries in both directions;
                # the dedicated coordinator is the only permitted transition path.
                self.assertEqual(entries, [])

    def test_coordinator_is_the_only_executor_caller(self):
        callers = [
            path.name for path in Path("app").glob("*.py")
            if "execute_reverse_position(" in path.read_text()
        ]
        self.assertEqual(sorted(callers), ["reverse_coordinator.py", "reverse_lifecycle.py"])


if __name__ == "__main__":
    unittest.main()
