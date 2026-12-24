import os
import unittest
from unittest.mock import patch

from app import main


class LiveNewEntryPauseTests(unittest.TestCase):
    def test_explicit_user_approval_unlocks_entries_but_keeps_env_pause_control(self):
        with patch.dict(
            os.environ,
            {
                "SAMER_LIVE_NEW_ENTRIES_ENABLED": "true",
                "SAMER_LIVE_NEW_ENTRIES_PAUSED": "false",
            },
            clear=True,
        ):
            self.assertTrue(main._live_new_entries_user_approved())
            self.assertTrue(main._live_new_entries_authorized())
            self.assertFalse(main._live_new_entries_paused())
            self.assertEqual(main._live_new_entries_pause_reason(), "ENABLED")
        with patch.dict(
            os.environ,
            {
                "SAMER_LIVE_NEW_ENTRIES_ENABLED": "true",
                "SAMER_LIVE_NEW_ENTRIES_PAUSED": "true",
            },
            clear=True,
        ):
            self.assertTrue(main._live_new_entries_user_approved())
            self.assertTrue(main._live_new_entries_authorized())
            self.assertTrue(main._live_new_entries_paused())
            self.assertEqual(main._live_new_entries_pause_reason(), "PAUSE_FLAG_ACTIVE")
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(main._live_new_entries_paused())
            self.assertEqual(main._live_new_entries_pause_reason(), "EXPLICIT_ENABLE_REQUIRED")


if __name__ == "__main__":
    unittest.main()
