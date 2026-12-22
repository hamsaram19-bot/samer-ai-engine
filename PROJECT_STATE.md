# SAMER AI ENGINE — Master Project State

> **Canonical continuity file.** Read this file before changing code, opening a new implementation task, or resuming work in another ChatGPT conversation. Update it in the same change as every meaningful implementation milestone.
>
> This file is a verified/reconstructed project snapshot, not a verbatim archive of every ChatGPT conversation. Historical chat messages not available to the assistant must not be invented or marked as recovered.

## 1. Project identity

- Repository: `hamsaram19-bot/samer-ai-engine`
- Primary branch: `main`
- Product name used in the repository: **SAMER OODA PRO** / **SAMER AI ENGINE**
- Production service: `samer-ai-engine` on Railway
- Production health endpoint: `https://samer-ai-engine-production.up.railway.app/health`
- Project goal: Persian, mobile-first market-intelligence and trading platform, with analytical advisory, paper engine, and explicitly gated live execution.
- User constraint: keep the rollout no-cost; do not upgrade or introduce paid services without explicit approval.
- Never commit API keys, exchange secrets, tokens, private keys, or account credentials.

## 2. Latest verified repository checkpoint

- Last implementation commit observed during this task: `1cbd8d472f9c9995ca27ccf6346b0bfd92461cba` (README advisory-contract documentation; preceding implementation commits `98896bd7bd95489dc0363d8b9a74179924a7f367`, `2501b07790c1abc64e013c9b2298e0af9ec52da0`, and `7524d59f4f7e66854e2df1b267bdb8042c6754a2`).
- Observed timestamp: 2026-12-22 (current task; exact commit timestamp and CI/deployment still need fresh verification).
- This task changed the advisor integration to best-effort/non-blocking and added focused tests; it is not considered deployed until a Railway SUCCESS deployment is observed.
- Recent work includes Toobit fixed TP/SL amendment behavior and exchange readback verification.
- The repository README is the detailed feature and limitation inventory. Read it alongside this file.
- Do not assume production is still on this commit without checking the latest Railway deployment and GitHub Actions.

## 3. Implemented capabilities (as documented in repository README)

### Market intelligence
- Toobit public perpetual tickers, contract catalog, candles, order book, funding, open interest, long/short account ratio and recent trade flow.
- Multi-timeframe technical analysis and conservative confirmation gate.
- Seven official RSS sources: Federal Reserve, ECB, Bank of England, BIS, US BLS and US EIA (press releases and Today in Energy).
- Alternative.me Fear & Greed context; not an entry signal and not asset-specific.
- BTC mempool observations via mempool.space; not wallet attribution or multi-chain whale intelligence.
- TradingView dashboard embed; mapped Binance USDT perpetual symbols may differ in price from Toobit.

### Strategy, paper and execution
- Closed-candle EMA/RSI strategy, ATR stop, 2R target and reversal monitoring.
- Chronological 70/30 holdout and five expanding-window rolling out-of-sample folds with fixed parameters.
- Market confirmation checks freshness, funding, positioning, OI trend, trade flow and news risk. Missing critical data blocks new entries.
- Live preflight ceilings documented in README: 1% per trade, 3% aggregate open risk and 50% single-position notional ceiling. Daily-loss entry lock was disabled by explicit owner approval. Do not silently change these settings.
- Exchange minimum quantity, contract precision, margin, fresh account snapshots, net reward/risk and verified TP/SL protection checks remain required.
- No guaranteed profits. Never represent a score as calibrated win probability unless validated statistics support it.

### Financial advisory engine
- Deterministic, read-only advisor evaluates modeled net reward/risk, costs, fees, funding, slippage, margin and portfolio-risk headroom after a risk-compliant candidate size is available and before remaining independent preflight checks.
- Returns FAVORABLE / CAUTION / UNFAVORABLE, a setup-quality score, concerns and recommendations; the score is not a win probability.
- Integration is best-effort and non-blocking: advisor errors or malformed advice inputs return an unavailable opinion and cannot reject, approve, delay, resize, create, cancel or otherwise modify trades. It has no execution authority. Existing trading-engine and exchange/risk decisions remain unchanged.
- Advice is logged at its evaluation stage, including candidates that later fail independent preflight checks. It is not yet a durable recommendation/outcome learning store or a validated predictive model.

### Mobile and persistence
- Responsive Persian dashboard and PWA shell; offline mode does not present cached market/trading state as current.
- SwiftUI WKWebView wrapper source at `ios/SAMERApp`; CI simulator build is unsigned. Physical-device install/App Store requires Apple signing; native APNs is not configured.
- SQLite durability requires a persistent Railway volume at `/data`; do not assume durable storage without verifying volume and runtime readiness.
- Web push requires VAPID secrets and Home Screen installation on supported iOS; do not expose private keys.

## 4. Adaptive live profit protection — latest task

