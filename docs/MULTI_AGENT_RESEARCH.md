# SAMER Multi-Agent Research Layer

This module implements the first isolated research component inspired by TradingAgents.
It is intentionally deterministic and read-only; it does not call an LLM or exchange API.

## Agents
- Trend: closed-candle EMA trend across 5m, 15m and 1h.
- Technical: 15m EMA, RSI(14), and relative volume confirmation.
- Market: funding, spread, order-book imbalance, and open-interest change.
- Risk: equity, available margin, portfolio open-risk ceiling, and per-trade risk budget.
- Coordinator: requires independent alignment, records disagreement/countercase, and fails closed.

## Contract
Call `evaluate_multi_agent_research(snapshot, now_ms=...)` with a single immutable snapshot:
- `generated_at_ms`, `symbol`
- `market.candles.{5m,15m,1h}`: chronological, aligned, contiguous, fully closed OHLCV bars
- `market.funding_rate`, `spread_bps`, `orderbook_imbalance`, `open_interest_change_pct`
- `account.equity_usdt`, `available_margin_usdt`, `open_risk_usdt`, `max_open_risk_pct`, `per_trade_risk_pct`

Missing, stale, malformed, forming, or conflicting evidence produces `NO_TRADE`.
The output includes each agent's evidence, blockers, and countercase. Scores are
heuristic evidence scores, not win probabilities. `execution_authority` is always
`NONE`; existing SAMER risk and execution gates remain authoritative.

This first phase is an isolated module and tests only. It is not wired into the live
signal bridge or production route and does not change Railway configuration.
