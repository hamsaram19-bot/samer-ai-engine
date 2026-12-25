import unittest
from unittest.mock import patch
from app.toobit_spot_strategy import evaluate_spot_candidate, SpotStrategyError

def candles(n=60):
    return [{"time":i*900000,"open":100+i*0.1,"high":101+i*0.1,"low":99+i*0.1,
             "close":100.5+i*0.1,"volume":100+i} for i in range(1,n+1)]

SIGNAL={"strategy_version":"samer-multi-model-v1","strategy_id":"TREND_FOLLOWING",
        "regime":"TRENDING","side":"LONG","setup_score":0.8,"atr":2.0,
        "features":{"rsi14":60},"score_is_probability":False}

class SpotStrategyTests(unittest.TestCase):
    def evaluate(self,**kw):
        base=dict(candles=candles(),now_ms=61*900000,quote_balance="1000",
            equity="1000",existing_open_risk="0",orderbook_imbalance="0.2",
            trade_flow_imbalance="0.2",spread_bps="2",fee_bps_per_side="5",
            slippage_bps_per_side="2",min_notional="5",quantity_step="0.0001",
            price_tick="0.01")
        base.update(kw)
        with patch("app.toobit_spot_strategy.select_regime_aware_strategy",return_value=SIGNAL):
            return evaluate_spot_candidate(**base)

    def test_confirmed_long_is_sized_and_protected_without_order_submission(self):
        result=self.evaluate()
        self.assertTrue(result["eligible"])
        self.assertEqual(result["side"],"BUY")
        self.assertGreater(float(result["quantity"]),0)
        self.assertLess(float(result["stop_loss_price"]),float(result["entry_reference"]))
        self.assertGreater(float(result["take_profit_price"]),float(result["entry_reference"]))
        self.assertFalse(result["exchange_order_submitted"])

    def test_short_model_signal_never_creates_spot_sell_or_short(self):
        short={**SIGNAL,"side":"SHORT"}
        with patch("app.toobit_spot_strategy.select_regime_aware_strategy",return_value=short):
            result=evaluate_spot_candidate(candles=candles(),now_ms=61*900000,
                quote_balance="1000",equity="1000",existing_open_risk="0")
        self.assertFalse(result["eligible"])
        self.assertEqual(result["side"],"NEUTRAL")
        self.assertIn("SHORT_SIGNAL_IGNORED",result["reason"])

    def test_opposing_orderbook_blocks_entry(self):
        result=self.evaluate(orderbook_imbalance="-0.3")
        self.assertFalse(result["eligible"])
        self.assertEqual(result["reason"],"ORDERBOOK_OPPOSES_LONG")

    def test_missing_confirmations_scale_size_not_global_block(self):
        result=self.evaluate(orderbook_imbalance=None,trade_flow_imbalance=None)
        self.assertTrue(result["eligible"])
        self.assertEqual(result["size_multiplier"],"0.75")

    def test_portfolio_risk_cap_blocks_new_entry(self):
        result=self.evaluate(existing_open_risk="50",equity="1000",max_portfolio_risk_pct="5")
        self.assertFalse(result["eligible"])
        self.assertEqual(result["reason"],"PORTFOLIO_RISK_CAP_REACHED")

    def test_minimum_notional_does_not_increase_risk_budget(self):
        result=self.evaluate(equity="100",quote_balance="100",min_notional="25",
                              per_trade_risk_pct="0.1",max_quote_allocation_pct="100")
        self.assertFalse(result["eligible"])
        self.assertEqual(result["reason"],"MIN_NOTIONAL_EXCEEDS_SAFE_RISK_BUDGET")

    def test_stale_candles_fail_closed(self):
        with patch("app.toobit_spot_strategy.select_regime_aware_strategy",return_value=SIGNAL):
            with self.assertRaisesRegex(SpotStrategyError,"stale"):
                evaluate_spot_candidate(candles=candles(),now_ms=100*900000,
                    quote_balance="1000",equity="1000",existing_open_risk="0")

    def test_invalid_decimal_or_nonfinite_market_data_rejected(self):
        with self.assertRaises(SpotStrategyError):
            self.evaluate(spread_bps="NaN")

    def test_risk_parameters_are_bounded(self):
        with self.assertRaisesRegex(SpotStrategyError,"out_of_bounds"):
            self.evaluate(per_trade_risk_pct="5")

if __name__=="__main__": unittest.main()
