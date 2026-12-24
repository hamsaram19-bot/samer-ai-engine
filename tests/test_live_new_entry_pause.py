import os
import unittest
from unittest.mock import patch

from app import main


class LiveNewEntryPauseTests(unittest.TestCase):
    def test_explicit_user_approval_hard_lock_is_enabled_after_user_instruction(self):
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
            self.assertTrue(main._live_new_entries_authorized())
            self.assertEqual(main._live_new_entries_pause_reason(), "ENABLED")
            self.assertFalse(main._live_new_entries_authorized())
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(main._live_new_entries_paused())
            self.assertEqual(main._live_new_entries_pause_reason(), "EXPLICIT_ENABLE_REQUIRED")


if __name__ == "__main__":
    unittest.main()
