import unittest

from app.main import _live_outcome_sync_days


class LiveOutcomeSyncWindowTests(unittest.TestCase):
    def test_first_cycle_uses_bounded_seven_day_catch_up(self):
        self.assertEqual(_live_outcome_sync_days(0), 7)

    def test_intermediate_cycles_use_one_day_incremental_window(self):
        for completed in (1, 2, 5, 10, 11):
            with self.subTest(completed=completed):
                self.assertEqual(_live_outcome_sync_days(completed), 1)

    def test_periodic_catch_up_uses_seven_days_not_89(self):
        self.assertEqual(_live_outcome_sync_days(12), 7)
        self.assertEqual(_live_outcome_sync_days(24), 7)


if __name__ == "__main__":
    unittest.main()