- Code is documented in README and deployed according to the latest conversation checkpoint.
- Worker evaluates closed 15-minute mark-price candles and ATR; moves fixed stop toward break-even and trails it without loosening.
- Exact active Toobit stop identity, current position state and market price are refreshed before amendment.
- Protection intent is persisted; replacement stop, unchanged TP and full-position coverage are checked using fresh exchange reads.
- Ambiguous amendment outcomes are not blindly retried.
- Feature flag was enabled in Railway production: `SAMER_TOOBIT_ADAPTIVE_PROFIT_PROTECTION_ENABLED=true`.
- First observed production cycle: one candidate, zero verified amendments, one skipped because proposed LONG stop was not safely below current mark (`long_stop_must_tighten_below_mark`). No stop amendment was sent in that cycle. Existing protection audit previously reported eight positions fully protected.
- Do not claim a live stop was successfully changed unless a later exchange readback confirms it.
- Recheck current deployment, flag state (without printing secrets), runtime logs and exchange readback before making any claim about current live behavior.

## 5. Production / infrastructure reference

- Railway project ID: `97b9e4e9-4454-4300-bdda-578f09d36212`
- Railway environment ID: `40713166-3828-4732-9869-a360b47c04ef`
- Railway service ID: `28a74676-3dd3-483b-b5cd-7db1c2da6fb6`
- Service: `samer-ai-engine`
- Previously observed successful deployment: `e10525e4-66ee-464f-bead-fb4355d1ec29`, commit `72f48bb90068502765e4c0f1856307218ae1a32d`.
- Previously observed production smoke workflow run: `50943579229` (success).
- These are historical observations; always query current status before relying on them.

## 6. Non-negotiable development protocol

1. **Read before change:** read this file, README, current code and recent commit history before modifying anything.
2. **Verify current state:** inspect current branch/head, worktree-equivalent repository state, CI and production deployment. Never assume a previous chat's status is still current.
3. **No regressions:** preserve working behavior; make the smallest targeted change; do not rewrite or recreate completed modules without evidence and a clear reason.
4. **No invented completion:** label each item as implemented, tested, deployed, or pending separately. A commit is not proof of deployment; a green unit test is not proof of live exchange behavior.
5. **Test proportionately:** run focused tests, relevant regression suite, and CI. For trading/exchange code, use mocks/read-only checks; never place a real order merely to test.
6. **Production safety:** never expose secrets. Never loosen live risk controls, remove fail-closed checks, or enable a live-trading capability without explicit authorization. Never withdraw or transfer funds.
7. **Financial truthfulness:** no guaranteed-profit claims. Separate backtest, paper, live and account-wide performance. State uncertainty and limitations.
8. **Record every milestone:** update this file with date, commit, test evidence, deployment evidence and unresolved issues after each meaningful task.
9. **Resume cleanly:** at the start of every new session, state internally the last verified checkpoint and next unfinished task; do not redo completed work.
10. **Conflicts:** current code and fresh tool evidence outrank old chat summaries. If a chat instruction conflicts with this file or current safety state, preserve safety and record the conflict for clarification.

## 7. ChatGPT conversation continuity

- The user confirmed on 2026-12-22 that all prior SAMER AI ENGINE project chats have been moved into the ChatGPT Project. Treat those conversations as supporting project context when available.
- Keep all future project discussions inside that same ChatGPT Project.
- Add this file and the repository README to the Project's sources/instructions if not already added.
- Moving chats into a Project does not make the assistant's active context unlimited and does not replace this durable state file. Do not claim every historical message has been exhaustively indexed or reconstructed.
- For each new chat, begin by reading `PROJECT_STATE.md` and checking current GitHub/Railway state.
- At the end of each work session, update this file and provide a concise checkpoint summary.
- This file is the durable source of truth for implementation status; chat history is supporting context, not the deployment ledger.

## 8. Historical coverage and known gap

- The user reports many separate project chats (conversation numbering observed by user up to at least 133) and confirmed that all prior project chats have now been moved into the same ChatGPT Project.
- This state file consolidates the currently verified repository evidence and available project context; it is not a verbatim transcript of all chats.
- Historical decisions, requirements, rejected approaches, completed milestones and outstanding tasks should be extracted from the Project conversations when relevant and added here with dates and evidence.
- Do not claim an item was implemented merely because it was discussed or approved in a chat; verify it in code, tests and deployment.

## 9. Next session checklist

- [ ] Read this file and README.
- [ ] Verify latest `main` commit and GitHub Actions results, including the new advisor isolation tests.
- [ ] Verify latest Railway deployment and `/health`.
- [ ] Check current adaptive-profit-protection cycle logs and exchange readback; distinguish skipped candidates from successful amendments.
- [ ] Verify the advisory-only/non-blocking behavior in CI and production logs after deployment; do not infer trade outcomes from advice scores.
- [ ] Identify the highest-priority unfinished task from current code/tests/issues, not from stale assumptions.
- [ ] Update this file with the new verified checkpoint before ending the session.

---
Last consolidated: 2026-12-22 (UTC); Project chat migration confirmed by user. Financial-advisor non-blocking integration committed; CI and production deployment verification pending. This is a living record; update after every meaningful project change.
