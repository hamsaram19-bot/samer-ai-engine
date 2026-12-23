"""Pure read-only adaptive audit orchestration; never performs exchange I/O."""
from __future__ import annotations

from typing import Any

from app.adaptive_market_analysis import derive_closed_candle_trend, validate_closed_candle_sequence
from app.adaptive_position_management import build_adaptive_position_decision
from app.reversal_signal_quality import assess_reversal_signal_quality


def audit_adaptive_positions(
    positions: list[dict[str, Any]],
    market_by_symbol: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Evaluate supplied live snapshots without placing or amending orders.

    Each market record must contain normalized candles, ATR, interval_ms and
    now_ms. Freshness and continuity are validated here; missing data fails closed.
    """
    if not isinstance(positions, list) or not isinstance(market_by_symbol, dict):
        raise ValueError("invalid_audit_inputs")
    results = []
    for position in positions:
        if not isinstance(position, dict):
            raise ValueError("invalid_position")
        symbol = str(position.get("symbol", "")).upper()
        side = str(position.get("side", "")).upper()
        if not symbol or side not in {"LONG", "SHORT"}:
            results.append({"symbol": symbol, "action": "HOLD", "reason": "invalid_position_identity"})
            continue
        try:
            from decimal import Decimal
            contracts = Decimal(str(position.get("contracts")))
            available = Decimal(str(position.get("available_contracts")))
            if (not contracts.is_finite() or not available.is_finite()
                    or contracts <= 0 or available != contracts):
                raise ValueError("position_not_fully_available")
        except (ValueError, TypeError, ArithmeticError):
            results.append({
                "symbol": symbol, "side": side, "action": "HOLD",
                "reason": "position_quantity_unverified",
                "exchange_mutation_performed": False,
            })
            continue
        if position.get("protection_verified") is not True:
            results.append({
                "symbol": symbol, "side": side, "action": "HOLD",
                "reason": "both_exchange_protection_legs_not_verified",
                "exchange_mutation_performed": False,
            })
            continue
        market = market_by_symbol.get(symbol)
        if not isinstance(market, dict):
            results.append({"symbol": symbol, "side": side, "action": "HOLD", "reason": "market_data_stale_or_unavailable"})
            continue
        try:
            validate_closed_candle_sequence(
                market.get("candles"),
                interval_ms=market.get("interval_ms"),
                now_ms=market.get("now_ms"),
            )
            trend = derive_closed_candle_trend(market.get("candles"), market.get("atr"))
            decision = build_adaptive_position_decision(
                side=side,
                entry_price=position.get("average_price"),
                mark_price=position.get("mark_price"),
                atr=market.get("atr"),
                current_stop_loss=position.get("stop_loss"),
                current_take_profit=position.get("take_profit"),
                confirmed_trend=trend["trend"],
                closed_candle_confirmations=trend["closed_candle_confirmations"],
                trend_strength=trend["trend_strength"],
                market_data_fresh=True,
            )
            reversal_quality = None
            # Only a close candidate needs reversal evidence; weaker opposite
            # trends must keep the ordinary protective-stop management.
            if decision["action"] == "CLOSE_AND_REEVALUATE":
                # A single 15m stream is insufficient to nominate a reversal.
                # Require independently supplied, fresh 5m/15m/1h closed-candle evidence.
                reversal_timeframes = market.get("reversal_timeframes")
                if not isinstance(reversal_timeframes, dict):
                    results.append({
                        "symbol": symbol, "side": side, "action": "HOLD",
                        "reason": "multi_timeframe_reversal_evidence_unavailable",
                        "exchange_mutation_performed": False,
                        "allow_reverse_entry": False,
                    })
                    continue
                try:
                    reversal_quality = assess_reversal_signal_quality(
                        timeframes=reversal_timeframes,
                        spread_pct=market.get("spread_pct"),
                        funding_rate_pct=market.get("funding_rate_pct"),
                    )
                except (ValueError, TypeError, ArithmeticError):
                    results.append({
                        "symbol": symbol, "side": side, "action": "HOLD",
                        "reason": "multi_timeframe_reversal_evidence_invalid",
                        "exchange_mutation_performed": False,
                        "allow_reverse_entry": False,
                    })
                    continue
                if reversal_quality.get("status") != "CONFIRMED" or reversal_quality.get("direction") != trend["trend"]:
                    results.append({
                        "symbol": symbol, "side": side, "action": "HOLD",
                        "reason": "multi_timeframe_reversal_not_confirmed",
                        "reversal_signal_quality": reversal_quality,
                        "exchange_mutation_performed": False,
                        "allow_reverse_entry": False,
                    })
                    continue
            results.append({
                "symbol": symbol,
                "side": side,
                "action": decision["action"],
                "reason": decision["reason"],
                "trend": trend["trend"],
                "trend_strength": trend["trend_strength"],
                "closed_candle_confirmations": trend["closed_candle_confirmations"],
                "mark_price": str(position.get("mark_price")),
                "unrealized_pnl": str(position.get("unrealized_pnl", "0")),
                "proposed_stop_loss": decision.get("stop_loss"),
                "proposed_take_profit": decision.get("take_profit"),
                "allow_reverse_entry": False,
                "exchange_mutation_performed": False,
                "reversal_signal_quality": reversal_quality,
                "decision": decision,
            })
        except (ValueError, TypeError, ArithmeticError):
            results.append({
                "symbol": symbol,
                "side": side,
                "action": "HOLD",
                "reason": "invalid_or_incomplete_market_or_position_data",
                "exchange_mutation_performed": False,
            })
    return {
        "mode": "READ_ONLY_ADAPTIVE_AUDIT",
        "positions": len(results),
        "hold": sum(item["action"] == "HOLD" for item in results),
        "update_protection_candidates": sum(item["action"] == "UPDATE_PROTECTION" for item in results),
        "close_and_reevaluate_candidates": sum(item["action"] == "CLOSE_AND_REEVALUATE" for item in results),
        "exchange_mutations": 0,
        "results": results,
    }
