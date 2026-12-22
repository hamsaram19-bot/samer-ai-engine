import unittest
import os
import tempfile
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import Response

import app.toobit_atr_protection as protection
from app.toobit_atr_protection import (
    _covers_full_position_protection, _protection_audit_detail,
    _supported_trigger_by, _trigger_by,
)


class ToobitAtrProtectionTests(unittest.TestCase):
    def test_missing_trigger_by_uses_exchange_default(self):
        self.assertEqual(_trigger_by({}), "CONTRACT_PRICE")

    def test_explicit_trigger_by_is_preserved(self):
        self.assertEqual(_trigger_by({"triggerBy": "MARK_PRICE"}), "MARK_PRICE")

    def test_explicit_lowercase_trigger_is_normalized(self):
        self.assertEqual(_trigger_by({"triggerBy": "mark_price"}), "MARK_PRICE")

    def test_missing_trigger_by_is_supported_exchange_default(self):
        self.assertTrue(_supported_trigger_by({}))

    def test_both_documented_trigger_types_are_supported(self):
        self.assertTrue(_supported_trigger_by({"triggerBy": "MARK_PRICE"}))
        self.assertTrue(_supported_trigger_by({"triggerBy": "CONTRACT_PRICE"}))

    def test_unknown_trigger_type_is_rejected(self):
        self.assertFalse(_supported_trigger_by({"triggerBy": "LAST_PRICE"}))


class FullPositionCoverageTests(unittest.TestCase):
    def test_exact_quantity_counts_only_when_full_position_is_available(self):
        row = {"origQty": "1"}
        self.assertTrue(_covers_full_position_protection(
            row, quantity="1", available_quantity="1"
        ))
        self.assertFalse(_covers_full_position_protection(
            row, quantity="1", available_quantity="0.8"
        ))

    def test_exchange_full_position_zero_quantity_requires_full_availability(self):
        row = {"origQty": "0"}
        self.assertTrue(_covers_full_position_protection(
            row, quantity="1", available_quantity="1"
        ))
        self.assertFalse(_covers_full_position_protection(
            row, quantity="1", available_quantity="0.8"
        ))

    def test_wrong_configured_quantity_is_not_full_coverage(self):
        self.assertFalse(_covers_full_position_protection(
            {"origQty": "0.5"}, quantity="1", available_quantity="1"
        ))


class ProtectionAuditClassificationTests(unittest.TestCase):
    def test_both_missing_is_distinguished(self):
        self.assertEqual(_protection_audit_detail(
            sl=[], tp=[], sl_full=[], tp_full=[],
            quantity="1", available_quantity="1",
        ), "BOTH_MISSING")

    def test_single_missing_leg_is_identified(self):
        valid = [{"origQty": "1"}]
        self.assertEqual(_protection_audit_detail(
            sl=[], tp=valid, sl_full=[], tp_full=valid,
            quantity="1", available_quantity="1",
        ), "MISSING_STOP_LOSS")
        self.assertEqual(_protection_audit_detail(
            sl=valid, tp=[], sl_full=valid, tp_full=[],
            quantity="1", available_quantity="1",
        ), "MISSING_TAKE_PROFIT")

    def test_duplicate_protection_is_ambiguous(self):
        duplicate = [{"origQty": "1"}, {"origQty": "1"}]
        valid = [{"origQty": "1"}]
        self.assertEqual(_protection_audit_detail(
            sl=duplicate, tp=valid, sl_full=duplicate, tp_full=valid,
            quantity="1", available_quantity="1",
        ), "AMBIGUOUS_DUPLICATE_PROTECTION")

    def test_duplicate_active_leg_is_ambiguous_even_if_one_order_is_partial(self):
        full = [{"origQty": "1"}]
        partial = [{"origQty": "0.5"}]
        self.assertEqual(_protection_audit_detail(
            sl=full + partial, tp=full, sl_full=full, tp_full=full,
            quantity="1", available_quantity="1",
        ), "AMBIGUOUS_DUPLICATE_PROTECTION")

    def test_partial_quantity_is_not_reported_as_missing_or_protected(self):
        partial = [{"origQty": "0.5"}]
        self.assertEqual(_protection_audit_detail(
            sl=partial, tp=[], sl_full=[], tp_full=[],
            quantity="1", available_quantity="1",
        ), "PARTIAL_OR_INVALID_QUANTITY")

    def test_locked_position_is_not_counted_as_fully_protected(self):
        valid = [{"origQty": "1"}]
        self.assertEqual(_protection_audit_detail(
            sl=valid, tp=valid, sl_full=valid, tp_full=valid,
            quantity="1", available_quantity="0.5",
        ), "POSITION_NOT_FULLY_AVAILABLE")


