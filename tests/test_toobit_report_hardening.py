import asyncio
import sqlite3
import tempfile
import time
import unittest
import httpx
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import app.toobit_live_adapter as adapter

DAY_MS = 24 * 60 * 60 * 1000


def _position_row(**overrides):
    now_ms = int(time.time() * 1000)
    row = {
        "id": "p-1", "symbol": "BTC-SWAP-USDT", "side": "LONG", "status": "CLOSED",
        "openTime": now_ms - 3_600_000, "closeTime": now_ms - 60_000,
        "realizedPnL": "1.8", "realizedPnlWithoutFee": "2",
        "openFee": "0.1", "closeFee": "0.1",
    }
    row.update(overrides)
    return row


def _flow(flow_id="7", change="-0.03", created=None):
    return {
        "id": flow_id, "symbol": "BTC-SWAP-USDT", "coin": "USDT",
        "flowType": "FUNDING_SETTLEMENT", "change": change,
        "created": str(created or int(time.time() * 1000) - 120_000),
    }


class _Client:
    def __init__(self, *args, **kwargs):
        pass

    async def aclose(self):
        return None

    async def get_user_trades(self, **kwargs):
        return {"code": 200, "data": []}

    async def list_history_algo_orders_v2_all(self, **kwargs):
        return {"code": 200, "data": []}


class _ReportCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = str(Path(directory.name) / "samer.db")

    async def report(self, rows, *, days=1, positions=(), fetch=None):
        with (
            patch.object(adapter, "_authorize"),
            patch.object(adapter, "_credentials", return_value=("key", "secret")),
            patch.object(adapter, "_db_path", return_value=self.database),
            patch.object(adapter, "_fetch_history_positions_range", new=AsyncMock(return_value=rows)),
            patch.object(adapter, "_positions", new=AsyncMock(return_value=list(positions))),
            patch.object(adapter, "ToobitV2OrderClient", _Client),
            patch.object(adapter, "_fetch_complete_funding_settlements",
                         new=fetch or AsyncMock(return_value=[])),
        ):
            return await adapter.read_live_toobit_reports(
                adapter.Response(), days=days, limit=500, authorization="test"
            )

    def stored(self, query):
        with sqlite3.connect(self.database) as db:
            return db.execute(query).fetchone()


class HistoryPositionFetchRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_history_positions_retries_503_with_fresh_signature(self):
        calls = []

        def handler(request):
            calls.append(request)
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, "/api/v1/futures/historyPositions")
            query = request.url.query.decode("ascii")
            self.assertIn("timestamp=", query)
            self.assertIn("signature=", query)
            if len(calls) == 1:
                return httpx.Response(503, json={"code": "TEMP", "msg": "unavailable"})
            return httpx.Response(200, json=[])

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="https://api.toobit.com"
        ) as http:
            rows = await adapter._fetch_history_positions_range(
                http, key="key", secret="secret", start_ms=1000, end_ms=2000, limit=2,
            )
        self.assertEqual(rows, [])
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0].url.query, calls[1].url.query)

    async def test_history_positions_does_not_retry_authentication_failure(self):
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(401, json={"code": "AUTH", "msg": "unauthorized"})

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="https://api.toobit.com"
        ) as http:
            with self.assertRaises(httpx.HTTPStatusError):
                await adapter._fetch_history_positions_range(
                    http, key="key", secret="secret", start_ms=1000, end_ms=2000, limit=2,
                )
        self.assertEqual(len(calls), 1)


    async def test_history_positions_retries_rate_limit_with_retry_after(self):
        calls = []

        def handler(request):
            calls.append(request)
            if len(calls) == 1:
                return httpx.Response(429, headers={"Retry-After": "0.15"}, json={"code": "RATE_LIMIT"})
            return httpx.Response(200, json=[])

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="https://api.toobit.com"
        ) as http:
            rows = await adapter._fetch_history_positions_range(
                http, key="key", secret="secret", start_ms=1000, end_ms=2000, limit=2,
            )
        self.assertEqual(rows, [])
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0].url.query, calls[1].url.query)


