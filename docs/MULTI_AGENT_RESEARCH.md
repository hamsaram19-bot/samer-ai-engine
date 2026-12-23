# SAMER Multi-Agent Research Layer

The TradingAgents-inspired research layer now has an authenticated read-only Toobit adapter and a dashboard panel.

## Agents
- Trend: 5m/15m/1h fully closed Toobit mark-price candles.
- Technical: 15m EMA, RSI(14), and relative-volume confirmation.
- Market: funding, spread, order-book imbalance, and a measured open-interest delta.
- Risk: advisory wallet-balance proxy, available margin, open-risk visibility, ATR-based stop/target distances, and a capped notional estimate when inputs are complete.
- Coordinator: evidence alignment, disagreement/countercase, and fail-closed NO_TRADE.

## Operational endpoint
GET /api/private/toobit/multi-agent-research/{symbol}

Requires Authorization: Bearer followed by the SAMER_INTERNAL_API_TOKEN. The endpoint:
- Fetches 5m, 15m and 1h closed mark-price candles from Toobit.
- Fetches public funding, depth and open-interest data.
- Accepts OI change only when two timestamped samples are 5–15 minutes apart.
- Fetches the authenticated read-only portfolio snapshot.
- Returns every agent's evidence, data-quality status, blockers and countercase.
- Never calls an order endpoint, modifies a position, or grants execution authority.

## Risk policy and advisory behavior
The live research policy is intentionally separate from Paper settings. Configure both environment variables as fractions when a quantitative recommendation is desired:
- SAMER_RESEARCH_PER_TRADE_RISK_PCT (for example 0.0025 means 0.25%).
- SAMER_RESEARCH_MAX_OPEN_RISK_PCT (for example 0.01 means 1%).

No defaults are invented. If either value or account risk evidence is missing, the Risk agent reports an advisory warning and omits unsupported sizing recommendations; it does not veto the directional research result. If any live position is open and stop-distance risk cannot be verified, that uncertainty is surfaced in the risk advice. The wallet balance is explicitly identified as a conservative capital proxy, not exchange-reported equity. The SAMER coordinator owns the research decision. The independent execution adapter's exchange, margin, protection, and kill-switch safety gates remain authoritative and cannot be overridden by the Risk agent or coordinator.

## Main live coordinator integration

The live candidate-selection loop now builds a fresh multi-agent research result for each ranked candidate using closed 5m/15m/1h candles, current funding, order-book spread/imbalance, measured open-interest change, and a read-only account snapshot when available. The result is attached to the candidate and the read-only sizing/preflight result as `multi_agent_research_advisory`.

The existing SAMER coordinator remains the final decision authority. Multi-agent direction disagreement and Risk-agent warnings are recorded as advisory context only; they do not independently veto a candidate, alter its quantity, or grant execution permission. Missing or failed research inputs are recorded as unavailable and do not bypass or weaken the existing candidate gate, exchange sizing, margin, position, protection, kill-switch, or live preflight checks. No new order route or exchange mutation was added.

## Dashboard
The multi-agent panel uses the same session-only internal token as the existing live positions panel. It refreshes on demand, when the selected symbol changes, and every 60 seconds while connected. It clears old results on any failed request.

## Safety
- Advisory-only; execution_authority=NONE.
- No LLM-generated order path, exchange mutation, order submission, cancellation, close, or reversal.
- Missing/stale/malformed market evidence fails closed for directional research. Missing risk inputs remain explicit advisory warnings and never grant execution permission.
- Evidence scores are heuristic, not calibrated win probabilities.
- Existing SAMER risk, protection, execution, and kill-switch gates remain authoritative.
