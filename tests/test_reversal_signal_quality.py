import unittest

from app.reversal_signal_quality import (
    ReversalSignalInputError,
    assess_reversal_signal_quality,
)


def snapshot(direction="SHORT", *, age="10", adx="30", volume="1.3"):
    if direction == "SHORT":
        closes = ["103", "102", "101"]
        fast, slow = "99", "100"
    elif direction == "LONG":
        closes = ["99", "100", "101"]
        fast, slow = "101", "100"
    else:
        closes = ["100", "101", "100"]
        fast, slow = "100", "100"
    return {
        "fast_ema": fast, "slow_ema": slow, "adx": adx,
        "volume_ratio": volume, "closed_closes": closes,
        "age_seconds": age,
    }


def good_inputs(**overrides):
    data = {"5m": snapshot(), "15m": snapshot(), "1h": snapshot()}
    data.update(overrides)
    return {
        "timeframes": data, "spread_pct": "0.03",
        "funding_rate_pct": "0.01",
    }


class ReversalSignalQualityTests(unittest.TestCase):
    def test_aligned_closed_timeframes_confirm_direction_but_never_authorize(self):
        result = assess_reversal_signal_quality(**good_inputs())
        self.assertEqual(result["status"], "CONFIRMED")
        self.assertEqual(result["direction"], "SHORT")
        self.assertFalse(result["execution_authorized"])
        self.assertFalse(result["confidence_is_win_probability"])

    def test_higher_timeframe_disagreement_blocks_signal(self):
        result = assess_reversal_signal_quality(**good_inputs(**{"1h": snapshot("LONG")}))
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason"], "timeframe_trend_disagreement")
        self.assertEqual(result["direction"], "NEUTRAL")

    def test_stale_data_blocks_signal(self):
        result = assess_reversal_signal_quality(**good_inputs(**{"5m": snapshot(age="46")}))
        self.assertEqual(result["reason"], "5m_market_data_stale")
        self.assertEqual(result["direction"], "NEUTRAL")

    def test_wide_spread_blocks_signal(self):
        args = good_inputs()
        args["spread_pct"] = "0.16"
        result = assess_reversal_signal_quality(**args)
        self.assertEqual(result["reason"], "spread_too_wide")
        self.assertEqual(result["direction"], "NEUTRAL")

    def test_extreme_funding_blocks_signal(self):
        args = good_inputs()
        args["funding_rate_pct"] = "0.11"
        result = assess_reversal_signal_quality(**args)
        self.assertEqual(result["reason"], "funding_extreme")

    def test_weak_adx_or_volume_blocks_direction(self):
        for tf in ("5m", "15m", "1h"):
            for key, value in (("adx", "19"), ("volume_ratio", "0.9")):
                data = {"5m": snapshot(), "15m": snapshot(), "1h": snapshot()}
                row = dict(data[tf])
                row[key] = value
                data[tf] = row
                result = assess_reversal_signal_quality(
                    timeframes=data, spread_pct="0.03", funding_rate_pct="0"
                )
                self.assertEqual(result["status"], "BLOCKED")

    def test_requires_exact_timeframes_and_closed_candle_data(self):
        with self.assertRaises(ReversalSignalInputError):
            assess_reversal_signal_quality(
                timeframes={"5m": snapshot()}, spread_pct="0.03",
                funding_rate_pct="0"
            )
        bad = snapshot()
        bad["closed_closes"] = ["100", "99"]
        with self.assertRaises(ReversalSignalInputError):
            assess_reversal_signal_quality(
                timeframes={"5m": bad, "15m": snapshot(), "1h": snapshot()},
                spread_pct="0.03", funding_rate_pct="0"
            )

    def test_invalid_nonfinite_inputs_fail_closed(self):
        args = good_inputs()
        args["spread_pct"] = "NaN"
        with self.assertRaises(ReversalSignalInputError):
            assess_reversal_signal_quality(**args)


if __name__ == "__main__":
    unittest.main()
