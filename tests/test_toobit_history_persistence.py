import sqlite3
from contextlib import redirect_stdout
from io import StringIO
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import app.toobit_live_adapter as adapter
from app.live_execution import PreparedOrder
from app.order_ledger import SQLiteOrderLedger


class _ReadOnlyFundingClient:
    fill_time_ms = int(time.time() * 1000) - 10_000

    def __init__(self, *args, **kwargs):
        if kwargs.get("mutations_enabled") is not False:
            raise AssertionError("funding client must remain read-only")

    async def aclose(self):
        return None

    async def list_history_algo_orders_v2_all(self, **kwargs):
        return {"code": 200, "data": []}

    async def get_user_trades(self, *, symbol, **kwargs):
        if symbol != "BTC-SWAP-USDT":
            return {"code": 200, "data": []}
        fill_time_ms = self.fill_time_ms
        return {"code": 200, "data": [
            {
                "id": "88003", "orderId": "500", "symbol": symbol,
                "time": str(fill_time_ms), "price": "101", "qty": "1",
                "commissionAsset": "USDT", "commission": "0.03", "makerRebate": "0",
                "type": "LIMIT", "isMaker": False, "side": "SELL_CLOSE",
                "realizedPnl": "0.6", "ticketId": "700",
            },
            {
                "id": "88002", "orderId": "500", "symbol": symbol,
                "time": str(fill_time_ms - 10_000), "price": "100.5", "qty": "1",
                "commissionAsset": "USDT", "commission": "0.02", "makerRebate": "0",
                "type": "LIMIT", "isMaker": False, "side": "SELL_CLOSE",
                "realizedPnl": "1.2", "ticketId": "700",
            },
            {
                "id": "88001", "orderId": "499", "symbol": symbol,
                "time": str(fill_time_ms - 180_000), "price": "100", "qty": "2",
                "commissionAsset": "USDT", "commission": "0.01", "makerRebate": "0",
                "type": "LIMIT", "isMaker": False, "side": "BUY_OPEN",
                "realizedPnl": "0", "ticketId": "699",
            },
        ]}


class UnmatchedLedgerClassificationTests(unittest.TestCase):
    def test_unmatched_order_ledger_reasons_are_distinguished(self):
        db = sqlite3.connect(":memory:")
        db.execute(
            "CREATE TABLE samer_order_ledger ("
            "exchange_order_id TEXT, client_order_id TEXT, symbol TEXT, "
            "side TEXT, executed_quantity TEXT)"
        )
        db.execute(
            "CREATE TABLE samer_live_order_protection ("
            "client_order_id TEXT, symbol TEXT, position_side TEXT, "
            "strategy_entry_submitted INTEGER, strategy_event_id TEXT)"
        )
        db.execute(
            "INSERT INTO samer_order_ledger VALUES "
            "('manual-order','manual-client','BTC-SWAP-USDT','BUY','1'),"
            "('unowned-order','unowned-client','BTC-SWAP-USDT','BUY','1'),"
            "('missing-event-order','missing-event-client','BTC-SWAP-USDT','BUY','1'),"
            "('mismatch-order','mismatch-client','ETH-SWAP-USDT','BUY','1'),"
            "('no-execution-order','no-execution-client','BTC-SWAP-USDT','BUY','0')"
        )
        db.execute(
            "INSERT INTO samer_live_order_protection VALUES "
            "('unowned-client','BTC-SWAP-USDT','LONG',0,NULL),"
            "('missing-event-client','BTC-SWAP-USDT','LONG',1,NULL),"
            "('mismatch-client','ETH-SWAP-USDT','LONG',1,'event-mismatch'),"
            "('no-execution-client','BTC-SWAP-USDT','LONG',1,'event-no-execution')"
        )
        self.assertEqual(
            adapter._classify_unmatched_toobit_ledger_rows(
                db, {"missing-order"}, "BTC-SWAP-USDT", "LONG", "BUY",
            ),
            "no_ledger_order_row",
        )
        self.assertEqual(
            adapter._classify_unmatched_toobit_ledger_rows(
                db, {"manual-order"}, "BTC-SWAP-USDT", "LONG", "BUY",
            ),
            "ledger_row_missing_protection_meta",
        )
        self.assertEqual(
            adapter._classify_unmatched_toobit_ledger_rows(
                db, {"unowned-order"}, "BTC-SWAP-USDT", "LONG", "BUY",
            ),
            "ledger_row_not_strategy_entry",
        )
        self.assertEqual(
            adapter._classify_unmatched_toobit_ledger_rows(
                db, {"missing-event-order"}, "BTC-SWAP-USDT", "LONG", "BUY",
            ),
            "ledger_row_missing_strategy_event",
        )
        self.assertEqual(
            adapter._classify_unmatched_toobit_ledger_rows(
                db, {"mismatch-order"}, "BTC-SWAP-USDT", "LONG", "BUY",
            ),
            "ledger_row_symbol_side_mismatch",
        )
        self.assertEqual(
            adapter._classify_unmatched_toobit_ledger_rows(
                db, {"no-execution-order"}, "BTC-SWAP-USDT", "LONG", "BUY",
            ),
            "ledger_row_no_execution",
        )
        db.close()


class ClosedHistoryPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_attribution_diagnostics_are_visible_in_runtime_logs(self):
        now_ms = int(time.time() * 1000)
        closed = {
            "id": "diagnostic-position", "symbol": "BTC-SWAP-USDT",
            "side": "LONG", "status": "CLOSED", "openTime": now_ms - 100_000,
            "closeTime": now_ms - 1_000, "openAvgPrice": "100",
            "closeAvgPrice": "101", "position": "1", "closeTotalQty": "1",
            "leverage": "2", "realizedPnL": "0.75",
            "realizedPnlWithoutFee": "1", "openFee": "0.1",
            "closeFee": "0.15", "unrealizedPnL": "0",
        }
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / "samer.db")
            output = StringIO()
            with patch.object(adapter, "_db_path", return_value=database):
                with redirect_stdout(output):
                    persisted = adapter._persist_report_history([closed], [], [])
        self.assertEqual(persisted, (True, None))
        diagnostic_line = output.getvalue()
        self.assertIn("TOOBIT_STRATEGY_ATTRIBUTION_DIAGNOSTICS", diagnostic_line)
        self.assertIn("history_rows=1", diagnostic_line)
        self.assertIn("matched=0", diagnostic_line)


    async def test_conflicting_trade_id_preserves_existing_fill(self):
        fill = {
            "id": "90001", "orderId": "500", "symbol": "BTC-SWAP-USDT",
            "time": str(int(time.time() * 1000) - 1000), "price": "100",
            "qty": "1", "commissionAsset": "USDT", "commission": "0.01",
            "makerRebate": "0", "type": "LIMIT", "isMaker": False,
            "side": "SELL_CLOSE", "realizedPnl": "1", "ticketId": "700",
        }
        changed = dict(fill, price="102")
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / "samer.db")
            with patch.object(adapter, "_db_path", return_value=database):
                first = adapter._persist_report_history([], [], [fill])
                second = adapter._persist_report_history([], [], [changed])
            with sqlite3.connect(database) as db:
                stored = db.execute(
                    "SELECT price FROM samer_user_trade_fill_history WHERE trade_id='90001'"
                ).fetchone()[0]
        self.assertEqual(first, (True, None))
        self.assertEqual(second, (False, "user_trade_id_conflict"))
        self.assertEqual(stored, "100")

    async def test_persisted_fill_endpoint_pages_by_exclusive_trade_id(self):
        now_ms = int(time.time() * 1000)
        fills = []
        for trade_id, side, pnl in (
            ("88003", "SELL_CLOSE", "0.6"),
            ("88002", "SELL_CLOSE", "1.2"),
            ("88001", "BUY_OPEN", "0"),
        ):
            fills.append({
                "id": trade_id, "orderId": "500", "symbol": "BTC-SWAP-USDT",
                "time": str(now_ms - (88003 - int(trade_id)) * 10_000),
                "price": "100", "qty": "1", "commissionAsset": "USDT",
                "commission": "0.01", "makerRebate": "0", "type": "LIMIT",
                "isMaker": False, "side": side, "realizedPnl": pnl,
                "ticketId": "700",
            })
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / "samer.db")
            with patch.object(adapter, "_db_path", return_value=database):
                self.assertEqual(adapter._persist_report_history([], [], fills), (True, None))
                with patch.object(adapter, "_authorize"):
                    first = await adapter.read_persisted_toobit_trade_fills(
                        limit=2, authorization="test"
                    )
                    second = await adapter.read_persisted_toobit_trade_fills(
                        limit=2, before_trade_id=first["next_before_trade_id"],
                        authorization="test"
                    )
        self.assertEqual([row["trade_id"] for row in first["trade_fills"]], ["88003", "88002"])
        self.assertTrue(first["has_more"])
        self.assertEqual(first["total_persisted_count"], 3)
        self.assertEqual([row["trade_id"] for row in second["trade_fills"]], ["88001"])
        self.assertFalse(second["has_more"])

    async def test_history_and_funding_are_durably_idempotent(self):
        now_ms = int(time.time() * 1000)
        closed = {
            "id": "position-closed", "symbol": "BTC-SWAP-USDT",
            "side": "LONG", "status": "CLOSED", "openTime": now_ms - 200_000,
            "closeTime": now_ms - 100_000, "openAvgPrice": "100",
            "closeAvgPrice": "101", "position": "2", "closeTotalQty": "2",
            "leverage": "3", "realizedPnL": "1.8",
            "realizedPnlWithoutFee": "2", "openFee": "0.1",
            "closeFee": "0.1", "unrealizedPnL": "0",
        }
        partial = {
            "id": "position-partial", "symbol": "ETH-SWAP-USDT",
            "side": "SHORT", "status": "PARTIAL_CLOSE", "openTime": now_ms - 200_000,
            "closeTime": now_ms - 40_000, "openAvgPrice": "2000",
            "closeAvgPrice": "1990", "position": "1", "closeTotalQty": "0.5",
            "leverage": "2", "realizedPnL": "0.4",
            "realizedPnlWithoutFee": "0.5", "openFee": "0.05",
            "closeFee": "0.05", "unrealizedPnL": "0.2",
        }
        funding = {
            "id": "99001", "symbol": "BTC-SWAP-USDT", "coin": "USDT",
            "flowType": "FUNDING_SETTLEMENT", "change": "-0.03",
            "created": str(now_ms - 50_000),
        }

        async def funding_for_symbol(client, *, target_symbol, **kwargs):
            return [funding] if target_symbol is None else []

        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / "samer.db")
            with (
                patch.object(adapter, "_authorize"),
                patch.object(adapter, "_credentials", return_value=("key", "secret")),
                patch.object(adapter, "_db_path", return_value=database),
                patch.object(adapter, "_fetch_history_positions_range",
                             new=AsyncMock(return_value=[closed, partial])),
                patch.object(adapter, "_positions",
                             new=AsyncMock(return_value=[SimpleNamespace(symbol="BTC-SWAP-USDT")])),
                patch.object(adapter, "ToobitV2OrderClient", _ReadOnlyFundingClient),
                patch.object(adapter, "_fetch_complete_funding_settlements",
                             new=AsyncMock(side_effect=funding_for_symbol)),
            ):
                first = await adapter.read_live_toobit_reports(
                    adapter.Response(), days=1, limit=500, authorization="test"
                )
                second = await adapter.read_live_toobit_reports(
                    adapter.Response(), days=1, limit=500, authorization="test"
                )

            self.assertEqual(first["returned_closed_positions"], 1)
            self.assertEqual(first["returned_partial_close_positions"], 1)
            self.assertEqual(first["funding_flow_count"], 1)
            self.assertTrue(first["funding_fetch_complete"])
            self.assertEqual(second["funding_flow_count"], 1)
            self.assertTrue(first["user_trade_fill_fetch_complete"])
            self.assertTrue(first["user_trade_fill_data_complete"])
            self.assertTrue(first["user_trade_fill_fee_data_complete"])
            self.assertEqual(first["user_trade_fill_count"], 3)
            self.assertEqual(first["user_trade_close_fill_count"], 2)
            self.assertEqual(first["user_trade_open_fill_count"], 1)
            self.assertEqual(first["user_trade_realized_pnl_usdt"], "1.8")
            self.assertEqual(first["user_trade_net_commission_usdt"], "0.06")
            self.assertEqual(
                [row["trade_id"] for row in first["user_trade_fills"]],
                ["88003", "88002", "88001"],
            )
            self.assertTrue(all(
                row["close_reason_status"] == "NOT_PROVIDED_BY_EXCHANGE"
                for row in first["user_trade_fills"] if row["side"] in {"BUY_CLOSE", "SELL_CLOSE"}
            ))

            with sqlite3.connect(database) as db:
                history_count = db.execute(
                    "SELECT COUNT(*) FROM samer_closed_trade_history"
                ).fetchone()[0]
                funding_count = db.execute(
                    "SELECT COUNT(*) FROM samer_funding_flow_ledger"
                ).fetchone()[0]
                funding_status = db.execute(
                    "SELECT attribution_status FROM samer_funding_flow_ledger "
                    "WHERE exchange_flow_id='99001'"
                ).fetchone()[0]
                fill_rows = db.execute(
                    "SELECT trade_id, side FROM samer_user_trade_fill_history ORDER BY CAST(trade_id AS INTEGER) DESC"
                ).fetchall()

            self.assertEqual(history_count, 2)
            self.assertEqual(funding_count, 1)
            self.assertEqual(funding_status, "SYMBOL_LEVEL_UNATTRIBUTED")
            self.assertEqual(fill_rows, [
                ("88003", "SELL_CLOSE"), ("88002", "SELL_CLOSE"), ("88001", "BUY_OPEN")
            ])


    async def test_unique_samer_live_order_is_linked_to_realized_toobit_outcome(self):
        import datetime
        from app.strategy_learning_journal import record_strategy_signal, strategy_performance_summary

        now_ms = int(time.time() * 1000)
        open_ms = now_ms - 100_000
        snapshot = datetime.datetime.fromtimestamp(
            (open_ms - 20_000) / 1000, tz=datetime.timezone.utc
        ).isoformat()
        closed = {
            "id": "position-live-linked", "symbol": "BTC-SWAP-USDT",
            "side": "LONG", "status": "CLOSED", "openTime": str(open_ms),
            "closeTime": str(now_ms - 1_000), "openAvgPrice": "100",
            "closeAvgPrice": "102", "position": "1", "closeTotalQty": "1",
            "leverage": "2", "realizedPnL": "1.75",
            "realizedPnlWithoutFee": "2", "openFee": "0.1",
            "closeFee": "0.15", "unrealizedPnL": "0",
        }
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / "samer.db")
            record_strategy_signal(
                event_id="live-event-1", symbol="BTC-SWAP-USDT", side="LONG",
                strategy_id="TREND_FOLLOWING", strategy_version="v1",
                regime="TRENDING", setup_score=0.8, path=database,
            )
            adapter._save_meta(
                database, "client-order-1", "LONG", "95", "MARK_PRICE",
                "SELL", "110", "MARK_PRICE",
                pre_entry_position_contracts="0",
                pre_entry_opposite_position_contracts="0",
                pre_entry_snapshot_at=snapshot,
                initial_net_risk_estimate_usdt="5",
                initial_order_quantity="1",
                symbol="BTC-SWAP-USDT", strategy_event_id="live-event-1",
                strategy_id="TREND_FOLLOWING", strategy_version="v1",
                market_regime="TRENDING", setup_score="0.8",
            )
            adapter._mark_strategy_entry_submitted(database, "client-order-1")
            order_ledger = SQLiteOrderLedger(database)
            order_ledger.register_submission(PreparedOrder(
                symbol="BTC-SWAP-USDT", side="BUY", order_type="MARKET",
                quantity="1", price=None, client_order_id="client-order-1",
            ))
            order_ledger.acknowledge("client-order-1", "exchange-order-1")
            order_ledger.apply_exchange_update(
                "client-order-1", status="FILLED", executed_quantity="1",
            )
            open_fill = {
                "id": "fill-entry-1", "orderId": "exchange-order-1",
                "symbol": "BTC-SWAP-USDT", "time": str(open_ms),
                "side": "BUY_OPEN",
            }
            with patch.object(adapter, "_db_path", return_value=database):
                persisted = adapter._persist_report_history([closed], [], [open_fill])
            summary = strategy_performance_summary(path=database)
            with sqlite3.connect(database) as db:
                attribution = db.execute(
                    "SELECT client_order_id,strategy_event_id,attribution_status,realized_pnl_usdt "
                    "FROM samer_strategy_live_attribution WHERE exchange_position_id=?",
                    ("position-live-linked",),
                ).fetchone()
        self.assertEqual(persisted, (True, None))
        self.assertEqual(attribution, ("client-order-1", "live-event-1", "CLOSED", "1.75"))
        self.assertEqual(summary["groups"][0]["closed_trades"], 1)
        self.assertEqual(summary["groups"][0]["realized_pnl_after_fees_ex_funding"], 1.75)


    async def test_archived_entry_fill_is_reused_when_position_closes_in_a_later_sync_window(self):
        import datetime
        from app.strategy_learning_journal import record_strategy_signal, strategy_performance_summary

        now_ms = int(time.time() * 1000)
        open_ms = now_ms - 2 * 24 * 60 * 60 * 1000
        close_ms = now_ms - 1_000
        snapshot = datetime.datetime.fromtimestamp(
            (open_ms - 20_000) / 1000, tz=datetime.timezone.utc
        ).isoformat()
        closed = {
            "id": "position-closed-later", "symbol": "BTC-SWAP-USDT",
            "side": "LONG", "status": "CLOSED", "openTime": str(open_ms),
            "closeTime": str(close_ms), "openAvgPrice": "100",
            "closeAvgPrice": "102", "position": "1", "closeTotalQty": "1",
            "leverage": "2", "realizedPnL": "1.75",
            "realizedPnlWithoutFee": "2", "openFee": "0.1",
            "closeFee": "0.15", "unrealizedPnL": "0",
        }
        entry_fill = {
            "id": "archived-entry-fill", "orderId": "exchange-order-archived",
            "symbol": "BTC-SWAP-USDT", "time": str(open_ms),
            "price": "100", "qty": "1", "commissionAsset": "USDT",
            "commission": "0.05", "makerRebate": "0", "type": "MARKET",
            "isMaker": False, "side": "BUY_OPEN", "realizedPnl": "0",
            "ticketId": "archived-entry-ticket",
        }
        exit_fill = {
            "id": "current-exit-fill", "orderId": "exchange-exit-order",
            "symbol": "BTC-SWAP-USDT", "time": str(close_ms),
            "price": "102", "qty": "1", "commissionAsset": "USDT",
            "commission": "0.05", "makerRebate": "0", "type": "MARKET",
            "isMaker": False, "side": "SELL_CLOSE", "realizedPnl": "1.75",
            "ticketId": "current-exit-ticket",
        }
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / "samer.db")
            record_strategy_signal(
                event_id="archived-entry-event", symbol="BTC-SWAP-USDT",
                side="LONG", strategy_id="TREND_FOLLOWING",
                strategy_version="v1", regime="TRENDING",
                setup_score=0.8, path=database,
            )
            adapter._save_meta(
                database, "client-order-archived", "LONG", "95", "MARK_PRICE",
                "SELL", "110", "MARK_PRICE",
                pre_entry_position_contracts="0",
                pre_entry_opposite_position_contracts="0",
                pre_entry_snapshot_at=snapshot,
                initial_net_risk_estimate_usdt="5",
                initial_order_quantity="1",
                symbol="BTC-SWAP-USDT", strategy_event_id="archived-entry-event",
                strategy_id="TREND_FOLLOWING", strategy_version="v1",
                market_regime="TRENDING", setup_score="0.8",
            )
            adapter._mark_strategy_entry_submitted(database, "client-order-archived")
            order_ledger = SQLiteOrderLedger(database)
            order_ledger.register_submission(PreparedOrder(
                symbol="BTC-SWAP-USDT", side="BUY", order_type="MARKET",
                quantity="1", price=None, client_order_id="client-order-archived",
            ))
            order_ledger.acknowledge("client-order-archived", "exchange-order-archived")
            order_ledger.apply_exchange_update(
                "client-order-archived", status="FILLED", executed_quantity="1",
            )
            with patch.object(adapter, "_db_path", return_value=database):
                first = adapter._persist_report_history([], [], [entry_fill])
                second = adapter._persist_report_history([closed], [], [exit_fill])
            summary = strategy_performance_summary(path=database)
            with sqlite3.connect(database) as db:
                attribution = db.execute(
                    "SELECT client_order_id,strategy_event_id,attribution_status,realized_pnl_usdt "
                    "FROM samer_strategy_live_attribution WHERE exchange_position_id=?",
                    ("position-closed-later",),
                ).fetchone()
        self.assertEqual(first, (True, None))
        self.assertEqual(second, (True, None))
        self.assertEqual(attribution, (
            "client-order-archived", "archived-entry-event", "CLOSED", "1.75",
        ))
        self.assertEqual(summary["groups"][0]["closed_trades"], 1)
        self.assertEqual(summary["groups"][0]["realized_pnl_after_fees_ex_funding"], 1.75)


    async def test_same_symbol_side_and_time_without_exact_order_id_is_not_attributed(self):
        import datetime
        from app.strategy_learning_journal import record_strategy_signal

        now_ms = int(time.time() * 1000)
        open_ms = now_ms - 100_000
        snapshot = datetime.datetime.fromtimestamp(
            (open_ms - 20_000) / 1000, tz=datetime.timezone.utc
        ).isoformat()
        closed = {
            "id": "position-manual-lookalike", "symbol": "BTC-SWAP-USDT",
            "side": "LONG", "status": "CLOSED", "openTime": str(open_ms),
            "closeTime": str(now_ms - 1_000), "realizedPnL": "1.75",
            "realizedPnlWithoutFee": "2", "openFee": "0.1",
            "closeFee": "0.15", "unrealizedPnL": "0",
        }
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / "samer.db")
            record_strategy_signal(
                event_id="manual-lookalike-event", symbol="BTC-SWAP-USDT",
                side="LONG", strategy_id="TREND_FOLLOWING",
                strategy_version="v1", regime="TRENDING",
                setup_score=0.8, path=database,
            )
            adapter._save_meta(
                database, "client-order-manual-lookalike", "LONG", "95", "MARK_PRICE",
                "SELL", "110", "MARK_PRICE",
                pre_entry_position_contracts="0",
                pre_entry_opposite_position_contracts="0",
                pre_entry_snapshot_at=snapshot,
                initial_net_risk_estimate_usdt="5",
                initial_order_quantity="1",
                symbol="BTC-SWAP-USDT",
                strategy_event_id="manual-lookalike-event",
                strategy_id="TREND_FOLLOWING", strategy_version="v1",
                market_regime="TRENDING", setup_score="0.8",
            )
            adapter._mark_strategy_entry_submitted(database, "client-order-manual-lookalike")
            order_ledger = SQLiteOrderLedger(database)
            order_ledger.register_submission(PreparedOrder(
                symbol="BTC-SWAP-USDT", side="BUY", order_type="MARKET",
                quantity="1", price=None, client_order_id="client-order-manual-lookalike",
            ))
            order_ledger.acknowledge("client-order-manual-lookalike", "samer-exchange-order")
            order_ledger.apply_exchange_update(
                "client-order-manual-lookalike", status="FILLED",
                executed_quantity="1",
            )
            manual_fill = {
                "id": "fill-manual-lookalike", "orderId": "different-manual-order",
                "symbol": "BTC-SWAP-USDT", "time": str(open_ms),
                "side": "BUY_OPEN",
            }
            with patch.object(adapter, "_db_path", return_value=database):
                persisted = adapter._persist_report_history([closed], [], [manual_fill])
            with sqlite3.connect(database) as db:
                attribution_count = db.execute(
                    "SELECT COUNT(*) FROM samer_strategy_live_attribution"
                ).fetchone()[0]
        self.assertEqual(persisted, (True, None))
        self.assertEqual(attribution_count, 0)



    async def test_unmatched_toobit_fills_are_split_by_ledger_presence(self):
        now_ms = int(time.time() * 1000)
        btc_open_ms = now_ms - 100_000
        eth_open_ms = now_ms - 120_000
        closed = [
            {
                "id": "position-no-ledger-row", "symbol": "BTC-SWAP-USDT",
                "side": "LONG", "status": "CLOSED", "openTime": str(btc_open_ms),
                "closeTime": str(now_ms - 1_000), "realizedPnL": "1.0",
                "realizedPnlWithoutFee": "1.1", "openFee": "0.05",
                "closeFee": "0.05", "unrealizedPnL": "0",
            },
            {
                "id": "position-unowned-ledger-row", "symbol": "ETH-SWAP-USDT",
                "side": "LONG", "status": "CLOSED", "openTime": str(eth_open_ms),
                "closeTime": str(now_ms - 1_000), "realizedPnL": "1.0",
                "realizedPnlWithoutFee": "1.1", "openFee": "0.05",
                "closeFee": "0.05", "unrealizedPnL": "0",
            },
        ]
        fills = [
            {
                "id": "fill-no-ledger-row", "orderId": "missing-exchange-order",
                "symbol": "BTC-SWAP-USDT", "time": str(btc_open_ms), "side": "BUY_OPEN",
            },
            {
                "id": "fill-unowned-ledger-row", "orderId": "unowned-exchange-order",
                "symbol": "ETH-SWAP-USDT", "time": str(eth_open_ms), "side": "BUY_OPEN",
            },
        ]
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / "samer.db")
            snapshot = "2026-01-01T00:00:00+00:00"
            adapter._save_meta(
                database, "metadata-seed", "LONG", "95", "MARK_PRICE",
                "SELL", "110", "MARK_PRICE",
                pre_entry_position_contracts="0",
                pre_entry_opposite_position_contracts="0",
                pre_entry_snapshot_at=snapshot,
                initial_net_risk_estimate_usdt="5",
                initial_order_quantity="1",
                symbol="ETH-SWAP-USDT",
            )
            order_ledger = SQLiteOrderLedger(database)
            order_ledger.register_submission(PreparedOrder(
                symbol="ETH-SWAP-USDT", side="BUY", order_type="MARKET",
                quantity="1", price=None, client_order_id="unowned-client-order",
            ))
            order_ledger.acknowledge("unowned-client-order", "unowned-exchange-order")
            order_ledger.apply_exchange_update(
                "unowned-client-order", status="FILLED", executed_quantity="1",
            )
            output = StringIO()
            with patch.object(adapter, "_db_path", return_value=database):
                with redirect_stdout(output):
                    persisted = adapter._persist_report_history(closed, [], fills)

        self.assertEqual(persisted, (True, None))
        diagnostic = output.getvalue()
        self.assertIn("no_ledger_match=2", diagnostic)
        self.assertIn("no_ledger_order_row=1", diagnostic)
        self.assertIn("ledger_order_row_present_but_unmatched=1", diagnostic)

    async def test_legacy_time_matched_attribution_is_quarantined_once(self):
        from app.strategy_learning_journal import (
            record_strategy_signal, record_strategy_outcome, strategy_performance_summary,
        )

        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / "samer.db")
            record_strategy_signal(
                event_id="legacy-event", symbol="BTC-SWAP-USDT", side="LONG",
                strategy_id="TREND_FOLLOWING", strategy_version="v1",
                regime="TRENDING", setup_score=0.8, path=database,
            )
            record_strategy_outcome(event_id="legacy-event", net_pnl=1.75, path=database)
            adapter._meta_db(database)
            with sqlite3.connect(database) as db:
                db.execute(
                    """INSERT INTO samer_strategy_live_attribution
                    (exchange_position_id,client_order_id,strategy_event_id,attribution_status,
                     realized_pnl_usdt,matched_at,updated_at)
                    VALUES(?,?,?,?,?,?,?)""",
                    ("legacy-position", "legacy-client-order", "legacy-event", "CLOSED",
                     "1.75", "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
                )
            with patch.object(adapter, "_db_path", return_value=database):
                first = adapter._persist_report_history([], [], [])
                second = adapter._persist_report_history([], [], [])
            summary = strategy_performance_summary(path=database)
            with sqlite3.connect(database) as db:
                attribution = db.execute(
                    "SELECT attribution_status FROM samer_strategy_live_attribution WHERE exchange_position_id=?",
                    ("legacy-position",),
                ).fetchone()[0]
                journal = db.execute(
                    "SELECT event_type,outcome_status,outcome_net_pnl FROM samer_strategy_journal WHERE event_id=?",
                    ("legacy-event",),
                ).fetchone()
                migrations = db.execute(
                    "SELECT COUNT(*) FROM samer_strategy_attribution_migrations WHERE version=?",
                    ("exact_toobit_entry_order_id_v1",),
                ).fetchone()[0]
        self.assertEqual(first, (True, None))
        self.assertEqual(second, (True, None))
        self.assertEqual(attribution, "LEGACY_UNVERIFIED")
        self.assertEqual(journal, ("LEGACY_UNVERIFIED", "LEGACY_UNVERIFIED", 1.75))
        self.assertEqual(summary["groups"], [])
        self.assertEqual(summary["legacy_unverified_outcomes"], 1)
        self.assertEqual(migrations, 1)



    async def test_archived_lifecycle_fills_expand_exit_order_history_window(self):
        now_ms = int(time.time() * 1000)
        open_ms = now_ms - 2 * 24 * 60 * 60 * 1000
        close_ms = now_ms - 1_000
        entry_fill = {
            "id": "archived-entry-for-order-history",
            "orderId": "archived-entry-order",
            "symbol": "BTC-SWAP-USDT", "time": str(open_ms),
            "side": "BUY_OPEN",
        }
        exit_fill = {
            "id": "current-exit-for-order-history",
            "orderId": "current-exit-order",
            "symbol": "BTC-SWAP-USDT", "time": str(close_ms),
            "side": "SELL_CLOSE",
        }
        closed = {
            "id": "position-exit-order-history",
            "symbol": "BTC-SWAP-USDT", "side": "LONG",
            "status": "CLOSED", "openTime": str(open_ms),
            "closeTime": str(close_ms),
        }
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / "samer.db")
            with patch.object(adapter, "_db_path", return_value=database):
                saved = adapter._persist_report_history([], [], [entry_fill])
            with sqlite3.connect(database) as db:
                lifecycle_fills = adapter._load_persisted_attribution_trade_fills(
                    db, [closed], [exit_fill], now_ms + 5_000,
                )
            windows = adapter._strategy_history_order_fill_windows(
                lifecycle_fills, {"BTC-SWAP-USDT"},
            )
        self.assertEqual(saved, (True, None))
        self.assertEqual(
            {str(fill["id"]) for fill in lifecycle_fills},
            {"archived-entry-for-order-history", "current-exit-for-order-history"},
        )
        self.assertEqual(windows["BTC-SWAP-USDT"], [open_ms, close_ms])


if __name__ == "__main__":
    unittest.main()
