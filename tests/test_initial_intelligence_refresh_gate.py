import asyncio
import unittest

from app.main import wait_for_initial_intelligence_refresh


class InitialIntelligenceRefreshGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_returns_true_when_first_refresh_finishes(self):
        event = asyncio.Event()

        async def finish_refresh():
            await asyncio.sleep(0)
            event.set()

        task = asyncio.create_task(finish_refresh())
        self.assertTrue(await wait_for_initial_intelligence_refresh(event, timeout_seconds=1))
        await task

    async def test_timeout_returns_false_and_does_not_open_the_gate(self):
        event = asyncio.Event()
        self.assertFalse(await wait_for_initial_intelligence_refresh(event, timeout_seconds=0.001))
        self.assertFalse(event.is_set())


if __name__ == "__main__":
    unittest.main()
