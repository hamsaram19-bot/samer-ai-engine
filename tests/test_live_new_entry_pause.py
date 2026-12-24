import os
import unittest
from unittest.mock import patch

from app import main


class LiveNewEntryPauseTests(unittest.TestCase):
    def test_new_entries_require_separate_explicit_user_approval(self):
        with patch.dict(
            os.environ,
            {
                "SAMER_LIVE_NEW_ENTRIES_ENABLED": "true",
                "SAMER_LIVE_NEW_ENTRIES_APPROVED_BY_USER": "false",
                "SAMER_LIVE_NEW_ENTRIES_PAUSED": "false",
            },
            clear=True,
        ):
            self.assertTrue(main._live_new_entries_paused())
            self.assertEqual(main._live_new_entries_pause_reason(), "USER_APPROVAL_REQUIRED")
        with patch.dict(
            os.environ,
            {
                "SAMER_LIVE_NEW_ENTRIES_ENABLED": "true",
                "SAMER_LIVE_NEW_ENTRIES_APPROVED_BY_USER": "true",
                "SAMER_LIVE_NEW_ENTRIES_PAUSED": "true",
            },
            clear=True,
        ):
            self.assertTrue(main._live_new_entries_paused())
            self.assertEqual(main._live_new_entries_pause_reason(), "PAUSE_FLAG_ACTIVE")
        with patch.dict(
            os.environ,
            {
                "SAMER_LIVE_NEW_ENTRIES_ENABLED": "true",
                "SAMER_LIVE_NEW_ENTRIES_APPROVED_BY_USER": "true",
                "SAMER_LIVE_NEW_ENTRIES_PAUSED": "false",
            },
            clear=True,
        ):
            self.assertFalse(main._live_new_entries_paused())
            self.assertEqual(main._live_new_entries_pause_reason(), "ENABLED")
            with patch.object(main, "_live_strategy_execution_enabled", return_value=True):
                self.assertTrue(main._live_strategy_execution_enabled())
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(main._live_new_entries_paused())
            self.assertEqual(main._live_new_entries_pause_reason(), "EXPLICIT_ENABLE_REQUIRED")


if __name__ == "__main__":
    unittest.main()
