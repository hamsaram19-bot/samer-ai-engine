import asyncio
import threading
import time
import unittest

from app.main import _run_adaptive_backtest_cpu


class AdaptiveBacktestExecutorTests(unittest.IsolatedAsyncioTestCase):
    async def test_calculation_runs_off_event_loop_thread(self):
        event_loop_thread = threading.get_ident()

        def cpu_work():
            time.sleep(0.02)
            return threading.get_ident()

        worker_thread = await _run_adaptive_backtest_cpu(cpu_work)
        self.assertNotEqual(worker_thread, event_loop_thread)

    async def test_large_calculations_are_serialized(self):
        guard = threading.Lock()
        active = 0
        peak_active = 0

        def cpu_work():
            nonlocal active, peak_active
            with guard:
                active += 1
                peak_active = max(peak_active, active)
            time.sleep(0.03)
            with guard:
                active -= 1
            return True

        results = await asyncio.gather(
            _run_adaptive_backtest_cpu(cpu_work),
            _run_adaptive_backtest_cpu(cpu_work),
        )
        self.assertEqual(results, [True, True])
        self.assertEqual(peak_active, 1)


if __name__ == "__main__":
    unittest.main()