class VerifiedCloseReasonTests(unittest.TestCase):
    def setUp(self):
        self.row = _position_row(
            openTime=1700000000000,
            closeTime=1700000005000,
            status="CLOSED",
        )
        self.fill = {
            "symbol": "BTC-SWAP-USDT", "side": "SELL_CLOSE",
            "orderId": "sl-1", "time": "1700000004000",
        }

    def classify(self, fills=None, **kwargs):
        options = {
            "stop_loss_order_ids": set(),
            "take_profit_order_ids": set(),
            "staged_profit_order_ids": set(),
            "end_ms": 1700000010000,
        }
        options.update(kwargs)
        return adapter._verified_close_reason_from_fills(
            self.row, [self.fill] if fills is None else fills, **options,
        )

    def test_exact_stop_loss_order_id_classifies_stop_loss(self):
        self.assertEqual(self.classify(stop_loss_order_ids={"sl-1"}), "STOP_LOSS")

    def test_exact_take_profit_order_id_classifies_take_profit(self):
        self.assertEqual(self.classify(take_profit_order_ids={"sl-1"}), "TAKE_PROFIT")

    def test_exact_staged_order_id_classifies_staged_profit(self):
        self.assertEqual(self.classify(staged_profit_order_ids={"sl-1"}), "STAGED_PROFIT_TAKE")

    def test_unknown_or_ambiguous_exit_order_remains_unclassified(self):
        self.assertIsNone(self.classify())
        self.assertIsNone(self.classify(
            stop_loss_order_ids={"sl-1"}, take_profit_order_ids={"sl-1"},
        ))

    def test_close_reason_evidence_distinguishes_missing_exit_fill_and_protection_ids(self):
        self.assertEqual(adapter._close_reason_evidence_bucket(
            self.row, [], stop_loss_order_ids=set(), take_profit_order_ids=set(),
            staged_profit_order_ids=set(), end_ms=1700000010000,
        ), "no_exit_fill")
        self.assertEqual(adapter._close_reason_evidence_bucket(
            self.row, [self.fill], stop_loss_order_ids=set(), take_profit_order_ids=set(),
            staged_profit_order_ids=set(), end_ms=1700000010000,
        ), "protection_ids_missing")
        self.assertEqual(adapter._close_reason_evidence_bucket(
            self.row, [self.fill], stop_loss_order_ids={"different"}, take_profit_order_ids=set(),
            staged_profit_order_ids=set(), end_ms=1700000010000,
        ), "exit_fill_unmapped")
        self.assertEqual(adapter._close_reason_evidence_bucket(
            self.row, [self.fill], stop_loss_order_ids={"sl-1"}, take_profit_order_ids=set(),
            staged_profit_order_ids=set(), end_ms=1700000010000,
        ), "exact_match")

    def test_exact_samer_market_exit_order_id_classifies_managed_exit(self):
        self.assertEqual(
            self.classify(strategy_exit_order_types={"sl-1": "MARKET"}),
            "SAMER_MARKET_EXIT",
        )
        self.assertEqual(adapter._close_reason_evidence_bucket(
            self.row, [self.fill], stop_loss_order_ids=set(), take_profit_order_ids=set(),
            staged_profit_order_ids=set(), strategy_exit_order_types={"sl-1": "MARKET"},
            end_ms=1700000010000,
        ), "exit_fill_samer_ledger_mapped")

    def test_exact_samer_limit_exit_order_id_classifies_managed_exit(self):
        self.assertEqual(
            self.classify(strategy_exit_order_types={"sl-1": "LIMIT"}),
            "SAMER_LIMIT_EXIT",
        )

    def test_samer_exit_order_lookup_requires_exact_exchange_id_symbol_side_and_fill(self):
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / "ledger.db")
            with sqlite3.connect(database) as db:
                db.execute("""CREATE TABLE samer_order_ledger (
                    exchange_order_id TEXT, symbol TEXT, side TEXT,
                    order_type TEXT, executed_quantity TEXT
                )""")
                db.execute("INSERT INTO samer_order_ledger VALUES ('sl-1','BTC-SWAP-USDT','SELL','MARKET','1')")
                db.execute("INSERT INTO samer_order_ledger VALUES ('wrong-side','BTC-SWAP-USDT','BUY','MARKET','1')")
                db.execute("INSERT INTO samer_order_ledger VALUES ('wrong-symbol','ETH-SWAP-USDT','SELL','MARKET','1')")
                db.execute("INSERT INTO samer_order_ledger VALUES ('zero-fill','BTC-SWAP-USDT','SELL','MARKET','0')")
                db.commit()
                matched = adapter._verified_samer_exit_order_types(
                    db, self.row, [self.fill], 1700000010000,
                )
                self.assertEqual(matched, {"sl-1": "MARKET"})

    def test_liquidation_and_adl_fill_types_are_classified_exactly(self):
        liquidation = dict(self.fill, type="LIQUI_IOC_ORDER")
        adl = dict(self.fill, type="LIQUI_ADL_ORDER")
        self.assertEqual(self.classify(fills=[liquidation]), "LIQUIDATION")
        self.assertEqual(self.classify(fills=[adl]), "AUTO_DELEVERAGING")
        self.assertEqual(adapter._close_reason_evidence_bucket(
            self.row,[liquidation],stop_loss_order_ids=set(),take_profit_order_ids=set(),
            staged_profit_order_ids=set(),end_ms=1700000010000,
        ), "liquidation_fill")
        self.assertEqual(adapter._close_reason_evidence_bucket(
            self.row,[adl],stop_loss_order_ids=set(),take_profit_order_ids=set(),
            staged_profit_order_ids=set(),end_ms=1700000010000,
        ), "adl_fill")

    def test_regular_close_without_samer_ledger_link_is_not_called_manual(self):
        regular = dict(self.fill, type="MARKET")
        self.assertEqual(
            self.classify(fills=[regular]),
            "REGULAR_CLOSE_UNLINKED_TO_SAMER_LEDGER",
        )
        self.assertEqual(adapter._close_reason_evidence_bucket(
            self.row,[regular],stop_loss_order_ids=set(),take_profit_order_ids=set(),
            staged_profit_order_ids=set(),end_ms=1700000010000,
        ), "regular_close_unlinked_to_samer_ledger")

    def test_mixed_liquidation_and_regular_exit_evidence_is_ambiguous(self):
        liquidation = dict(self.fill, orderId="liq-1", type="LIQUI_IOC_ORDER")
        regular = dict(self.fill, orderId="market-2", type="MARKET")
        self.assertIsNone(self.classify(fills=[liquidation, regular]))
        self.assertEqual(adapter._close_reason_evidence_bucket(
            self.row,[liquidation,regular],stop_loss_order_ids=set(),
            take_profit_order_ids=set(),staged_profit_order_ids=set(),
            end_ms=1700000010000,
        ), "ambiguous")

    def test_liquidation_and_adl_fill_types_are_classified_exactly(self):
        liquidation = dict(self.fill, type="LIQUI_IOC_ORDER")
        adl = dict(self.fill, type="LIQUI_ADL_ORDER")
        self.assertEqual(self.classify(fills=[liquidation]), "LIQUIDATION")
        self.assertEqual(self.classify(fills=[adl]), "AUTO_DELEVERAGING")
        self.assertEqual(adapter._close_reason_evidence_bucket(
            self.row,[liquidation],stop_loss_order_ids=set(),take_profit_order_ids=set(),
            staged_profit_order_ids=set(),end_ms=1700000010000,
        ), "liquidation_fill")
        self.assertEqual(adapter._close_reason_evidence_bucket(
            self.row,[adl],stop_loss_order_ids=set(),take_profit_order_ids=set(),
            staged_profit_order_ids=set(),end_ms=1700000010000,
        ), "adl_fill")

    def test_regular_close_without_samer_ledger_link_is_not_called_manual(self):
        regular = dict(self.fill, type="MARKET")
        self.assertEqual(
            self.classify(fills=[regular]),
            "REGULAR_CLOSE_UNLINKED_TO_SAMER_LEDGER",
        )
        self.assertEqual(adapter._close_reason_evidence_bucket(
            self.row,[regular],stop_loss_order_ids=set(),take_profit_order_ids=set(),
            staged_profit_order_ids=set(),end_ms=1700000010000,
        ), "regular_close_unlinked_to_samer_ledger")

    def test_mixed_liquidation_and_regular_exit_evidence_is_ambiguous(self):
        liquidation = dict(self.fill, orderId="liq-1", type="LIQUI_IOC_ORDER")
        regular = dict(self.fill, orderId="market-2", type="MARKET")
        self.assertIsNone(self.classify(fills=[liquidation, regular]))
        self.assertEqual(adapter._close_reason_evidence_bucket(
            self.row,[liquidation,regular],stop_loss_order_ids=set(),
            take_profit_order_ids=set(),staged_profit_order_ids=set(),
            end_ms=1700000010000,
        ), "ambiguous")

    def test_partial_wrong_side_or_out_of_window_fill_remains_unclassified(self):
        self.row["status"] = "PARTIAL_CLOSE"
        self.assertIsNone(self.classify(stop_loss_order_ids={"sl-1"}))
        self.row["status"] = "CLOSED"
        wrong_side = dict(self.fill, side="BUY_CLOSE")
        self.assertIsNone(self.classify(fills=[wrong_side], stop_loss_order_ids={"sl-1"}))
        late_fill = dict(self.fill, time="1700000010001")
        self.assertIsNone(self.classify(fills=[late_fill], stop_loss_order_ids={"sl-1"}))


