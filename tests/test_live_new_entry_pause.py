import os
import unittest
from unittest.mock import patch

from app import main


class LiveNewEntryPauseTests(unittest.TestCase):
    def test_environment_flags_cannot_bypass_code_level_user_approval_lock(self):
        with patch.dict(
            os.environ,
            {
                "SAMER_LIVE_NEW_ENTRIES_ENABLED": "true",
                "SAMER_LIVE_NEW_ENTRIES_APPROVED_BY_USER": "true",
                "SAMER_LIVE_NEW_ENTRIES_PAUSED": "false",
            },
            clear=True,
        ):
            self.assertFalse(main._live_new_entries_user_approved())
            self.assertTrue(main._live_new_entries_paused())
            self.assertEqual(main._live_new_entries_pause_reason(), "USER_APPROVAL_REQUIRED")
            self.assertFalse(main._live_new_entries_authorized())
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(main._live_new_entries_paused())
            self.assertEqual(main._live_new_entries_pause_reason(), "EXPLICIT_ENABLE_REQUIRED")


if __name__ == "__main__":
    unittest.main()
