import asyncio
import unittest
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

from fastapi import HTTPException

from app.toobit_live_adapter import (
    _fetch_history_positions_range,
    _closed_history_rows,
    _history_close_time,
    _summarize_history_positions,
)


class _Response:
    def __init__(self, rows):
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



class LiveHistoryPnlTests(unittest.TestCase):
    def test_summary_separates_gross_net_fees_and_uses_net_for_win_rate(self):
        rows = [
            {
                "realizedPnL": "8.5",
                "realizedPnlWithoutFee": "10",
                "openFee": "0.5",
                "closeFee": "1",
            },
            {
                "realizedPnL": "-3",
                "realizedPnlWithoutFee": "-2",
                "openFee": "0.4",
                "closeFee": "0.6",
            },
            {
                "realizedPnL": "0",
                "realizedPnlWithoutFee": "0",
                "openFee": "0",
                "closeFee": "0",
            },
        ]
        result = _summarize_history_positions(rows)
        self.assertEqual(result["gross_profit"], Decimal("10"))
        self.assertEqual(result["gross_loss"], Decimal("2"))
        self.assertEqual(result["realized_net_pnl"], Decimal("5.5"))
        self.assertEqual(result["reported_open_and_close_fees"], Decimal("2.5"))
        self.assertEqual(result["win_count"], 1)
        self.assertEqual(result["loss_count"], 1)
        self.assertEqual(result["breakeven_count"], 1)
        self.assertEqual(result["win_rate_pct"], Decimal("33.33"))

    def test_summary_derives_gross_from_net_and_fees_when_exchange_gross_is_absent(self):
        result = _summarize_history_positions([{
            "realizedPnL": "1.5",
            "realizedPnlWithoutFee": None,
            "openFee": "0.2",
            "closeFee": "0.3",
        }])
        self.assertEqual(result["gross_profit"], Decimal("2.0"))
        self.assertEqual(result["realized_net_pnl"], Decimal("1.5"))
        self.assertEqual(result["reported_open_and_close_fees"], Decimal("0.5"))

    def test_summary_rejects_missing_or_malformed_pnl_and_fee_fields(self):
        invalid_rows = [
            {"realizedPnlWithoutFee": "1", "openFee": "0", "closeFee": "0"},
            {"realizedPnL": "NaN", "openFee": "0", "closeFee": "0"},
            {"realizedPnL": "1", "openFee": "not-a-number", "closeFee": "0"},
            {"realizedPnL": "1", "openFee": "0", "closeFee": None},
        ]
        for row in invalid_rows:
            with self.subTest(row=row):
                with self.assertRaises(HTTPException) as raised:
                    _summarize_history_positions([row])
                self.assertEqual(raised.exception.status_code, 502)

    def test_history_status_filter_keeps_closed_and_excludes_partial_close(self):
        rows = [
            {"id": "1", "status": "CLOSED"},
            {"id": "2", "status": "PARTIAL_CLOSE"},
        ]
        self.assertEqual(_closed_history_rows(rows), [rows[0]])

    def test_history_status_filter_rejects_unknown_or_missing_status(self):
        for row in ({"id": "1"}, {"id": "2", "status": "OPEN"}, {"id": "3", "status": "UNKNOWN"}, "not-an-object"):
            with self.subTest(row=row):
                with self.assertRaises(HTTPException) as raised:
                    _closed_history_rows([row])
                self.assertEqual(raised.exception.status_code, 502)

    def test_close_time_must_be_an_integer_timestamp(self):
        self.assertEqual(_history_close_time({"closeTime": "1800000000000"}), 1800000000000)
        for value in (None, "bad", "1.5", 1.5, True, -1, 0):
            with self.subTest(value=value):
                with self.assertRaises(HTTPException) as raised:
                    _history_close_time({"closeTime": value})
                self.assertEqual(raised.exception.status_code, 502)


if __name__ == "__main__":
    unittest.main()
