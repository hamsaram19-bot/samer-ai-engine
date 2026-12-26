import tempfile
from datetime import datetime
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from app.live_execution import PreparedOrder
from app.order_ledger import SQLiteOrderLedger
from app.staged_profit_ledger import SQLiteStagedProfitLedger

from app.toobit_live_adapter import (
    _get_meta,
    _save_meta,
    _actual_fill_net_economics,
    _set_protection_amendment_state,
    _save_verified_protection_ids,
    _replace_verified_protection_ids,
    _replace_one_verified_protection_id,
    _recover_ambiguous_protection_amendment,
    _sync_one_fixed_protection_leg,
    persist_staged_protection_metadata,
    reconcile_live_protection_growth_once,
)
from app.toobit_tpsl_lifecycle import ProtectionVerificationError


class ActualFillNetEconomicsTests(unittest.TestCase):
    def test_long_fill_reprices_stop_target_slippage_fees_and_adverse_funding(self):
        result = _actual_fill_net_economics(
            position_side="LONG",
            fill_price=Decimal("100"),
            stop_price=Decimal("95"),
            target_price=Decimal("120"),
            underlying_quantity=Decimal("1"),
            open_fee_rate=Decimal("0.001"),
            close_fee_rate=Decimal("0.001"),
            slippage_rate_each_side=Decimal("0.001"),
            funding_rate=Decimal("0.0001"),
            funding_periods=2,
        )
        self.assertEqual(result["effective_stop_price"], Decimal("94.905"))
        self.assertEqual(result["effective_target_price"], Decimal("119.880"))
        self.assertEqual(result["funding_cost_usdt"], Decimal("0.0200"))
        self.assertGreater(result["net_reward_risk_ratio"], Decimal("2.0"))

    def test_short_fill_charges_adverse_negative_funding_not_favorable_credit(self):
        result = _actual_fill_net_economics(
            position_side="SHORT",
            fill_price=Decimal("100"),
            stop_price=Decimal("105"),
            target_price=Decimal("80"),
            underlying_quantity=Decimal("1"),
            open_fee_rate=Decimal("0.001"),
            close_fee_rate=Decimal("0.001"),
            slippage_rate_each_side=Decimal("0.001"),
            funding_rate=Decimal("-0.0001"),
            funding_periods=2,
        )
        self.assertEqual(result["funding_cost_usdt"], Decimal("0.0200"))
        favorable = _actual_fill_net_economics(
            position_side="SHORT",
            fill_price=Decimal("100"),
            stop_price=Decimal("105"),
            target_price=Decimal("80"),
            underlying_quantity=Decimal("1"),
            open_fee_rate=Decimal("0.001"),
            close_fee_rate=Decimal("0.001"),
            slippage_rate_each_side=Decimal("0.001"),
            funding_rate=Decimal("0.0001"),
            funding_periods=2,
        )
        self.assertEqual(favorable["funding_cost_usdt"], Decimal("0"))

    def test_actual_fill_economics_reject_wrong_side_geometry(self):
        with self.assertRaisesRegex(ValueError, "actual_fill_exit_geometry_degraded"):
            _actual_fill_net_economics(
                position_side="LONG",
                fill_price=Decimal("100"),
                stop_price=Decimal("101"),
                target_price=Decimal("120"),
                underlying_quantity=Decimal("1"),
                open_fee_rate=Decimal("0.001"),
                close_fee_rate=Decimal("0.001"),
                slippage_rate_each_side=Decimal("0.001"),
                funding_rate=Decimal("0"),
                funding_periods=0,
            )


class VerifiedProtectionMetadataTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp.name) / "orders.sqlite")
        _save_meta(
            self.db_path, "entry-123", "LONG", "90", "MARK_PRICE",
            "SELL", "120", "MARK_PRICE",
        )
        self.stop = {
            "order_id": "sl-101",
            "stop_client_order_id": "sl-client-101",
        }
        self.take_profit = {
            "order_id": "tp-202",
            "take_profit_client_order_id": "tp-client-202",
        }

    def test_zero_position_pre_entry_snapshot_is_durably_persisted(self):
        _save_meta(
            self.db_path, "entry-preflight", "LONG", "90", "MARK_PRICE",
            "SELL", "120", "MARK_PRICE",
            pre_entry_position_contracts="0",
            pre_entry_opposite_position_contracts="0.25",
            pre_entry_snapshot_at="2026-12-22T00:00:00+00:00",
        )
        meta = _get_meta(self.db_path, "entry-preflight")
        self.assertEqual(meta["pre_entry_position_contracts"], "0")
        self.assertEqual(meta["pre_entry_opposite_position_contracts"], "0.25")
        self.assertEqual(
            meta["pre_entry_snapshot_at"], "2026-12-22T00:00:00+00:00"
        )

    def test_initial_net_risk_and_order_quantity_are_durably_persisted(self):
        _save_meta(
            self.db_path, "entry-risk", "LONG", "90", "MARK_PRICE",
            "SELL", "120", "MARK_PRICE",
            pre_entry_position_contracts="0",
            pre_entry_opposite_position_contracts="0",
            pre_entry_snapshot_at="2026-12-22T00:00:00+00:00",
            initial_net_risk_estimate_usdt="12.5",
            initial_order_quantity="25",
        )
        meta = _get_meta(self.db_path, "entry-risk")
        self.assertEqual(meta["initial_net_risk_estimate_usdt"], "12.5")
        self.assertEqual(meta["initial_order_quantity"], "25")

    def test_staged_protection_metadata_updates_replaced_identities_after_readback(self):
        _save_verified_protection_ids(
            self.db_path, "entry-123", stop=self.stop,
            take_profit=self.take_profit, protected_quantity=Decimal("1"),
        )
        position_key = "toobit-entry:entry-123:exchange-1"
        ledger = SQLiteStagedProfitLedger(self.db_path)
        ledger.register_submission(
            position_key=position_key, stage="P1",
            symbol="BTC-SWAP-USDT", position_side="LONG",
            client_order_id="samer-stage-p1-123",
            requested_quantity="0.25", expected_remaining_quantity="0.75",
            pre_close_stop_order_id=self.stop["order_id"],
            pre_close_stop_client_order_id=self.stop["stop_client_order_id"],
            pre_close_take_profit_order_id=self.take_profit["order_id"],
            pre_close_take_profit_client_order_id=self.take_profit["take_profit_client_order_id"],
        )
        record = ledger.get(position_key, "P1")
        stale_record = dict(record)
        persist_staged_protection_metadata(
            record,
            {"orderId": "sl-301", "clientOrderId": "sl-client-301"},
            {"orderId": "tp-402", "clientOrderId": "tp-client-402"},
            Decimal("0.75"), path=self.db_path,
        )
        meta = _get_meta(self.db_path, "entry-123")
        updated = ledger.get(position_key, "P1")
        self.assertEqual(meta["stop_loss_order_id"], "sl-301")
        self.assertEqual(meta["stop_loss_client_order_id"], "sl-client-301")
        self.assertEqual(meta["take_profit_order_id"], "tp-402")
        self.assertEqual(meta["take_profit_client_order_id"], "tp-client-402")
        self.assertEqual(meta["protected_quantity"], "0.75")
        self.assertEqual(updated["pre_close_stop_order_id"], "sl-301")
        self.assertEqual(updated["pre_close_stop_client_order_id"], "sl-client-301")
        self.assertEqual(updated["pre_close_take_profit_order_id"], "tp-402")
        self.assertEqual(updated["pre_close_take_profit_client_order_id"], "tp-client-402")
        with self.assertRaisesRegex(ProtectionVerificationError, "compare_and_swap_failed"):
            persist_staged_protection_metadata(
                stale_record,
                {"orderId": "sl-replaced", "clientOrderId": "sl-client-replaced"},
                {"orderId": "tp-replaced", "clientOrderId": "tp-client-replaced"},
                Decimal("0.5"), path=self.db_path,
            )
        self.assertEqual(_get_meta(self.db_path, "entry-123")["protected_quantity"], "0.75")

    def test_amendment_intent_is_durably_recorded_before_exchange_write(self):
        _save_verified_protection_ids(
            self.db_path, "entry-123", stop=self.stop,
            take_profit=self.take_profit, protected_quantity=Decimal("0.4"),
        )
        _set_protection_amendment_state(
            self.db_path, "entry-123", state="STOP_LOSS_AMENDMENT_IN_FLIGHT",
            order_id="sl-101", client_order_id="sl-client-101",
            symbol="BTC-SWAP-USDT", side="SELL", position_side="LONG",
            leg="STOP_LOSS", quantity="0.7", stop_price="90", trigger_by="MARK_PRICE",
        )
        meta = _get_meta(self.db_path, "entry-123")
        self.assertEqual(meta["amendment_state"], "STOP_LOSS_AMENDMENT_IN_FLIGHT")
        self.assertEqual(meta["amendment_status"], "SUBMISSION_UNKNOWN")
        self.assertTrue(meta["amendment_started_at"])
        self.assertEqual(meta["amendment_order_id"], "sl-101")
        self.assertEqual(meta["amendment_client_order_id"], "sl-client-101")
        self.assertEqual(meta["amendment_symbol"], "BTC-SWAP-USDT")
        self.assertEqual(meta["amendment_side"], "SELL")
        self.assertEqual(meta["amendment_position_side"], "LONG")
        self.assertEqual(meta["amendment_leg"], "STOP_LOSS")
        self.assertEqual(meta["amendment_quantity"], "0.7")
        self.assertEqual(meta["amendment_stop_price"], "90")
        self.assertEqual(meta["amendment_trigger_by"], "MARK_PRICE")

    async def test_ambiguous_amendment_recovers_only_unique_exact_exchange_replacement(self):
        _save_verified_protection_ids(
            self.db_path, "entry-123", stop=self.stop,
            take_profit=self.take_profit, protected_quantity=Decimal("0.4"),
        )
        _set_protection_amendment_state(
            self.db_path, "entry-123", state="STOP_LOSS_AMENDMENT_IN_FLIGHT",
            order_id="sl-101", client_order_id="sl-client-101",
            symbol="BTC-SWAP-USDT", side="SELL", position_side="LONG",
            leg="STOP_LOSS", quantity="0.7", stop_price="90", trigger_by="MARK_PRICE",
        )
        meta = _get_meta(self.db_path, "entry-123")
        started = datetime.fromisoformat(meta["amendment_started_at"])
        event_ms = int(started.timestamp() * 1000) + 1000
        candidate = {
            "orderId": "301", "clientOrderId": "sl-client-301",
            "symbol": "BTC-SWAP-USDT", "side": "SELL", "positionSide": "LONG",
            "stopOrderType": "STOP_LOSS", "stopType": "FIXED_STOP",
            "type": "STOP_PROFIT_LOSS", "origQty": "0.7", "stopPrice": "90",
            "triggerBy": "MARK_PRICE", "time": str(event_ms), "status": "ORDER_NEW",
        }
        old = {
            "orderId": "sl-101", "clientOrderId": "sl-client-101",
            "symbol": "BTC-SWAP-USDT", "side": "SELL", "positionSide": "LONG",
            "stopOrderType": "STOP_LOSS", "stopType": "FIXED_STOP",
            "stopPrice": "90", "triggerBy": "MARK_PRICE",
            "type": "STOP_PROFIT_LOSS", "origQty": "0.4", "status": "ORDER_CANCELED",
        }
        class ReadOnlyExchange:
            async def get_algo_order(self, *, order_id):
                return {"code": 200, "data": old if order_id == "sl-101" else candidate}
            async def list_open_algo_orders_all(self, *, symbol):
                return {"code": 200, "data": [candidate]}
            async def list_history_algo_orders(self, *, symbol, start_time_ms, end_time_ms):
                return {"code": 200, "data": []}
        recovered = await _recover_ambiguous_protection_amendment(
            ReadOnlyExchange(), path=self.db_path, client_order_id="entry-123",
            symbol="BTC-SWAP-USDT", meta=meta,
        )
        self.assertTrue(recovered)
        updated = _get_meta(self.db_path, "entry-123")
        self.assertEqual(updated["stop_loss_order_id"], "301")
        self.assertEqual(updated["stop_loss_client_order_id"], "sl-client-301")
        self.assertEqual(updated["amendment_state"], "STOP_LOSS_VERIFY_PENDING")
        self.assertEqual(updated["amendment_status"], "RESPONSE_RECEIVED")

    async def test_ambiguous_amendment_does_not_guess_between_multiple_candidates(self):
        _save_verified_protection_ids(
            self.db_path, "entry-123", stop=self.stop,
            take_profit=self.take_profit, protected_quantity=Decimal("0.4"),
        )
        _set_protection_amendment_state(
            self.db_path, "entry-123", state="STOP_LOSS_AMENDMENT_IN_FLIGHT",
            order_id="sl-101", client_order_id="sl-client-101",
            symbol="BTC-SWAP-USDT", side="SELL", position_side="LONG",
            leg="STOP_LOSS", quantity="0.7", stop_price="90", trigger_by="MARK_PRICE",
        )
        meta = _get_meta(self.db_path, "entry-123")
        started = datetime.fromisoformat(meta["amendment_started_at"])
        event_ms = int(started.timestamp() * 1000) + 1000
        base = {
            "symbol": "BTC-SWAP-USDT", "side": "SELL", "positionSide": "LONG",
            "stopOrderType": "STOP_LOSS", "stopType": "FIXED_STOP",
            "type": "STOP_PROFIT_LOSS", "origQty": "0.7", "stopPrice": "90",
            "triggerBy": "MARK_PRICE", "time": str(event_ms), "status": "ORDER_NEW",
        }
        candidates = [{**base, "orderId": "301", "clientOrderId": "c-301"},
                      {**base, "orderId": "302", "clientOrderId": "c-302"}]
        old = {
            "orderId": "sl-101", "clientOrderId": "sl-client-101",
            "symbol": "BTC-SWAP-USDT", "side": "SELL", "positionSide": "LONG",
            "stopOrderType": "STOP_LOSS", "stopType": "FIXED_STOP",
            "stopPrice": "90", "triggerBy": "MARK_PRICE",
            "type": "STOP_PROFIT_LOSS", "origQty": "0.4", "status": "ORDER_CANCELED",
        }
        class ReadOnlyExchange:
            async def get_algo_order(self, *, order_id):
                return {"code": 200, "data": old}
            async def list_open_algo_orders_all(self, *, symbol):
                return {"code": 200, "data": candidates}
            async def list_history_algo_orders(self, *, symbol, start_time_ms, end_time_ms):
                return {"code": 200, "data": []}
        with self.assertRaisesRegex(ProtectionVerificationError, "candidate_not_unique"):
            await _recover_ambiguous_protection_amendment(
                ReadOnlyExchange(), path=self.db_path, client_order_id="entry-123",
                symbol="BTC-SWAP-USDT", meta=meta,
            )
        unchanged = _get_meta(self.db_path, "entry-123")
        self.assertEqual(unchanged["stop_loss_order_id"], "sl-101")
        self.assertEqual(unchanged["amendment_state"], "STOP_LOSS_AMENDMENT_IN_FLIGHT")
    def test_amendment_intent_rejects_non_positive_quantity(self):
        with self.assertRaisesRegex(ProtectionVerificationError, "invalid_protection_amendment_intent"):
            _set_protection_amendment_state(
                self.db_path, "entry-123", state="STOP_LOSS_AMENDMENT_IN_FLIGHT",
                order_id="sl-101", client_order_id="sl-client-101",
                symbol="BTC-SWAP-USDT", side="SELL", position_side="LONG",
                leg="STOP_LOSS", quantity="0", stop_price="90", trigger_by="MARK_PRICE",
            )
    def tearDown(self):
        self.temp.cleanup()

    def test_verified_exchange_ids_and_quantity_persist(self):
        _save_verified_protection_ids(
            self.db_path, "entry-123", stop=self.stop,
            take_profit=self.take_profit, protected_quantity=Decimal("0.4"),
        )
        meta = _get_meta(self.db_path, "entry-123")
        self.assertEqual(meta["stop_loss_order_id"], "sl-101")
        self.assertEqual(meta["stop_loss_client_order_id"], "sl-client-101")
        self.assertEqual(meta["take_profit_order_id"], "tp-202")
        self.assertEqual(meta["take_profit_client_order_id"], "tp-client-202")
        self.assertEqual(meta["protected_quantity"], "0.4")

    def test_missing_exchange_identity_is_rejected(self):
        with self.assertRaisesRegex(
            ProtectionVerificationError, "identity_incomplete"
        ):
            _save_verified_protection_ids(
                self.db_path, "entry-123",
                stop={"order_id": "sl-101"},
                take_profit=self.take_profit,
                protected_quantity=Decimal("0.4"),
            )

    def test_identity_collision_is_rejected(self):
        duplicate = {
            "order_id": "sl-101",
            "take_profit_client_order_id": "sl-client-101",
        }
        with self.assertRaisesRegex(
            ProtectionVerificationError, "identity_collision"
        ):
            _save_verified_protection_ids(
                self.db_path, "entry-123", stop=self.stop,
                take_profit=duplicate, protected_quantity=Decimal("0.4"),
            )

    def test_existing_exchange_identity_cannot_silently_change(self):
        _save_verified_protection_ids(
            self.db_path, "entry-123", stop=self.stop,
            take_profit=self.take_profit, protected_quantity=Decimal("0.4"),
        )
        changed_stop = {**self.stop, "order_id": "sl-replacement"}
        with self.assertRaisesRegex(
            ProtectionVerificationError, "identity_changed"
        ):
            _save_verified_protection_ids(
                self.db_path, "entry-123", stop=changed_stop,
                take_profit=self.take_profit, protected_quantity=Decimal("0.7"),
            )

    def test_amended_ids_replace_previous_ids_only_with_compare_and_swap(self):
        _save_verified_protection_ids(
            self.db_path, "entry-123", stop=self.stop,
            take_profit=self.take_profit, protected_quantity=Decimal("0.4"),
        )
        replacement_stop = {
            "order_id": "sl-301",
            "stop_client_order_id": "sl-client-301",
        }
        replacement_tp = {
            "order_id": "tp-402",
            "take_profit_client_order_id": "tp-client-402",
        }
        _replace_verified_protection_ids(
            self.db_path, "entry-123",
            expected_stop_order_id="sl-101",
            expected_stop_client_order_id="sl-client-101",
            expected_take_profit_order_id="tp-202",
            expected_take_profit_client_order_id="tp-client-202",
            stop=replacement_stop, take_profit=replacement_tp,
            protected_quantity=Decimal("0.7"),
        )
        meta = _get_meta(self.db_path, "entry-123")
        self.assertEqual(meta["stop_loss_order_id"], "sl-301")
        self.assertEqual(meta["take_profit_order_id"], "tp-402")
        self.assertEqual(meta["protected_quantity"], "0.7")

    def test_each_amended_leg_identity_can_be_persisted_before_the_other_leg(self):
        _save_verified_protection_ids(
            self.db_path, "entry-123", stop=self.stop,
            take_profit=self.take_profit, protected_quantity=Decimal("0.4"),
        )
        _replace_one_verified_protection_id(
            self.db_path, "entry-123", leg="STOP_LOSS",
            expected_order_id="sl-101",
            expected_client_order_id="sl-client-101",
            replacement={
                "order_id": "sl-301",
                "stop_client_order_id": "sl-client-301",
            },
        )
        meta = _get_meta(self.db_path, "entry-123")
        self.assertEqual(meta["stop_loss_order_id"], "sl-301")
        self.assertEqual(meta["take_profit_order_id"], "tp-202")
        self.assertEqual(meta["protected_quantity"], "0.4")

    def test_one_leg_amendment_compare_and_swap_rejects_stale_id(self):
        _save_verified_protection_ids(
            self.db_path, "entry-123", stop=self.stop,
            take_profit=self.take_profit, protected_quantity=Decimal("0.4"),
        )
        with self.assertRaisesRegex(
            ProtectionVerificationError, "identity_stale"
        ):
            _replace_one_verified_protection_id(
                self.db_path, "entry-123", leg="TAKE_PROFIT",
                expected_order_id="wrong-tp",
                expected_client_order_id="tp-client-202",
                replacement={
                    "order_id": "tp-402",
                    "take_profit_client_order_id": "tp-client-402",
                },
            )

    def test_one_leg_amendment_rejects_collision_with_other_leg(self):
        _save_verified_protection_ids(
            self.db_path, "entry-123", stop=self.stop,
            take_profit=self.take_profit, protected_quantity=Decimal("0.4"),
        )
        with self.assertRaisesRegex(
            ProtectionVerificationError, "identity_collision"
        ):
            _replace_one_verified_protection_id(
                self.db_path, "entry-123", leg="STOP_LOSS",
                expected_order_id="sl-101",
                expected_client_order_id="sl-client-101",
                replacement={
                    "order_id": "tp-202",
                    "stop_client_order_id": "new-stop-client",
                },
            )

    def test_amended_ids_reject_stale_expected_identity(self):
        _save_verified_protection_ids(
            self.db_path, "entry-123", stop=self.stop,
            take_profit=self.take_profit, protected_quantity=Decimal("0.4"),
        )
        with self.assertRaisesRegex(
            ProtectionVerificationError, "identity_stale"
        ):
            _replace_verified_protection_ids(
                self.db_path, "entry-123",
                expected_stop_order_id="old-stop",
                expected_stop_client_order_id="sl-client-101",
                expected_take_profit_order_id="tp-202",
                expected_take_profit_client_order_id="tp-client-202",
                stop={"order_id": "sl-301", "stop_client_order_id": "sl-client-301"},
                take_profit={"order_id": "tp-402", "take_profit_client_order_id": "tp-client-402"},
                protected_quantity=Decimal("0.7"),
            )

    async def test_partial_fill_amends_exact_saved_stop_and_persists_new_identity(self):
        _save_verified_protection_ids(
            self.db_path, "entry-123", stop=self.stop,
            take_profit=self.take_profit, protected_quantity=Decimal("0.4"),
        )
        old_row = {
            "orderId": "sl-101", "clientOrderId": "sl-client-101",
            "symbol": "BTC-SWAP-USDT", "side": "SELL", "positionSide": "LONG",
            "stopOrderType": "STOP_LOSS", "stopType": "FIXED_STOP",
            "status": "ORDER_NEW", "type": "STOP_PROFIT_LOSS_MARKET",
            "origQty": "0.4", "stopPrice": "90", "triggerBy": "MARK_PRICE",
        }
        new_row = {**old_row, "orderId": "sl-301", "clientOrderId": "sl-client-301",
                   "origQty": "0.7"}
        class FakeClient:
            calls = []
            async def amend_fixed_tpsl_order(self, **kwargs):
                self.calls.append(kwargs)
                return {"code": 200, "data": {
                    "orderId": "sl-301", "clientOrderId": "sl-client-301",
                    "status": "ORDER_NEW", "origQty": "0.7",
                    "stopPrice": "90", "triggerBy": "MARK_PRICE",
                    "symbol": "BTC-SWAP-USDT", "side": "SELL",
                    "positionSide": "LONG", "stopOrderType": "STOP_LOSS",
                }}
            async def list_open_algo_orders(self, *, symbol):
                return {"code": 200, "data": [new_row], "source": "TEST"}
            async def get_positions(self, *, symbol, side):
                return {"code": 200, "data": [{
                    "symbol": symbol, "side": side,
                    "position": "0.7", "available": "0.7",
                }]}
        client = FakeClient()
        meta = {
            "stop_loss_order_id": "sl-101",
            "stop_loss_client_order_id": "sl-client-101",
            "take_profit_order_id": "tp-202",
            "take_profit_client_order_id": "tp-client-202",
            "position_side": "LONG", "close_side": "SELL",
            "stop_price": "90", "trigger_by": "MARK_PRICE",
            "take_profit_price": "120", "tp_trigger_by": "MARK_PRICE",
            "protected_quantity": "0.4",
        }
        verified, _ = await _sync_one_fixed_protection_leg(
            client, path=self.db_path, client_order_id="entry-123",
            symbol="BTC-SWAP-USDT", meta=meta, quantity=Decimal("0.7"),
            available_quantity=Decimal("0.7"),
            algo_payload={"code": 200, "data": [old_row]},
            leg="STOP_LOSS",
        )
        self.assertEqual(client.calls[0]["order_id"], "sl-101")
        self.assertEqual(client.calls[0]["quantity"], "0.7")
        self.assertEqual(verified["order_id"], "sl-301")
        saved = _get_meta(self.db_path, "entry-123")
        self.assertEqual(saved["stop_loss_order_id"], "sl-301")
        self.assertEqual(saved["take_profit_order_id"], "tp-202")
        self.assertEqual(saved["protected_quantity"], "0.4")

    async def test_ambiguous_amendment_timeout_is_fenced_from_automatic_retry(self):
        _save_verified_protection_ids(
            self.db_path, "entry-123", stop=self.stop,
            take_profit=self.take_profit, protected_quantity=Decimal("0.4"),
        )
        old_row = {
            "orderId": "sl-101", "clientOrderId": "sl-client-101",
            "symbol": "BTC-SWAP-USDT", "side": "SELL", "positionSide": "LONG",
            "stopOrderType": "STOP_LOSS", "stopType": "FIXED_STOP",
            "status": "ORDER_NEW", "type": "STOP_PROFIT_LOSS_MARKET",
            "origQty": "0.4", "stopPrice": "90", "triggerBy": "MARK_PRICE",
        }
        class TimeoutClient:
            calls = 0
            async def get_positions(self, *, symbol, side):
                return {"code": 200, "data": [{
                    "symbol": symbol, "side": side,
                    "position": "0.7", "available": "0.7",
                }]}
            async def amend_fixed_tpsl_order(self, **kwargs):
                self.calls += 1
                raise TimeoutError("simulated ambiguous network timeout")
        client = TimeoutClient()
        meta = _get_meta(self.db_path, "entry-123")
        with self.assertRaises(TimeoutError):
            await _sync_one_fixed_protection_leg(
                client, path=self.db_path, client_order_id="entry-123",
                symbol="BTC-SWAP-USDT", meta=meta, quantity=Decimal("0.7"),
                available_quantity=Decimal("0.7"),
                algo_payload={"code": 200, "data": [old_row]}, leg="STOP_LOSS",
            )
        fenced = _get_meta(self.db_path, "entry-123")
        self.assertEqual(fenced["amendment_state"], "STOP_LOSS_AMENDMENT_IN_FLIGHT")
        with self.assertRaisesRegex(
            ProtectionVerificationError, "outcome_unknown_manual_reconciliation_required"
        ):
            await _sync_one_fixed_protection_leg(
                client, path=self.db_path, client_order_id="entry-123",
                symbol="BTC-SWAP-USDT", meta=fenced, quantity=Decimal("0.7"),
                available_quantity=Decimal("0.7"),
                algo_payload={"code": 200, "data": [old_row]}, leg="STOP_LOSS",
            )
        self.assertEqual(client.calls, 1)

    async def test_replacement_pending_verification_recovers_read_only_without_second_amend(self):
        _save_verified_protection_ids(
            self.db_path, "entry-123", stop=self.stop,
            take_profit=self.take_profit, protected_quantity=Decimal("0.4"),
        )
        _replace_one_verified_protection_id(
            self.db_path, "entry-123", leg="STOP_LOSS",
            expected_order_id="sl-101", expected_client_order_id="sl-client-101",
            replacement={"order_id": "sl-301", "stop_client_order_id": "sl-client-301"},
        )
        new_row = {
            "orderId": "sl-301", "clientOrderId": "sl-client-301",
            "symbol": "BTC-SWAP-USDT", "side": "SELL", "positionSide": "LONG",
            "stopOrderType": "STOP_LOSS", "stopType": "FIXED_STOP",
            "status": "ORDER_NEW", "type": "STOP_PROFIT_LOSS_MARKET",
            "origQty": "0.7", "stopPrice": "90", "triggerBy": "MARK_PRICE",
        }
        class ReadOnlyClient:
            async def get_positions(self, *, symbol, side):
                return {"code": 200, "data": [{
                    "symbol": symbol, "side": side,
                    "position": "0.7", "available": "0.7",
                }]}
            async def amend_fixed_tpsl_order(self, **kwargs):
                raise AssertionError("pending replacement must only be verified, never amended again")
        meta = _get_meta(self.db_path, "entry-123")
        self.assertEqual(meta["amendment_state"], "STOP_LOSS_VERIFY_PENDING")
        verified, _ = await _sync_one_fixed_protection_leg(
            ReadOnlyClient(), path=self.db_path, client_order_id="entry-123",
            symbol="BTC-SWAP-USDT", meta=meta, quantity=Decimal("0.7"),
            available_quantity=Decimal("0.7"),
            algo_payload={"code": 200, "data": [new_row]}, leg="STOP_LOSS",
        )
        self.assertEqual(verified["order_id"], "sl-301")
        self.assertEqual(_get_meta(self.db_path, "entry-123")["amendment_state"], "")

    async def test_fixed_protection_leg_rejects_exchange_qty_not_matching_saved_baseline(self):
        _save_verified_protection_ids(
            self.db_path, "entry-123", stop=self.stop,
            take_profit=self.take_profit, protected_quantity=Decimal("0.4"),
        )
        row = {
            "orderId": "sl-101", "clientOrderId": "sl-client-101",
            "symbol": "BTC-SWAP-USDT", "side": "SELL", "positionSide": "LONG",
            "stopOrderType": "STOP_LOSS", "stopType": "FIXED_STOP",
            "status": "ORDER_NEW", "type": "STOP_PROFIT_LOSS_MARKET",
            "origQty": "0.3", "stopPrice": "90", "triggerBy": "MARK_PRICE",
        }
        class FakeClient:
            async def amend_fixed_tpsl_order(self, **kwargs):
                raise AssertionError("baseline mismatch must fail before mutation")
        meta = {
            "stop_loss_order_id": "sl-101",
            "stop_loss_client_order_id": "sl-client-101",
            "take_profit_order_id": "tp-202",
            "take_profit_client_order_id": "tp-client-202",
            "position_side": "LONG", "close_side": "SELL",
            "stop_price": "90", "trigger_by": "MARK_PRICE",
            "take_profit_price": "120", "tp_trigger_by": "MARK_PRICE",
            "protected_quantity": "0.4",
        }
        with self.assertRaisesRegex(
            ProtectionVerificationError, "differs_from_saved_baseline"
        ):
            await _sync_one_fixed_protection_leg(
                FakeClient(), path=self.db_path, client_order_id="entry-123",
                symbol="BTC-SWAP-USDT", meta=meta, quantity=Decimal("0.7"),
                available_quantity=Decimal("0.7"),
                algo_payload={"code": 200, "data": [row]}, leg="STOP_LOSS",
            )

    async def test_partial_fill_does_not_amend_when_saved_order_is_missing(self):
        _save_verified_protection_ids(
            self.db_path, "entry-123", stop=self.stop,
            take_profit=self.take_profit, protected_quantity=Decimal("0.4"),
        )
        class FakeClient:
            called = False
            async def amend_fixed_tpsl_order(self, **kwargs):
                self.called = True
                raise AssertionError("must not amend a missing order")
        client = FakeClient()
        meta = {
            "stop_loss_order_id": "sl-101",
            "stop_loss_client_order_id": "sl-client-101",
            "take_profit_order_id": "tp-202",
            "take_profit_client_order_id": "tp-client-202",
            "position_side": "LONG", "close_side": "SELL",
            "stop_price": "90", "trigger_by": "MARK_PRICE",
            "take_profit_price": "120", "tp_trigger_by": "MARK_PRICE",
            "protected_quantity": "0.4",
        }
        with self.assertRaisesRegex(
            ProtectionVerificationError, "missing_or_ambiguous"
        ):
            await _sync_one_fixed_protection_leg(
                client, path=self.db_path, client_order_id="entry-123",
                symbol="BTC-SWAP-USDT", meta=meta, quantity=Decimal("0.7"),
                available_quantity=Decimal("0.7"),
                algo_payload={"code": 200, "data": []}, leg="STOP_LOSS",
            )
        self.assertFalse(client.called)

    def test_missing_entry_metadata_is_rejected(self):
        with self.assertRaisesRegex(
            ProtectionVerificationError, "metadata_missing"
        ):
            _save_verified_protection_ids(
                self.db_path, "unknown-entry", stop=self.stop,
                take_profit=self.take_profit, protected_quantity=Decimal("0.4"),
            )


class ProtectionGrowthWorkerSelectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_confirmed_fill_growth_does_not_read_credentials_or_call_exchange(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = str(Path(directory) / "orders.sqlite")
            ledger = SQLiteOrderLedger(db_path)
            intent = PreparedOrder(
                symbol="BTC-SWAP-USDT", side="BUY", order_type="MARKET",
                quantity="0.8", price=None, client_order_id="entry-no-growth",
            )
            ledger.register_submission(intent)
            ledger.acknowledge("entry-no-growth", "exchange-entry-1")
            ledger.apply_exchange_update(
                "entry-no-growth", status="PARTIALLY_FILLED", executed_quantity="0.4"
            )
            _save_meta(
                db_path, "entry-no-growth", "LONG", "90", "MARK_PRICE",
                "SELL", "120", "MARK_PRICE",
            )
            _save_verified_protection_ids(
                db_path, "entry-no-growth",
                stop={"order_id": "sl-1", "stop_client_order_id": "sl-client-1"},
                take_profit={
                    "order_id": "tp-1", "take_profit_client_order_id": "tp-client-1"
                },
                protected_quantity=Decimal("0.4"),
            )
            with patch("app.toobit_live_adapter._db_path", return_value=db_path), patch(
                "app.toobit_live_adapter._credentials",
                side_effect=AssertionError("credentials must not be read without growth"),
            ):
                stats = await reconcile_live_protection_growth_once(limit=50)
            self.assertEqual(
                stats, {"scanned": 0, "growth_detected": 0, "verified": 0, "attention": 0}
            )



if __name__ == "__main__":
    unittest.main()
