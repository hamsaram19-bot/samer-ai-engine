import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from decimal import Decimal
from unittest.mock import patch

from app import live_signal_bridge as bridge

from app.live_signal_bridge import (
    LiveSignalPreflightError,
    _clean_credential,
    _d,
    _available_margin,
    _floor_step,
    _ceil_step,
    _minimum_compliant_quantity,
    _require_openable_contract,
    _prepare_order_intent_safely,
    _validated_snapshot_fetch_duration,
    _verified_account_equity,
    _validate_symbol_leverage,
    _validate_exchange_minimum,
    _minimum_order_fits_risk_budget,
    _minimum_risk_to_budget_multiple,
    _risk_budget_with_exchange_minimum,
    _margin_compliant_quantity,
    _build_exchange_minimum_advice,
    MIN_NET_REWARD_RISK_RATIO,
    _require_min_net_reward_risk_ratio,
    _validate_unit_net_trade_economics,
    _commission_rates,
    _net_trade_cost_estimates,
    _funding_periods_from_exchange,
    prepare_live_signal,
)


class LiveSignalBridgeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._risk_temp = tempfile.TemporaryDirectory()
        self._risk_env = patch.dict(os.environ, {
            "SAMER_SQLITE_PATH": str(Path(self._risk_temp.name) / "risk.sqlite")
        })
        self._risk_env.start()

    def tearDown(self):
        self._risk_env.stop()
        self._risk_temp.cleanup()

    def test_net_reward_risk_ratio_must_clear_configured_floor(self):
        self.assertEqual(MIN_NET_REWARD_RISK_RATIO, Decimal("2.0"))
        self.assertEqual(_require_min_net_reward_risk_ratio("2.0"), Decimal("2.0"))
        with self.assertRaisesRegex(LiveSignalPreflightError, "net_reward_risk_ratio_below_minimum"):
            _require_min_net_reward_risk_ratio("1.999")
        with self.assertRaisesRegex(LiveSignalPreflightError, "invalid_net_reward_risk_ratio"):
            _require_min_net_reward_risk_ratio("NaN")

    def test_unit_economics_rejects_bad_net_rr_before_sizing(self):
        valid = {"net_reward_usdt": Decimal("4"), "net_loss_usdt": Decimal("2")}
        self.assertEqual(_validate_unit_net_trade_economics(valid), Decimal("2"))
        with self.assertRaisesRegex(
            LiveSignalPreflightError, "net_reward_risk_ratio_below_minimum"
        ):
            _validate_unit_net_trade_economics({
                "net_reward_usdt": Decimal("0.1635"),
                "net_loss_usdt": Decimal("1"),
            })
        with self.assertRaisesRegex(
            LiveSignalPreflightError, "expected_net_profit_not_positive_after_all_modeled_costs"
        ):
            _validate_unit_net_trade_economics({
                "net_reward_usdt": Decimal("-0.1"),
                "net_loss_usdt": Decimal("1"),
            })

    def test_live_exit_levels_require_registered_strategy_geometry(self):
        with self.assertRaisesRegex(LiveSignalPreflightError, "strategy_exit_geometry_not_oos_qualified"):
            bridge._signal_exit_levels(
                {"symbol": "NEAR-SWAP-USDT", "strategy_id": "TREND_FOLLOWING"},
                side="LONG", entry=Decimal("50000"),
            )

        from app.strategy_exit_geometry import resolve_strategy_exit_geometry
        geometry = resolve_strategy_exit_geometry("NEAR-SWAP-USDT", "BREAKOUT", require_live_eligible=False)
        objective = {
            "policy_version": "samer-60m-aggregate-objective-v1",
            "status": "MULTI_HORIZON_EDGE_PRESENT",
            "side": "LONG",
            "horizon_minutes": 60,
            "expected_move_atr": 0.5,
            "atr_horizon": 40,
            "target_price": 50500,
        }
        from app.strategy_exit_geometry import build_strategy_exit_prices
        levels = build_strategy_exit_prices(
            side="LONG", entry_price=50000, objective=objective, geometry=geometry,
        )
        signal = {
            "symbol": "NEAR-SWAP-USDT",
            "strategy_id": "BREAKOUT",
            "expected_horizon_minutes": 60,
            "exit_geometry": geometry,
            "stop_loss": str(levels["stop_loss"]),
            "take_profit": str(levels["take_profit"]),
            "trade_objective": objective,
            "atr": "40",
        }
        stop, target, resolved = bridge._signal_exit_levels(
            signal, side="LONG", entry=Decimal("50000"), require_live_eligible=False,
        )
        self.assertEqual(stop, Decimal("49950.0"))
        self.assertEqual(target, Decimal("52000.0"))
        self.assertEqual(resolved["geometry_id"], geometry["geometry_id"])

    def test_live_exit_levels_reject_caller_price_or_geometry_mismatch(self):
        from app.strategy_exit_geometry import resolve_strategy_exit_geometry
        geometry = resolve_strategy_exit_geometry("NEAR-SWAP-USDT", "BREAKOUT", require_live_eligible=False)
        signal = {
            "symbol": "NEAR-SWAP-USDT", "strategy_id": "BREAKOUT",
            "expected_horizon_minutes": 60, "exit_geometry": geometry,
            "stop_loss": "49900", "take_profit": "52000", "atr": "40",
            "trade_objective": {
                "policy_version": "samer-60m-aggregate-objective-v1",
                "status": "MULTI_HORIZON_EDGE_PRESENT", "side": "LONG",
                "horizon_minutes": 60, "expected_move_atr": 0.5,
                "atr_horizon": 40, "target_price": 50500,
            },
        }
        with self.assertRaisesRegex(LiveSignalPreflightError, "strategy_exit_prices_do_not_match_registered_geometry"):
            bridge._signal_exit_levels(signal, side="LONG", entry=Decimal("50000"), require_live_eligible=False)
        signal["stop_loss"] = "49980"
        signal["exit_geometry"] = {**geometry, "target_multiplier": 3.0}
        with self.assertRaisesRegex(LiveSignalPreflightError, "strategy_exit_geometry_mismatch"):
            bridge._signal_exit_levels(signal, side="LONG", entry=Decimal("50000"), require_live_eligible=False)

    def test_equity_includes_isolated_unrealized_pnl(self):
        equity = _verified_account_equity(
            Decimal("10000"), Decimal("0"),
            (SimpleNamespace(
                margin_type="ISOLATED", unrealized_pnl=Decimal("-100"),
                unrealized_pnl_reported=True,
            ),),
        )
        self.assertEqual(equity, Decimal("9900"))

    def test_cross_unrealized_balance_is_reconciled_to_position_rows(self):
        equity = _verified_account_equity(
            Decimal("10000"), Decimal("-50"),
            (SimpleNamespace(
                margin_type="CROSSED", unrealized_pnl=Decimal("-50"),
                unrealized_pnl_reported=True,
            ),),
        )
        self.assertEqual(equity, Decimal("9950"))
        with self.assertRaisesRegex(LiveSignalPreflightError, "cross_unrealized_pnl_snapshot_mismatch"):
            _verified_account_equity(
                Decimal("10000"), Decimal("0"),
                (SimpleNamespace(
                    margin_type="CROSSED", unrealized_pnl=Decimal("-50"),
                    unrealized_pnl_reported=True,
                ),),
            )

    def test_equity_fails_closed_when_position_unrealized_pnl_is_missing(self):
        with self.assertRaisesRegex(LiveSignalPreflightError, "position_unrealized_pnl_unreported"):
            _verified_account_equity(
                Decimal("10000"), Decimal("0"),
                (SimpleNamespace(
                    margin_type="ISOLATED", unrealized_pnl=Decimal("0"),
                    unrealized_pnl_reported=False,
                ),),
            )
        with self.assertRaisesRegex(LiveSignalPreflightError, "position_margin_type_unverified"):
            _verified_account_equity(
                Decimal("10000"), Decimal("0"),
                (SimpleNamespace(
                    margin_type="UNKNOWN", unrealized_pnl=Decimal("0"),
                    unrealized_pnl_reported=True,
                ),),
            )

    def test_credential_cleanup_preserves_valid_key_characters(self):
        self.assertEqual(
            _clean_credential("  tRnfV-123\t\r\n\v\f "),
            "tRnfV-123",
        )

    def test_floor_step_uses_decimal_rounding_down(self):
        self.assertEqual(
            _floor_step(Decimal("1.239"), Decimal("0.01")),
            Decimal("1.23"),
        )

    def test_exchange_minimum_cannot_exceed_normal_per_trade_risk_budget(self):
        with self.assertRaisesRegex(
            LiveSignalPreflightError, "exchange_minimum_exceeds_per_trade_risk_budget"
        ):
            _risk_budget_with_exchange_minimum(
                minimum_compliant_underlying=Decimal("0.01"),
                net_loss_per_underlying=Decimal("2"),
                adaptive_risk_budget_usdt=Decimal("0.019"),
                equity_usdt=Decimal("1000"),
                existing_open_risk_usdt=Decimal("40"),
            )

    def test_negative_funding_credit_cannot_understate_hard_portfolio_stop_risk(self):
        # The existing portfolio ledger uses gross mark-to-stop risk. A funding
        # credit may lower net loss, but must not make an oversized minimum fit.
        with self.assertRaisesRegex(
            LiveSignalPreflightError, "exchange_minimum_exceeds_portfolio_risk_headroom"
        ):
            _risk_budget_with_exchange_minimum(
                minimum_compliant_underlying=Decimal("0.01"),
                net_loss_per_underlying=Decimal("50"),
                portfolio_risk_per_unit=Decimal("100"),
                adaptive_risk_budget_usdt=Decimal("0.25"),
                equity_usdt=Decimal("1000"),
                existing_open_risk_usdt=Decimal("49.2"),
            )

    def test_normal_budget_is_capped_by_gross_portfolio_headroom(self):
        budget, exception = _risk_budget_with_exchange_minimum(
            minimum_compliant_underlying=Decimal("0.01"),
            net_loss_per_underlying=Decimal("50"),
            portfolio_risk_per_unit=Decimal("100"),
            adaptive_risk_budget_usdt=Decimal("2"),
            equity_usdt=Decimal("1000"),
            existing_open_risk_usdt=Decimal("49"),
        )
        self.assertEqual(budget, Decimal("0.50"))
        self.assertFalse(exception)

    def test_exchange_minimum_does_not_use_more_than_hard_portfolio_headroom(self):
        with self.assertRaisesRegex(
            LiveSignalPreflightError, "exchange_minimum_exceeds_portfolio_risk_headroom"
        ):
            _risk_budget_with_exchange_minimum(
                minimum_compliant_underlying=Decimal("0.01"),
                net_loss_per_underlying=Decimal("2"),
                adaptive_risk_budget_usdt=Decimal("0.01"),
                equity_usdt=Decimal("1000"),
                existing_open_risk_usdt=Decimal("49.99"),
            )

    def test_normal_trade_budget_is_unchanged_when_it_covers_minimum(self):
        budget, exception = _risk_budget_with_exchange_minimum(
            minimum_compliant_underlying=Decimal("0.01"),
            net_loss_per_underlying=Decimal("2"),
            adaptive_risk_budget_usdt=Decimal("0.03"),
            equity_usdt=Decimal("1000"),
            existing_open_risk_usdt=Decimal("40"),
        )
        self.assertEqual(budget, Decimal("0.03"))
        self.assertFalse(exception)

    def test_exchange_minimum_risk_budget_rejects_invalid_values(self):
        with self.assertRaisesRegex(LiveSignalPreflightError, "invalid_minimum_order_risk_inputs"):
            _risk_budget_with_exchange_minimum(
                minimum_compliant_underlying=Decimal("0.01"),
                net_loss_per_underlying=Decimal("2"),
                adaptive_risk_budget_usdt=Decimal("-0.01"),
                equity_usdt=Decimal("1000"),
                existing_open_risk_usdt=Decimal("0"),
            )
        minimum = Decimal("0.01")
        loss_per_unit = Decimal("2")
        self.assertTrue(_minimum_order_fits_risk_budget(
            minimum_underlying=minimum, net_loss_per_underlying=loss_per_unit,
            quantity_risk_budget_usdt=Decimal("0.02"),
        ))
        self.assertFalse(_minimum_order_fits_risk_budget(
            minimum_underlying=minimum, net_loss_per_underlying=loss_per_unit,
            quantity_risk_budget_usdt=Decimal("0.019"),
        ))
        self.assertEqual(_minimum_risk_to_budget_multiple(
            minimum_underlying=minimum, net_loss_per_underlying=loss_per_unit,
            quantity_risk_budget_usdt=Decimal("0.01"),
        ), Decimal("2"))
        self.assertIsNone(_minimum_risk_to_budget_multiple(
            minimum_underlying=minimum, net_loss_per_underlying=loss_per_unit,
            quantity_risk_budget_usdt=Decimal("0"),
        ))

    def test_exchange_minimum_rejects_without_upscaling(self):
        with self.assertRaisesRegex(LiveSignalPreflightError, "quantity_below_exchange_minimum"):
            _validate_exchange_minimum(Decimal("0"), Decimal("1"))

    def test_ceil_step_rounds_up_to_exchange_step(self):
        self.assertEqual(_ceil_step(Decimal("1.001"), Decimal("0.01")), Decimal("1.01"))

    def test_exchange_minimum_is_used_when_inside_dynamic_margin_ceiling(self):
        underlying, contracts = _minimum_compliant_quantity(
            Decimal("1.25"), Decimal("1.01"), Decimal("0.1"),
            Decimal("1"), Decimal("0.1"),
        )
        self.assertEqual(underlying, Decimal("1.1"))
        self.assertEqual(contracts, Decimal("1.1"))

    def test_exchange_minimum_is_rejected_when_it_exceeds_exchange_maximum(self):
        with self.assertRaisesRegex(LiveSignalPreflightError, "quantity_below_exchange_minimum"):
            _minimum_compliant_quantity(
                Decimal("0.99"), Decimal("1"), Decimal("0.1"),
                Decimal("1"), Decimal("0.1"),
            )

    def test_minimum_notional_converts_to_underlying_quantity_floor(self):
        entry = Decimal("100")
        min_notional = Decimal("5")
        step = Decimal("0.01")
        required = _ceil_step(min_notional / entry, step)
        self.assertEqual(required, Decimal("0.05"))
        underlying, contracts = _minimum_compliant_quantity(
            Decimal("0.10"), required, step, Decimal("1"), Decimal("0.01")
        )
        self.assertEqual(underlying * entry, Decimal("5.00"))
        self.assertEqual(contracts, Decimal("0.05"))

    def test_minimum_notional_is_blocked_if_exchange_maximum_cannot_fit(self):
        required = _ceil_step(Decimal("5") / Decimal("100"), Decimal("0.01"))
        with self.assertRaisesRegex(LiveSignalPreflightError, "quantity_below_exchange_minimum"):
            _minimum_compliant_quantity(
                Decimal("0.04"), required, Decimal("0.01"),
                Decimal("1"), Decimal("0.01"),
            )

    def test_exchange_minimum_rejects_unrepresentable_contract_step(self):
        with self.assertRaisesRegex(LiveSignalPreflightError, "minimum_quantity_not_representable"):
            _minimum_compliant_quantity(
                Decimal("2"), Decimal("1.21"), Decimal("0.3"),
                Decimal("1"), Decimal("0.2"),
            )

    def test_exchange_minimum_accepts_exact_minimum(self):
        _validate_exchange_minimum(Decimal("1"), Decimal("1"))

    def test_margin_sizing_rounds_down_to_both_toobit_quantity_grids(self):
        underlying, contracts = _margin_compliant_quantity(
            max_underlying=Decimal("0.0109"),
            minimum_underlying=Decimal("0.001"),
            exchange_max_underlying=Decimal("100"),
            underlying_step=Decimal("0.001"),
            contract_multiplier=Decimal("0.001"),
            contract_precision=Decimal("0.1"),
        )
        self.assertEqual(underlying, Decimal("0.010"))
        self.assertEqual(contracts, Decimal("10"))

    def test_available_margin_below_exchange_minimum_is_rejected(self):
        with self.assertRaisesRegex(LiveSignalPreflightError, "available_margin_below_exchange_minimum"):
            _margin_compliant_quantity(
                max_underlying=Decimal("0.0009"),
                minimum_underlying=Decimal("0.001"),
                exchange_max_underlying=Decimal("100"),
                underlying_step=Decimal("0.001"),
                contract_multiplier=Decimal("0.001"),
                contract_precision=Decimal("0.1"),
            )

    def test_contract_must_allow_both_opening_and_closing(self):
        _require_openable_contract({"status": "TRADING", "can_open": True, "can_close": True})
        for status, can_open, can_close in (
            ("ONLINE", False, False),
            ("API_TRADE_FORBIDDEN", False, False),
            ("OPEN_FORBIDDEN", False, True),
            ("OFFLINE", False, False),
            ("CLOSE_FORBIDDEN", True, False),
        ):
            with self.subTest(status=status):
                with self.assertRaisesRegex(
                    LiveSignalPreflightError, f"toobit_contract_not_fully_tradable:{status}"
                ):
                    _require_openable_contract({
                        "status": status, "can_open": can_open, "can_close": can_close
                    })

    def test_missing_close_permission_fails_closed(self):
        with self.assertRaisesRegex(
            LiveSignalPreflightError, "toobit_contract_not_fully_tradable:TRADING"
        ):
            _require_openable_contract({"status": "TRADING", "can_open": True})

    def test_floor_step_rejects_non_positive_step(self):
        with self.assertRaisesRegex(LiveSignalPreflightError, "invalid_exchange_quantity_step"):
            _floor_step(Decimal("1"), Decimal("0"))

    def test_decimal_parser_rejects_nan_and_boolean(self):
        with self.assertRaises(LiveSignalPreflightError):
            _d("NaN", "value")
        with self.assertRaises(LiveSignalPreflightError):
            _d(True, "value")

    def test_negative_available_margin_is_valid_but_never_spendable(self):
        self.assertEqual(_available_margin("-12.50"), Decimal("0"))
        self.assertEqual(_available_margin("0"), Decimal("0"))
        self.assertEqual(_available_margin("25.75"), Decimal("25.75"))

    def test_malformed_available_margin_still_fails_closed(self):
        with self.assertRaisesRegex(LiveSignalPreflightError, "invalid_available_balance"):
            _available_margin("not-a-number")

    async def test_invalid_signal_fails_before_credentials_or_network(self):
        with self.assertRaisesRegex(LiveSignalPreflightError, "invalid_futures_symbol"):
            await prepare_live_signal({
                "symbol": "not-a-contract",
                "side": "LONG",
                "entry_price": "100",
                "atr": "2",
            })

    async def test_live_preflight_sizes_from_margin_without_static_local_caps(self):
        exchange_info = {
            "contracts": [{
                "symbol": "NEAR-SWAP-USDT", "status": "TRADING",
                "underlying": "NEAR", "quoteAsset": "USDT",
                "contractMultiplier": "0.001", "minTradePrecision": "0.1",
                "inverse": False, "categories": ["Crypto"],
                "filters": [
                    {"filterType": "LOT_SIZE", "minQty": "0.001", "maxQty": "100", "stepSize": "0.001"},
                    {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                    {"filterType": "MIN_NOTIONAL", "minNotional": "0"},
                ],
            }]
        }

        class FakeResponse:
            status_code = 200
            is_error = False

            def __init__(self, payload):
                self.payload = payload

            def json(self):
                return self.payload

        class FakeAsyncClient:
            def __init__(self, *args, **kwargs):
                self.paths = []

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def get(self, url, headers=None):
                path = url.split("?", 1)[0]
                self.paths.append(path)
                payloads = {
                    "/api/v1/futures/balance": {"code": 200, "data": [{
                        "coin": "USDT", "balance": "10000",
                        "availableBalance": "10000", "crossUnRealizedPnl": "0",
                    }]},
                    "/api/v1/futures/accountLeverage": {"code": 200, "data": [{
                        "symbolId": "NEAR-SWAP-USDT", "leverage": "2",
                    }]},
                    "/api/v1/exchangeInfo": exchange_info,
                    "/api/v1/futures/commissionRate": {
                        "code": 200, "openTakerFee": "0.0001", "closeTakerFee": "0.0004",
                    },
                    "/api/v1/futures/positions": [],
                    "/api/v1/futures/historyPositions": {"code": 200, "data": []},
                    "/api/v1/futures/fundingRate": [{
                        "symbol": "NEAR-SWAP-USDT", "rate": "0.0001",
                        "period": "8H",
                        "nextFundingTime": int(__import__("time").time() * 1000) + 60 * 60 * 1000,
                    }],
                    "/api/v1/futures/openOrders": {"code": 200, "data": []},
                    "/api/v2/futures/open-algo-orders": {"code": 200, "data": []},
                }
                if path not in payloads:
                    raise AssertionError("unexpected Toobit path: " + path)
                return FakeResponse(payloads[path])

        class FakeKillSwitch:
            def status(self):
                return {"stopped": False}

        with (
            patch.dict("os.environ", {
                "TOOBIT_LIVE_API_KEY": "test-key",
                "TOOBIT_LIVE_API_SECRET": "test-secret",
            }),
            patch.object(bridge.httpx, "AsyncClient", FakeAsyncClient),
            patch.object(bridge, "DurableLiveKillSwitch", FakeKillSwitch),
            patch("app.strategy_exit_geometry.LIVE_EXIT_GEOMETRY_ELIGIBLE", frozenset({("NEAR-SWAP-USDT", "BREAKOUT")})),
        ):
            from app.strategy_exit_geometry import resolve_strategy_exit_geometry, build_strategy_exit_prices
            geometry = resolve_strategy_exit_geometry("NEAR-SWAP-USDT", "BREAKOUT", require_live_eligible=False)
            objective = {
                "policy_version": "samer-60m-aggregate-objective-v1",
                "status": "MULTI_HORIZON_EDGE_PRESENT",
                "side": "LONG",
                "horizon_minutes": 60,
                "expected_move_atr": 0.5,
                "atr_horizon": 40,
                "target_price": 50500,
            }
            levels = build_strategy_exit_prices(
                side="LONG", entry_price=50000, objective=objective, geometry=geometry,
            )
            result = await prepare_live_signal({
                "symbol": "NEAR-SWAP-USDT",
                "side": "LONG",
                "strategy_id": "BREAKOUT",
                "entry_price": "50000",
                "expected_horizon_minutes": 60,
                "stop_loss": "49950",
                "take_profit": "52000",
                "exit_geometry": geometry,
                "trade_objective": {
                    "policy_version": "samer-60m-aggregate-objective-v1",
                    "status": "MULTI_HORIZON_EDGE_PRESENT",
                    "side": "LONG",
                    "horizon_minutes": 60,
                    "expected_move_atr": 0.5,
                    "atr_horizon": 40,
                    "target_price": 50500,
                },
                "atr": "40",
                "funding_rate": "0.00001",
                "funding_period": "8H",
                "funding_next_time_ms": int(__import__("time").time() * 1000) + 60 * 60 * 1000,
                "funding_observed_at_ms": int(__import__("time").time() * 1000),
            })

        self.assertEqual(result["mode"], "READ_ONLY_LIVE_SIGNAL_PREFLIGHT")
        self.assertEqual(
            result["risk_limits"]["automatic_limits"],
            "adaptive_per_trade_and_aggregate_risk_plus_durable_equity_drawdown",
        )
        self.assertEqual(result["risk_limits"]["per_trade_risk_pct"], "0.5")
        self.assertEqual(result["risk_limits"]["portfolio_open_risk_soft_target_pct"], "2.0")
        self.assertEqual(result["risk_limits"]["portfolio_open_risk_emergency_lock_pct"], "5.0")
        self.assertEqual(
            result["risk_limits"]["aggregate_risk_size_scaling_pct"],
            {"1.0": "0.90", "2.0": "0.80", "3.0": "0.65", "4.0": "0.50"},
        )
        self.assertIsNone(result["risk_limits"]["max_single_position_notional_pct"])
        self.assertGreater(Decimal(result["notional_usdt"]), Decimal("1000"))
        self.assertEqual(result["existing_open_risk_usdt"], "0")
        self.assertTrue(result["risk_decision"]["approved"])
        self.assertGreater(Decimal(result["quantity_contracts"]), Decimal("20"))
        self.assertEqual(result["risk_limits"]["margin_headroom_reserve_multiple"], "1.20")
        self.assertGreaterEqual(
            Decimal(result["financial_advice"]["margin_headroom_multiple"]),
            Decimal("1.20"),
        )
        self.assertEqual(result["minimum_net_reward_risk_ratio"], "2.0")
        self.assertEqual(result["funding_period_hours"], "8")
        self.assertEqual(result["funding_periods_assumed"], 3)
        self.assertEqual(result["funding_horizon_hours"], "24")
        self.assertGreater(result["funding_next_time_ms"], int(__import__("time").time() * 1000))
        self.assertGreaterEqual(Decimal(result["estimated_net_reward_risk_ratio"]), Decimal("2.0"))
        self.assertEqual(result["daily_pnl_usdt"], "DISABLED")
        self.assertEqual(result["financial_advice"]["engine"], "SAMER_DETERMINISTIC_FINANCIAL_ADVISOR")
        self.assertTrue(result["financial_advice"]["advisory_only"])
        self.assertEqual(result["financial_advice"]["execution_authority"], "NONE")
        self.assertIn(result["financial_advice"]["verdict"], {"FAVORABLE", "CAUTION", "UNFAVORABLE"})

    def test_invalid_exchange_order_intent_becomes_preflight_blocker(self):
        with self.assertRaisesRegex(
            LiveSignalPreflightError,
            "exchange_order_intent_invalid:invalid_futures_symbol",
        ):
            _prepare_order_intent_safely(
                symbol="not-a-contract",
                side="BUY",
                order_type="MARKET",
                quantity="1",
                client_order_id="SAMER-PREFLIGHT",
                filters=None,
            )

    def test_commission_rates_use_authenticated_taker_rates(self):
        self.assertEqual(
            _commission_rates({
                "code": 200,
                "openTakerFee": "0.0001",
                "closeTakerFee": "0.0004",
            }),
            (Decimal("0.0001"), Decimal("0.0004")),
        )

    def test_net_trade_cost_estimates_include_fees_slippage_and_funding(self):
        common = dict(
            entry=Decimal("100"), stop=Decimal("95"), target=Decimal("110"),
            quantity=Decimal("2"), open_fee_rate=Decimal("0.001"),
            close_fee_rate=Decimal("0.001"), funding_rate=Decimal("0.0001"),
            funding_periods=3, slippage_rate=Decimal("0.001"),
        )
        long = _net_trade_cost_estimates(side="LONG", **common)
        short = _net_trade_cost_estimates(side="SHORT", **common)
        self.assertGreater(long["funding_cost_usdt"], Decimal("0"))
        self.assertEqual(short["funding_cost_usdt"], Decimal("0"))
        self.assertLess(short["funding_cashflow_signed_usdt"], Decimal("0"))
        self.assertLess(long["net_reward_usdt"], long["gross_reward_usdt"])
        self.assertGreater(long["net_loss_usdt"], long["gross_loss_usdt"])
        short_without_funding = _net_trade_cost_estimates(
            side="SHORT", **{**common, "funding_rate": Decimal("0")}
        )
        # Favorable funding is not guaranteed income and must not inflate expected RR.
        self.assertEqual(short["net_reward_usdt"], short_without_funding["net_reward_usdt"])
        long_with_favorable_funding = _net_trade_cost_estimates(
            side="LONG", **{**common, "funding_rate": Decimal("-0.0001")}
        )
        long_without_funding = _net_trade_cost_estimates(
            side="LONG", **{**common, "funding_rate": Decimal("0")}
        )
        self.assertEqual(
            long_with_favorable_funding["net_reward_usdt"],
            long_without_funding["net_reward_usdt"],
        )
        self.assertEqual(long_with_favorable_funding["funding_cost_usdt"], Decimal("0"))

    def test_net_trade_cost_estimates_reject_invalid_funding_and_slippage(self):
        common = dict(
            side="LONG", entry=Decimal("100"), stop=Decimal("95"),
            target=Decimal("110"), quantity=Decimal("1"),
            open_fee_rate=Decimal("0.001"), close_fee_rate=Decimal("0.001"),
            funding_rate=Decimal("0"), funding_periods=2,
        )
        with self.assertRaisesRegex(LiveSignalPreflightError, "invalid_slippage_rate"):
            _net_trade_cost_estimates(**common, slippage_rate=Decimal("1"))

    def test_commission_rates_fail_closed_when_missing_or_invalid(self):
        with self.assertRaisesRegex(LiveSignalPreflightError, "invalid_open_taker_fee"):
            _commission_rates({"code": 200, "closeTakerFee": "0.0004"})

    def test_symbol_leverage_accepts_toobit_setting_at_three_x(self):
        self.assertEqual(
            _validate_symbol_leverage(
                [{"symbolId": "NEAR-SWAP-USDT", "leverage": "3"}],
                "NEAR-SWAP-USDT",
            ),
            Decimal("3"),
        )

    def test_symbol_leverage_rejects_zero_setting(self):
        with self.assertRaisesRegex(LiveSignalPreflightError, "invalid_configured_symbol_leverage"):
            _validate_symbol_leverage(
                [{"symbolId": "NEAR-SWAP-USDT", "leverage": "0"}],
                "NEAR-SWAP-USDT",
            )

    def test_symbol_leverage_accepts_account_owner_setting_above_three_x(self):
        self.assertEqual(
            _validate_symbol_leverage(
                [{"symbolId": "NEAR-SWAP-USDT", "leverage": "10"}],
                "NEAR-SWAP-USDT",
            ),
            Decimal("10"),
        )

    def test_symbol_leverage_rejects_missing_or_ambiguous_setting(self):
        with self.assertRaisesRegex(LiveSignalPreflightError, "symbol_leverage_setting_missing_or_ambiguous"):
            _validate_symbol_leverage([], "NEAR-SWAP-USDT")

    def test_funding_period_count_uses_live_toobit_interval_and_next_settlement(self):
        now_ms = 1_800_000_000_000
        next_ms = now_ms + 60 * 60 * 1000
        count_8h, hours_8h, _ = _funding_periods_from_exchange(
            "8H", next_ms, now_ms=now_ms, minimum_periods=3
        )
        count_4h, hours_4h, _ = _funding_periods_from_exchange(
            4, next_ms, now_ms=now_ms, minimum_periods=3
        )
        count_1h, hours_1h, _ = _funding_periods_from_exchange(
            "1", next_ms, now_ms=now_ms, minimum_periods=3
        )
        self.assertEqual((count_8h, hours_8h), (3, Decimal("8")))
        self.assertEqual((count_4h, hours_4h), (6, Decimal("4")))
        self.assertEqual((count_1h, hours_1h), (24, Decimal("1")))

    def test_funding_period_count_fails_closed_for_missing_or_invalid_exchange_schedule(self):
        now_ms = 1_800_000_000_000
        for period, next_time in ((None, now_ms + 1000), ("8H", None), ("0H", now_ms + 1000), ("8H", now_ms)):
            with self.subTest(period=period, next_time=next_time):
                with self.assertRaises(LiveSignalPreflightError):
                    _funding_periods_from_exchange(
                        period, next_time, now_ms=now_ms, minimum_periods=3
                    )

    def test_funding_observation_age_accepts_fresh_service_receipt(self):
        self.assertLessEqual(
            bridge._validated_funding_observation_age(100000, 110000),
            Decimal("10"),
        )

    def test_funding_observation_age_rejects_stale_receipt(self):
        with self.assertRaisesRegex(LiveSignalPreflightError, "stale_funding_observation"):
            bridge._validated_funding_observation_age(100000, 140001)

    def test_funding_observation_age_rejects_missing_or_invalid_receipt(self):
        for value in (None, 0, "bad"):
            with self.subTest(value=value):
                with self.assertRaises(LiveSignalPreflightError):
                    bridge._validated_funding_observation_age(value, 110000)

    def test_funding_observation_age_rejects_future_receipt(self):
        with self.assertRaisesRegex(LiveSignalPreflightError, "invalid_funding_observation_timestamp"):
            bridge._validated_funding_observation_age(120001, 110000)

    async def test_live_preflight_rejects_missing_funding_timestamp_before_network(self):
        with patch.object(bridge.httpx, "AsyncClient", side_effect=AssertionError("network must not be called")):
            with self.assertRaisesRegex(LiveSignalPreflightError, "invalid_funding_observed_at_ms"):
                await prepare_live_signal({
                    "symbol": "NEAR-SWAP-USDT", "side": "LONG",
                    "entry_price": "50000", "atr": "500",
                    "funding_rate": "0.0001",
                })

    async def test_live_preflight_rejects_stale_funding_timestamp_before_network(self):
        stale_ms = int(__import__("time").time() * 1000) - 31000
        with patch.object(bridge.httpx, "AsyncClient", side_effect=AssertionError("network must not be called")):
            with self.assertRaisesRegex(LiveSignalPreflightError, "stale_funding_observation"):
                await prepare_live_signal({
                    "symbol": "NEAR-SWAP-USDT", "side": "LONG",
                    "entry_price": "50000", "atr": "500",
                    "funding_rate": "0.0001",
                    "funding_observed_at_ms": stale_ms,
                })

    async def test_live_preflight_rejects_future_funding_timestamp_before_network(self):
        future_ms = int(__import__("time").time() * 1000) + 6000
        with patch.object(bridge.httpx, "AsyncClient", side_effect=AssertionError("network must not be called")):
            with self.assertRaisesRegex(LiveSignalPreflightError, "invalid_funding_observation_timestamp"):
                await prepare_live_signal({
                    "symbol": "NEAR-SWAP-USDT", "side": "LONG",
                    "entry_price": "50000", "atr": "500",
                    "funding_rate": "0.0001",
                    "funding_observed_at_ms": future_ms,
                })

    def test_exchange_minimum_advice_is_hypothetical_and_non_executable(self):
        result = _build_exchange_minimum_advice(
            symbol="NEAR-SWAP-USDT",
            side="LONG",
            minimum_underlying=Decimal("6"),
            entry=Decimal("100"),
            stop=Decimal("95"),
            target=Decimal("112.5"),
            open_fee_rate=Decimal("0.001"),
            close_fee_rate=Decimal("0.001"),
            funding_rate=Decimal("0"),
            funding_periods=3,
            slippage_rate=Decimal("0.001"),
            available_margin=Decimal("500"),
            configured_leverage=Decimal("5"),
            equity=Decimal("1000"),
            per_trade_budget=Decimal("10"),
            existing_open_risk=Decimal("5"),
            portfolio_open_risk_pct=Decimal("0.03"),
            single_position_notional_pct=Decimal("0.50"),
        )
        self.assertTrue(result["advisory_only"])
        self.assertEqual(result["advisory_context"], "HYPOTHETICAL_EXCHANGE_MINIMUM")
        self.assertFalse(result["executable"])
        self.assertEqual(result["execution_authority"], "NONE")
        self.assertEqual(result["hypothetical_minimum_notional_usdt"], "600")
        self.assertIn("single_position_notional_limit_exceeded", result["concerns"])

    def test_snapshot_fetch_duration_accepts_fresh_exchange_reads(self):
        self.assertEqual(_validated_snapshot_fetch_duration(10.0, 18.5), Decimal("8.5"))

    def test_snapshot_fetch_duration_rejects_slow_exchange_reads(self):
        with self.assertRaisesRegex(LiveSignalPreflightError, "account_snapshot_fetch_too_slow"):
            _validated_snapshot_fetch_duration(10.0, 26.0)

    def test_snapshot_fetch_duration_rejects_invalid_clock_values(self):
        with self.assertRaisesRegex(LiveSignalPreflightError, "invalid_snapshot_fetch_duration"):
            _validated_snapshot_fetch_duration(20.0, 19.0)


if __name__ == "__main__":
    unittest.main()
