from __future__ import annotations

import unittest

from app.adaptive_audit_worker import adaptive_audit_summary


class AdaptiveAuditWorkerTests(unittest.TestCase):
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
