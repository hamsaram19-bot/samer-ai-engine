import unittest
from unittest.mock import patch

from app.adaptive_entry_exit_shadow_worker import (
    entry_exit_shadow_interval_seconds,
    entry_exit_shadow_symbols,
    entry_exit_shadow_worker_enabled,
)


class AdaptiveEntryExitShadowWorkerTests(unittest.TestCase):
    def test_worker_defaults_off(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertFalse(entry_exit_shadow_worker_enabled())

    def test_worker_requires_explicit_opt_in(self):
        with patch.dict("os.environ", {"SAMER_TOOBIT_ENTRY_EXIT_SHADOW_ENABLED": "true"}, clear=True):
            self.assertTrue(entry_exit_shadow_worker_enabled())

    def test_interval_defaults_and_is_clamped(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(entry_exit_shadow_interval_seconds(), 900)
        with patch.dict("os.environ", {"SAMER_TOOBIT_ENTRY_EXIT_SHADOW_INTERVAL_SECONDS": "1"}):
            self.assertEqual(entry_exit_shadow_interval_seconds(), 300)
        with patch.dict("os.environ", {"SAMER_TOOBIT_ENTRY_EXIT_SHADOW_INTERVAL_SECONDS": "9000"}):
            self.assertEqual(entry_exit_shadow_interval_seconds(), 3600)

    def test_worker_includes_active_oos_candidates_and_preserves_maintenance_symbols(self):
        with patch.dict("os.environ", {
            "SAMER_TOOBIT_ENTRY_EXIT_SHADOW_SYMBOLS": "BTC-SWAP-USDT,ETH-SWAP-USDT,SOL-SWAP-USDT"
        }, clear=True):
            self.assertEqual(entry_exit_shadow_symbols(), ["BTC-SWAP-USDT", "ETH-SWAP-USDT", "SOL-SWAP-USDT", "ADA-SWAP-USDT", "CATI-SWAP-USDT", "DOGE-SWAP-USDT", "GWEI-SWAP-USDT"])


if __name__ == "__main__":
    unittest.main()
