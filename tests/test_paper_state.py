import unittest
import math
from unittest.mock import AsyncMock, Mock, patch
from fastapi import HTTPException
import httpx

from app import main


def valid_snapshot():
    return {
        "enabled": True,
        "initial_balance": 10000.0,
        "balance": 9990.0,
        "equity": 9990.0,
        "positions": {},
        "trades": [],
        "events": [],
        "day": "2026-12-19",
        "day_start": 10000.0,
        "locked": False,
        "last_scan": None,
        "last_error": None,
        "scanned": 0,
        "scan_skipped": 0,
    }


class CandleSequenceQualityTests(unittest.TestCase):
    def test_contiguous_fresh_candles_are_ok(self):
        result = main.candle_sequence_quality([{"time": 1000}, {"time": 2000}, {"time": 3000}], 1000, 4000)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["gap_count"], 0)
        self.assertFalse(result["stale"])

    def test_missing_interval_marks_series_degraded(self):
        result = main.candle_sequence_quality([{"time": 1000}, {"time": 3000}], 1000, 4000)
        self.assertEqual(result["status"], "degraded")
        self.assertEqual(result["gaps"][0]["missing_intervals"], 1)

    def test_stale_last_candle_marks_series_degraded(self):
        result = main.candle_sequence_quality([{"time": 1000}, {"time": 2000}], 1000, 5001)
        self.assertTrue(result["stale"])

    def test_non_chronological_series_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "strictly_chronological"):
            main.candle_sequence_quality([{"time": 2000}, {"time": 1000}], 1000, 3000)

    def test_invalid_interval_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "interval_ms"):
            main.candle_sequence_quality([], 0, 1)

    def test_boolean_candle_timestamp_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "invalid_candle_timestamp"):
            main.candle_sequence_quality([{"time": True}], 1000, 3000)

    def test_non_finite_candle_timestamp_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "invalid_candle_timestamp"):
            main.candle_sequence_quality([{"time": float("nan")}], 1000, 3000)

    def test_fractional_candle_timestamp_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "invalid_candle_timestamp"):
            main.candle_sequence_quality([{"time": 1000.5}], 1000, 3000)

    def test_non_object_candle_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "invalid_candle"):
            main.candle_sequence_quality([None], 1000, 3000)

    def test_off_grid_candle_timestamps_are_degraded(self):
        result = main.candle_sequence_quality([{"time": 1500}, {"time": 2500}], 1000, 4000)
        self.assertEqual(result["status"], "degraded")
        self.assertEqual(result["misaligned_candle_count"], 2)

    def test_not_yet_closed_candle_is_degraded(self):
        result = main.candle_sequence_quality([{"time": 1000}, {"time": 2000}], 1000, 2500)
        self.assertTrue(result["future_candle"])
        self.assertEqual(result["status"], "degraded")

    def test_multiple_missing_intervals_are_counted(self):
        result = main.candle_sequence_quality(
            [{"time": 1000}, {"time": 5000}], 1000, 6000
        )
        self.assertEqual(result["gap_count"], 1)
        self.assertEqual(result["gaps"][0]["missing_intervals"], 3)

    def test_empty_series_is_stale_and_degraded(self):
        result = main.candle_sequence_quality([], 1000, 5000)
        self.assertEqual(result["status"], "degraded")
        self.assertTrue(result["stale"])

class PaperSnapshotValidationTests(unittest.TestCase):
    def test_valid_snapshot_is_accepted(self):
        self.assertEqual(main.validate_paper_snapshot(valid_snapshot())["balance"], 9990.0)

    def test_non_object_is_rejected(self):
        with self.assertRaises(ValueError):
            main.validate_paper_snapshot([])

    def test_missing_required_field_is_rejected(self):
        data = valid_snapshot()
        del data["positions"]
        with self.assertRaises(ValueError):
            main.validate_paper_snapshot(data)

    def test_nan_balance_is_rejected(self):
        data = valid_snapshot()
        data["balance"] = float("nan")
        with self.assertRaises(ValueError):
            main.validate_paper_snapshot(data)

    def test_invalid_collection_is_rejected(self):
        data = valid_snapshot()
        data["trades"] = {}
        with self.assertRaises(ValueError):
            main.validate_paper_snapshot(data)


    def test_negative_market_confirmation_counter_is_rejected(self):
        data = valid_snapshot()
        data["signals_rejected"] = -1
        with self.assertRaises(ValueError):
            main.validate_paper_snapshot(data)

    def test_negative_scan_skipped_counter_is_rejected(self):
        data = valid_snapshot()
        data["scan_skipped"] = -1
        with self.assertRaises(ValueError):
            main.validate_paper_snapshot(data)

    def test_snapshot_rejects_invalid_round_robin_cursor_symbol(self):
        data = valid_snapshot()
        data["scan_after_symbol"] = "../invalid"
        with self.assertRaisesRegex(ValueError, "snapshot_invalid_scan_after_symbol"):
            main.validate_paper_snapshot(data)

    def test_paper_open_rejects_non_finite_or_invalid_order_inputs(self):
        old = {key: main.PAPER[key] for key in ("positions", "balance", "enabled", "locked", "equity")}
        try:
            main.PAPER["positions"] = {}
            main.PAPER["balance"] = 10000.0
            main.PAPER["equity"] = 10000.0
            main.PAPER["enabled"] = True
            main.PAPER["locked"] = False
            main.paper_open("BTC-SWAP-USDT", "LONG", float("nan"), 1.0)
            main.paper_open("BTC-SWAP-USDT", "LONG", 100.0, float("inf"))
            main.paper_open("BTC-SWAP-USDT", "BUY", 100.0, 1.0)
            self.assertEqual(main.PAPER["positions"], {})
            self.assertEqual(main.PAPER["balance"], 10000.0)
        finally:
            for key, value in old.items():
                main.PAPER[key] = value

    def test_slippage_is_adverse_for_long_and_short(self):
        reference = 100.0
        self.assertGreater(main.paper_execution_price(reference, "LONG", True), reference)
        self.assertLess(main.paper_execution_price(reference, "LONG", False), reference)
        self.assertLess(main.paper_execution_price(reference, "SHORT", True), reference)
        self.assertGreater(main.paper_execution_price(reference, "SHORT", False), reference)

    def test_paper_rank_candidates_prioritizes_quote_liquidity(self):
        ranked = main.paper_rank_candidates([(10.0, "Z-ASSET", 1.0), (30.0, "B-ASSET", 1.0), (30.0, "A-ASSET", 1.0)])
        self.assertEqual([x[1] for x in ranked], ["A-ASSET", "B-ASSET", "Z-ASSET"])

    def test_scan_rotation_covers_entire_universe_without_duplicates(self):
        universe = [(float(100 - i), f"ASSET-{i}", 1.0) for i in range(19)]
        cursor = 0
        seen = []
        for _ in range(3):
            batch, cursor = main.paper_select_batch(universe, cursor, 8)
            seen.extend(item[1] for item in batch)
        self.assertEqual(len(seen), 19)
        self.assertEqual(len(set(seen)), 19)

    def test_scan_rotation_stops_at_end_then_restarts(self):
        universe = [(1.0, f"ASSET-{i}", 1.0) for i in range(10)]
        batch, next_cursor = main.paper_select_batch(universe, 8, 8)
        self.assertEqual([x[1] for x in batch], ["ASSET-8", "ASSET-9"])
        self.assertEqual(next_cursor, 0)

    def test_symbol_rotation_is_stable_when_liquidity_ranking_changes(self):
        first = [(90.0, "C-COIN", 1.0), (100.0, "A-COIN", 1.0),
                 (80.0, "D-COIN", 1.0), (95.0, "B-COIN", 1.0)]
        batch1, cursor1 = main.paper_select_batch_after_symbol(first, "", 2)
        self.assertEqual({item[1] for item in batch1}, {"A-COIN", "B-COIN"})
        changed = [(200.0, "D-COIN", 1.0), (300.0, "C-COIN", 1.0),
                   (400.0, "B-COIN", 1.0), (500.0, "A-COIN", 1.0)]
        batch2, cursor2 = main.paper_select_batch_after_symbol(changed, cursor1, 2)
        self.assertEqual({item[1] for item in batch2}, {"C-COIN", "D-COIN"})
        batch3, _ = main.paper_select_batch_after_symbol(changed, cursor2, 2)
        self.assertEqual({item[1] for item in batch3}, {"A-COIN", "B-COIN"})

