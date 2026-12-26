from __future__ import annotations

import unittest

from app.time_exit_worker import TimeExitWorkerError, run_owned_time_exit_cycle


class FakeExecutor:
    def __init__(self):
        self.calls = []

    async def execute(self, candidate, *, now_ms):
        self.calls.append((candidate, now_ms))
        return {"state": "VERIFIED", "client_order_id": "SAMER6Htest"}


class TimeExitWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_completed_verified_mapped_candidates_reach_executor(self):
        executor = FakeExecutor()

        async def audit():
            return {
                "status": "completed",
                "results": [
                    {
                        "status": "MAPPED", "position_key": "owned-1",
                        "trade_history_verified": True, "lifecycle_verified": True,
                        "available_quantity_matches": True,
                    },
                    {
                        "status": "MAPPED", "position_key": "unknown-2",
                        "trade_history_verified": False, "lifecycle_verified": True,
                        "available_quantity_matches": True,
                    },
                    {"status": "UNRESOLVED", "position_key": "manual-3"},
                ],
            }

        result = await run_owned_time_exit_cycle(
            audit_provider=audit, executor=executor, now_ms=123456,
        )
        self.assertEqual(len(executor.calls), 1)
        self.assertEqual(executor.calls[0][0]["position_key"], "owned-1")
        self.assertEqual(executor.calls[0][1], 123456)
        self.assertEqual(result["mapped_candidates"], 2)
        self.assertEqual(result["outcomes"][1]["state"], "BLOCKED")

    async def test_incomplete_audit_fails_closed_before_executor(self):
        executor = FakeExecutor()

        async def audit():
            return {"status": "unavailable", "results": []}

        with self.assertRaisesRegex(TimeExitWorkerError, "audit_not_completed"):
            await run_owned_time_exit_cycle(audit_provider=audit, executor=executor, now_ms=1)
        self.assertEqual(executor.calls, [])

    async def test_malformed_audit_results_fail_closed(self):
        executor = FakeExecutor()

        async def audit():
            return {"status": "completed", "results": {"not": "a list"}}

        with self.assertRaisesRegex(TimeExitWorkerError, "results_invalid"):
            await run_owned_time_exit_cycle(audit_provider=audit, executor=executor, now_ms=1)
        self.assertEqual(executor.calls, [])