class HistoryWindowValidationTests(unittest.TestCase):
    def test_supported_89_day_window_is_accepted(self):
        adapter._validate_history_report_query(89, 500)

    def test_unsupported_88_day_window_is_rejected(self):
        with self.assertRaises(adapter.HTTPException) as raised:
            adapter._validate_history_report_query(88, 500)
        self.assertEqual(raised.exception.status_code, 422)


class FundingCompletenessTests(_ReportCase):
    def test_history_fetch_budgets_remain_bounded_for_89_day_sync(self):
        self.assertEqual(adapter.FUNDING_MAX_FETCH_OPERATIONS, 300)
        self.assertEqual(adapter.USER_TRADES_MAX_FETCH_OPERATIONS, 300)
        self.assertEqual(adapter.FUNDING_FETCH_DEADLINE_SECONDS, 90.0)
        self.assertEqual(adapter.USER_TRADES_FETCH_DEADLINE_SECONDS, 90.0)


    async def test_start_older_than_90_days_is_incomplete_not_zero(self):
        fetch = AsyncMock(return_value=[])
        old = _position_row(openTime=int(time.time() * 1000) - 120 * DAY_MS)
        result = await self.report([old], days=0, fetch=fetch)
        self.assertFalse(result["funding_fetch_complete"])
        self.assertIn("funding_history_exceeds_90_days", result["funding_fetch_errors"])
        self.assertIsNone(result["funding_net_cashflow_usdt"])
        self.assertFalse(result["funding_covers_full_lifecycle"])
        self.assertEqual(
            result["funding_window_end_ms"] - result["funding_window_start_ms"],
            90 * DAY_MS - 60_000,
        )
        spans = [
            (call.kwargs["start_time_ms"], call.kwargs["end_time_ms"])
            for call in fetch.await_args_list
        ]
        self.assertEqual(len(spans), 2)
        self.assertLess(spans[1][0], spans[0][1])
        self.assertEqual(spans[1][1], result["funding_window_end_ms"])
        self.assertTrue(all(end - start <= 90 * DAY_MS for start, end in spans))

    async def test_all_history_open_position_without_start_is_incomplete(self):
        position = SimpleNamespace(symbol="ETH-SWAP-USDT", side="SHORT")
        result = await self.report([_position_row()], days=0, positions=[position])
        self.assertFalse(result["funding_fetch_complete"])
        self.assertIn("funding_start_time_unavailable", result["funding_fetch_errors"])

    async def test_lifecycle_coverage_is_true_only_when_every_open_time_is_inside(self):
        self.assertTrue((await self.report([_position_row()]))["funding_covers_full_lifecycle"])
        early = _position_row(openTime=int(time.time() * 1000) - 2 * DAY_MS)
        result = await self.report([early])
        self.assertTrue(result["funding_fetch_complete"])
        self.assertFalse(result["funding_covers_full_lifecycle"])

    async def test_overlap_duplicates_are_counted_once(self):
        fetch = AsyncMock(return_value=[_flow()])
        result = await self.report([_position_row()], days=90, fetch=fetch)
        self.assertEqual(fetch.await_count, 2)
        self.assertEqual(result["funding_flow_count"], 1)
        self.assertIsNone(result["funding_net_cashflow_usdt"])
        self.assertEqual(result["funding_observed_partial_net_cashflow_usdt"], "-0.03")
        self.assertFalse(result["funding_fetch_complete"])

    async def test_conflicting_duplicate_is_rejected(self):
        first = _flow()
        fetch = AsyncMock(side_effect=[[first], [dict(first, change="-9")]])
        result = await self.report([_position_row()], days=90, fetch=fetch)
        self.assertFalse(result["funding_fetch_complete"])
        self.assertEqual(result["funding_flow_count"], 0)
        self.assertIn("conflicting_duplicate_funding_flow:7", result["funding_fetch_errors"])

    async def test_account_wide_funding_fetch_keeps_exact_usdt_contract_flows(self):
        now_ms = int(time.time() * 1000)

        class AccountWide:
            calls = 0

            async def get_futures_balance_flow(self, **kwargs):
                self.calls += 1
                self.assert_no_symbol = "symbol" not in kwargs
                return {"data": [
                    {"id": "13", "coin": "USDT", "flowType": "USER_ACCOUNT_TRANSFER", "change": "2", "created": str(now_ms - 10_000)},
                    dict(_flow("12", created=now_ms - 30_000), symbol="ETH-SWAP-USDT", symbolId="ETH-SWAP-USDT"),
                    _flow("11", created=now_ms - 60_000),
                ]}

        client = AccountWide()
        with patch.object(adapter, "FUNDING_FETCH_DEADLINE_SECONDS", 5):
            rows, errors, observed = await adapter._collect_funding_flows(
                client, symbols=["BTC-SWAP-USDT", "ETH-SWAP-USDT"],
                start_ms=now_ms - DAY_MS, end_ms=now_ms,
            )
        self.assertEqual(client.calls, 1)
        self.assertTrue(client.assert_no_symbol)
        self.assertEqual(errors, [])
        self.assertTrue(observed)
        self.assertEqual({row["id"] for row in rows}, {"11", "12"})

    async def test_accountwide_symbol_conflict_preserves_funding_total_as_unattributed(self):
        now_ms = int(time.time() * 1000)

        class AccountWide:
            async def get_futures_balance_flow(self, **kwargs):
                return {"data": [
                    {
                        "id": "12", "symbol": "ID-SWAP-USDT",
                        "symbolId": "ID2-SWAP-USDT", "coin": "USDT",
                        "flowType": "FUNDING_SETTLEMENT", "change": "-0.02",
                        "created": str(now_ms - 30_000),
                    },
                    _flow("11", created=now_ms - 60_000),
                ]}

        rows, errors, observed = await adapter._collect_funding_flows(
            AccountWide(), symbols=["BTC-SWAP-USDT"],
            start_ms=now_ms - DAY_MS, end_ms=now_ms,
        )
        self.assertTrue(observed)
        self.assertEqual(errors, [])
        self.assertEqual({row["id"] for row in rows}, {"11", "12"})
        unresolved = next(row for row in rows if row["id"] == "12")
        self.assertEqual(unresolved["symbol_identity_status"], "UNRESOLVED_CONFLICT")
        self.assertEqual(unresolved["change"], "-0.02")

    async def test_symbol_conflict_still_fails_symbol_specific_funding_lookup(self):
        now_ms = int(time.time() * 1000)

        class AccountWide:
            async def get_futures_balance_flow(self, **kwargs):
                return {"data": [
                    {
                        "id": "12", "symbol": "ID-SWAP-USDT",
                        "symbolId": "ID2-SWAP-USDT", "coin": "USDT",
                        "flowType": "FUNDING_SETTLEMENT", "change": "-0.02",
                        "created": str(now_ms - 30_000),
                    }
                ]}

        with self.assertRaisesRegex(
            adapter.ToobitV2OrderError, "balance_flow_page_symbol_conflict"
        ):
            await adapter._fetch_complete_funding_settlements(
                AccountWide(), target_symbol="BTC-SWAP-USDT",
                start_time_ms=now_ms - DAY_MS, end_time_ms=now_ms,
            )


    async def test_operation_cap_marks_incomplete(self):
        with patch.object(adapter, "FUNDING_MAX_FETCH_OPERATIONS", 1):
            result = await self.report([_position_row()], days=90)
        self.assertFalse(result["funding_fetch_complete"])
        self.assertIn("funding_fetch_operation_cap_reached", result["funding_fetch_errors"])

    async def test_page_requests_count_against_operation_cap(self):
        class Endless:
            calls = 0

            async def get_futures_balance_flow(self, **kwargs):
                self.calls += 1
                row_id = 100 - self.calls
                return {"data": [_flow(str(row_id), created=kwargs["end_time_ms"])]}

        async def one_row_pages(client, **kwargs):
            return await adapter._fetch_complete_futures_balance_flow(
                client, symbol=kwargs["target_symbol"], page_limit=1,
                start_time_ms=kwargs["start_time_ms"], end_time_ms=kwargs["end_time_ms"],
            )

        client = Endless()
        now_ms = int(time.time() * 1000)
        with (
            patch.object(adapter, "FUNDING_MAX_FETCH_OPERATIONS", 3),
            patch.object(adapter, "_fetch_complete_funding_settlements", new=one_row_pages),
        ):
            _, errors, observed = await adapter._collect_funding_flows(
                client, symbols=["BTC-SWAP-USDT"], start_ms=now_ms - DAY_MS, end_ms=now_ms
            )
        self.assertEqual(client.calls, 3)
        self.assertFalse(observed)
        self.assertEqual(errors, ["funding_fetch_operation_cap_reached"])


    async def test_days_90_boundary_is_incomplete_with_margin(self):
        result = await self.report([_position_row()], days=90, fetch=AsyncMock(return_value=[]))
        self.assertFalse(result["funding_fetch_complete"])
        self.assertIn("funding_history_exceeds_90_days", result["funding_fetch_errors"])
        self.assertIsNone(result["funding_net_cashflow_usdt"])
        self.assertEqual(
            result["funding_window_end_ms"] - result["funding_window_start_ms"],
            90 * DAY_MS - 60_000,
        )

    async def test_conflicting_id_stays_excluded_after_third_matching_occurrence(self):
        first = _flow()
        conflicting = dict(first, change="-9")
        fetch = AsyncMock(side_effect=[[first], [conflicting], [first]])
        now_ms = int(time.time() * 1000)
        with (
            patch.object(adapter, "FUNDING_WINDOW_MS", 30 * DAY_MS),
            patch.object(adapter, "FUNDING_WINDOW_OVERLAP_MS", 60 * 60 * 1000),
            patch.object(adapter, "_fetch_complete_funding_settlements", new=fetch),
        ):
            rows, errors, observed = await adapter._collect_funding_flows(
                _Client(), symbols=["BTC-SWAP-USDT"],
                start_ms=now_ms - 80 * DAY_MS, end_ms=now_ms,
            )
        self.assertEqual(fetch.await_count, 3)
        self.assertEqual(rows, [])
        self.assertTrue(observed)
        self.assertEqual(errors, ["conflicting_duplicate_funding_flow:7"])

    async def test_total_deadline_marks_incomplete(self):
        async def slow(client, **kwargs):
            await asyncio.sleep(1)
            return []

        with patch.object(adapter, "FUNDING_FETCH_DEADLINE_SECONDS", 0.01):
            result = await self.report([_position_row()], fetch=slow)
        self.assertFalse(result["funding_fetch_complete"])
        self.assertIn("funding_fetch_deadline_reached", result["funding_fetch_errors"])


