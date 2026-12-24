import asyncio
import unittest
from decimal import Decimal
from fastapi import HTTPException
from urllib.parse import parse_qs, urlparse

from app.toobit_live_adapter import (
    _fetch_history_positions_range,
    _history_close_time,
    _summarize_history_positions,
    _validated_history_rows,
    _validate_history_report_query,
    router,
)


class _Response:
    def __init__(self, rows):
        self.status_code = 200
        self._rows = rows

    def raise_for_status(self):
        return None

    def json(self):
        return self._rows


class _HistoryClient:
    def __init__(self, responder):
        self.responder = responder
        self.calls = []

    async def get(self, url, headers):
        params = parse_qs(urlparse(url).query)
        start = int(params["startTime"][0])
        end = int(params["endTime"][0])
        limit = int(params["limit"][0])
        self.calls.append((start, end, limit))
        return _Response(self.responder(start, end, limit))


class LiveHistoryPaginationTests(unittest.TestCase):
    def test_saturated_time_range_is_split_without_gaps(self):
        def respond(start, end, limit):
            if (start, end) == (0, 3):
                return [{"id": "1"}, {"id": "2"}]
            if (start, end) == (0, 1):
                return [{"id": "1"}]
            if (start, end) == (2, 3):
                return [{"id": "2"}]
            raise AssertionError((start, end, limit))

        client = _HistoryClient(respond)
        rows = asyncio.run(_fetch_history_positions_range(
            client, key="key", secret="secret",
            start_ms=0, end_ms=3, limit=2,
        ))
        self.assertEqual([row["id"] for row in rows], ["1", "2"])
        self.assertEqual(client.calls, [(0, 3, 2), (0, 1, 2), (2, 3, 2)])

    def test_saturated_one_millisecond_window_fails_closed(self):
        client = _HistoryClient(lambda start, end, limit: [{"id": "same-ms"}])
        with self.assertRaises(HTTPException) as raised:
            asyncio.run(_fetch_history_positions_range(
                client, key="key", secret="secret",
                start_ms=100, end_ms=100, limit=1,
            ))
        self.assertEqual(raised.exception.status_code, 502)
        self.assertIn("completeness cannot be proven", raised.exception.detail)



class LiveHistoryPnlIntegrityTests(unittest.TestCase):
    def _row(self, row_id, status, net, gross, open_fee, close_fee, unrealized=None):
        return {
            "id": str(row_id),
            "symbol": "BTC-SWAP-USDT",
            "side": "LONG",
            "status": status,
            "closeTime": str(1_800_000_000_000 + row_id),
            "realizedPnL": str(net),
            "realizedPnlWithoutFee": None if gross is None else str(gross),
            "openFee": str(open_fee),
            "closeFee": str(close_fee),
            "unrealizedPnL": None if unrealized is None else str(unrealized),
        }

    def test_valid_close_timestamp_is_positive_integer(self):
        self.assertEqual(_history_close_time({"closeTime": "1800000000000"}), 1800000000000)

    def test_partial_close_realized_and_unrealized_are_separate(self):
        rows = [
            self._row(1, "CLOSED", "8.5", "10", "0.5", "1"),
            self._row(2, "CLOSED", "-3", "-2", "0.4", "0.6"),
            self._row(3, "PARTIAL_CLOSE", "1.5", "2", "0.2", "0.3", "-0.5"),
        ]
        validated = _validated_history_rows(rows)
        result = _summarize_history_positions(validated)
        self.assertEqual(result["closed_count"], 2)
        self.assertEqual(result["partial_close_count"], 1)
        self.assertEqual(result["win_count"], 1)
        self.assertEqual(result["loss_count"], 1)
        self.assertEqual(result["breakeven_count"], 0)
        self.assertEqual(result["win_rate_pct"], Decimal("50.00"))
        self.assertEqual(result["gross_profit"], Decimal("12"))
        self.assertEqual(result["gross_loss"], Decimal("2"))
        self.assertEqual(result["realized_net_pnl"], Decimal("7.0"))
        self.assertEqual(result["partial_unrealized_pnl"], Decimal("-0.5"))
        self.assertEqual(result["realized_plus_partial_unrealized_pnl"], Decimal("6.5"))
        self.assertEqual(result["reported_open_and_close_fees"], Decimal("3.0"))

    def test_partial_close_requires_valid_unrealized_pnl(self):
        row = self._row(1, "PARTIAL_CLOSE", "1", "1.2", "0.1", "0.1")
        with self.assertRaises(HTTPException) as raised:
            _summarize_history_positions([row])
        self.assertEqual(raised.exception.status_code, 502)

    def test_gross_pnl_falls_back_to_net_plus_fees_when_optional_gross_missing(self):
        row = self._row(1, "CLOSED", "1.5", None, "0.2", "0.3")
        result = _summarize_history_positions([row])
        self.assertEqual(result["gross_profit"], Decimal("2.0"))

    def test_history_validation_rejects_bad_rows_status_and_close_time(self):
        invalid_rows = [
            "not-an-object",
            {"id": "1", "symbol": "BTC", "side": "LONG", "status": "OPEN", "closeTime": "1800000000000"},
            {"id": "2", "symbol": "BTC", "side": "LONG", "status": "CLOSED", "closeTime": "bad"},
            {"id": "3", "symbol": "BTC", "side": "LONG", "status": "CLOSED", "closeTime": "0"},
            {"id": "4", "symbol": "BTC", "side": "SIDEWAYS", "status": "CLOSED", "closeTime": "1800000000000"},
        ]
        for row in invalid_rows:
            with self.subTest(row=row):
                with self.assertRaises(HTTPException) as raised:
                    _validated_history_rows([row])
                self.assertEqual(raised.exception.status_code, 502)

    def test_private_history_report_route_is_registered_on_handler(self):
        matches = [
            route for route in router.routes
            if getattr(route, "path", None) == "/api/private/toobit/reports"
        ]
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].endpoint.__name__, "read_live_toobit_reports")
        self.assertIn("GET", matches[0].methods)

    def test_all_time_history_query_is_valid(self):
        _validate_history_report_query(0, 500)
        for days, limit in ((-1, 500), (365, 500), (7, 0), (7, 1001)):
            with self.subTest(days=days, limit=limit):
                with self.assertRaises(HTTPException) as raised:
                    _validate_history_report_query(days, limit)
                self.assertEqual(raised.exception.status_code, 422)


if __name__ == "__main__":
    unittest.main()
