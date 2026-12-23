from __future__ import annotations

import unittest

from app.adaptive_audit_worker import adaptive_audit_summary


class AdaptiveAuditWorkerTests(unittest.TestCase):
    def test_summary_includes_only_position_mode_metadata(self):
        result = adaptive_audit_summary({
            "results": [{"symbol": "BTC-SWAP-USDT", "side": "LONG", "action": "HOLD"}],
            "exchange_mutations": 0,
            "account_mode": {
                "status": "UNKNOWN",
                "mode": "UNKNOWN",
                "source": "TOOBIT_API_DOES_NOT_EXPOSE_EXPLICIT_MODE",
                "reason": "margin_type_and_single_side_positions_are_not_position_mode",
            },
        })
        self.assertEqual(result["position_mode"], "UNKNOWN")
        self.assertEqual(result["position_mode_source"], "TOOBIT_API_DOES_NOT_EXPOSE_EXPLICIT_MODE")
        self.assertNotIn("symbol", result)

    def test_summary_contains_only_counts(self):
        result = adaptive_audit_summary({
            "results": [
                {"symbol": "BTC-SWAP-USDT", "action": "HOLD", "mark_price": "123"},
                {"symbol": "ETH-SWAP-USDT", "action": "UPDATE_PROTECTION"},
                {"symbol": "SOL-SWAP-USDT", "action": "CLOSE_AND_REEVALUATE"},
            ],
            "exchange_mutations": 0,
        })
        self.assertEqual(result, {
            "positions": 3,
            "hold": 1,
            "update_protection_candidates": 1,
            "close_and_reevaluate_candidates": 1,
            "exchange_mutations": 0,
        })
        self.assertNotIn("symbol", result)
        self.assertNotIn("mark_price", result)


if __name__ == "__main__":
    unittest.main()
