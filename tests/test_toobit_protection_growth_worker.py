import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from app.live_execution import PreparedOrder
from app.order_ledger import SQLiteOrderLedger
from app.toobit_live_adapter import (
    _clear_protection_amendment_state,
    _get_meta,
    _replace_one_verified_protection_id,
    _save_meta,
    _save_verified_protection_ids,
    reconcile_live_protection_growth_once,
)
from app.toobit_tpsl_lifecycle import ProtectionVerificationError


class ProtectionGrowthWorkerLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.temp.name) / "orders.sqlite")
        self.ledger = SQLiteOrderLedger(self.path)
        self.cid = "entry-growth"
        self.symbol = "BTC-SWAP-USDT"
        self.ledger.register_submission(PreparedOrder(
            symbol=self.symbol, side="BUY", order_type="MARKET",
            quantity="0.8", price=None, client_order_id=self.cid,
        ))
        self.ledger.acknowledge(self.cid, "exchange-entry")
        self.ledger.apply_exchange_update(
            self.cid, status="PARTIALLY_FILLED", executed_quantity="0.7"
        )
        _save_meta(
            self.path, self.cid, "LONG", "90", "MARK_PRICE",
            "SELL", "120", "MARK_PRICE",
        )
        _save_verified_protection_ids(
            self.path, self.cid,
            stop={"order_id": "sl-old", "stop_client_order_id": "sl-client-old"},
            take_profit={"order_id": "tp-old", "take_profit_client_order_id": "tp-client-old"},
            protected_quantity=Decimal("0.4"),
        )

    def tearDown(self):
        self.temp.cleanup()

    def _build_worker(self, sync_side_effect, position_side_effect=None):
        events = []

        class FakeClient:
            async def get_positions(self, *, symbol, side):
                events.append(("position", symbol, side))
                return {"code": 200, "data": [{
                    "symbol": symbol, "side": side,
                    "position": "0.7", "available": "0.7",
                }]}

            async def list_open_tpsl_orders(self, *, symbol):
                events.append(("list_algo", symbol))
                return {"code": 200, "data": []}
            async def list_open_tpsl_orders_all(self, *, symbol):
                events.append(("list_algo_all", symbol))
                return {"code": 200, "data": []}

            async def aclose(self):
                events.append(("close",))

        client = FakeClient()

        async def reconcile(*args, **kwargs):
            events.append(("reconcile",))
            return {"executed_quantity": "0.7"}

        async def sync(client_arg, **kwargs):
            leg = kwargs["leg"]
            events.append(("sync", leg))
            return await sync_side_effect(kwargs, leg)

        def verify_position(*args, **kwargs):
            events.append(("verify_position",))
            available = position_side_effect() if position_side_effect else Decimal("0.7")
            if available != Decimal("0.7"):
                raise ProtectionVerificationError("position_not_fully_available")
            return available

        patches = [
            patch("app.toobit_live_adapter._db_path", return_value=self.path),
            patch("app.toobit_live_adapter._credentials", return_value=("key", "secret")),
            patch("app.toobit_live_adapter.ToobitV2OrderClient", return_value=client),
            patch("app.toobit_live_adapter._reconcile", side_effect=reconcile),
            patch("app.toobit_live_adapter._sync_one_fixed_protection_leg", side_effect=sync),
            patch("app.toobit_live_adapter.verify_position_available_for_full_protection", side_effect=verify_position),
        ]
        return events, patches

    def _replace_leg(self, kwargs, leg):
        meta = kwargs["meta"]
        if leg == "STOP_LOSS":
            replacement = {"order_id": "sl-new", "stop_client_order_id": "sl-client-new"}
            _replace_one_verified_protection_id(
                self.path, self.cid, leg=leg,
                expected_order_id=meta["stop_loss_order_id"],
                expected_client_order_id=meta["stop_loss_client_order_id"],
                replacement=replacement,
            )
            meta["stop_loss_order_id"] = replacement["order_id"]
            meta["stop_loss_client_order_id"] = replacement["stop_client_order_id"]
            _clear_protection_amendment_state(
                self.path, self.cid, expected_state="STOP_LOSS_VERIFY_PENDING"
            )
            return replacement, {"code": 200, "data": []}
        replacement = {"order_id": "tp-new", "take_profit_client_order_id": "tp-client-new"}
        _replace_one_verified_protection_id(
            self.path, self.cid, leg=leg,
            expected_order_id=meta["take_profit_order_id"],
            expected_client_order_id=meta["take_profit_client_order_id"],
            replacement=replacement,
        )
        meta["take_profit_order_id"] = replacement["order_id"]
        meta["take_profit_client_order_id"] = replacement["take_profit_client_order_id"]
        _clear_protection_amendment_state(
            self.path, self.cid, expected_state="TAKE_PROFIT_VERIFY_PENDING"
        )
        return replacement, {"code": 200, "data": []}

    async def test_worker_resizes_sl_then_tp_and_advances_baseline_only_after_final_checks(self):
        async def sync(kwargs, leg):
            return self._replace_leg(kwargs, leg)

        events, patches = self._build_worker(sync)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            stats = await reconcile_live_protection_growth_once(limit=50)

        self.assertEqual(stats, {
            "scanned": 1, "growth_detected": 1, "verified": 1, "attention": 0,
        })
        self.assertEqual(
            [event for event in events if event[0] == "sync"],
            [("sync", "STOP_LOSS"), ("sync", "TAKE_PROFIT")],
        )
        saved = _get_meta(self.path, self.cid)
        self.assertEqual(saved["stop_loss_order_id"], "sl-new")
        self.assertEqual(saved["take_profit_order_id"], "tp-new")
        self.assertEqual(saved["protected_quantity"], "0.7")
        self.assertEqual(saved["amendment_state"], "")

    async def test_tp_failure_keeps_new_sl_identity_but_does_not_advance_baseline(self):
        async def sync(kwargs, leg):
            if leg == "STOP_LOSS":
                return self._replace_leg(kwargs, leg)
            raise ProtectionVerificationError("simulated_tp_verification_failure")

        events, patches = self._build_worker(sync)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            stats = await reconcile_live_protection_growth_once(limit=50)

        self.assertEqual(stats["verified"], 0)
        self.assertEqual(stats["attention"], 1)
        self.assertEqual(
            [event for event in events if event[0] == "sync"],
            [("sync", "STOP_LOSS"), ("sync", "TAKE_PROFIT")],
        )
        saved = _get_meta(self.path, self.cid)
        self.assertEqual(saved["stop_loss_order_id"], "sl-new")
        self.assertEqual(saved["take_profit_order_id"], "tp-old")
        self.assertEqual(saved["protected_quantity"], "0.4")

    async def test_position_change_between_legs_prevents_tp_and_baseline_advance(self):
        async def sync(kwargs, leg):
            return self._replace_leg(kwargs, leg)

        checks = iter([Decimal("0.7"), Decimal("0.6")])
        events, patches = self._build_worker(
            sync, position_side_effect=lambda: next(checks)
        )
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            stats = await reconcile_live_protection_growth_once(limit=50)

        self.assertEqual(stats["verified"], 0)
        self.assertEqual(stats["attention"], 1)
        self.assertEqual(
            [event for event in events if event[0] == "sync"],
            [("sync", "STOP_LOSS")],
        )
        saved = _get_meta(self.path, self.cid)
        self.assertEqual(saved["stop_loss_order_id"], "sl-new")
        self.assertEqual(saved["take_profit_order_id"], "tp-old")
        self.assertEqual(saved["protected_quantity"], "0.4")

    async def test_worker_does_not_touch_eight_already_protected_entries(self):
        protected_ids = []
        for index in range(8):
            cid = f"already-protected-{index}"
            protected_ids.append(cid)
            ledger = self.ledger
            ledger.register_submission(PreparedOrder(
                symbol=f"ETH{index}-SWAP-USDT", side="BUY", order_type="MARKET",
                quantity="0.8", price=None, client_order_id=cid,
            ))
            ledger.acknowledge(cid, f"exchange-{cid}")
            ledger.apply_exchange_update(
                cid, status="PARTIALLY_FILLED", executed_quantity="0.4"
            )
            _save_meta(
                self.path, cid, "LONG", "90", "MARK_PRICE",
                "SELL", "120", "MARK_PRICE",
            )
            _save_verified_protection_ids(
                self.path, cid,
                stop={"order_id": f"sl-{index}", "stop_client_order_id": f"sl-client-{index}"},
                take_profit={"order_id": f"tp-{index}", "take_profit_client_order_id": f"tp-client-{index}"},
                protected_quantity=Decimal("0.4"),
            )

        async def sync(kwargs, leg):
            if kwargs.get("client_order_id") != self.cid:
                raise AssertionError("an already-protected entry must not be synchronized")
            return self._replace_leg(kwargs, leg)

        events, patches = self._build_worker(sync)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            stats = await reconcile_live_protection_growth_once(limit=50)

        self.assertEqual(stats["scanned"], 1)
        self.assertEqual(stats["growth_detected"], 1)
        self.assertEqual(len([event for event in events if event[0] == "sync"]), 2)
        for cid in protected_ids:
            saved = _get_meta(self.path, cid)
            self.assertEqual(saved["protected_quantity"], "0.4")
            self.assertEqual(saved["stop_loss_order_id"], f"sl-{protected_ids.index(cid)}")
            self.assertEqual(saved["take_profit_order_id"], f"tp-{protected_ids.index(cid)}")


if __name__ == "__main__":
    unittest.main()