class ProtectionAuditExchangeReadTests(unittest.IsolatedAsyncioTestCase):
    async def test_audit_reads_each_live_symbol_separately(self):
        positions = [
            SimpleNamespace(symbol="BTC-SWAP-USDT", side="LONG",
                contracts=Decimal("1"), available_contracts=Decimal("1")),
            SimpleNamespace(symbol="ETH-SWAP-USDT", side="SHORT",
                contracts=Decimal("2"), available_contracts=Decimal("2")),
        ]
        rows = {
            "BTC-SWAP-USDT": [
                {"symbol":"BTC-SWAP-USDT","positionSide":"LONG","side":"SELL","status":"ORDER_NEW",
                 "stopOrderType":"STOP_LOSS","origQty":"1","stopPrice":"90"},
                {"symbol":"BTC-SWAP-USDT","positionSide":"LONG","side":"SELL","status":"ORDER_NEW",
                 "stopOrderType":"TAKE_PROFIT","origQty":"1","stopPrice":"120"},
            ],
            "ETH-SWAP-USDT": [
                {"symbol":"ETH-SWAP-USDT","positionSide":"SHORT","side":"BUY","status":"ORDER_NEW",
                 "stopOrderType":"STOP_LOSS","origQty":"2","stopPrice":"110"},
                {"symbol":"ETH-SWAP-USDT","positionSide":"SHORT","side":"BUY","status":"ORDER_NEW",
                 "stopOrderType":"TAKE_PROFIT","origQty":"2","stopPrice":"80"},
            ],
        }
        calls = []

        class FakeClient:
            def __init__(self, *args, **kwargs):
                pass
            async def list_open_algo_orders_all(self, *, symbol, page_size=20, max_pages=20):
                calls.append(symbol)
                return {"code":200,"data":rows[symbol]}
            async def aclose(self):
                return None

        with (
            patch.object(protection, "_authorize"),
            patch.object(protection, "get_live_open_positions_readonly", new=AsyncMock(return_value=positions)),
            patch.object(protection, "ToobitV2OrderClient", return_value=FakeClient()),
            patch.object(protection, "_read_protection_intent_state_counts", return_value={"status":"READ_ONLY_OK"}),
        ):
            result = await protection.audit_live_position_protection(authorization="Bearer test")

        self.assertEqual(set(calls), {"BTC-SWAP-USDT", "ETH-SWAP-USDT"})
        self.assertEqual(result["positions"], 2)
        self.assertEqual(result["fully_protected"], 2)
        self.assertEqual(result["needs_attention"], 0)


class AtrProtectionRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_existing_stop_is_preserved_and_only_missing_take_profit_is_added(self):
        position = SimpleNamespace(
            symbol="BTC-SWAP-USDT", side="LONG",
            contracts=Decimal("1"), available_contracts=Decimal("1"),
            average_price=Decimal("100"), mark_price=Decimal("105"),
        )
        existing_stop = {
            "orderId": "sl-1", "clientOrderId": "sl-client-1", "symbol": "BTC-SWAP-USDT",
            "positionSide": "LONG", "side": "SELL",
            "status": "ORDER_NEW", "stopOrderType": "STOP_LOSS",
            "origQty": "1", "stopPrice": "90",
            # triggerBy intentionally omitted: Toobit default is CONTRACT_PRICE.
        }
        take_profit = {
            "orderId": "tp-1", "clientOrderId": "tp-client-1", "symbol": "BTC-SWAP-USDT",
            "positionSide": "LONG", "side": "SELL",
            "status": "ORDER_NEW", "stopOrderType": "TAKE_PROFIT",
            "triggerBy": "MARK_PRICE", "origQty": "1", "stopPrice": "130",
        }

        class FakeClient:
            def __init__(self, *args, **kwargs):
                self.rows = [existing_stop]
                self.set_calls = []

            async def list_open_algo_orders(self, *, symbol):
                return {"code": 0, "data": list(self.rows)}

            async def list_open_algo_orders_all(self, *, symbol=None, page_size=20, max_pages=20):
                return {"code": 0, "data": list(self.rows)}

            async def set_trading_stop(self, **kwargs):
                self.set_calls.append(kwargs)
                self.rows.append({**take_profit, "stopPrice": kwargs["take_profit"]})
                return {"code": 0}

            async def get_positions(self, *, symbol, side):
                return {"code": 0, "data": [{
                    "symbol": symbol, "side": side,
                    "position": "1", "available": "1",
                }]}

            async def aclose(self):
                return None

        fake_client = FakeClient()
        with (
            patch.object(protection, "_authorize"),
            patch.object(protection, "_acquire_protection_lease", return_value=True),
            patch.object(protection, "_renew_protection_lease", return_value=True),
            patch.object(protection, "_release_protection_lease"),
            patch.object(protection, "_begin_protection_intent", return_value=True),
            patch.object(protection, "_finish_protection_intent"),
            patch.object(protection, "get_live_open_positions_readonly", new=AsyncMock(return_value=[position])),
            patch.object(protection, "ToobitV2OrderClient", return_value=fake_client),
            patch.object(protection, "_atr_15m", new=AsyncMock(return_value=Decimal("10"))),
            patch.object(protection, "_contract_filters", new=AsyncMock(return_value=SimpleNamespace(tick_size=Decimal("0.1")))),
        ):
            response = Response()
            result = await protection.protect_uncovered_positions_from_atr(
                response=response, symbols="BTC-SWAP-USDT", confirm=True, authorization="Bearer test",
            )

        self.assertEqual(result["verified"], 1)
        self.assertEqual(result["results"][0]["status"], "VERIFIED")
        self.assertEqual(len(fake_client.set_calls), 1)
        call = fake_client.set_calls[0]
        self.assertIsNone(call["stop_loss"])
        self.assertEqual(call["take_profit"], "135.0")
        self.assertEqual(call["symbol"], "BTC-SWAP-USDT")


    async def test_missing_both_legs_adds_and_verifies_both(self):
        position = SimpleNamespace(
            symbol="BTC-SWAP-USDT", side="LONG",
            contracts=Decimal("1"), available_contracts=Decimal("1"),
            average_price=Decimal("100"), mark_price=Decimal("105"),
        )
        class FakeClient:
            def __init__(self, *args, **kwargs):
                self.rows = []
                self.set_calls = []
            async def list_open_algo_orders(self, *, symbol):
                return {"code": 0, "data": list(self.rows)}
            async def list_open_algo_orders_all(self, *, symbol=None, page_size=20, max_pages=20):
                return {"code": 0, "data": list(self.rows)}
            async def set_trading_stop(self, **kwargs):
                self.set_calls.append(kwargs)
                self.rows.extend([
                    {"orderId":"sl-2","clientOrderId":"sl-client-2","symbol":kwargs["symbol"],"positionSide":"LONG",
                     "side":"SELL","status":"ORDER_NEW","stopOrderType":"STOP_LOSS",
                     "triggerBy":"MARK_PRICE","origQty":"1","stopPrice":kwargs["stop_loss"]},
                    {"orderId":"tp-2","clientOrderId":"tp-client-2","symbol":kwargs["symbol"],"positionSide":"LONG",
                     "side":"SELL","status":"ORDER_NEW","stopOrderType":"TAKE_PROFIT",
                     "triggerBy":"MARK_PRICE","origQty":"1","stopPrice":kwargs["take_profit"]},
                ])
                return {"code":0}
            async def get_positions(self, *, symbol, side):
                return {"code":0,"data":[{"symbol":symbol,"side":side,"position":"1","available":"1"}]}
            async def aclose(self):
                return None
        client = FakeClient()
        with (
            patch.object(protection, "_authorize"),
            patch.object(protection, "_acquire_protection_lease", return_value=True),
            patch.object(protection, "_renew_protection_lease", return_value=True),
            patch.object(protection, "_release_protection_lease"),
            patch.object(protection, "_begin_protection_intent", return_value=True),
            patch.object(protection, "_finish_protection_intent"),
            patch.object(protection, "get_live_open_positions_readonly", new=AsyncMock(return_value=[position])),
            patch.object(protection, "ToobitV2OrderClient", return_value=client),
            patch.object(protection, "_atr_15m", new=AsyncMock(return_value=Decimal("10"))),
            patch.object(protection, "_contract_filters", new=AsyncMock(return_value=SimpleNamespace(tick_size=Decimal("0.1")))),
        ):
            result = await protection.protect_uncovered_positions_from_atr(
                response=Response(), symbols="BTC-SWAP-USDT", confirm=True, authorization="Bearer test",
            )
        self.assertEqual(result["verified"], 1)
        self.assertEqual(result["results"][0]["status"], "VERIFIED")
        self.assertEqual(len(client.set_calls), 1)
        self.assertEqual(client.set_calls[0]["stop_loss"], "90.0")
        self.assertEqual(client.set_calls[0]["take_profit"], "135.0")

    async def test_both_existing_legs_are_verified_without_mutation(self):
        position = SimpleNamespace(
            symbol="BTC-SWAP-USDT", side="LONG",
            contracts=Decimal("1"), available_contracts=Decimal("1"),
            average_price=Decimal("100"), mark_price=Decimal("105"),
        )
        rows = [
            {"orderId":"sl-3","clientOrderId":"sl-client-3","symbol":"BTC-SWAP-USDT","positionSide":"LONG",
             "side":"SELL","status":"ORDER_NEW","stopOrderType":"STOP_LOSS",
             "triggerBy":"MARK_PRICE","origQty":"1","stopPrice":"90"},
            {"orderId":"tp-3","clientOrderId":"tp-client-3","symbol":"BTC-SWAP-USDT","positionSide":"LONG",
             "side":"SELL","status":"ORDER_NEW","stopOrderType":"TAKE_PROFIT",
             "triggerBy":"MARK_PRICE","origQty":"1","stopPrice":"130"},
        ]
        class FakeClient:
            def __init__(self, *args, **kwargs):
                self.set_calls = []
            async def list_open_algo_orders(self, *, symbol):
                return {"code":0,"data":rows}
            async def list_open_algo_orders_all(self, *, symbol=None, page_size=20, max_pages=20):
                return {"code":0,"data":rows}
            async def set_trading_stop(self, **kwargs):
                self.set_calls.append(kwargs)
                raise AssertionError("must_not_mutate_already_protected_position")
            async def aclose(self):
                return None
        client = FakeClient()
        with (
            patch.object(protection, "_authorize"),
            patch.object(protection, "_acquire_protection_lease", return_value=True),
            patch.object(protection, "_renew_protection_lease", return_value=True),
            patch.object(protection, "_release_protection_lease"),
            patch.object(protection, "_begin_protection_intent", return_value=True),
            patch.object(protection, "_finish_protection_intent"),
            patch.object(protection, "get_live_open_positions_readonly", new=AsyncMock(return_value=[position])),
            patch.object(protection, "ToobitV2OrderClient", return_value=client),
        ):
            result = await protection.protect_uncovered_positions_from_atr(
                response=Response(), symbols="BTC-SWAP-USDT", confirm=True, authorization="Bearer test",
            )
        self.assertEqual(result["verified"], 1)
        self.assertEqual(result["results"][0]["status"], "ALREADY_VERIFIED")
        self.assertEqual(client.set_calls, [])



    async def test_exact_position_side_targets_leave_same_symbol_opposite_side_untouched(self):
        positions = [
            SimpleNamespace(symbol=symbol, side="SHORT",
                contracts=Decimal("2"), available_contracts=Decimal("2"),
                average_price=Decimal("100"), mark_price=Decimal("100"))
            for symbol in (
                "BTC-SWAP-USDT", "ASR-SWAP-USDT", "AT-SWAP-USDT",
                "CRCL-SWAP-USDT", "G-SWAP-USDT",
            )
        ]
        positions.append(SimpleNamespace(
            symbol="AKT-SWAP-USDT", side="LONG",
            contracts=Decimal("3"), available_contracts=Decimal("3"),
            average_price=Decimal("100"), mark_price=Decimal("100"),
        ))

        class FakeClient:
            def __init__(self, *args, **kwargs):
                self.set_calls = []
            async def list_open_algo_orders_all(self, *, symbol=None, page_size=20, max_pages=20):
                return {"code": 0, "data": []}
            async def list_open_algo_orders(self, *, symbol):
                return {"code": 0, "data": []}
            async def set_trading_stop(self, **kwargs):
                self.set_calls.append(kwargs)
                return {"code": 0}
            async def get_positions(self, *, symbol, side):
                qty = "2" if side == "SHORT" else "3"
                return {"code": 0, "data": [{"symbol": symbol, "side": side, "position": qty, "available": qty}]}
            async def aclose(self):
                return None

        client = FakeClient()
        with (
            patch.object(protection, "_authorize"),
            patch.object(protection, "_acquire_protection_lease", return_value=True),
            patch.object(protection, "_renew_protection_lease", return_value=True),
            patch.object(protection, "_release_protection_lease"),
            patch.object(protection, "_begin_protection_intent", return_value=True),
            patch.object(protection, "_finish_protection_intent"),
            patch.object(protection, "get_live_open_positions_readonly", new=AsyncMock(return_value=positions)),
            patch.object(protection, "ToobitV2OrderClient", return_value=client),
            patch.object(protection, "_atr_15m", new=AsyncMock(return_value=Decimal("10"))),
            patch.object(protection, "_contract_filters", new=AsyncMock(return_value=SimpleNamespace(tick_size=Decimal("0.1")))),
            patch.object(protection, "verify_effective_stop_loss"),
            patch.object(protection, "verify_effective_take_profit"),
        ):
            result = await protection.protect_uncovered_positions_from_atr(
                response=Response(), symbols="",
                position_sides="BTC-SWAP-USDT:SHORT,ASR-SWAP-USDT:SHORT,AT-SWAP-USDT:SHORT,CRCL-SWAP-USDT:SHORT,G-SWAP-USDT:SHORT",
                confirm=True, authorization="Bearer test",
            )

        self.assertEqual(result["processed"], 5)
        self.assertEqual(result["verified"], 5)
        self.assertEqual(len(client.set_calls), 5)
        akt_calls = [call for call in client.set_calls if call["symbol"] == "AKT-SWAP-USDT"]
        self.assertEqual(len(akt_calls), 0)


    async def test_allowlisted_subset_targets_are_accepted_and_opposite_side_is_untouched(self):
        positions = [
            SimpleNamespace(
                symbol="CRCL-SWAP-USDT", side="SHORT",
                contracts=Decimal("2"), available_contracts=Decimal("2"),
                average_price=Decimal("100"), mark_price=Decimal("100"),
            ),
            SimpleNamespace(
                symbol="AKT-SWAP-USDT", side="LONG",
                contracts=Decimal("3"), available_contracts=Decimal("3"),
                average_price=Decimal("100"), mark_price=Decimal("100"),
            ),
        ]

        class FakeClient:
            def __init__(self, *args, **kwargs):
                self.set_calls = []
            async def list_open_algo_orders_all(self, *, symbol=None, page_size=20, max_pages=20):
                return {"code": 0, "data": []}
            async def list_open_algo_orders(self, *, symbol):
                return {"code": 0, "data": []}
            async def set_trading_stop(self, **kwargs):
                self.set_calls.append(kwargs)
                return {"code": 0}
            async def get_positions(self, *, symbol, side):
                qty = "2" if side == "SHORT" else "3"
                return {"code": 0, "data": [{"symbol": symbol, "side": side, "position": qty, "available": qty}]}
            async def aclose(self):
                return None

        client = FakeClient()
        with (
            patch.object(protection, "_authorize"),
            patch.object(protection, "_acquire_protection_lease", return_value=True),
            patch.object(protection, "_renew_protection_lease", return_value=True),
            patch.object(protection, "_release_protection_lease"),
            patch.object(protection, "_begin_protection_intent", return_value=True),
            patch.object(protection, "_finish_protection_intent"),
            patch.object(protection, "get_live_open_positions_readonly", new=AsyncMock(return_value=positions)),
            patch.object(protection, "ToobitV2OrderClient", return_value=client),
            patch.object(protection, "_atr_15m", new=AsyncMock(return_value=Decimal("10"))),
            patch.object(protection, "_contract_filters", new=AsyncMock(return_value=SimpleNamespace(tick_size=Decimal("0.1")))),
            patch.object(protection, "verify_effective_stop_loss"),
            patch.object(protection, "verify_effective_take_profit"),
        ):
            result = await protection.protect_uncovered_positions_from_atr(
                response=Response(), symbols="",
                position_sides="CRCL-SWAP-USDT:SHORT",
                confirm=True, authorization="Bearer test",
            )

        self.assertEqual(result["processed"], 1)
        self.assertEqual(result["verified"], 1)
        self.assertEqual(len(client.set_calls), 1)
        self.assertEqual(client.set_calls[0]["symbol"], "CRCL-SWAP-USDT")
        self.assertEqual(client.set_calls[0]["side"], "SHORT")


class DurableProtectionIntentFenceTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.env_patch = patch.dict(
            os.environ,
            {"SAMER_SQLITE_PATH": self.temp_dir.name + "/protection.sqlite3"},
        )
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
        self.temp_dir.cleanup()

    def test_ambiguous_intent_blocks_retry_after_position_quantity_changes(self):
        self.assertTrue(protection._begin_protection_intent("BTC-SWAP-USDT|LONG|1"))
        protection._finish_protection_intent(
            "BTC-SWAP-USDT|LONG|1", "AMBIGUOUS", "exchange_readback_timeout"
        )
        self.assertFalse(protection._begin_protection_intent("BTC-SWAP-USDT|LONG|1.5"))

    def test_verified_intent_allows_new_quantity_reconciliation(self):
        self.assertTrue(protection._begin_protection_intent("ETH-SWAP-USDT|SHORT|2"))
        protection._finish_protection_intent(
            "ETH-SWAP-USDT|SHORT|2", "VERIFIED", "both_legs_exchange_verified"
        )
        self.assertTrue(protection._begin_protection_intent("ETH-SWAP-USDT|SHORT|2.5"))

    def test_stale_verified_same_quantity_can_be_reconciled_after_fresh_missing_order_snapshot(self):
        self.assertTrue(protection._begin_protection_intent("ALICE-SWAP-USDT|SHORT|3"))
        protection._finish_protection_intent(
            "ALICE-SWAP-USDT|SHORT|3", "VERIFIED", "both_legs_exchange_verified"
        )
        # The repair route calls this only after its fresh exchange snapshot
        # confirms that one or both protection legs are now missing.
        self.assertTrue(protection._begin_protection_intent("ALICE-SWAP-USDT|SHORT|3"))

    def test_superseded_intent_does_not_fence_a_reopened_same_size_position(self):
        key = "BTC-SWAP-USDT|LONG|1"
        self.assertTrue(protection._begin_protection_intent(key))
        protection._finish_protection_intent(key, "AMBIGUOUS", "exchange_readback_timeout")
        self.assertEqual(protection._supersede_closed_ambiguous_protection_intents([key]), 1)
        self.assertTrue(protection._begin_protection_intent(key))
        # The reclaimed intent is in flight again and must stay fenced.
        self.assertFalse(protection._begin_protection_intent(key))

    def test_unresolved_intent_blocks_same_position_side(self):
        self.assertTrue(protection._begin_protection_intent("SOL-SWAP-USDT|LONG|10"))
        self.assertFalse(protection._begin_protection_intent("SOL-SWAP-USDT|LONG|11"))



