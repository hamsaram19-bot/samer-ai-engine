import os
import unittest
from unittest.mock import patch

from app import main


class LiveNewEntryPauseTests(unittest.TestCase):
    def test_explicit_user_authorization_unlocks_new_live_entries(self):
        with patch.object(main, "LIVE_NEW_ENTRIES_USER_APPROVAL_HARD_LOCK", True):
            with patch.dict(
                os.environ,
                {
                    "SAMER_LIVE_NEW_ENTRIES_ENABLED": "true",
                    "SAMER_LIVE_NEW_ENTRIES_APPROVED_BY_USER": "true",
                    "SAMER_LIVE_NEW_ENTRIES_PAUSED": "false",
                },
                clear=True,
            ):
                self.assertTrue(main._live_new_entries_user_approved())
                self.assertFalse(main._live_new_entries_paused())
                self.assertEqual(main._live_new_entries_pause_reason(), "ENABLED")
                with patch.object(main, "_live_strategy_execution_enabled", return_value=True):
                    self.assertTrue(main._live_strategy_execution_enabled())
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(main._live_new_entries_paused())
            self.assertEqual(main._live_new_entries_pause_reason(), "EXPLICIT_ENABLE_REQUIRED")


if __name__ == "__main__":
    unittest.main()