class MarketConfirmationTests(unittest.TestCase):
    def test_long_requires_buy_side_orderbook_confirmation(self):
        result = main.market_confirmation_decision("LONG", 0.20, 0.0001, 0.55)
        self.assertTrue(result["eligible"])

    def test_short_requires_sell_side_orderbook_confirmation(self):
        result = main.market_confirmation_decision("SHORT", -0.20, -0.0001, 0.45)
        self.assertTrue(result["eligible"])

    def test_missing_or_stale_orderbook_fails_closed(self):
        result = main.market_confirmation_decision("LONG", None, 0.0, 0.5)
        self.assertFalse(result["eligible"])
        self.assertEqual(result["reason"], "ORDERBOOK_UNAVAILABLE")

    def test_crowded_long_funding_and_positioning_blocks_long(self):
        result = main.market_confirmation_decision("LONG", 0.20, 0.001, 0.80)
        self.assertFalse(result["eligible"])

    def test_opposing_orderbook_blocks_entry(self):
        result = main.market_confirmation_decision("LONG", -0.25, 0.0, 0.5)
        self.assertFalse(result["eligible"])
    def test_open_interest_and_price_buildup_confirms_long(self):
        result = main.market_confirmation_decision("LONG", 0.20, 0.0, 0.5, 1.2, 0.6)
        self.assertTrue(result["eligible"])
        self.assertEqual(result["oi_signal"], "POSITION_BUILDUP_CONFIRMS")

    def test_open_interest_buildup_against_direction_reduces_score(self):
        result = main.market_confirmation_decision("LONG", 0.20, 0.0, 0.5, 1.2, -0.6)
        self.assertFalse(result["eligible"])
        self.assertEqual(result["oi_signal"], "POSITION_BUILDUP_OPPOSES")

    def test_open_interest_parser_accepts_supported_response_envelopes(self):
        symbol = "BTC-SWAP-USDT"
        payloads = [
            {"openInterestList": [{"symbol": symbol, "size": "123.45"}]},
            {"symbol": symbol, "size": "123.45"},
            {"data": {"symbol": symbol, "size": "123.45"}},
            {"data": [{"symbol": symbol, "size": "123.45"}]},
            [{"symbol": symbol, "size": "123.45"}],
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                self.assertEqual(main.parse_open_interest_value(payload, symbol), 123.45)

    def test_open_interest_parser_rejects_mismatched_or_ambiguous_data(self):
        symbol = "BTC-SWAP-USDT"
        self.assertIsNone(main.parse_open_interest_value(
            {"openInterestList": [{"symbol": "ETH-SWAP-USDT", "size": "123.45"}]}, symbol
        ))
        self.assertIsNone(main.parse_open_interest_value(
            {"openInterestList": [
                {"symbol": symbol, "size": "123.45"},
                {"symbol": symbol, "size": "124.00"},
            ]}, symbol
        ))
        self.assertIsNone(main.parse_open_interest_value(
            {"symbol": symbol, "size": "0"}, symbol
        ))
        self.assertIsNone(main.parse_open_interest_value(
            {"symbol": symbol, "size": "NaN"}, symbol
        ))
        self.assertIsNone(main.parse_open_interest_value(None, symbol))

    def test_open_interest_history_requires_two_samples_and_minimum_gap(self):
        old = main.PAPER.get("oi_history", {})
        try:
            main.PAPER["oi_history"] = {}
            self.assertIsNone(main.update_oi_history("TEST-SWAP-USDT", 100, 100, 1_000_000))
            fast_revisit = main.update_oi_history("TEST-SWAP-USDT", 101, 101, 1_100_000)
            self.assertIsNotNone(fast_revisit)
            self.assertGreater(fast_revisit["oi_change_pct"], 0)
            self.assertEqual(len(main.PAPER["oi_history"]["TEST-SWAP-USDT"]), 1)
            trend = main.update_oi_history("TEST-SWAP-USDT", 102, 102, 1_400_000)
            self.assertIsNotNone(trend)
            self.assertGreater(trend["oi_change_pct"], 0)
            self.assertEqual(len(main.PAPER["oi_history"]["TEST-SWAP-USDT"]), 2)
        finally:
            main.PAPER["oi_history"] = old

    def test_open_interest_history_snapshot_accepts_full_rolling_window(self):
        data = valid_snapshot()
        data["oi_history"] = {
            "BTC-SWAP-USDT": [
                {"time_ms": 1_000_000 + i * 300_000, "open_interest": 100 + i, "price": 100 + i}
                for i in range(24)
            ]
        }
        restored = main.validate_paper_snapshot(data)
        self.assertEqual(len(restored["oi_history"]["BTC-SWAP-USDT"]), 24)

    def test_open_interest_history_snapshot_rejects_more_than_rolling_window(self):
        data = valid_snapshot()
        data["oi_history"] = {
            "BTC-SWAP-USDT": [
                {"time_ms": 1_000_000 + i * 300_000, "open_interest": 100 + i, "price": 100 + i}
                for i in range(25)
            ]
        }
        with self.assertRaisesRegex(ValueError, "snapshot_invalid_oi_history"):
            main.validate_paper_snapshot(data)

    def test_invalid_open_interest_history_snapshot_is_rejected(self):
        data = valid_snapshot()
        data["oi_history"] = {"BTC-SWAP-USDT": [{"time_ms": 1, "open_interest": -1, "price": 100}]}
        with self.assertRaises(ValueError):
            main.validate_paper_snapshot(data)

    def test_trade_flow_confirms_and_opposes_direction(self):
        confirms = main.market_confirmation_decision("LONG", 0.20, 0.0, 0.5, None, None, 0.20)
        opposes = main.market_confirmation_decision("LONG", 0.20, 0.0, 0.5, None, None, -0.20)
        self.assertTrue(confirms["eligible"])
        self.assertEqual(confirms["trade_flow_signal"], "CONFIRMS")
        self.assertFalse(opposes["eligible"])
        self.assertEqual(opposes["trade_flow_signal"], "OPPOSES")

    def test_fresh_high_impact_news_blocks_entry(self):
        result = main.market_confirmation_decision(
            "LONG", 0.20, 0.0, 0.5, None, None, 0.20, {"blocked": True}
        )
        self.assertFalse(result["eligible"])
        self.assertEqual(result["reason"], "FRESH_HIGH_IMPACT_NEWS")

    def test_funding_pnl_sign_is_correct_for_long_and_short(self):
        self.assertAlmostEqual(main.funding_pnl_pct("LONG", [0.001]), -0.1)
        self.assertAlmostEqual(main.funding_pnl_pct("SHORT", [0.001]), 0.1)
        self.assertAlmostEqual(main.funding_pnl_pct("LONG", [-0.001]), 0.1)

    def test_paper_funding_settlement_is_applied_once(self):
        old_balance = main.PAPER["balance"]
        old_count = main.PAPER.get("funding_settlements", 0)
        old_pnl = main.PAPER.get("funding_pnl", 0.0)
        try:
            main.PAPER["balance"] = 10000.0
            main.PAPER["funding_settlements"] = 0
            main.PAPER["funding_pnl"] = 0.0
            position = {
                "symbol": "BTC-SWAP-USDT", "side": "LONG", "notional": 1000.0,
                "opened_at": "2026-01-01T00:00:00+00:00",
                "funding_applied_ids": [], "funding_pnl": 0.0,
            }
            rows = [{"id": "fund-1", "settleTime": 1767312000000, "settleRate": "0.001"}]
            first = main.apply_paper_funding(position, rows, 1767315600000)
            second = main.apply_paper_funding(position, rows, 1767315600000)
            self.assertAlmostEqual(first, -1.0)
            self.assertEqual(second, 0.0)
            self.assertAlmostEqual(main.PAPER["balance"], 9999.0)
            self.assertEqual(main.PAPER["funding_settlements"], 1)
        finally:
            main.PAPER["balance"] = old_balance
            main.PAPER["funding_settlements"] = old_count
            main.PAPER["funding_pnl"] = old_pnl

    def test_central_bank_news_is_classified_and_blocks_new_entries(self):
        old_cache = main.INTELLIGENCE_CACHE.get("news")
        try:
            now = main.datetime(2026, 12, 19, 12, 0, tzinfo=main.timezone.utc)
            title = "Bank of Japan announces monetary policy decision"
            tags = main.classify_headline(title)
            self.assertIn("central_banks", tags)
            main.INTELLIGENCE_CACHE["news"] = {"status": "connected", "feeds_connected": 7, "items": [{
                "title": title, "published_ts": "2026-12-19T11:30:00+00:00",
                "tags": tags, "source": "Bank of Japan", "url": "https://www.boj.or.jp/"
            }]}
            self.assertTrue(main.news_risk_for_symbol("BTC-SWAP-USDT", now)["blocked"])
        finally:
            main.INTELLIGENCE_CACHE["news"] = old_cache

    def test_fresh_relevant_news_is_detected_but_old_news_is_not(self):
        old_cache = main.INTELLIGENCE_CACHE.get("news")
        try:
            now = main.datetime(2026, 12, 19, 12, 0, tzinfo=main.timezone.utc)
            main.INTELLIGENCE_CACHE["news"] = {"status": "connected", "feeds_connected": 7, "items": [{
                "title": "Federal Reserve interest rate decision",
                "published_ts": "2026-12-19T11:30:00+00:00",
                "tags": ["rates"], "source": "Test", "url": "https://example.com"
            }]}
            self.assertTrue(main.news_risk_for_symbol("BTC-SWAP-USDT", now)["blocked"])
            main.INTELLIGENCE_CACHE["news"]["items"][0]["published_ts"] = "2026-12-19T08:00:00+00:00"
            self.assertFalse(main.news_risk_for_symbol("BTC-SWAP-USDT", now)["blocked"])
        finally:
            main.INTELLIGENCE_CACHE["news"] = old_cache

    def test_paper_performance_metrics_include_funding_in_trade_net(self):
        old_trades = main.PAPER["trades"]
        try:
            main.PAPER["trades"] = [
                {"exit_time": "2026-01-02T00:00:00+00:00", "net_pnl": 12.0, "fees": 1.0, "funding_pnl": 2.0},
                {"exit_time": "2026-01-03T00:00:00+00:00", "net_pnl": -4.0, "fees": 1.0, "funding_pnl": -1.0},
            ]
            metrics = main.paper_performance_metrics()
            self.assertEqual(metrics["closed_trades"], 2)
            self.assertEqual(metrics["realized_net_pnl"], 8.0)
            self.assertEqual(metrics["funding_pnl"], 1.0)
            self.assertEqual(metrics["win_rate_pct"], 50.0)
        finally:
            main.PAPER["trades"] = old_trades

    def test_new_entries_block_when_legacy_portfolio_risk_exceeds_cap(self):
        old_positions = main.PAPER["positions"]
        old_equity = main.PAPER["equity"]
        old_enabled = main.PAPER["enabled"]
        old_locked = main.PAPER["locked"]
        try:
            main.PAPER["positions"] = {"LEGACY": {"risk_amount": 151.0, "notional": 0.0}}
            main.PAPER["equity"] = 10000.0
            main.PAPER["enabled"] = True
            main.PAPER["locked"] = False
            main.paper_open("NEW-SWAP-USDT", "LONG", 100.0, 1.0)
            self.assertNotIn("NEW-SWAP-USDT", main.PAPER["positions"])
        finally:
            main.PAPER["positions"] = old_positions
            main.PAPER["equity"] = old_equity
            main.PAPER["enabled"] = old_enabled
            main.PAPER["locked"] = old_locked

    def test_status_reports_estimated_full_universe_rotation(self):
        old_count = main.PAPER.get("universe_count", 0)
        try:
            main.PAPER["universe_count"] = 915
            status = main.asyncio.run(main.paper_status())
            self.assertEqual(status["rotation_batch_size"], main.PAPER_SCAN_LIMIT)
            self.assertEqual(
                status["rotation_estimated_minutes"],
                math.ceil(915 / main.PAPER_SCAN_LIMIT),
            )
        finally:
            main.PAPER["universe_count"] = old_count

    def test_status_reports_portfolio_risk_cap_breach(self):
        old_positions = main.PAPER["positions"]
        old_equity = main.PAPER["equity"]
        old_balance = main.PAPER["balance"]
        old_day_start = main.PAPER["day_start"]
        try:
            main.PAPER["positions"] = {"LEGACY": {"risk_amount": 200.0, "unrealized_pnl": 0.0}}
            main.PAPER["equity"] = 10000.0
            main.PAPER["balance"] = 10000.0
            main.PAPER["day_start"] = 10000.0
            status = main.asyncio.run(main.paper_status())
            self.assertTrue(status["portfolio_risk_over_cap"])
            self.assertTrue(status["new_entries_blocked_by_portfolio_risk"])
            self.assertEqual(status["portfolio_open_risk_cap_amount"], 150.0)
        finally:
            main.PAPER["positions"] = old_positions
            main.PAPER["equity"] = old_equity
            main.PAPER["balance"] = old_balance
            main.PAPER["day_start"] = old_day_start

    def test_funding_pnl_snapshot_must_be_finite(self):
        data = valid_snapshot()
        data["funding_pnl"] = float("nan")
        with self.assertRaises(ValueError):
            main.validate_paper_snapshot(data)

    def _valid_open_position(self, side="LONG"):
        entry = 100.0
        return {
            "symbol": "BTC-SWAP-USDT", "side": side,
            "entry_price": entry, "quantity": 1.0, "notional": 100.0,
            "risk_amount": 1.0,
            "stop_loss": 99.0 if side == "LONG" else 101.0,
            "take_profit": 102.0 if side == "LONG" else 98.0,
            "unrealized_pnl": 0.0,
            "opened_at": "2026-12-19T00:00:00+00:00",
            "funding_applied_ids": [],
        }

    def test_valid_long_and_short_positions_are_accepted(self):
        for side in ("LONG", "SHORT"):
            data = valid_snapshot()
            data["positions"] = {"BTC-SWAP-USDT": self._valid_open_position(side)}
            self.assertIn("BTC-SWAP-USDT", main.validate_paper_snapshot(data)["positions"])

    def test_snapshot_rejects_non_finite_open_position_quantity(self):
        data = valid_snapshot()
        position = self._valid_open_position()
        position["quantity"] = float("nan")
        data["positions"] = {"BTC-SWAP-USDT": position}
        with self.assertRaisesRegex(ValueError, "snapshot_invalid_position_quantity"):
            main.validate_paper_snapshot(data)

    def test_snapshot_rejects_inverted_long_stop_and_target(self):
        data = valid_snapshot()
        position = self._valid_open_position("LONG")
        position["stop_loss"] = 101.0
        data["positions"] = {"BTC-SWAP-USDT": position}
        with self.assertRaisesRegex(ValueError, "snapshot_invalid_long_price_levels"):
            main.validate_paper_snapshot(data)

    def test_snapshot_rejects_position_notional_mismatch(self):
        data = valid_snapshot()
        position = self._valid_open_position("LONG")
        position["quantity"] = 10.0
        data["positions"] = {"BTC-SWAP-USDT": position}
        with self.assertRaisesRegex(ValueError, "snapshot_position_notional_mismatch"):
            main.validate_paper_snapshot(data)

    def test_snapshot_rejects_risk_exceeding_position_notional(self):
        data = valid_snapshot()
        position = self._valid_open_position("LONG")
        position["risk_amount"] = 101.1
        data["positions"] = {"BTC-SWAP-USDT": position}
        with self.assertRaisesRegex(ValueError, "snapshot_position_risk_exceeds_notional"):
            main.validate_paper_snapshot(data)

    def test_snapshot_rejects_position_key_symbol_mismatch(self):
        data = valid_snapshot()
        data["positions"] = {"ETH-SWAP-USDT": self._valid_open_position()}
        with self.assertRaisesRegex(ValueError, "snapshot_invalid_position"):
            main.validate_paper_snapshot(data)

    def test_snapshot_rejects_invalid_position_open_timestamp(self):
        data = valid_snapshot()
        position = self._valid_open_position()
        position["opened_at"] = "not-a-date"
        data["positions"] = {"BTC-SWAP-USDT": position}
        with self.assertRaisesRegex(ValueError, "snapshot_invalid_position_opened_at"):
            main.validate_paper_snapshot(data)

    def test_closed_trade_and_event_share_fully_costed_net_pnl(self):
        keys = ("positions", "trades", "events", "balance", "equity")
        old = {key: main.PAPER[key] for key in keys}
        try:
            main.PAPER["positions"] = {
                "BTC-SWAP-USDT": {
                    "symbol": "BTC-SWAP-USDT", "side": "LONG",
                    "entry_price": 100.0, "quantity": 1.0,
                    "fee_bps": 5.0, "entry_fee": 0.05, "funding_pnl": 0.25,
                }
            }
            main.PAPER["trades"] = []
            main.PAPER["events"] = []
            # Simulate the account after the entry fee and funding cashflow
            # have already been booked, as happens during normal paper execution.
            main.PAPER["balance"] = 10000.0 - 0.05 + 0.25
            main.PAPER["equity"] = main.PAPER["balance"]
            main.paper_close("BTC-SWAP-USDT", 110.0, "TEST_EXIT")
            trade = main.PAPER["trades"][0]
            self.assertAlmostEqual(main.PAPER["balance"], 10000.0 + trade["net_pnl"], places=6)
            event = next(item for item in main.PAPER["events"] if item["kind"] == "closed")
            self.assertAlmostEqual(event["net_pnl"], trade["net_pnl"], places=6)
            self.assertAlmostEqual(
                trade["net_pnl"],
                trade["gross_pnl"] - trade["fees"] + trade["funding_pnl"],
                places=6,
            )
        finally:
            for key, value in old.items():
                main.PAPER[key] = value



class MarketSentimentNormalizationTests(unittest.TestCase):
    def test_valid_fear_and_greed_payload_is_normalized(self):
        result = main.normalize_market_sentiment({
            "data": [{"value": "27", "value_classification": "Fear", "timestamp": "1797638400"}]
        })
        self.assertEqual(result["status"], "connected")
        self.assertEqual(result["value"], 27)
        self.assertEqual(result["classification"], "Fear")
        self.assertIn("not an asset-specific signal", result["scope"])

    def test_invalid_sentiment_range_is_rejected(self):
        with self.assertRaises(ValueError):
            main.normalize_market_sentiment({
                "data": [{"value": "101", "value_classification": "Extreme Greed", "timestamp": "1797638400"}]
            })

    def test_missing_sentiment_data_is_rejected(self):
        with self.assertRaises(ValueError):
            main.normalize_market_sentiment({"data": []})


class NewsKeywordMatchingTests(unittest.TestCase):
    def test_missing_news_cache_fails_closed(self):
        old_cache = main.INTELLIGENCE_CACHE.get("news")
        try:
            main.INTELLIGENCE_CACHE["news"] = None
            result = main.news_risk_for_symbol("BTC-SWAP-USDT")
            self.assertTrue(result["blocked"])
            self.assertEqual(result["reason"], "NEWS_DATA_UNAVAILABLE")
            self.assertEqual(result["risk_score"], 100)
        finally:
            main.INTELLIGENCE_CACHE["news"] = old_cache

    def test_all_news_feeds_unavailable_fails_closed(self):
        old_cache = main.INTELLIGENCE_CACHE.get("news")
        try:
            main.INTELLIGENCE_CACHE["news"] = {
                "status": "unavailable", "feeds_connected": 0, "feeds_total": 7, "items": []
            }
            result = main.news_risk_for_symbol("BTC-SWAP-USDT")
            self.assertTrue(result["blocked"])
            self.assertEqual(result["reason"], "NEWS_DATA_UNAVAILABLE")
        finally:
            main.INTELLIGENCE_CACHE["news"] = old_cache

    def test_partial_news_feed_availability_still_checks_fresh_headlines(self):
        old_cache = main.INTELLIGENCE_CACHE.get("news")
        try:
            now = main.datetime(2026, 12, 19, 12, 0, tzinfo=main.timezone.utc)
            main.INTELLIGENCE_CACHE["news"] = {
                "status": "connected", "feeds_connected": 1, "feeds_total": 7,
                "items": [{
                    "title": "Federal Reserve interest rate decision",
                    "published_ts": "2026-12-19T11:30:00+00:00",
                    "tags": ["rates", "central_banks"], "source": "Test",
                    "url": "https://example.com"
                }]
            }
            result = main.news_risk_for_symbol("BTC-SWAP-USDT", now)
            self.assertEqual(result["reason"], "FRESH_HIGH_IMPACT_NEWS")
        finally:
            main.INTELLIGENCE_CACHE["news"] = old_cache

    def test_business_does_not_match_bis_acronym_inside_word(self):
        tags = main.classify_headline("Business confidence improves across major markets")
        self.assertNotIn("central_banks", tags)

    def test_bis_as_standalone_acronym_is_classified(self):
        tags = main.classify_headline("BIS publishes its annual economic report")
        self.assertIn("central_banks", tags)

    def test_war_is_not_matched_inside_award(self):
        old_cache = main.INTELLIGENCE_CACHE.get("news")
        try:
            now = main.datetime(2026, 12, 19, 12, 0, tzinfo=main.timezone.utc)
            main.INTELLIGENCE_CACHE["news"] = {"status": "connected", "feeds_connected": 7, "items": [{
                "title": "Gold industry award ceremony announced",
                "published_ts": "2026-12-19T11:30:00+00:00",
                "tags": ["gold_metals"], "source": "Test", "url": "https://example.com"
            }]}
            self.assertFalse(main.news_risk_for_symbol("XAU-SWAP-USDT", now)["blocked"])
        finally:
            main.INTELLIGENCE_CACHE["news"] = old_cache

    def test_real_high_impact_phrase_still_matches(self):
        old_cache = main.INTELLIGENCE_CACHE.get("news")
        try:
            now = main.datetime(2026, 12, 19, 12, 0, tzinfo=main.timezone.utc)
            main.INTELLIGENCE_CACHE["news"] = {"status": "connected", "feeds_connected": 7, "items": [{
                "title": "Federal Reserve interest rate decision",
                "published_ts": "2026-12-19T11:30:00+00:00",
                "tags": ["rates", "central_banks"], "source": "Test", "url": "https://example.com"
            }]}
            self.assertTrue(main.news_risk_for_symbol("BTC-SWAP-USDT", now)["blocked"])
        finally:
            main.INTELLIGENCE_CACHE["news"] = old_cache

    def test_eia_crude_inventory_headline_is_tagged_for_energy_markets(self):
        tags = main.classify_headline("EIA reports crude oil inventories")
        self.assertIn("oil_energy", tags)

    def test_fresh_eia_crude_inventory_release_blocks_new_energy_entries(self):
        old_cache = main.INTELLIGENCE_CACHE.get("news")
        try:
            now = main.datetime(2026, 12, 19, 12, 0, tzinfo=main.timezone.utc)
            title = "EIA reports crude oil inventories"
            main.INTELLIGENCE_CACHE["news"] = {"status": "connected", "feeds_connected": 7, "items": [{
                "title": title,
                "published_ts": "2026-12-19T11:30:00+00:00",
                "tags": main.classify_headline(title) + ["oil_energy"],
                "source": "US Energy Information Administration",
                "url": "https://www.eia.gov/"
            }]}
            result = main.news_risk_for_symbol("OIL-SWAP-USDT", now)
            self.assertTrue(result["blocked"])
            self.assertEqual(result["reason"], "FRESH_HIGH_IMPACT_NEWS")
        finally:
            main.INTELLIGENCE_CACHE["news"] = old_cache

    def test_energy_agency_feeds_are_present_in_official_feed_registry(self):
        feeds = {item["url"] for item in main.NEWS_FEEDS}
        self.assertIn("https://www.eia.gov/rss/press_rss.xml", feeds)
        self.assertIn("https://www.eia.gov/rss/todayinenergy.xml", feeds)

    def test_official_news_feed_registry_has_seven_sources(self):
        self.assertEqual(len(main.NEWS_FEEDS), 7)


class PublicRetryDelayTests(unittest.TestCase):
    def test_numeric_retry_after_is_honored(self):
        response = httpx.Response(429, headers={"Retry-After": "2.5"})
        self.assertEqual(main.public_retry_delay(response, 0), 2.5)

    def test_retry_after_is_capped_to_five_seconds(self):
        response = httpx.Response(503, headers={"Retry-After": "60"})
        self.assertEqual(main.public_retry_delay(response, 1), 5.0)

    def test_invalid_retry_after_uses_exponential_backoff(self):
        response = httpx.Response(429, headers={"Retry-After": "not-a-date"})
        self.assertEqual(main.public_retry_delay(response, 1), 0.8)


class MarketDataFreshnessTests(unittest.IsolatedAsyncioTestCase):
    async def _fetch_with_payloads(self, depth, ratio):
        async def fake_optional_get(path):
            if "/depth?" in path:
                return depth
            if "/contract/ticker/bookTicker?" in path:
                return []
            if "fundingRate" in path:
                return []
            if "openInterest" in path:
                return {"openInterestList": []}
            if "globalLongShortAccountRatio" in path:
                return ratio
            if "/trades?" in path:
                return []
            raise AssertionError(f"Unexpected endpoint: {path}")

        with patch.object(main, "optional_toobit_get", side_effect=fake_optional_get):
            return await main.fetch_paper_market_confirmation("BTC-SWAP-USDT")

    async def test_missing_exchange_timestamps_fail_closed(self):
        depth = {"b": [["100", "12"]], "a": [["101", "8"]]}
        ratio = [{"longAccount": "0.60", "longShortRatio": "1.5"}]
        result = await self._fetch_with_payloads(depth, ratio)
        self.assertIsNone(result["orderbook_imbalance"])
        self.assertIsNone(result["long_account"])

    async def test_fresh_timestamped_depth_and_ratio_are_accepted(self):
        now_ms = int(main.datetime.now(main.timezone.utc).timestamp() * 1000)
        depth = {"t": now_ms, "b": [["100", "12"]], "a": [["101", "8"]]}
        ratio = [{"timeStamp": now_ms, "longAccount": "0.60", "longShortRatio": "1.5"}]
        result = await self._fetch_with_payloads(depth, ratio)
        self.assertAlmostEqual(result["orderbook_imbalance"], 0.2, places=5)
        self.assertEqual(result["long_account"], 0.60)

    async def test_non_finite_depth_quantities_are_ignored(self):
        now_ms = int(main.datetime.now(main.timezone.utc).timestamp() * 1000)
        depth = {"t": now_ms, "b": [["100", "nan"], ["99", "-5"]], "a": [["101", "8"]]}
        ratio = []
        result = await self._fetch_with_payloads(depth, ratio)
        self.assertEqual(result["orderbook_imbalance"], -1.0)


class ClosedCandleValidationTests(unittest.IsolatedAsyncioTestCase):
    async def test_malformed_historical_ohlcv_rows_are_excluded(self):
        now_ms = int(main.datetime.now(main.timezone.utc).timestamp() * 1000)
        base = now_ms - 4 * 900_000
        rows = [
            [base, "100", "105", "99", "103", "12"],
            [base + 900_000, "100", "98", "99", "101", "12"],
            [base + 1_800_000, "100", "105", "99", "nan", "12"],
        ]
        async def fake_toobit_get(path):
            return rows
        with patch.object(main, "toobit_get", side_effect=fake_toobit_get):
            candles = await main.fetch_closed_candles("BTC-SWAP-USDT", "15m", limit=1)
        self.assertEqual(len(candles), 1)
        self.assertEqual(candles[0]["close"], 103.0)
        self.assertEqual(candles[0]["high"], 105.0)

    async def test_negative_volume_historical_row_is_excluded(self):
        now_ms = int(main.datetime.now(main.timezone.utc).timestamp() * 1000)
        base = now_ms - 4 * 900_000
        rows = [[base, "100", "105", "99", "103", "-1"]]
        async def fake_toobit_get(path):
            return rows
        with patch.object(main, "toobit_get", side_effect=fake_toobit_get):
            candles = await main.fetch_closed_candles("BTC-SWAP-USDT", "15m", limit=1)
        self.assertEqual(candles, [])


class PaperResumeSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_resume_fails_closed_without_restored_snapshot(self):
        old = main.PAPER.get("state_restored")
        old_enabled = main.PAPER["enabled"]
        try:
            main.PAPER["state_restored"] = False
            main.PAPER["enabled"] = False
            with self.assertRaises(HTTPException) as ctx:
                await main.paper_resume()
            self.assertEqual(ctx.exception.status_code, 503)
            self.assertFalse(main.PAPER["enabled"])
        finally:
            main.PAPER["state_restored"] = old
            main.PAPER["enabled"] = old_enabled



class LiveOnlyOiHistoryStartupTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_only_startup_does_not_overwrite_history_when_restore_fails(self):
        old_paper = dict(main.PAPER)
        old_task = main.PAPER_TASK
        running_task = Mock()
        running_task.done.return_value = False
        main.PAPER_TASK = running_task
        try:
            with patch.object(main, "_live_strategy_execution_enabled", return_value=True), \
                 patch.object(main.persistence, "sqlite_enabled", return_value=True), \
                 patch.object(main.persistence, "load_oi_history", side_effect=OSError("storage unavailable")), \
                 patch.object(main, "paper_restore", new_callable=AsyncMock) as restore_paper:
                await main.start_paper_worker()
                restore_paper.assert_not_awaited()
            self.assertEqual(main.PAPER["oi_history"], {})
            self.assertFalse(main.PAPER["oi_history_persistence_ready"])
            self.assertEqual(main.PAPER["positions"], {})
            self.assertEqual(main.PAPER["trades"], [])
        finally:
            main.PAPER.clear()
            main.PAPER.update(old_paper)
            main.PAPER_TASK = old_task

    async def test_live_only_startup_restores_only_public_oi_history(self):
        old_paper = dict(main.PAPER)
        old_task = main.PAPER_TASK
        history = {
            "BTC-SWAP-USDT": [
                {"time_ms": 1_800_000_000_000, "open_interest": 100.0, "price": 50000.0}
            ]
        }
        running_task = Mock()
        running_task.done.return_value = False
        main.PAPER_TASK = running_task
        main.PAPER["positions"] = {"SIMULATED": {"symbol": "SIMULATED"}}
        main.PAPER["trades"] = [{"symbol": "SIMULATED"}]
        try:
            with patch.object(main, "_live_strategy_execution_enabled", return_value=True), \
                 patch.object(main.persistence, "sqlite_enabled", return_value=True), \
                 patch.object(main.persistence, "load_oi_history", return_value=history) as load_oi, \
                 patch.object(main, "paper_restore", new_callable=AsyncMock) as restore_paper:
                await main.start_paper_worker()
                load_oi.assert_called_once_with()
                restore_paper.assert_not_awaited()
            self.assertEqual(main.PAPER["oi_history"], history)
            self.assertEqual(main.PAPER["positions"], {})
            self.assertEqual(main.PAPER["trades"], [])
            self.assertFalse(main.PAPER["state_restored"])
            self.assertTrue(main.PAPER["oi_history_persistence_ready"])
            self.assertEqual(main.PAPER["storage_backend"], "LIVE_ONLY_NO_PAPER_LEDGER")
        finally:
            main.PAPER.clear()
            main.PAPER.update(old_paper)
            main.PAPER_TASK = old_task



class StopPaperWorkerPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_only_shutdown_does_not_write_paper_ledger(self):
        old_task = main.PAPER_TASK
        main.PAPER_TASK = None
        try:
            with patch.object(main, "_live_strategy_execution_enabled", return_value=True), \
                 patch.object(main, "paper_persist") as persist:
                await main.stop_paper_worker()
                persist.assert_not_called()
        finally:
            main.PAPER_TASK = old_task

    async def test_paper_only_shutdown_persists_paper_state(self):
        old_task = main.PAPER_TASK
        main.PAPER_TASK = None
        try:
            with patch.object(main, "_live_strategy_execution_enabled", return_value=False), \
                 patch.object(main, "paper_persist") as persist:
                await main.stop_paper_worker()
                persist.assert_called_once_with()
        finally:
            main.PAPER_TASK = old_task


if __name__ == "__main__":
    unittest.main()



class BacktestHoldoutMetricsTests(unittest.TestCase):
    def test_summarize_backtest_trades_calculates_holdout_metrics(self):
        trades = [
            {"net_return_pct": 2.0},
            {"net_return_pct": -1.0},
            {"net_return_pct": 1.0},
        ]
        result = main.summarize_backtest_trades(trades)
        self.assertEqual(result["trades"], 3)
        self.assertEqual(result["wins"], 2)
        self.assertEqual(result["losses"], 1)
        self.assertEqual(result["win_rate_pct"], 66.67)
        self.assertAlmostEqual(result["net_compounded_return_pct"], 0.1999, places=3)
        self.assertEqual(result["position_notional_pct"], 10.0)
        self.assertEqual(result["profit_factor"], 3.0)
        self.assertGreater(result["max_drawdown_pct_closed_trade_path"], 0)

    def test_summarize_backtest_trades_handles_empty_holdout(self):
        result = main.summarize_backtest_trades([])
        self.assertEqual(result["trades"], 0)
        self.assertEqual(result["win_rate_pct"], 0.0)
        self.assertEqual(result["net_compounded_return_pct"], 0.0)
        self.assertIsNone(result["profit_factor"])


class RollingOutOfSampleEvaluationTests(unittest.TestCase):
    def test_rolling_windows_exclude_trades_that_cross_window_boundary(self):
        candles = [{"time": index * 10} for index in range(10)]
        trades = [
            {"entry_time": 10, "exit_time": 20, "net_return_pct": 1.0},
            {"entry_time": 55, "exit_time": 60, "net_return_pct": 2.0},
            {"entry_time": 55, "exit_time": 65, "net_return_pct": -1.0},
            {"entry_time": 70, "exit_time": 80, "net_return_pct": 3.0},
        ]
        result = main.rolling_out_of_sample_evaluation(
            trades, candles, initial_train_fraction=0.5, folds=2
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["folds_evaluated"], 2)
        self.assertEqual(result["windows"][0]["out_of_sample"]["trades"], 1)
        self.assertEqual(result["windows"][1]["out_of_sample"]["trades"], 1)
        self.assertEqual(result["excluded_boundary_trades"], 1)
        self.assertEqual(result["aggregated_out_of_sample"]["trades"], 2)
        stability = result["stability_summary"]
        self.assertEqual(stability["active_folds"], 2)
        self.assertEqual(stability["positive_folds"], 2)
        self.assertEqual(stability["positive_fold_rate_pct"], 100.0)
        self.assertEqual(stability["median_fold_return_pct"], 0.25)
        self.assertEqual(stability["best_fold_return_pct"], 0.3)
        self.assertEqual(stability["worst_fold_return_pct"], 0.2)
        self.assertAlmostEqual(stability["fold_return_stddev_pct"], 0.05)

    def test_rolling_evaluation_handles_insufficient_candles(self):
        result = main.rolling_out_of_sample_evaluation([], [{"time": 1}] * 5)
        self.assertEqual(result["status"], "insufficient_candles")
        self.assertEqual(result["folds_evaluated"], 0)
        self.assertEqual(result["stability_summary"]["active_folds"], 0)
        self.assertIsNone(result["stability_summary"]["positive_fold_rate_pct"])

    def test_rolling_evaluation_rejects_invalid_fold_count(self):
        candles = [{"time": index} for index in range(20)]
        with self.assertRaisesRegex(ValueError, "folds"):
            main.rolling_out_of_sample_evaluation([], candles, folds=1)


class BacktestRollingEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_backtest_endpoint_returns_five_rolling_oos_windows(self):
        candles = []
        for index in range(500):
            price = 100.0 + index * 0.1
            candles.append({
                "time": 1_700_000_000_000 + index * 900_000,
                "open": price,
                "high": price + 1.0,
                "low": price - 1.0,
                "close": price + 0.1,
                "volume": 100.0,
            })
        async def fake_candles(symbol, interval, limit=100):
            self.assertEqual(symbol, "BTC-SWAP-USDT")
            self.assertEqual(interval, "15m")
            self.assertEqual(limit, 500)
            return candles
        with patch.object(main, "fetch_closed_candles", side_effect=fake_candles):
            result = await main.backtest(
                "BTC-SWAP-USDT", interval="15m", limit=500,
                fee_bps=5.0, slippage_bps=2.0, include_funding=False
            )
        rolling = result["rolling_out_of_sample"]
        self.assertEqual(result["mode"], "HISTORICAL_BACKTEST_ONLY")
        self.assertIn("expectancy_pct_per_trade", result["metrics"])
        self.assertIn("average_win_pct", result["metrics"])
        self.assertIn("average_loss_pct", result["metrics"])
        self.assertIn("max_consecutive_losses", result["metrics"])
        self.assertIn("sharpe_ratio_per_trade", result["metrics"])
        self.assertIn("sortino_ratio_per_trade", result["metrics"])
        self.assertEqual(rolling["status"], "ok")
        self.assertEqual(rolling["folds_evaluated"], 5)
        self.assertEqual(len(rolling["windows"]), 5)
        self.assertGreater(rolling["aggregated_out_of_sample"]["trades"], 0)
        self.assertEqual(rolling["parameter_optimization"].split(";")[0], "none")


class BacktestDashboardUiTests(unittest.TestCase):
    def test_dashboard_exposes_historical_backtest_controls_and_results(self):
        dashboard = (main.ROOT / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="runBacktest"', dashboard)
        self.assertIn('id="backtestSummary"', dashboard)
        self.assertIn('id="backtestFolds"', dashboard)
        self.assertIn("rolling_out_of_sample", dashboard)
        self.assertIn("sharpe_ratio_per_trade", dashboard)
        self.assertIn("sortino_ratio_per_trade", dashboard)
        self.assertIn("expectancy_pct_per_trade", dashboard)
        self.assertIn("max_consecutive_losses", dashboard)
        self.assertIn("stability_summary", dashboard)
        self.assertIn("positive_fold_rate_pct", dashboard)
        self.assertIn("'/api/backtest/'", dashboard)
        self.assertIn("encodeURIComponent(symbol)", dashboard)

    def test_backtest_ui_keeps_real_orders_out_of_scope(self):
        dashboard = (main.ROOT / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn("هیچ سفارش واقعی ارسال نمی‌شود", dashboard)
        self.assertIn("fee_bps=5&slippage_bps=2&include_funding=true", dashboard)


class BacktestRiskMetricTests(unittest.TestCase):
    def test_summary_exposes_per_trade_risk_and_expectancy_metrics(self):
        result = main.summarize_backtest_trades([
            {"net_return_pct": 2.0},
            {"net_return_pct": -1.0},
            {"net_return_pct": 1.0},
            {"net_return_pct": -0.5},
        ])
        self.assertAlmostEqual(result["expectancy_pct_per_trade"], 0.375, places=4)
        self.assertAlmostEqual(result["average_win_pct"], 1.5, places=4)
        self.assertAlmostEqual(result["average_loss_pct"], -0.75, places=4)
        self.assertAlmostEqual(result["sharpe_ratio_per_trade"], 0.3145, places=3)
        self.assertAlmostEqual(result["sortino_ratio_per_trade"], 0.6708, places=3)
        self.assertEqual(result["max_consecutive_losses"], 1)
        self.assertEqual(result["best_trade_pct"], 2.0)
        self.assertEqual(result["worst_trade_pct"], -1.0)

    def test_summary_returns_null_ratios_for_zero_variance_or_no_downside(self):
        result = main.summarize_backtest_trades([
            {"net_return_pct": 1.0},
            {"net_return_pct": 1.0},
        ])
        self.assertIsNone(result["sharpe_ratio_per_trade"])
        self.assertIsNone(result["sortino_ratio_per_trade"])

    def test_summary_rejects_non_finite_trade_returns(self):
        with self.assertRaisesRegex(ValueError, "finite"):
            main.summarize_backtest_trades([{"net_return_pct": float("nan")}])


class DailyReportNumberSafetyTests(unittest.TestCase):
    def test_finite_report_number_accepts_finite_values(self):
        self.assertEqual(main.finite_report_number(12.5), 12.5)
        self.assertEqual(main.finite_report_number("3.25"), 3.25)

    def test_finite_report_number_rejects_non_finite_and_malformed_values(self):
        for value in (float("nan"), float("inf"), float("-inf"), "not-a-number", None, True):
            self.assertEqual(main.finite_report_number(value, default=-1.0), -1.0)


class StrategyComparisonTests(unittest.IsolatedAsyncioTestCase):
    def make_candles(self, count=240):
        candles = []
        for i in range(count):
            close = 100 + 0.12 * i + 2.0 * math.sin(i / 7.0)
            candles.append({
                "time": i * 900000,
                "open": close - 0.05,
                "high": close + 0.8,
                "low": close - 0.8,
                "close": close,
                "volume": 1000 + (i % 11) * 10,
            })
        return candles

    def test_strategy_variants_share_execution_contract(self):
        candles = self.make_candles()
        for strategy_id in ("ema_rsi_9_21", "ema_cross_12_26", "ema_rsi_20_50", "rsi_reversion"):
            result = main.evaluate_strategy_variant(candles, strategy_id, 5, 2, [], False)
            self.assertEqual(result["strategy_id"], strategy_id)
            self.assertIn("net_total_return_pct", result["metrics"])
            self.assertIn("net_compounded_return_pct", result["holdout"])
            self.assertIn("stability_summary", result["rolling_out_of_sample"])

    def test_unknown_strategy_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "unsupported_strategy"):
            main.evaluate_strategy_variant(self.make_candles(), "made_up")

    def test_funding_coverage_reports_window_overlap_without_claiming_completeness(self):
        candles = self.make_candles(120)
        events = [
            {"time": candles[0]["time"] - 1, "rate": 0.001, "period": "8H"},
            {"time": candles[20]["time"], "rate": 0.001, "period": "8H"},
            {"time": candles[40]["time"], "rate": -0.001, "period": "8H"},
            {"time": candles[-1]["time"] + 1, "rate": 0.001, "period": "8H"},
        ]
        summary = main.funding_coverage_summary(candles, events, True)
        self.assertEqual(summary["status"], "available_partial_possible")
        self.assertEqual(summary["coverage_completeness"], "unverified")
        self.assertEqual(summary["events_inside_candle_window"], 2)
        self.assertEqual(summary["settlement_period_counts_in_window"], {"8H": 2})
        self.assertEqual(summary["history_request_limit"], 1000)

    def test_funding_coverage_disabled_and_unavailable_states(self):
        candles = self.make_candles(120)
        self.assertEqual(main.funding_coverage_summary(candles, [], False)["status"], "disabled")
        self.assertEqual(main.funding_coverage_summary(candles, [], True)["status"], "unavailable")

    async def test_comparison_endpoint_fetches_one_shared_candle_series(self):
        candles = self.make_candles(240)
        with patch.object(main, "fetch_closed_candles", return_value=candles) as fetch, \
             patch.object(main, "optional_toobit_get", return_value=None):
            result = await main.compare_backtest_strategies(
                "BTC-SWAP-USDT", interval="15m", limit=240,
                fee_bps=5.0, slippage_bps=2.0, include_funding=False
            )
        fetch.assert_awaited_once()
        self.assertEqual(result["mode"], "HISTORICAL_BACKTEST_COMPARISON_ONLY")
        self.assertEqual(len(result["strategies"]), 4)
        self.assertEqual(result["cost_assumptions"]["fee_per_side_bps"], 5.0)
        self.assertEqual(result["cost_assumptions"]["slippage_per_side_bps"], 2.0)



    def test_dashboard_displays_oos_stability_for_each_strategy(self):
        from pathlib import Path
        dashboard = Path("static/index.html").read_text(encoding="utf-8")
        self.assertIn("پنجره‌های مثبت", dashboard)
        self.assertIn("میانه بازده پنجره", dashboard)
        self.assertIn("data.candles_used/data.candles_requested*100", dashboard)

    def test_dashboard_exposes_strategy_comparison_controls(self):
        from pathlib import Path
        dashboard = Path("static/index.html").read_text(encoding="utf-8")
        self.assertIn('id="runStrategyCompare"', dashboard)
        self.assertIn('id="strategyCompareResults"', dashboard)
        self.assertIn('/api/backtest/compare/', dashboard)
        self.assertIn('HISTORICAL_BACKTEST_COMPARISON_ONLY', dashboard)


class SymbolRiskMonitorTests(unittest.TestCase):
    def test_symbol_metrics_separate_closed_results_from_open_exposure(self):
        trades = [
            {"symbol": "BTC-SWAP-USDT", "net_pnl": 12.0, "fees": 1.0, "funding_pnl": -0.5},
            {"symbol": "BTC-SWAP-USDT", "net_pnl": -4.0, "fees": 0.8, "funding_pnl": 0.1},
            {"symbol": "ETH-SWAP-USDT", "net_pnl": 3.0},
            {"symbol": "BAD", "net_pnl": float("nan")},
        ]
        positions = {
            "BTC-SWAP-USDT": {"risk_amount": 20.0, "notional": 500.0, "unrealized_pnl": -2.0},
            "SOL-SWAP-USDT": {"risk_amount": 10.0, "notional": 200.0, "unrealized_pnl": 1.0},
        }
        rows = {row["symbol"]: row for row in main.summarize_symbol_risk(trades, positions, 1000.0)}
        self.assertEqual(rows["BTC-SWAP-USDT"]["closed_trades"], 2)
        self.assertEqual(rows["BTC-SWAP-USDT"]["wins"], 1)
        self.assertEqual(rows["BTC-SWAP-USDT"]["losses"], 1)
        self.assertAlmostEqual(rows["BTC-SWAP-USDT"]["realized_net_pnl"], 8.0)
        self.assertAlmostEqual(rows["BTC-SWAP-USDT"]["open_risk_pct_equity"], 2.0)
        self.assertAlmostEqual(rows["BTC-SWAP-USDT"]["unrealized_pnl"], -2.0)
        self.assertEqual(rows["SOL-SWAP-USDT"]["closed_trades"], 0)
        self.assertEqual(rows["SOL-SWAP-USDT"]["open_positions"], 1)
        self.assertNotIn("BAD", rows)

    def test_symbol_risk_monitor_handles_malformed_numbers(self):
        rows = main.summarize_symbol_risk(
            [{"symbol": "BTC-SWAP-USDT", "net_pnl": "bad", "fees": float("inf")}],
            {"BTC-SWAP-USDT": {"risk_amount": float("nan"), "notional": "bad", "unrealized_pnl": float("inf")}},
            float("nan"),
        )
        self.assertEqual(rows[0]["closed_trades"], 0)
        self.assertEqual(rows[0]["open_risk_amount"], 0.0)
        self.assertEqual(rows[0]["open_notional"], 0.0)
        self.assertEqual(rows[0]["unrealized_pnl"], 0.0)
        self.assertIsNone(rows[0]["open_risk_pct_equity"])


class WeeklyPaperReportTests(unittest.TestCase):
    def test_weekly_summary_uses_utc_half_open_window_and_daily_breakdown(self):
        start = main.datetime(2026, 12, 13, tzinfo=main.timezone.utc)
        end = main.datetime(2026, 12, 20, tzinfo=main.timezone.utc)
        trades = [
            {"exit_time": "2026-12-13T00:00:00Z", "net_pnl": 10, "fees": 1, "funding_pnl": -0.2},
            {"exit_time": "2026-12-19T12:00:00Z", "net_pnl": -4, "fees": 0.5, "funding_pnl": 0.1},
            {"exit_time": "2026-12-20T00:00:00Z", "net_pnl": 99},
            {"exit_time": "invalid", "net_pnl": 5},
            {"exit_time": "2026-12-18T10:00:00Z", "net_pnl": float("nan")},
        ]
        result = main.summarize_paper_period(trades, start, end)
        self.assertEqual(result["closed_trades"], 2)
        self.assertEqual(result["wins"], 1)
        self.assertEqual(result["losses"], 1)
        self.assertAlmostEqual(result["realized_net_pnl"], 6.0)
        self.assertAlmostEqual(result["fees_paid"], 1.5)
        self.assertEqual([x["date_utc"] for x in result["daily_breakdown"]], ["2026-12-13", "2026-12-19"])

    def test_weekly_summary_empty_and_malformed_input_is_safe(self):
        start = main.datetime(2026, 12, 13, tzinfo=main.timezone.utc)
        end = main.datetime(2026, 12, 20, tzinfo=main.timezone.utc)
        result = main.summarize_paper_period(
            [{"exit_time": "2026-12-19T12:00:00Z", "net_pnl": "bad"}], start, end
        )
        self.assertEqual(result["closed_trades"], 0)
        self.assertEqual(result["realized_net_pnl"], 0.0)
        self.assertEqual(result["daily_breakdown"], [])


class ChronologicalHoldoutBoundaryTests(unittest.TestCase):
    def test_holdout_excludes_trades_crossing_split_boundary(self):
        candles = [{"time": i * 10} for i in range(11)]
        trades = [
            {"entry_time": 10, "exit_time": 20, "net_return_pct": 1.0},
            {"entry_time": 40, "exit_time": 70, "net_return_pct": 9.0},
            {"entry_time": 70, "exit_time": 80, "net_return_pct": -1.0},
            {"entry_time": 80, "exit_time": 90, "net_return_pct": 2.0},
        ]
        result = main.chronological_holdout_evaluation(trades, candles, split_fraction=0.5)
        self.assertEqual(result["in_sample"]["trades"], 1)
        self.assertEqual(result["out_of_sample"]["trades"], 2)
        self.assertEqual(result["excluded_boundary_trades"], 1)
        self.assertAlmostEqual(result["out_of_sample"]["net_compounded_return_pct"], 0.0998, places=4)
        self.assertEqual(result["sample_status"], "insufficient_sample")

    def test_holdout_marks_large_enough_sample_as_screening_only(self):
        candles = [{"time": i * 10} for i in range(301)]
        trades = [
            {"entry_time": 1510 + i * 10, "exit_time": 1511 + i * 10, "net_return_pct": 0.1}
            for i in range(20)
        ]
        result = main.chronological_holdout_evaluation(trades, candles, split_fraction=0.5)
        self.assertEqual(result["out_of_sample"]["trades"], 20)
        self.assertEqual(result["sample_status"], "adequate_for_screening_only")
        self.assertIn("not proof", result["warning"])

    def test_holdout_rejects_invalid_split_and_minimum(self):
        candles = [{"time": i} for i in range(10)]
        with self.assertRaisesRegex(ValueError, "split_fraction"):
            main.chronological_holdout_evaluation([], candles, split_fraction=0.2)
        with self.assertRaisesRegex(ValueError, "minimum_oos_trades"):
            main.chronological_holdout_evaluation([], candles, minimum_oos_trades=0)


class LiveTradingReadinessGateTests(unittest.TestCase):
    def test_live_readiness_is_always_blocked_and_never_enables_orders(self):
        old = {key: main.PAPER.get(key) for key in ("state_restored", "enabled")}
        try:
            main.PAPER["state_restored"] = True
            main.PAPER["enabled"] = True
            with patch.dict(main.os.environ, {
                "SAMER_LIVE_TRADING_ENABLED": "true",
                "TOOBIT_API_KEY": "test-key",
                "TOOBIT_API_SECRET": "test-secret",
            }, clear=True):
                result = main.live_trading_readiness_report()
            self.assertEqual(result["status"], "BLOCKED")
            self.assertFalse(result["ready_for_live_trading"])
            self.assertFalse(result["live_trading_enabled"])
            self.assertTrue(result["live_orders_supported"])
            self.assertFalse(result["secrets_returned"])
            codes = {item["code"] for item in result["blockers"]}
            self.assertNotIn("LIVE_RISK_CONTROLS_ENFORCED", codes)
            self.assertIn("LIVE_KILL_SWITCH_STOPPED", codes)
            self.assertIn("LIVE_TRADE_API_CREDENTIALS_REQUIRED", codes)
            self.assertNotIn("TESTNET_CERTIFICATION_MISSING", codes)
            self.assertNotIn("INDEPENDENT_KILL_SWITCH_CERTIFIED", codes)
            self.assertFalse(result["testnet_available"])
            self.assertEqual(set(result["checks"]), {
                "live_exchange_api_key_present", "live_exchange_api_secret_present",
                "internal_api_token_present", "persistent_order_storage_configured",
                "live_order_router_registered", "live_order_reconciliation_registered",
                "live_signal_account_sizing_wired", "live_strategy_loop_wired",
                "live_trading_environment_enabled", "kill_switch_storage_available",
                "kill_switch_stopped", "live_submission_implemented",
                "live_risk_controls_enforced",
            })
            self.assertTrue(result["checks"]["kill_switch_stopped"])
            self.assertTrue(result["checks"]["live_submission_implemented"])
            self.assertTrue(result["checks"]["live_risk_controls_enforced"])
            self.assertTrue(result["checks"]["live_strategy_loop_wired"])
            self.assertTrue(result["checks"]["live_trading_environment_enabled"])
            self.assertTrue(result["checks"]["live_risk_controls_enforced"])
        finally:
            for key, value in old.items():
                if value is None:
                    main.PAPER.pop(key, None)
                else:
                    main.PAPER[key] = value

    def test_live_readiness_does_not_disclose_credentials(self):
        with patch.dict(main.os.environ, {
            "TOOBIT_API_KEY": "never-return-this-key",
            "TOOBIT_API_SECRET": "never-return-this-secret",
        }, clear=True):
            result = main.live_trading_readiness_report()
        serialized = main.json.dumps(result)
        self.assertNotIn("never-return-this-key", serialized)
        self.assertNotIn("never-return-this-secret", serialized)


class LiveReadinessDashboardTests(unittest.TestCase):
    def test_dashboard_exposes_read_only_live_readiness_and_blockers(self):
        dashboard = (main.ROOT / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="liveReadinessPanel"', dashboard)
        self.assertIn('id="liveReadinessRefresh"', dashboard)
        self.assertIn("/api/live/readiness", dashboard)
        self.assertIn("live_trading_enabled!==false", dashboard)
        self.assertIn("سفارش واقعی غیرفعال", dashboard)


class LiveExecutionRouteInventoryTests(unittest.TestCase):
    def test_only_explicit_paper_controls_accept_post_requests(self):
        post_routes = {
            route.path
            for route in main.app.routes
            if hasattr(route, "methods") and "POST" in (route.methods or set())
        }
        self.assertEqual(post_routes, {"/api/paper/pause", "/api/paper/resume", "/api/private/live/kill-switch/stop", "/api/private/live/kill-switch/start", "/api/private/toobit/order", "/api/private/toobit/order/{client_order_id}/sync-protection", "/api/private/toobit/kill-switch/stop", "/api/private/toobit/position/{symbol}/{position_side}/flash-close", "/api/private/toobit/protect-existing-from-stored-intents", "/api/private/toobit/protect-uncovered-from-atr", "/api/private/storage/volume-check", "/api/private/storage/restart-marker", "/api/auth/session", "/api/private/toobit/spot/order-test", "/api/private/toobit/spot/reconcile/{idempotency_key}"})

    def test_only_authenticated_toobit_order_submission_route_is_registered(self):
        registered = [
            (route.path, method)
            for route in main.app.routes
            if hasattr(route, "methods")
            for method in (route.methods or set())
            if method in {"POST", "PUT", "PATCH", "DELETE"}
            and any(term in route.path.lower() for term in ("order", "withdraw", "transfer", "execution"))
        ]
        self.assertEqual(registered, [("/api/private/toobit/order", "POST"), ("/api/private/toobit/order/{client_order_id}/sync-protection", "POST"), ("/api/private/toobit/order/{client_order_id}", "DELETE"), ("/api/private/toobit/spot/order-test", "POST")])
        for path in ("/api/private/toobit/order", "/api/private/toobit/order/{client_order_id}/sync-protection", "/api/private/toobit/order/{client_order_id}", "/api/private/toobit/spot/order-test"):
            route = next(route for route in main.app.routes if getattr(route, "path", None) == path)
            self.assertIn("authorization", route.dependant.header_params[0].name.lower())

    def test_live_readiness_stays_blocked_under_all_opt_in_flags(self):
        with patch.dict(main.os.environ, {
            "SAMER_ENABLE_LIVE_TRADING": "true",
            "SAMER_LIVE_RISK_ACK": "I_ACCEPT_LIVE_TRADING_RISK",
            "TOOBIT_API_KEY": "dummy-key",
            "TOOBIT_API_SECRET": "dummy-secret",
        }, clear=True):
            report = main.live_trading_readiness_report()
        self.assertEqual(report["status"], "BLOCKED")
        self.assertIs(report["ready_for_live_trading"], False)
        self.assertIs(report["live_trading_enabled"], False)
        self.assertIs(report["live_orders_supported"], True)
