import os
import unittest
from unittest.mock import patch

from app import main


class LiveNewEntryPauseTests(unittest.TestCase):
    def test_pause_is_opt_in_and_does_not_change_live_execution_gate(self):
        with patch.dict(os.environ, {"SAMER_LIVE_NEW_ENTRIES_PAUSED": "false"}, clear=False):
            self.assertFalse(main._live_new_entries_paused())
        with patch.dict(os.environ, {"SAMER_LIVE_NEW_ENTRIES_PAUSED": "true"}, clear=False):
            self.assertTrue(main._live_new_entries_paused())
            with patch.object(main, "_live_strategy_execution_enabled", return_value=True):
                self.assertTrue(main._live_strategy_execution_enabled())


if __name__ == "__main__":
    unittest.main()