class ReadOnlyProtectionIntentAuditTests(unittest.TestCase):
    def test_reads_intent_counts_without_mutating_database(self):
        with tempfile.TemporaryDirectory() as directory:
            database = os.path.join(directory, "samer.db")
            import sqlite3
            db = sqlite3.connect(database)
            db.execute(
                "CREATE TABLE samer_protection_intents "
                "(intent_key TEXT PRIMARY KEY, state TEXT NOT NULL, created_at REAL NOT NULL, "
                "updated_at REAL NOT NULL, detail TEXT)"
            )
            db.executemany(
                "INSERT INTO samer_protection_intents "
                "(intent_key, state, created_at, updated_at, detail) VALUES (?, ?, 1, 1, NULL)",
                [("a", "VERIFIED"), ("b", "AMBIGUOUS"), ("c", "SUBMITTING"),
                 ("d", "VERIFIED")],
            )
            db.commit()
            before = db.execute("PRAGMA schema_version").fetchone()[0]
            db.close()
            with patch.dict(os.environ, {"SAMER_SQLITE_PATH": database}):
                result = protection._read_protection_intent_state_counts()
            self.assertEqual(result, {
                "status": "READ_ONLY_OK", "SUBMITTING": 1, "AMBIGUOUS": 1,
                "VERIFIED": 2, "other": 0,
            })
            db = sqlite3.connect(database)
            self.assertEqual(db.execute("PRAGMA schema_version").fetchone()[0], before)
            db.close()

    def test_missing_database_is_not_created(self):
        with tempfile.TemporaryDirectory() as directory:
            database = os.path.join(directory, "missing.db")
            with patch.dict(os.environ, {"SAMER_SQLITE_PATH": database}):
                result = protection._read_protection_intent_state_counts()
            self.assertEqual(result["status"], "UNAVAILABLE")
            self.assertFalse(os.path.exists(database))


