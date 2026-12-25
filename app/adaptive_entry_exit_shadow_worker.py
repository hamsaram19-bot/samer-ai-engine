"""Opt-in scheduler for the persistent, read-only entry/exit shadow simulator."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable
from typing import Any

from app.adaptive_entry_exit_shadow import ACTIVE_ENTRY_SHADOW_SYMBOLS, SUPPORTED_ENTRY_SHADOW_SYMBOLS, process_forward_closed_candles, summarize_shadow_trades

logger = logging.getLogger("samer.toobit.entry_exit_shadow")
CycleCallable = Callable[[str], Awaitable[dict[str, Any]]]


def entry_exit_shadow_worker_enabled() -> bool:
    return os.getenv("SAMER_TOOBIT_ENTRY_EXIT_SHADOW_ENABLED", "false").strip().lower() in {
        "1", "true", "yes", "on"
    }


def entry_exit_shadow_interval_seconds() -> int:
    try:
        value = int(os.getenv("SAMER_TOOBIT_ENTRY_EXIT_SHADOW_INTERVAL_SECONDS", "900"))
    except (TypeError, ValueError):
        return 900
    return min(3600, max(300, value))


def entry_exit_shadow_symbols() -> list[str]:
    raw = os.getenv("SAMER_TOOBIT_ENTRY_EXIT_SHADOW_SYMBOLS", "BTC-SWAP-USDT,ETH-SWAP-USDT,SOL-SWAP-USDT,DOGE-SWAP-USDT,CATI-SWAP-USDT,ADA-SWAP-USDT,GWEI-SWAP-USDT")
    result = []
    for value in raw.split(","):
        symbol = value.strip().upper()
        if re.fullmatch(r"[A-Z0-9]{2,20}-SWAP-USDT", symbol) and symbol not in result:
            result.append(symbol)
    # Keep configured symbols for existing-row maintenance, but always schedule
    # every currently OOS-qualified default candidate even if an older explicit
    # environment allowlist predates the newly qualified symbols.
    for symbol in sorted(ACTIVE_ENTRY_SHADOW_SYMBOLS):
        if symbol not in result:
            result.append(symbol)
    return [symbol for symbol in result if symbol in SUPPORTED_ENTRY_SHADOW_SYMBOLS]


async def adaptive_entry_exit_shadow_background_worker(
    market_data_callable: CycleCallable,
) -> None:
    print(
        "TOOBIT_ENTRY_EXIT_SHADOW_WORKER_STARTED "
        f"enabled={entry_exit_shadow_worker_enabled()} symbols={len(entry_exit_shadow_symbols())} "
        "exchange_mutations=0 live_order_submission=False",
        flush=True,
    )
    while True:
        if not entry_exit_shadow_worker_enabled():
            await asyncio.sleep(60)
            continue
        symbols = entry_exit_shadow_symbols()
        for symbol in symbols:
            try:
                payload = await market_data_callable(symbol)
                if (
                    not isinstance(payload, dict)
                    or payload.get("exchange_mutations") != 0
                    or payload.get("live_order_submission") is not False
                    or not isinstance(payload.get("candles"), list)
                ):
                    raise ValueError("invalid_read_only_shadow_market_data")
                summary = await asyncio.to_thread(
                    process_forward_closed_candles,
                    symbol,
                    payload["candles"],
                    funding_events=payload.get("funding_events") or [],
                    funding_coverage_verified=payload.get("funding_coverage_verified") is True,
                )
                line = (
                    "TOOBIT_ENTRY_EXIT_SHADOW_CYCLE "
                    f"symbol={symbol} mode={summary['mode']} initialized={summary.get('initialized', False)} "
                    f"signals_created={summary['signals_created']} "
                    f"open_or_updated={summary['open_or_updated']} "
                    "exchange_mutations=0 live_order_submission=False"
                )
                print(line, flush=True)
                logger.info("%s", line)
                outcome = await asyncio.to_thread(summarize_shadow_trades, symbol)
                outcome_line = (
                    "TOOBIT_ENTRY_EXIT_SHADOW_OUTCOME "
                    f"symbol={symbol} mode=FORWARD_ONLY_AFTER_ACTIVATION "
                    f"total={outcome['total_records']} "
                    f"open={outcome['open_hypothetical_positions']} "
                    f"closed={outcome['closed_hypothetical_trades']} "
                    f"wins={outcome['winning_hypothetical_trades']} "
                    f"losses={outcome['losing_hypothetical_trades']} "
                    f"sum_net_pct={outcome['sum_trade_net_return_pct']} "
                    f"sum_fees_pct={outcome['sum_trade_fees_pct']} "
                    f"sum_funding_pct={outcome['sum_trade_funding_return_pct']} "
                    f"avg_win_pct={outcome['average_winning_trade_net_pct']} "
                    f"avg_loss_pct={outcome['average_losing_trade_net_pct']} "
                    f"profit_factor={outcome['profit_factor']} "
                    f"expectancy_pct={outcome['expectancy_per_trade_net_pct']} "
                    f"by_strategy={json.dumps(outcome['strategy_breakdown'], sort_keys=True, separators=(',', ':'))} "
                    f"by_exit={json.dumps(outcome['exit_reason_breakdown'], sort_keys=True, separators=(',', ':'))} "
                    "exchange_mutations=0 live_order_submission=False"
                )
                print(outcome_line, flush=True)
                logger.info("%s", outcome_line)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(
                    "Entry/exit shadow cycle failed symbol=%s error=%s",
                    symbol, type(exc).__name__,
                )
        await asyncio.sleep(entry_exit_shadow_interval_seconds())
