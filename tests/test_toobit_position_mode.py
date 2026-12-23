from __future__ import annotations

import unittest

from app.toobit_position_mode import assess_toobit_position_mode


class ToobitPositionModeTests(unittest.TestCase):
    def test_margin_type_is_not_mistaken_for_position_mode(self):
        result = assess_toobit_position_mode([
            {"symbolId": "BTC-SWAP-USDT", "leverage": "10", "marginType": "CROSS"}
        ])
        self.assertEqual(result["mode"], "UNKNOWN")
        self.assertEqual(result["status"], "UNKNOWN")

    def test_explicit_one_way_field_is_confirmed(self):
        result = assess_toobit_position_mode([
            {"symbolId": "BTC-SWAP-USDT", "positionMode": "ONE_WAY"}
        ])
        self.assertEqual(result["mode"], "ONE_WAY")
        self.assertEqual(result["status"], "CONFIRMED")

    def test_whole_and_separate_position_types_do_not_infer_hedge_or_one_way(self):
        whole = assess_toobit_position_mode([
            {"symbolId": "BTC-SWAP-USDT", "positionType": "WHOLE"}
        ])
        separate = assess_toobit_position_mode([
            {"symbolId": "BTC-SWAP-USDT", "positionType": "SEPARATE"}
        ])
        self.assertEqual(whole["mode"], "UNKNOWN")
        self.assertEqual(whole["status"], "UNKNOWN")
        self.assertEqual(separate["mode"], "UNKNOWN")
        self.assertEqual(separate["status"], "UNKNOWN")

    def test_boolean_dual_side_field_is_confirmed_hedge(self):
        result = assess_toobit_position_mode([
            {"symbolId": "BTC-SWAP-USDT", "dualSidePosition": True}
        ])
        self.assertEqual(result["mode"], "HEDGE")
        self.assertEqual(result["status"], "CONFIRMED")

    def test_both_open_sides_do_not_identify_account_mode(self):
        result = assess_toobit_position_mode(
            [],
            [
                {"symbol": "BTC-SWAP-USDT", "side": "LONG"},
                {"symbol": "BTC-SWAP-USDT", "side": "SHORT"},
            ],
        )
        self.assertEqual(result["mode"], "UNKNOWN")
        self.assertEqual(result["status"], "UNKNOWN")
        self.assertEqual(
            result["reason"],
            "opposite_sides_do_not_identify_one_way_vs_hedge_mode",
        )

    def test_single_side_position_does_not_prove_one_way(self):
        result = assess_toobit_position_mode(
            [{"symbolId": "BTC-SWAP-USDT", "marginType": "CROSS"}],
            [{"symbol": "BTC-SWAP-USDT", "side": "LONG"}],
        )
        self.assertEqual(result["mode"], "UNKNOWN")

    def test_conflicting_explicit_fields_fail_closed(self):
        result = assess_toobit_position_mode([
            {"positionMode": "ONE_WAY"},
            {"positionMode": "HEDGE"},
        ])
        self.assertEqual(result["mode"], "UNKNOWN")
        self.assertEqual(result["reason"], "conflicting_explicit_position_mode_fields")


if __name__ == "__main__":
    unittest.main()