class ApprovedRepairTargetTests(unittest.TestCase):
    def test_exact_twenty_eight_approved_positions_are_allowlisted(self):
        expected = {
            ("BTC-SWAP-USDT", "SHORT"), ("ASR-SWAP-USDT", "SHORT"),
            ("AKT-SWAP-USDT", "LONG"), ("AT-SWAP-USDT", "SHORT"),
            ("CRCL-SWAP-USDT", "SHORT"), ("G-SWAP-USDT", "SHORT"),
            ("BEAMX-SWAP-USDT", "SHORT"), ("ETH-SWAP-USDT", "SHORT"),
            ("FOGO-SWAP-USDT", "SHORT"), ("GTC-SWAP-USDT", "SHORT"),
            ("NXPC-SWAP-USDT", "SHORT"), ("PEOPLE-SWAP-USDT", "SHORT"),
            ("AVAAI-SWAP-USDT", "SHORT"), ("ATOM-SWAP-USDT", "SHORT"),
            ("ACU-SWAP-USDT", "SHORT"), ("EIGEN-SWAP-USDT", "SHORT"),
            ("IO-SWAP-USDT", "SHORT"), ("DYDX-SWAP-USDT", "SHORT"),
            ("AERO-SWAP-USDT", "SHORT"),
            ("ARKM-SWAP-USDT", "SHORT"),
            ("BABY-SWAP-USDT", "SHORT"),
            ("CETUS-SWAP-USDT", "SHORT"),
            ("1000SATS-SWAP-USDT", "SHORT"),
            ("AEVO-SWAP-USDT", "SHORT"),
            ("BANANA-SWAP-USDT", "LONG"),
            ("AIXBT-SWAP-USDT", "SHORT"),
            ("ARPA-SWAP-USDT", "SHORT"),
            ("BIO-SWAP-USDT", "SHORT"),
        }
        self.assertEqual(protection._APPROVED_PROTECTION_REPAIR_TARGETS, expected)
        positions = [SimpleNamespace(symbol=symbol, side=side) for symbol, side in expected]
        self.assertEqual(set(protection.approved_protection_repair_targets(positions)), expected)

    def test_ambiguous_duplicate_target_snapshot_fails_closed(self):
        positions = [
            SimpleNamespace(symbol="BTC-SWAP-USDT", side="SHORT"),
            SimpleNamespace(symbol="BTC-SWAP-USDT", side="SHORT"),
        ]
        self.assertIsNone(protection.approved_protection_repair_targets(positions))