class ReportPersistenceHardeningTests(_ReportCase):
    async def test_missing_fees_do_not_erase_known_values_and_reason_is_null(self):
        row = _position_row(closeReason="guessed")
        await self.report([row])
        later = {
            key: value for key, value in row.items()
            if key not in ("openFee", "closeFee", "realizedPnlWithoutFee")
        }
        result = await self.report([later])
        self.assertEqual(
            self.stored(
                "SELECT open_fee_usdt, close_fee_usdt, realized_pnl_without_fee_usdt, "
                "close_reason FROM samer_closed_trade_history"
            ),
            ("0.1", "0.1", "2", None),
        )
        self.assertIsNone(result["positions"][0]["close_reason"])
        self.assertEqual(result["positions"][0]["close_reason_status"], "NOT_EXACTLY_ATTRIBUTED")
        self.assertTrue(result["persistence_complete"])

    async def test_failed_write_rolls_back_funding_and_history_together(self):
        adapter._meta_db(self.database)
        with sqlite3.connect(self.database) as db:
            db.execute(
                "CREATE TRIGGER fail_history BEFORE INSERT ON samer_closed_trade_history "
                "BEGIN SELECT RAISE(ABORT, 'private detail'); END"
            )
        result = await self.report([_position_row()], fetch=AsyncMock(return_value=[_flow()]))
        self.assertFalse(result["persistence_complete"])
        self.assertEqual(result["persistence_error"], "sqlite_error:IntegrityError")
        self.assertEqual(result["returned_history_positions"], 1)
        self.assertEqual(self.stored("SELECT COUNT(*) FROM samer_funding_flow_ledger"), (0,))


    async def test_conflicting_reused_funding_id_preserves_old_row_and_rolls_back(self):
        now_ms = int(time.time() * 1000)
        first = _flow(created=now_ms - 120_000)
        await self.report([_position_row()], fetch=AsyncMock(return_value=[first]))
        later = _flow(change="-9", created=now_ms - 120_000)
        second_position = _position_row(id="p-2")
        result = await self.report([second_position], fetch=AsyncMock(return_value=[later]))
        self.assertFalse(result["persistence_complete"])
        self.assertEqual(result["persistence_error"], "funding_flow_id_conflict")
        self.assertEqual(
            self.stored("SELECT change_usdt FROM samer_funding_flow_ledger WHERE exchange_flow_id='7'"),
            ("-0.03",),
        )
        self.assertEqual(self.stored("SELECT COUNT(*) FROM samer_closed_trade_history"), (1,))

    async def test_closed_position_snapshot_cannot_be_downgraded_to_partial(self):
        original = _position_row(closeTotalQty="2", closeAvgPrice="101")
        await self.report([original])
        partial = dict(
            original, status="PARTIAL_CLOSE", closeTotalQty="0.5",
            closeAvgPrice="100.5", realizedPnL="0.5", unrealizedPnL="0.2",
            closeTime=int(time.time() * 1000) - 30_000,
        )
        await self.report([partial])
        stored = self.stored(
            "SELECT status, closed_quantity, close_avg_price, realized_pnl_usdt "
            "FROM samer_closed_trade_history WHERE exchange_position_id='p-1'"
        )
        self.assertEqual(stored, ("CLOSED", "2", "101", "1.8"))

    async def test_empty_symbol_universe_has_no_observed_zero(self):
        result = await self.report([], days=1, positions=[])
        self.assertFalse(result["funding_observation_available"])
        self.assertIsNone(result["funding_observed_partial_paid_usdt"])
        self.assertIsNone(result["funding_observed_partial_received_usdt"])
        self.assertIsNone(result["funding_observed_partial_net_cashflow_usdt"])
        self.assertFalse(result["user_trade_fill_observation_available"])
        self.assertFalse(result["user_trade_fill_fetch_complete"])
        self.assertEqual(result["user_trade_fill_count"], 0)

    async def test_report_exposes_only_persisted_exact_samer_close_reason(self):
        with patch.object(
            adapter, "_load_persisted_close_reasons",
            return_value={"p-1": "STOP_LOSS"},
        ):
            result = await self.report([_position_row()])
        self.assertEqual(result["positions"][0]["close_reason"], "STOP_LOSS")
        self.assertEqual(
            result["positions"][0]["close_reason_status"],
            "EXACT_SAMER_PROTECTION_ORDER_ID_MATCH",
        )
        self.assertEqual(result["close_reason_classified_positions"], 1)

    async def test_locked_database_is_bounded_and_report_still_returns(self):
        adapter._meta_db(self.database)
        locker = sqlite3.connect(self.database)
        self.addCleanup(locker.close)
        locker.execute("BEGIN EXCLUSIVE")
        with patch.object(adapter, "REPORT_SQLITE_BUSY_TIMEOUT_SECONDS", 0.05):
            result = await self.report([_position_row()])
        self.assertFalse(result["persistence_complete"])
        self.assertEqual(result["persistence_error"], "sqlite_error:OperationalError")


