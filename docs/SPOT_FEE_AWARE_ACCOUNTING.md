# SAMER Spot fee-aware accounting

`fifo_net_realized_pnl` calculates realized quote-asset PnL using FIFO lots.
It handles commissions charged in base, quote, or a third asset:
- Base-asset BUY fees reduce acquired inventory; base-asset SELL fees consume additional inventory.
- Quote-asset fees adjust acquisition cost or net sale proceeds.
- Third-asset fees require an explicit conversion rate supplied by a trusted market-data source.
- Missing conversion rates make the result incomplete; no zero-fee or guessed-price fallback is used.
- Oversells, malformed fills, and inconsistent quote notional are rejected.

The calculation is realized PnL only. Unrealized valuation, funding (not applicable to Spot), tax, deposits/withdrawals, and complete portfolio-level asset conversion are outside this module.
