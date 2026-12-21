import asyncio
import unittest
from urllib.parse import parse_qs, urlparse

from fastapi import HTTPException

from app.toobit_live_adapter import _fetch_history_positions_range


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


if __name__ == "__main__":
    unittest.main()