class ToobitTpslExecutionOrderIdTests(unittest.TestCase):
    def test_long_stop_and_take_profit_algo_ids_resolve_to_exact_execution_ids(self):
        row = {"symbol": "BTC-SWAP-USDT", "side": "LONG"}
        orders = [
            {"orderId": "sl-algo", "executedOrderId": "501", "symbol": "BTC-SWAP-USDT",
             "positionSide": "LONG", "status": "ORDER_FILLED", "stopOrderType": "STOP_LOSS", "side": "SELL_CLOSE"},
            {"orderId": "tp-algo", "executedOrderId": "502", "symbol": "BTC-SWAP-USDT",
             "positionSide": "LONG", "status": "ORDER_FILLED", "stopOrderType": "TAKE_PROFIT", "side": "SELL_CLOSE"},
        ]
        self.assertEqual(
            adapter._verified_tpsl_execution_order_ids(
                row, stop_loss_order_ids={"sl-algo"}, take_profit_order_ids={"tp-algo"},
                history_order_rows=orders,
            ),
            ({"501"}, {"502"}),
        )

    def test_saved_entry_ledger_selects_exact_strategy_and_staged_prior_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / "samer.db")
            adapter._meta_db(database)
            with sqlite3.connect(database) as db:
                db.execute("""CREATE TABLE samer_order_ledger (
                    client_order_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, side TEXT NOT NULL,
                    order_type TEXT NOT NULL, quantity TEXT NOT NULL, price TEXT,
                    original_quantity TEXT NOT NULL, executed_quantity TEXT NOT NULL,
                    state TEXT NOT NULL, exchange_order_id TEXT, cancel_requested INTEGER NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                )""")
                db.execute("""INSERT INTO samer_order_ledger VALUES
                    ('client-1','BTC-SWAP-USDT','BUY','MARKET','1',NULL,'1','1','FILLED','100',0,'now','now'),
                    ('client-2','ETH-SWAP-USDT','SELL','MARKET','1',NULL,'1','1','FILLED','101',0,'now','now')""")
                db.execute("""INSERT INTO samer_live_order_protection
                    (client_order_id,position_side,stop_price,trigger_by,close_side,created_at,
                     symbol,strategy_event_id,strategy_entry_submitted,stop_loss_order_id,take_profit_order_id)
                    VALUES ('client-1','LONG','90','MARK_PRICE','SELL_CLOSE','now',
                            'BTC-SWAP-USDT','event-1',0,'200','201'),
                           ('client-2','SHORT','110','MARK_PRICE','BUY_CLOSE','now',
                            'ETH-SWAP-USDT','event-2',0,'202','203')""")
                db.execute("""CREATE TABLE samer_staged_profit_intents (
                    position_key TEXT NOT NULL, stage TEXT NOT NULL,
                    pre_close_stop_order_id TEXT, pre_close_take_profit_order_id TEXT
                )""")
                db.execute("""INSERT INTO samer_staged_profit_intents VALUES
                    ('toobit-entry:client-1:100','1','300','301'),
                    ('toobit-entry:client-1:999','1','400','401'),
                    ('toobit-entry:client-2:101','1','310','311')""")
                db.commit()
            records, error = adapter._load_saved_tpsl_order_records_for_entries(database, [
                {"orderId": "100", "symbol": "BTC-SWAP-USDT", "side": "BUY_OPEN"},
                {"orderId": "100", "symbol": "ETH-SWAP-USDT", "side": "BUY_OPEN"},
                {"orderId": "101", "symbol": "ETH-SWAP-USDT", "side": "SELL_OPEN"},
                {"orderId": "999", "symbol": "BTC-SWAP-USDT", "side": "BUY_OPEN"},
            ])
        self.assertIsNone(error)
        self.assertEqual(
            {row["order_id"] for row in records},
            {"200", "201", "202", "203", "300", "301", "310", "311"},
        )
        self.assertEqual(
            {row["order_id"]: row["position_side"] for row in records},
            {"200": "LONG", "201": "LONG", "202": "SHORT", "203": "SHORT",
             "300": "LONG", "301": "LONG", "310": "SHORT", "311": "SHORT"},
        )


    def test_direct_v1_execution_lookup_uses_exact_saved_ids_and_validates_details(self):
        class FakeClient:
            def __init__(self):
                self.calls = []

            async def get_algo_execution_order(self, *, order_id):
                self.calls.append(order_id)
                if order_id == "200":
                    return {"data": {
                        "orderId": "200", "executedOrderId": "9001",
                        "symbol": "BTC-SWAP-USDT", "side": "SELL_CLOSE",
                        "type": "STOP_PROFIT_LOSS", "orderType": "STOP_LONG_LOSS",
                        "status": "ORDER_FILLED",
                    }}
                return {"data": {
                    "orderId": "201", "executedOrderId": "0",
                    "symbol": "BTC-SWAP-USDT", "side": "SELL_CLOSE",
                    "type": "STOP_PROFIT_LOSS", "orderType": "STOP_LONG_PROFIT",
                    "status": "ORDER_CANCELED",
                }}

        client = FakeClient()
        records = [
            {"order_id": "200", "symbol": "BTC-SWAP-USDT", "position_side": "LONG", "stop_order_type": "STOP_LOSS"},
            {"order_id": "201", "symbol": "BTC-SWAP-USDT", "position_side": "LONG", "stop_order_type": "TAKE_PROFIT"},
        ]
        enriched, errors = asyncio.run(adapter._attach_tpsl_execution_order_ids(
            client, records, request_spacing_seconds=0,
        ))
        self.assertEqual(client.calls, ["200", "201"])
        self.assertEqual(len(enriched), 1)
        self.assertEqual(enriched[0]["executedOrderId"], "9001")
        self.assertEqual(enriched[0]["orderId"], "200")
        self.assertEqual(errors, [])

    def test_direct_v1_execution_lookup_rejects_mismatched_identity(self):
        class FakeClient:
            async def get_algo_execution_order(self, *, order_id):
                return {"data": {
                    "orderId": order_id, "executedOrderId": "9001",
                    "symbol": "ETH-SWAP-USDT", "side": "SELL_CLOSE",
                    "type": "STOP_PROFIT_LOSS", "orderType": "STOP_LONG_LOSS",
                    "status": "ORDER_FILLED",
                }}

        records = [
            {"order_id": "200", "symbol": "BTC-SWAP-USDT", "position_side": "LONG", "stop_order_type": "STOP_LOSS"}
        ]
        enriched, errors = asyncio.run(adapter._attach_tpsl_execution_order_ids(
            FakeClient(), records, request_spacing_seconds=0,
        ))
        self.assertEqual(enriched, [])
        self.assertEqual(errors, ["history_algo_execution_link_unavailable"])



if __name__ == "__main__":
    unittest.main()
