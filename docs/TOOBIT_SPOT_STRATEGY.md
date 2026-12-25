# Spot strategy and sizing

The Spot candidate evaluator reuses SAMER's regime-aware multi-model engine on validated closed 15-minute candles, then applies Spot-only rules:
- Long-only spot; a shared-model SHORT signal becomes NEUTRAL and never becomes a sell/short.
- Market regime, trend, mean-reversion, breakout and momentum selection come from the shared model.
- Freshness and continuity are checked before strategy evaluation.
- Opposing order-book or trade-flow pressure rejects a candidate; missing/weak confirmation reduces size instead of globally blocking all trades.
- Quantity is capped by risk budget, available quote balance and an equity allocation ceiling.
- Stop and target levels are derived from ATR and rounded to exchange tick precision.
- Estimated round-trip fees, spread and slippage are included in per-unit risk and target net-profit checks.
- Exchange minimum notional never overrides the risk budget; candidates that cannot meet it safely are rejected.
- The module is pure decision logic: it does not place, cancel or amend orders and is not yet wired to a live Spot worker.