class AmbiguousProtectionIntentReconciliationTests(unittest.TestCase):
    def test_only_exact_ambiguous_intent_with_verified_full_position_is_resolved(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = os.path.join(directory, "samer.db")
            with patch.dict(os.environ, {"SAMER_SQLITE_PATH": database_path}):
                db = protection._protection_db_connect()
                try:
                    db.executemany(
                        """INSERT INTO samer_protection_intents
                           (intent_key, state, created_at, updated_at, detail)
                           VALUES(?, ?, 1, 1, 'old ambiguity')""",
                        [
                            ("BTC-SWAP-USDT|LONG|1", "AMBIGUOUS"),
                            ("BTC-SWAP-USDT|LONG|2", "AMBIGUOUS"),
                            ("ETH-SWAP-USDT|SHORT|1", "SUBMITTING"),
                        ],
                    )
                finally:
                    db.close()

                reconciled = protection._reconcile_ambiguous_protection_intents(
                    ["BTC-SWAP-USDT|LONG|1"]
                )
                self.assertEqual(reconciled, 1)

                db = protection._protection_db_connect()
                try:
                    states = {
                        row[0]: (row[1], row[2])
                        for row in db.execute(
                            "SELECT intent_key, state, detail FROM samer_protection_intents"
                        )
                    }
                finally:
                    db.close()

                self.assertEqual(
                    states["BTC-SWAP-USDT|LONG|1"],
                    ("VERIFIED", "both_legs_verified_by_readonly_exchange_audit"),
                )
                self.assertEqual(states["BTC-SWAP-USDT|LONG|2"][0], "AMBIGUOUS")
                self.assertEqual(states["ETH-SWAP-USDT|SHORT|1"][0], "SUBMITTING")

    def test_empty_verified_snapshot_does_not_touch_database(self):
        self.assertEqual(
            protection._reconcile_ambiguous_protection_intents([]), 0
        )



class SupersededProtectionIntentTests(unittest.TestCase):
    def test_only_exchange_confirmed_exact_ambiguous_intents_can_be_superseded(self):
        with tempfile.TemporaryDirectory() as directory:
            database = os.path.join(directory, "samer.db")
            with patch.dict(os.environ, {"SAMER_SQLITE_PATH": database}):
                db = protection._protection_db_connect()
                try:
                    db.executemany(
                        "INSERT INTO samer_protection_intents "
                        "(intent_key, state, created_at, updated_at, detail) VALUES (?, ?, 1, 1, NULL)",
                        [
                            ("BTC-SWAP-USDT|LONG|1", "AMBIGUOUS"),
                            ("BTC-SWAP-USDT|LONG|2", "AMBIGUOUS"),
                            ("ETH-SWAP-USDT|SHORT|1", "SUBMITTING"),
                        ],
                    )
                finally:
                    db.close()

                self.assertEqual(
                    protection._read_ambiguous_protection_intent_keys(),
                    ["BTC-SWAP-USDT|LONG|1", "BTC-SWAP-USDT|LONG|2"],
                )
                changed = protection._supersede_closed_ambiguous_protection_intents(
                    ["BTC-SWAP-USDT|LONG|1"]
                )
                self.assertEqual(changed, 1)

                db = protection._protection_db_connect()
                try:
                    states = {
                        row[0]: (row[1], row[2])
                        for row in db.execute(
                            "SELECT intent_key, state, detail FROM samer_protection_intents"
                        )
                    }
                finally:
                    db.close()

                self.assertEqual(
                    states["BTC-SWAP-USDT|LONG|1"],
                    ("SUPERSEDED", "exchange_verified_position_absent_no_active_protection"),
                )
                self.assertEqual(states["BTC-SWAP-USDT|LONG|2"][0], "AMBIGUOUS")
                self.assertEqual(states["ETH-SWAP-USDT|SHORT|1"][0], "SUBMITTING")

    def test_empty_superseded_snapshot_does_not_change_any_intent(self):
        self.assertEqual(protection._supersede_closed_ambiguous_protection_intents([]), 0)


if __name__ == "__main__":
    unittest.main()
