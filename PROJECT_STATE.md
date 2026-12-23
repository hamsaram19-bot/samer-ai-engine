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

- Latest verified implementation commit: `55dae499df23d449806ffead167d12b49d93c795` (best-effort non-blocking financial-advisor integration, advisory logging, focused failure/isolation tests, README and state documentation).
- Observed timestamp: 2026-12-22 UTC.
- GitHub Actions for this commit: all four push workflows succeeded, including `SAMER automated tests` run `50950194885`; its `unit-tests` job passed both `python -m unittest discover -s tests -v` and `node --test tests-js/*.test.mjs`.
- Railway production deployment `11ef70d6-f419-4229-bfbc-393e556f0ac7` reached `SUCCESS` for this commit at `2026-12-22T02:03:36.020Z`.
- Post-deploy `/health` returned HTTP 200 repeatedly. A few HTTP 502 responses occurred during the rolling deployment window, followed by stable 200 responses in the inspected sample.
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
- Advice is logged at its evaluation stage, including candidates that later fail independent preflight checks after reaching the advisory stage. It is not yet a durable recommendation/outcome learning store or a validated predictive model.
- Production log review after deployment found no `LIVE_FINANCIAL_ADVICE` event in the sampled window because the scanner's observed candidates were rejected earlier (insufficient confirmation or exchange-minimum/risk-budget sizing); therefore the deployed code path passed CI and health checks, but a real candidate's advice output has not yet been observed in production. Do not claim otherwise.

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
- Latest verified successful deployment: `11ef70d6-f419-4229-bfbc-393e556f0ac7`, commit `55dae499df23d449806ffead167d12b49d93c795`, status `SUCCESS`.
- Latest push CI: `SAMER automated tests` run `50950194885` success; production smoke run `50950194803` success; production watchdog run `50950194866` success; paper-trading state backup run `50950194965` success.
- Latest inspected production protection audit: 2 open positions, 2 fully protected, 0 needing attention; 94 verified historical protection intents, 0 submitting, 0 ambiguous. This is a point-in-time log observation, not a guarantee of future protection.
- Latest inspected scanner cycles had no new entry: candidates were rejected for insufficient confirmation or exchange minimum order size exceeding risk budget. Do not remove these independent checks merely to increase trade frequency.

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

## 9. Latest scanner-capacity change (2026-12-22)

- Increased PAPER_SCAN_LIMIT from 24 to 32 symbols per cycle; independent OI-only sampling remains 24 symbols and batches remain non-overlapping.
- Added a regression test asserting 32 full-context symbols, 24 OI-only symbols, and no overlap; updated the fallback OI rotation estimate test from 19 to 17 minutes to reflect the 56 combined samples per cycle.
- This increases full-context public market-data request volume by approximately 33%. It does not relax market confirmation, net reward/risk, exchange minimum, margin, position-duplicate, or risk-budget checks.
- Functional code commit `b9427caf2375246972cbdc28faa3c647ab49b365` deployed successfully to Railway as deployment `44afc936-b1fc-486f-8770-f5f599a6d36e` at `2026-12-22T02:27:08.201Z`.
- Production `/health` returned HTTP 200 repeatedly after rollout. First observed live scan after rollout reported `market_contexts=27`, `pending=12`, `gate_eligible=4`, and 8 insufficient-confirmation rejections. Three candidates then failed net reward/risk below 2.0 and one failed because exchange minimum size exceeded the risk/notional ceiling; no new entry was opened in that cycle.
- GitHub `SAMER automated tests` run `50954058554` completed successfully, including Python safety/unit tests and JavaScript risk-guard tests. Production smoke run `50954058485` and production watchdog run `50954058609` succeeded. Free paper-trading state backup run `50954058607` was still in progress at the last check.
- An earlier test run exposed one stale OI-rotation expectation (19 minutes); the test was updated to 17 minutes, and the subsequent full automated test run passed.
- No market-confirmation, net-RR, exchange-minimum, margin, position-duplicate, or risk-budget thresholds were relaxed. No live order was created as a test.

## 10. Next session checklist

- [ ] Read this file and README.
- [x] Verify latest `main` commit and GitHub Actions results, including the new advisor isolation tests.
- [x] Verify latest Railway deployment and `/health` (stable 200 responses after brief rollout 502s).
- [ ] Check current adaptive-profit-protection cycle logs and exchange readback; distinguish skipped candidates from successful amendments.
- [x] Verify advisory isolation tests in CI and deployment success. [ ] Still observe a production candidate reaching the advisor and emitting `LIVE_FINANCIAL_ADVICE`; no such candidate occurred in the sampled post-deploy window.
- [ ] Identify the highest-priority unfinished task from current code/tests/issues, not from stale assumptions.
- [ ] Update this file with the new verified checkpoint before ending the session.

---
Last consolidated: 2026-12-22 (UTC); Project chat migration confirmed by user. Financial-advisor best-effort/non-blocking integration, tests, CI and Railway deployment verified. A production candidate has not yet reached the advisor in the sampled window. This is a living record; update after every meaningful project change.

## 11. Multi-factor market confirmation adjustment (2026-12-22)

- Production log inspection after the 32-symbol scanner expansion showed that the remaining confirmation gate required directional order-book confirmation in every case (`book_confirmed AND score >= 1`). This rejected setups even when two independent non-book context signals agreed.
- Updated the rule: a directional order-book confirmation requires one net supporting score; a neutral or opposed book requires two net context confirmations. The order-book sample must still be present and valid; missing/invalid book data remains blocked, and fresh high-impact news remains an unconditional veto. Opposing book pressure subtracts from the score, so it requires stronger context to overcome.
- Added regression coverage for neutral-book multi-factor confirmation, stronger evidence against an opposed book, and the unchanged news veto. Exchange minimums, net reward/risk, fees/funding/slippage, margin, position duplication, portfolio/per-trade risk and protective-order verification are unchanged.
- This is a gate-policy expansion, not a profitability claim. GitHub Actions for the functional change passed: automated safety/unit + JavaScript tests (`50954453104`), Toobit regression (`50954453159`), production smoke (`50954453097`), production watchdog (`50954453171`) and paper-state backup (`50954453142`).
- Railway production deployment `1eba31f6-e9cb-4278-a41c-91f771418d74` for the latest main commit `09fd42961079a495bf1081af9ea60d019f1b172c` reached `SUCCESS` at `2026-12-22T02:30:34.136Z`; environment status reported service online, one running replica, zero warnings/criticals, and no pending work.
- First observed scan after rollout: `pending=8`, `market_contexts=27`, `gate_eligible=0`, `INSUFFICIENT_CONFIRMATION=8`, no preflight candidates and no new entry. The observed AAVE sample had only one net confirmation (score 1) with a neutral book, so it was correctly rejected by the new two-factor rule. The earlier score-2 neutral-book examples were logged before rollout and therefore do not prove the new behavior in production. Continue observing later cycles for a real candidate that reaches multi-factor eligibility; never force an order for testing.
- No live order was created as a test. Exchange minimum, net-RR, cost, margin, position-duplicate, risk-budget and protection checks remain unchanged.

## 12. Post-rollout production observation (2026-12-22)

- The documentation/state checkpoint commit `26524e3e27d328d3aa27d3fc66cc9b3c103f4a92` is now deployed successfully as Railway deployment `c5af72ec-a3b7-42fd-b2b5-ea1a865d67a7`; previous deployment `1eba31f6-e9cb-4278-a41c-91f771418d74` was replaced/removed as expected. Production environment is `online`, one replica running, zero crashed, zero warnings/criticals, zero recent failures, and no pending work.
- GitHub Actions for the checkpoint completed successfully: automated tests `50954657782`, production smoke `50954657771`, production watchdog `50954657821`, and paper-state backup `50954657749`.
- Two scanner cycles after the functional multi-factor gate rollout: first `pending=8`, `market_contexts=27`, `gate_eligible=0`; next `pending=8`, `market_contexts=31`, `gate_eligible=1`, `INSUFFICIENT_CONFIRMATION=7`. The one eligible candidate was `ASE-SWAP-USDT` LONG, but preflight rejected it because Toobit minimum quantity `0.28` exceeded both the per-trade risk ceiling (`minimum_order_risk_pct=1.299325` vs `1.0%`) and single-position notional ceiling (`minimum_order_notional_pct=143.605841` vs `50%`). No order was submitted. Do not bypass these constraints or change leverage to disguise notional/risk exposure.
- Production protection audit at `2026-12-22 02:33:49 UTC`: 2 open positions, both `FULLY_PROTECTED`, 0 needing attention, 0 `SUBMITTING`, 0 `AMBIGUOUS`, 94 verified historical protection intents. Point-in-time only.
- No `LIVE_FINANCIAL_ADVICE` event appeared in the inspected interval because the only market-confirmed candidate failed the independent sizing preflight before an advice result could be logged. Advisor remains recommendation-only and cannot influence execution.
- This confirms the revised confirmation gate is now allowing at least one multi-factor-eligible candidate in production, but does not demonstrate profitability or a successful new order. Continue observing cycles; do not force a live order for testing.


## 13. Latest production observation after documentation rollout (2026-12-22)

- Latest repository commit before this observation: `a7c9a93f4e2d3ab4618dbe8b552e3bf31868dd9d`. Its Railway deployment `e37b52e8-02a5-4151-a3b1-e5ac5ed5f18c` reached `SUCCESS` at `2026-12-22T02:34:47.667Z`. The current production environment check reports service `online`, one running replica, zero crashed replicas, zero warnings/criticals, zero recent failures and no pending work.
- GitHub Actions for `a7c9a93f4e2d3ab4618dbe8b552e3bf31868dd9d` all completed successfully: automated tests `50955177251`, production smoke `50955177277`, production watchdog `50955177190`, and paper-state backup `50955177308`. Combined commit status is success.
- Two subsequent production scanner cycles show the expanded confirmation gate is admitting candidates, but no new trade was submitted:
  - At `02:34:52.799 UTC`: `pending=8`, `market_contexts=27`, `gate_eligible=2`; both candidates failed `risk_budget_below_exchange_minimum`. AAVE minimum order risk was `2.407894%` and minimum notional `287.368346%` of equity; 1000PEPE minimum order risk was `0.550663%` but minimum notional `59.848620%`, exceeding the `50%` single-position notional ceiling.
  - At `02:36:02.939 UTC`: `pending=8`, `market_contexts=31`, `gate_eligible=3`; all three candidates (ASE, AMZN and ARM) failed exchange-minimum sizing. Minimum notional requirements were approximately `144.08%`, `168.01%`, and `242.90%` of equity, respectively, above the `50%` ceiling; ASE and ARM also exceeded the `1%` per-trade risk ceiling.
- This is evidence that the revised market-confirmation gate is passing multiple real production candidates. The remaining observed blocker is exchange minimum quantity versus current risk/notional ceilings, not the confirmation gate. Do not bypass these constraints or silently raise exposure limits. No live order was submitted.
- Production protection audit at `02:35:46.949 UTC`: 2 open positions, both `FULLY_PROTECTED`, 0 needing attention, 0 `SUBMITTING`, 0 `AMBIGUOUS`, 94 verified historical protection intents. Point-in-time only. Adaptive-profit-protection cycles at `02:34:55` and `02:36:05` reported zero candidates, zero amendments and zero skips; no adaptive stop change was required in those cycles.
- Advisor observation remains open: the exchange-minimum sizing helper rejects these candidates before the current financial-advisor calculation stage, so no `LIVE_FINANCIAL_ADVICE` event was emitted for them. If advisory coverage is expanded, it must remain informational only and must not affect entry decisions, risk sizing or exchange actions.
- Next work: continue read-only production observation; investigate whether a separate, explicitly labeled hypothetical-size advisory can be calculated for candidates blocked by exchange minimums without mutating sizing or execution. Do not alter live risk ceilings or place test orders.


## 14. Hypothetical exchange-minimum advisory extension (2026-12-22)

- Added a separate, best-effort advisory calculation for a candidate whose Toobit minimum quantity exceeds the independently calculated live risk/notional ceiling. It uses modeled fees, funding, slippage, net reward/loss, margin and portfolio headroom at the hypothetical minimum quantity.
- Extended the advisor to report single-position notional headroom. Exceeding that limit is surfaced as a CAUTION with an explicit recommendation not to increase size merely to satisfy the exchange minimum.
- Hypothetical results are tagged `HYPOTHETICAL_EXCHANGE_MINIMUM`, `executable=false`, and `execution_authority=NONE`; the original `_risk_compliant_quantity` check still runs afterward and rejects the candidate exactly as before. No order, quantity, leverage or risk limit is changed by the advisory extension.
- Added regression tests for single-position notional warnings and for non-executable hypothetical exchange-minimum advice. GitHub Actions for code commit `f176bbace00431a194e77b850f10cd062773b2cb` all passed: automated tests `50955851672`, Toobit regressions `50955851727`, production smoke `50955851896`, production watchdog `50955851762`, and paper-state backup `50955851654`.
- Railway production deployment `0c5cfff0-d9c9-4f10-9adf-aec5fc9db1d6` for `f176bbace00431a194e77b850f10cd062773b2cb` reached `SUCCESS` at `2026-12-22T02:39:19.512Z`. The immediate environment check reported the service online, one running replica, zero crashed replicas, zero warnings/criticals and no recent failures. Combined Railway deployment status and GitHub commit status were successful.
- Post-deployment runtime observation of a candidate producing `LIVE_FINANCIAL_ADVICE_HYPOTHETICAL_MINIMUM` is still pending. Do not claim that a real candidate has yet exercised this new log path. Continue read-only observation and verify that the hypothetical log carries `executable=false` and `execution_authority=NONE` while the independent live sizing rejection remains unchanged. No live order was placed as a test.


## 15. Production verification of advisor visibility and hypothetical sizing (2026-12-22)

- Final code commit `b926c9a8dfde366db4eb0a72e78cb33e3a5882c9` routes financial-advisor observations through a small stdout emitter so Railway captures them even when the application logging handler suppresses INFO-level records. Both normal and hypothetical advisory observations use this path; the advisor remains read-only and best-effort.
- GitHub Actions for the final code commit all passed: automated tests `50956574323`, Toobit regressions `50956574355`, production smoke `50956574438`, production watchdog `50956574285`, and paper-state backup `50956574241`. Combined commit status is success.
- Railway deployment `06c664f5-33e7-427f-a02f-6d96c6a26256` for `b926c9a8dfde366db4eb0a72e78cb33e3a5882c9` reached `SUCCESS` at `2026-12-22T02:44:09.915Z`. Production is `online`, one replica running, zero crashed replicas, zero warnings/criticals, zero recent failures and no pending work.
- Verified live production scan at `02:44:45.681 UTC`: `pending=8`, `market_contexts=27`, `gate_eligible=4`, `INSUFFICIENT_CONFIRMATION=4`; 2 candidates failed `risk_budget_below_exchange_minimum` and 2 failed the independent net reward/risk floor. No new order was submitted.
- The hypothetical advisory log path is now verified in production:
  - AAVE LONG: `verdict=CAUTION`, net RR about `1.1973`, hypothetical minimum notional `9.273 USDT`, hypothetical risk `0.07770 USDT`, `executable=False`, `execution_authority=NONE`.
  - 1000PEPE LONG: `verdict=CAUTION`, net RR about `1.3917`, hypothetical minimum notional `1.9283715 USDT`, hypothetical risk `0.01775 USDT`, `executable=False`, `execution_authority=NONE`.
  - Normal advisory also logged 1MBABYDOGE LONG as `CAUTION` with net RR about `1.3512` before the independent `net_reward_risk_ratio_below_minimum` rejection.
- The scan confirms advisory output is informational only: it did not alter candidate eligibility, bypass the minimum-size rejection, relax the net-RR floor, or submit an order. The independent risk, notional, exchange-minimum, margin, cost and protection checks remain authoritative.
- Production protection audit at `02:44:07.869 UTC`: 2 open positions, both `FULLY_PROTECTED`, 0 needing attention, 0 `SUBMITTING`, 0 `AMBIGUOUS`, 94 verified historical protection intents. The adaptive shadow result evaluated both positions, held both, and reported `exchange_mutations=0`. Point-in-time only.
- During startup, the public RSS/market-feed transport reported transient `ReadTimeout` events, including Decrypt. The scanner still completed a cycle; do not treat external feed availability as guaranteed. Continue monitoring feed freshness and keep the high-impact-news safety behavior.
- Next work: continue observing subsequent live scans and protection audits. Do not change the 1% per-trade risk, 3% portfolio open-risk, 50% single-position notional, exchange-minimum or 2.0 net-RR constraints without explicit review. Never place a live test order or claim guaranteed profitability.


## 16. Owner-approved risk ceiling reduction with mandatory adaptive profit protection (2026-12-22)

- User explicitly approved reducing the remaining entry restrictions, with the requirement that profit protection apply to every live trade.
- Updated live preflight ceilings in `app/live_signal_bridge.py`:
  - Per-trade maximum modeled net loss: `1.5%` of equity (previously `1.0%`).
  - Aggregate open risk: `5%` of equity (previously `3.0%`).
  - Single-position notional: `150%` of equity (previously `50%`).
  - Minimum net reward/risk remains `2.0`; no relaxation to the net-profit floor.
  - Exchange minimum quantity, contract precision, configured exchange leverage, available margin, fresh account snapshots, funding/fees/slippage estimates, kill switch, duplicate-position checks, and attached protection checks remain enforced. The new limits are ceilings, not sizing targets.
- Updated `app/toobit_live_adapter.py`: a new live entry is rejected unless `SAMER_TOOBIT_ADAPTIVE_PROFIT_PROTECTION_ENABLED=true`. Each entry still carries attached stop-loss and take-profit prices, and the adapter verifies both protection legs against fresh exchange reads for the filled quantity. The adaptive worker separately tightens stops only after verified conditions; it does not loosen stops or open positions.
- Regression tests added for the approved risk ceilings, unchanged 2.0 net-RR floor, and the adaptive-protection entry prerequisite. One first CI run exposed an expected sizing fixture change (quantity 61 to 92 after the 1.5% risk cap); the regression expectation was corrected and the final run passed.
- Final code/test commit: `de666652a332ebba7ebc8136efced79b82699897`.
- Final GitHub Actions for that commit passed:
  - Automated tests `50958195907`.
  - Toobit regression tests `50958196074`.
  - Production smoke `50958195975`.
  - Production watchdog `50958195940`.
  - Paper-state backup `50958195959`.
  - Combined commit status: success.
- Railway production deployment `b3b4873f-7fab-43b3-8e54-dcc83fbfaa4c` reached `SUCCESS` at `2026-12-22T02:54:43.824Z`. Production is online with one running replica, zero crashed replicas, zero warnings/criticals, zero recent failures, and no pending work.
- Post-deployment verification:
  - `/health`, `/api/live/readiness`, `/api/paper/status`, `/api/paper/positions` and `/api/paper/metrics` returned HTTP 200.
  - Startup log confirmed `ADAPTIVE_PROFIT_PROTECTION_FLAG enabled=True` and the protection audit worker started.
  - Protection audit at `02:54:41.956 UTC`: 2 open positions, both `FULLY_PROTECTED`, 0 needing attention, 0 `SUBMITTING`, 0 `AMBIGUOUS`, 94 verified historical intents.
  - Adaptive profit-protection cycle ran at `02:55:25.055 UTC` and evaluated 0 candidates; no stop amendment was needed in that cycle.
  - Live scan at `02:55:23.225 UTC`: 12 pending candidates, 27 market contexts, 2 passed market confirmation. AAVE failed the revised ceilings because Toobit minimum quantity implied about `2.5074%` net risk and `288.38%` notional, above the new `1.5%` and `150%` ceilings. 1000PEPE failed the unchanged net reward/risk floor at about `1.4692` versus `2.0`. No new order was submitted.
- Public RSS/news sources emitted transient `ReadTimeout` errors during the observation window. The scanner completed a cycle and the high-impact-news gate remains fail-closed; monitor source freshness rather than bypassing this safety check.
- Do not further increase these risk ceilings or reduce the 2.0 net-RR floor without a separate explicit review. Never place live test orders or claim guaranteed profitability.


## 17. Owner-approved removal of locally imposed live-entry caps
- User explicitly confirmed: retain only invalid-order prevention, the bot's own strategy filters, and the user's requirements for net-profit/cost calculations and stop-loss/profit protection; disable other locally imposed entry restrictions.
- Removed from live preflight: the locally imposed 1.5% per-trade risk ceiling, 5% aggregate open-risk ceiling, 150% single-position notional ceiling, daily-loss entry lock, and hard 2.0 net reward/risk entry threshold. The 2.0 ratio remains an advisory reference only.
- Position sizing now uses the fresh Toobit available-margin snapshot, the account-configured symbol leverage, opening taker fee and estimated entry slippage, then rounds down to exchange quantity grids and caps at the exchange's maximum quantity. It does not scale up to bypass an exchange minimum.
- Preserved: positive modeled net reward after fees/funding/slippage; exact exchange symbol/contract status, minimum/maximum quantity and precision; available margin; configured account leverage; fresh account/position/order snapshots; kill-switch state; duplicate/conflicting-order checks; attached SL/TP; exchange readback verification; adaptive profit protection and monotonic stop tightening.
- Financial advisor remains advisory-only with no execution authority. Net reward/risk below 2.0 can be reported as a caution but no longer blocks the live preflight.
- No live test order was submitted. Changes are staged on branch `remove-owner-unrequested-entry-caps`; merge/deploy only after CI and production-safety review succeed.


## 18. Production follow-up: exchange insufficient-margin rejections
- After rollout of section 17, production logs showed strategy candidates reaching Toobit, but several market orders were explicitly rejected with Toobit `-1131 Balance insufficient`. The preflight had sized too close to the entire reported available margin (advisor headroom around 1.01–1.04x).
- Follow-up branch `fix-toobit-margin-preflight-rejection` adds a 1.20x margin-headroom reserve over initial margin plus estimated opening taker fee and entry slippage. This is a margin-validity sizing reserve, not a trade-quality filter or per-trade/portfolio risk cap.
- Explicit Toobit `-1131` business rejection is recorded as REJECTED with zero execution instead of being marked UNKNOWN and subjected to a failing lookup. Other uncertain write outcomes remain UNKNOWN and are never blindly retried.
- Strategy-order error logs now include the generated client order ID for reconciliation. The follow-up has not yet been merged or deployed at this checkpoint.


### 18.1. Merge, deployment and production verification
- Follow-up PR #188 merged successfully; production commit: `4e7181efc55317ead807c5b53b512e981ae82860`.
- Railway production deployment `15734c55-ff60-4e1e-b759-83fe9abc4eeb` completed SUCCESS at `2026-12-22T03:21:54Z`.
- CI on the PR head passed: full unit/safety suite, Toobit regressions, and read-only production safety check.
- Production service is ONLINE with one running replica, zero reported warnings/critical issues and zero recent deployment failures. Health and live-readiness endpoints returned HTTP 200.
- Post-deploy protection audit at `03:21:51Z`: 3 open positions, all 3 FULLY_PROTECTED, 0 needing attention; protection audit reported 0 SUBMITTING and 0 AMBIGUOUS intents, with 94 verified historical intents and 1 other state.
- Latest live scan at `03:22:00Z`: 20 pending candidates, 27 market contexts, 6 market-gate eligible, 14 rejected by the bot's own insufficient-confirmation filter; 5 candidates failed account preflight with `invalid_available_balance`. No new order was submitted in that scan. The bot correctly fails closed because available margin cannot be validated; do not bypass this as it is required to prevent invalid/underfunded orders.
- The earlier Toobit `-1131 Balance insufficient` responses are now classified as definitive REJECTED outcomes for future attempts; previously persisted UNKNOWN records are not retroactively rewritten. Other transport-ambiguous submissions remain UNKNOWN and must be reconciled before any retry.
- Margin sizing now keeps a 1.20x headroom reserve over initial margin plus estimated opening taker fee and entry slippage. This is a margin-validity reserve only; no per-trade, portfolio, daily-loss, single-position notional or hard net-RR entry cap has been reintroduced.
- No live test order was submitted.


## 19. Staged net-profit taking — implementation in progress (2026-12-22)

- User requested staged profit-taking be implemented and applied to every currently open position.
- Added `app/staged_profit_taking.py`, a deterministic pure planner with net-R stages P1=1.0R, P2=1.5R, P3=2.0R. Each stage plans 25% of original quantity, leaving approximately 25% as a runner. Threshold input is explicitly `net_profit_after_costs`; the caller must calculate net PnL after fees, funding and slippage.
- Planner validates LONG/SHORT close direction, exchange quantity step and minimum, remaining quantity, and dust. It returns at most the next eligible stage and requires stage completion to be durably recorded only after exchange fill reconciliation.
- Added `tests/test_staged_profit_taking.py` for thresholds, sequencing, short close side, net-vs-gross threshold, precision, minimums, dust and invalid inputs.
- PR #189: https://github.com/hamsaram19-bot/samer-ai-engine/pull/189; branch `feature/staged-net-profit-taking`; head commit `b32df8f5b312ce1f73ee85237fbf02069bc96631`.
- **Not production-ready / not live-enabled:** the PR currently contains planning logic and unit tests only. It does not submit partial-close orders, persist per-stage execution intents, reconcile partial fills, resize/reverify remaining TP/SL, or attach this planner to the live position worker. No currently open position has had a staged close applied. Do not merge/deploy or enable live stage mutations until these integration and regression tasks are complete.
- Toobit API docs reviewed: V1 futures orders expose explicit `BUY_CLOSE`/`SELL_CLOSE` sides; V2 regular orders encode close direction using `side` + `positionSide`. V2 plan-order documentation warns specified quantities do not automatically track remaining position size. Implement the supported close path with exact live quantity preflight and post-fill position/order reconciliation; never blindly retry ambiguous writes.
- No live test order was placed. Next: implement the dedicated partial-close transport and durable per-position/per-stage ledger; then worker orchestration, fill/fee reconciliation and protection resizing, tests, CI, merge, deploy, and read-only verification across all open positions.

### 19.1. Partial-close transport foundation (2026-12-22)
- Added a dedicated ToobitV2OrderClient.create_close_order_v1 method on the staged-profit branch. It only accepts an explicit LONG/SHORT position side and maps LONG to V1 SELL_CLOSE, SHORT to BUY_CLOSE; it sends the documented V1 market execution form (type=LIMIT, priceType=MARKET) with exact contract quantity and unique client order ID.
- The transport is disabled unless mutation opt-in is present, validates symbol/side/positive finite quantity/client ID, signs the request, and never retries a write after a transport error. It does not by itself submit any live order; the future worker must first persist a stage intent and verify fresh position and available-to-close quantity under the shared submission lock.
- Added mock-transport tests for mutation-off behavior, LONG/SHORT close-side mapping, signed request fields, invalid inputs, and single-attempt ambiguous transport behavior.
- Official Toobit V1 docs reviewed for explicit close sides and market-order semantics. Official docs also expose userTrades commission/realizedPnL and symbol-level futures balance-flow funding records. Funding flows are not uniquely attributed to LONG vs SHORT when both sides of the same symbol are open; any future stage executor must fail closed for that ambiguous case or obtain a stronger attribution source.
- Latest branch commit at this checkpoint: 61e246c16f2d9a491fab24b856e0c2675c5f7831. GitHub Actions has not yet reported a run for this latest commit; the earlier planner-only PR checks passed, but the new transport tests are still unverified. PR #189 remains open and is not deployed.
- Staged-profit execution remains disabled. No live order was placed. Next: durable stage lifecycle/intent ledger, authoritative net-PnL and funding attribution, fill reconciliation, TP/SL resizing and readback, worker integration, then full CI and production read-only verification.

### 19.2. Durable stage-intent ledger foundation (2026-12-22)
- Added app/staged_profit_ledger.py with file-backed SQLite intent persistence keyed by position lifecycle identity plus stage, unique client-order IDs, immutable intent conflict checks, and transactionally serialized state transitions.
- Lifecycle states: SUBMITTING, ACKNOWLEDGED, AMBIGUOUS, PARTIALLY_FILLED, VERIFIED, REJECTED, CANCELLED. Exchange acknowledgement alone never completes a stage; VERIFIED requires exchange status FILLED and cumulative executed quantity exactly equal to requested quantity. Partial fills and ambiguous outcomes remain fenced against blind resubmission; rejected/cancelled intents also remain non-retryable under the same stage key.
- Added tests/test_staged_profit_ledger.py covering persistence across ledger instances, duplicate/retry blocking, acknowledgement not completing, exact-fill verification, partial-fill and ambiguous fencing, terminal rejection, invalid/overfill quantities, and file-backed DB requirement.
- Latest commit at this checkpoint: 671f2b2e9f767a08093a16bc4735a44dcdfebea4. GitHub Actions run IDs 50965576466 (Toobit regression), 50965576462 (automated tests), and 50965576498 (supplementary safety watch) were queued; outcomes not yet known at checkpoint.
- The ledger is not yet wired to exchange submission or a background worker. Staged exits remain disabled and no live order has been placed. Next: test CI, authoritative fees/funding PnL attribution, fresh position validation, exchange fill/order reconciliation, TP/SL remaining-quantity verification, and worker integration.


### 19.3. CI verification and authoritative Toobit data audit (2026-12-22)
- Latest PR head before this checkpoint: `7d82483f3bf0f9f7a32ec56a2d658315005a5edd`. PR #189 remains OPEN, mergeable, and NOT merged.
- GitHub Actions for that exact head all completed successfully:
  - SAMER automated tests run `50965615191`: SUCCESS.
  - Toobit regression tests run `50965615189`: SUCCESS.
  - Supplementary safety watch run `50965615222`: SUCCESS.
  - The combined commit-status endpoint returned no status rows; the workflow-run conclusions above are the evidence for these checks.
- Railway production remains on the independent main branch, not this PR. At the time of this audit, environment status was ONLINE (1/1 replica running, 0 crashed, 0 warnings, 0 criticals, 0 recent failures, no pending work). The active deployment was `5e6bcc62-2fd8-4b39-93bc-3661100e9ac3`, commit `ed351d00e98de6815d45b917b9abdc6896b71ce5`. Staged-profit code is not deployed or live-enabled.
- Reviewed the official Toobit API documentation in detail:
  - Current `GET /api/v1/futures/positions` exposes symbol, side, average price, position quantity, available-to-close quantity, leverage, mark/last price, unrealizedPnL and realizedPnL; the documented response does not expose a position ID, opening order ID, or open timestamp.
  - `GET /api/v1/futures/historyPositions` is for historical positions that are already closed (including partial-close history rows), and exposes a history ID/openTime/fees. It cannot provide a reliable identity for a currently open position.
  - `GET /api/v1/futures/userTrades` exposes trade ID, orderId, time, symbol, qty, commissionAsset, commission, makerRebate, side, realizedPnl and ticketId. Documentation links trades to orders but does not define ticketId as a stable position-lifecycle identifier. Trade-history indexing is limited to the most recent 90 days; pagination and coverage must be verified.
  - The futures `balanceFlow` example is symbol-level and does not document a sufficiently precise funding-flow enum or position-side association. It is not safe to attribute a symbol's funding cash flow to one side when LONG and SHORT coexist.
  - Official docs: https://api-docs.toobit.com/api/usdt-m-account-and-trading and https://api-docs.toobit.com/api/usdt-m-api-v2.html
- Consequence: do not invent a lifecycle key from symbol+side or assume ticketId is a position ID. A robust executor must use a durable SAMER-owned entry lifecycle record (entry order/fills + unique lifecycle key) and reconcile the exchange position against it. Existing/manual/untracked positions, ambiguous same-symbol activity, missing trade-history coverage, and funding that cannot be attributed must be held out of automated staged closes until safely reconciled.
- Remaining implementation before activation: add/verify durable entry-to-position lifecycle association; read/paginate and validate userTrades; define authoritative realized/unrealized PnL and commission/rebate accounting; resolve funding attribution or fail closed; include conservative estimated exit slippage and close fees; serialize per symbol/side; validate fresh position and available quantity immediately before close; reconcile order/fills and partial fills; resize/read back TP/SL protection without leaving any uncovered remainder; integrate the worker and test restart/concurrency/ambiguous states.
- README on this PR branch was corrected because it still described obsolete live-entry risk ceilings. It now reflects the owner-approved removal of locally imposed entry caps while retaining strategy filters, positive net-after-costs, exchange validity, available-margin validation with 1.20x reserve, and mandatory TP/SL/profit protection. This documentation change is not merged or deployed.
- No live test order was submitted. Do not merge/deploy or enable staged-profit mutations until the remaining items and full regression suite are complete.



### 19.4. Stage-ledger reconciliation hardening (2026-12-22)
- Review of the durable ledger found that reconciliation did not reject a cumulative executed-quantity decrease, and could accept a changed exchange order ID. Added explicit guards for both conditions and regression tests.
- A second review identified a concurrency race: checking monotonic fill quantity before opening the SQLite transaction was not sufficient because two workers could read the same old value and write in reverse order. The invariants are now enforced again inside `BEGIN IMMEDIATE` in the same transaction as the update; a regression test exercises the transactional guard against a stale lower fill update.
- ACK handling also refuses to replace an already-known exchange order ID. Tests cover this identity invariant.
- Latest implementation/test commit: `c179b230d54adf21d1d43f3e1a3c902720fafe06` (current branch head may advance for this checkpoint update).
- GitHub Actions for that implementation commit passed:
  - Automated tests run `51012896327`: SUCCESS; Python safety/unit tests and JavaScript risk-guard tests completed successfully.
  - Toobit regression run `51012896286`: SUCCESS.
  - Supplementary read-only production safety watch run `51012896214`: SUCCESS.
- The previous CI pass for the docs-correction commit `355629e1a6ce552f0bfd3732f03e878722228a7b` also passed all three workflows: automated tests `51012668225`, Toobit regressions `51012668251`, and read-only production safety check `51012668239`.
- PR #189 remains unmerged and not deployed. The planner, V1 close transport and stage-intent ledger remain disconnected from the production position worker; no live staged close was sent.
- Remaining blockers are unchanged: durable entry-to-position lifecycle association; authoritative per-position PnL/fees/funding; complete trade-history pagination/coverage; fresh position and available quantity checks; live order/fill reconciliation including partial fills; TP/SL resizing and readback after partial fills; worker integration; concurrency/restart tests; latest-head CI and read-only production verification.
- No live test order was submitted.



### 19.5. Durable entry-lifecycle resolver foundation (2026-12-22)
- Added `app/staged_profit_position_lifecycle.py`, a pure fail-closed resolver for matching one live Toobit position to one durable SAMER entry lifecycle.
- Stable key format is `toobit-entry:<entry_client_order_id>:<entry_exchange_order_id>`; it does not use symbol+side as a lifecycle identity.
- Resolver requires exact symbol/side and exact exchange-contract quantity; an entry order in a fill-bearing terminal/partial state; both saved TP/SL exchange and client IDs plus prices; and protection metadata whose verified protected quantity equals the projected remaining quantity.
- Previously staged closes are subtracted only when their ledger state is VERIFIED and executed quantity exactly equals requested quantity. Any non-terminal/ambiguous stage outcome, unresolved historical entry on the same symbol/side, multiple exact matches, missing protection metadata, or quantity drift fails closed.
- Added `tests/test_staged_profit_position_lifecycle.py` covering exact match, verified stage projection, ambiguous stage, protection quantity drift, untracked position, multiple entry matches, opposite side, and unresolved historical entry attribution.
- This module is a pure projection foundation only. It is not yet wired to SQLite reads or the live worker; no exchange calls, PnL calculations, funding attribution, or order mutations occur in it.
- CI for exact implementation head `cf6f0128cd75cb230049b3426ebe044623a8c699` passed:
  - Automated tests `51014008663`: SUCCESS.
  - Toobit regressions `51014008569`: SUCCESS.
  - Supplementary read-only production safety watch `51014008583`: SUCCESS.
- PR #189 remains open, mergeable, unmerged and undeployed. No live test order was submitted.
- Remaining blockers: connect the resolver to authoritative SQLite order/protection/stage records; prove actual current position quantity and available-to-close quantity immediately before close; obtain complete, position-attributed trade/commission/rebate history; resolve funding attribution (or continue to fail closed); compute net PnL including remaining exit fee/slippage; serialize per lifecycle; submit/reconcile close orders including partial/ambiguous outcomes; resize and read back both TP/SL legs safely after each verified partial close; integrate a worker; and run latest-head CI plus read-only production verification before activation.



### 19.6. Read-only lifecycle audit endpoint (2026-12-22)
- Added authenticated GET `/api/private/toobit/staged-profit/lifecycle-audit` in `app/toobit_live_adapter.py`.
- Endpoint reads fresh exchange open positions and joins local `samer_order_ledger`, `samer_live_order_protection`, and `samer_staged_profit_intents` records. It prefers the explicitly persisted protection `position_side`, using entry order side only as a fallback for older metadata.
- Each live position is reported as MAPPED only when one exact durable entry lifecycle, verified prior staged-close projection, and saved protection quantity/identity match. Otherwise it reports UNRESOLVED with a bounded reason. It also reports whether available-to-close quantity equals current position quantity.
- Endpoint is read-only: it does not calculate profit triggers, place/close orders, change TP/SL, or enable staged-profit execution. `profit_trigger_ready_positions` is hardcoded to 0 until authoritative position-attributed net PnL/funding accounting and execution protections are implemented.
- Resolver hardening: unresolved entry states block mapping; canceled zero-fill entries are ignored; any unresolvable historical entry on the same symbol/side blocks mapping rather than being silently ignored.
- CI for exact head `0102f1d823e87c9953afb901c3acae3e450ca47e` passed:
  - SAMER automated tests `51014444445`: SUCCESS.
  - Toobit regression tests `51014444334`: SUCCESS.
  - Supplementary read-only production safety watch `51014444328`: SUCCESS.
- Previous head `76d78f13113ca8373120cc3381f433dc7855213e` also passed unit tests `51014354013`, Toobit regressions `51014354002`, and supplementary safety watch `51014353961`.
- This endpoint has not been called against production in this session; no endpoint response or live position mapping is claimed. PR #189 remains unmerged and undeployed. No live test order was submitted.
- Remaining blockers: verify the new endpoint on a safe read-only production call; implement complete position-attributed PnL/commission/rebate/funding data (or fail closed when any component is missing); add conservative exit fee/slippage; implement per-position serialization and live close reconciliation; safely resize and read back both TP/SL legs after verified partial fills; integrate the worker; run latest-head CI and read-only production checks before activation.



### 19.7. Stronger lifecycle identity fence (2026-12-22)
- A final safety review identified a remaining false-match scenario: an old bot entry could have been closed manually or by exchange TP/SL, then a manual position could later be opened on the same symbol/side with coincidentally identical quantity. Local entry identity plus quantity equality cannot prove that the historical entry is still the currently open exchange lifecycle.
- Hardened `resolve_staged_position_lifecycle` to require an explicit `lifecycle_verified=True` proof from a separate authoritative exchange-history reconciliation step. Without that proof it returns `entry_lifecycle_not_authoritatively_verified`.
- The read-only audit endpoint explicitly supplies `lifecycle_verified=False` until that proof mechanism exists. Therefore it will report positions as UNRESOLVED rather than claim a false lifecycle mapping; no profit trigger becomes ready.
- Added a regression test proving that exact local identity and quantity do not substitute for authoritative lifecycle proof.
- This is intentionally a fail-closed fence. Implementing the proof requires documented, complete entry-fill/userTrades and close-history correlation (including manual/out-of-band activity); do not simply flip the flag or infer identity from symbol+side/quantity.
- Latest implementation commit at this checkpoint: `aff6208a250757cbee5269887a891fa0b092c3b5`. CI is pending for this head.
- Previous head `0102f1d823e87c9953afb901c3acae3e450ca47e` passed automated tests `51014444445`, Toobit regressions `51014444334`, and read-only safety watch `51014444328`.
- Production remains on Railway deployment `5e6bcc62-2fd8-4b39-93bc-3661100e9ac3`, commit `ed351d00e98de6815d45b917b9abdc6896b71ce5`, state ONLINE, 1 running replica, 0 crashes, 0 warnings, 0 critical issues, 0 recent failures. PR #189 is not deployed.
- No live test order was submitted.



### 19.8. Trade-history lifecycle proof and pre-entry snapshot (2026-12-22)
- Added signed `ToobitV2OrderClient.get_user_trades()` for documented V1 `GET /api/v1/futures/userTrades`, including strict symbol/time/cursor/limit validation and array/data response validation.
- Added bounded `_fetch_complete_user_trade_history()`: paginates descending trade IDs using exclusive `fromId`, de-duplicates only identical trade IDs, validates requested time range and symbol, and fails closed on cursor stalls, conflicting duplicates, saturation, or more than 100 pages. Query windows are capped at the documented 90-day history index.
- Added `app/staged_profit_trade_reconciliation.py`. It replays BUY_OPEN/SELL_OPEN/BUY_CLOSE/SELL_CLOSE fills in timestamp/trade-ID order, reconstructs the active non-flat lifecycle, and requires:
  - The active lifecycle's only opening order ID is the saved SAMER entry order.
  - Every close fill in the active lifecycle belongs to a saved TP/SL or staged-close order ID.
  - Reconstructed contract quantity exactly matches the current Toobit position.
  - Weighted average opening price matches the exchange average within the contract tick size.
  - Complete history coverage is explicitly asserted by the caller; missing or inconsistent data fails closed.
- Persisted `pre_entry_position_contracts=0` and an offset-aware pre-entry snapshot timestamp in `samer_live_order_protection` at the final live-entry boundary, immediately after a fresh Toobit read proved that exact symbol/side was flat. Added schema migration and metadata readback.
- The read-only `/api/private/toobit/staged-profit/lifecycle-audit` now fetches complete trade history from each saved pre-entry snapshot and sets `lifecycle_verified=True` only after trade replay proves the current lifecycle. It also checks saved protection and stage-ledger projection. Existing entries without the pre-entry proof, entries older than the supported 90-day history window, manual scale-ins, unrecognized manual closes, manual reopen, or quantity/average-price drift remain UNRESOLVED.
- This endpoint remains strictly read-only. It never submits a close, never modifies TP/SL, and `profit_trigger_ready_positions` remains 0 because funding attribution and exchange PnL/fee semantics are not yet fully reconciled.
- Added tests for trade-history pagination, cursor progress, saturation, symbol/time validation, pre-entry snapshot persistence, and trade lifecycle reconstruction including manual activity.
- CI for exact implementation head `a5a62b721380774a2253111ea8b0bf8bed681957` passed:
  - SAMER automated tests `51015851487`: SUCCESS.
  - Toobit regression tests `51015851439`: SUCCESS.
  - Supplementary read-only production safety watch `51015851465`: SUCCESS.
- CI exposed and fixed a nullable SQLite metadata comparison issue: SQL NULL is now compared as None rather than the string `"None"`. No failed check was waived.
- No live test order was submitted. The new audit endpoint has not yet been invoked against production; PR #189 remains unmerged and undeployed.
- Remaining work before staged-close activation: verify the read-only audit endpoint on production after a reviewed deployment; implement authoritative net PnL semantics including position-level realized/unrealized PnL, all commissions/rebates, and funding attribution (or fail closed); include conservative remaining exit fee/slippage; implement per-position serialization and live close/fill reconciliation; safely resize and read back both TP/SL legs after each verified partial close; integrate a worker; and pass latest-head CI plus production read-only verification.



### 19.9. Funding attribution, verified net PnL and read-only stage plan (2026-12-22)
- Added signed Toobit V2 `GET /api/v2/account/balance-flow` reader with `accountType=FUTURES`, `coin=USDT`, and `flowType=FUNDING_SETTLEMENT`. Added complete bounded pagination, ID de-duplication, account/asset/type/symbol/time validation, and exact target-symbol filtering.
- Funding attribution now reconstructs both LONG and SHORT contract balances from the saved pre-entry snapshot and complete V1 trade fills. A symbol-level funding change is attributed to the target position only when exactly one side was open at the settlement time. Both-side, neither-side, trade-near-settlement (60-second guard), incomplete history, invalid balance, or unrecognized flow cases fail closed. Positive flow change is treated as received cashflow; negative as paid.
- Added persistence/readback of the opposite-side quantity at the pre-entry snapshot, so a pre-existing hedge side is not assumed to be flat.
- Added strict net PnL accounting:
  - Verify exchange unrealized PnL against contract quantity × contract multiplier × signed mark/entry price difference.
  - Reconcile exchange realized PnL against the complete trade-fill realized PnL either before fees or net of recorded opening/closing net commissions; reject ambiguous or mismatched fee basis.
  - Include attributed funding cashflow, actual historical commissions/rebates, current Toobit close-taker fee rate from `GET /api/v1/futures/commissionRate`, and remaining exit slippage estimate (floored at 0.1%).
  - Missing/unverified accounting inputs or geometry mismatch prevent a net PnL result.
- Read-only lifecycle audit now calculates `net_profit_after_costs`, scales the stored initial net-risk estimate by actual filled quantity, computes net R, and produces the next P1/P2/P3 staged-profit plan using exact contract step/minimum rules. The planner now returns HOLD for zero/negative net profit rather than treating a loss as an invalid input.
- Added original opened quantity to trade-history replay and cross-checks it against the durable entry order ledger's executed quantity before using the initial risk denominator.
- The audit response remains strictly read-only: `profit_trigger_ready=false`, `profit_trigger_ready_positions=0`; no staged close worker is connected and no order is submitted. The audit endpoint has not yet been invoked against production.
- CI for exact implementation head `45910efa52dc294810e8df16c0096732de973474` passed:
  - SAMER automated tests `51018220173`: SUCCESS.
  - Toobit regression tests `51018220147`: SUCCESS.
  - Supplementary read-only production safety watch `51018220187`: SUCCESS.
- The earlier fixture-only failure in the funding-settlement fetch test was corrected by supplying a valid `accountType=FUTURES` row; latest-head CI is green.
- Railway production remains ONLINE, one running replica, zero crashes/warnings/criticals/recent failures. Active deployment `5e6bcc62-2fd8-4b39-93bc-3661100e9ac3` is main commit `ed351d00e98de6815d45b917b9abdc6896b71ce5`; PR #189 is not deployed.
- No live test order was submitted.
- Remaining work before activation: implement and test the actual serialized staged-close worker; persist submission intent before transport; reconcile acknowledged/partial/ambiguous/final fills without blind retries; after each verified partial close, amend and read back both TP/SL legs to the exact remaining quantity without cancelling existing protection prematurely; add restart/concurrency and failure-recovery tests; then run latest-head CI and read-only production verification. Do not merge/deploy or enable stage mutations until these are complete.



### 19.9. Staged-profit executor integration and protection continuity (2026-12-22)
- Kept the canonical orchestrator in `app/staged_profit_executor.py`; removed a duplicate adapter-local worker so there is exactly one staged execution path.
- Integrated the executor into the existing 60-second live management cycle behind `SAMER_TOOBIT_STAGED_PROFIT_TAKING_ENABLED` (default false). The worker is invoked when the feature flag is on **or** a durable stage intent remains pending.
- Pending-intent reconciliation continues even if the staged feature flag is switched off, live-entry readiness is false, or the kill switch blocks new submissions. The separate `submission_allowed` callback gates only new staged close orders on feature flag + live readiness + kill switch.
- Pending intents are reconciled before the fresh market/account audit. If the feature flag/readiness/kill switch prevents new submissions, the expensive new-candidate audit is skipped, but already-submitted close orders are still looked up, partial remainders cancelled, and protective legs reconciled.
- Added a safe SQLite release operation for a `SUBMITTING` claim only when no exchange order ID or execution quantity exists and the live submission gate closes before the exchange write. Exchange-visible or ambiguous intents cannot be released.
- Added V1-specific signed Toobit order lookup and cancellation for the V1 partial-close transport. The executor no longer tries to reconcile V1 close orders through the V2 order endpoint.
- If a market close is partially filled, the executor cancels the unfilled remainder and requires a terminal V1 order readback before resizing protection. If cancellation remains ambiguous/open, it does not resize or submit another stage.
- Each stage intent now durably records the exact pre-close SL/TP order IDs and client IDs. The executor rechecks those identities before resizing. After both new protection legs are read back, the metadata writer atomically compare-and-swaps the new SL/TP identities and remaining protected quantity in both the protection metadata table and stage-intent ledger. If readback or CAS fails, the stage remains pending; no blind protection mutation retry occurs.
- The lifecycle audit exposes saved verified protection identities and a separate `stage_candidate_ready` signal. The read-only audit still reports `profit_trigger_ready=false`; actual execution requires the executor's fresh locked preflight and exchange acknowledgment.
- Added/updated regression coverage for V1 close lookup/cancel, partial remainder cancellation, exact protection identity, atomic protection metadata CAS, failure recovery without repeating a resize, pending reconciliation when fresh audit fails, kill-switch/readiness submission gating, and safe unsubmitted-claim release.
- Latest exact implementation head `2d8a3ac4b039445888ce5f0db3715f3cfe6d1df7` passed all required CI:
  - SAMER automated tests `51024029551`: SUCCESS.
  - Toobit regression tests `51024029597`: SUCCESS.
  - Supplementary read-only production safety watch `51024029607`: SUCCESS.
- The staged feature flag remains disabled by default and has not been enabled in Railway. No staged close order has been submitted; no live test order was placed. PR #189 remains unmerged and undeployed at this checkpoint.
- After merge/deploy, required next step is a read-only production lifecycle audit. Existing positions without the saved zero-position pre-entry snapshot, complete trade history, attributable funding, and verified TP/SL identities must remain UNRESOLVED and must not be staged. Enable the feature flag only after the production audit and endpoint health checks succeed.



### 19.10. Serialized staged-profit executor and recovery (2026-12-22)
- Added `app/staged_profit_executor.py` and wired it into the main worker loop on this feature branch only.
- Runtime opt-in is `SAMER_TOOBIT_STAGED_PROFIT_TAKING_ENABLED`; default is `false`. Production `main` does not import or call this worker, and the feature branch has not been merged or deployed.
- New close submissions share the global `_SUBMIT_LOCK` with other live position/protection mutations. The worker re-runs the read-only net-PnL audit under the lock immediately before submission; verifies exact position and available quantity, saved and live TP/SL identities, active full-position dynamic TP/SL orders, valid mark-price bracket, and absence of any regular open order on the symbol.
- A deterministic client order ID and durable stage claim are registered before transport. Duplicate claims cannot submit. The live strategy/readiness/kill-switch gate is checked before the fresh audit and again after the durable claim; if it closes before exchange I/O, the unsubmitted claim is safely deleted.
- Close execution uses explicit V1 close-side semantics. ACK is never treated as fill: the worker reads the order back by client ID, validates symbol/client identity, and reconciles cumulative executed quantity. Unfilled NEW market orders and partially filled market orders have their remainder cancelled and re-read; if the remainder remains open, the worker keeps the intent pending and does not submit another close.
- On exact full fill or terminal partial fill, the worker persists a one-shot TP/SL resize attempt before the exchange write, updates both protection legs through the Toobit trading-stop operation, then verifies live position, available quantity, both active fixed TP/SL legs, exact remaining size, and a valid bracket around mark price.
- The protection metadata writer performs an atomic compare-and-swap across `samer_live_order_protection` and `samer_staged_profit_intents`, updating both exchange order/client IDs and protected quantity together. It requires the exact pre-close identities saved in the stage intent.
- Restart recovery is readback-only after a persisted resize attempt: if Toobit replaced the TP/SL IDs but metadata persistence was interrupted, the next cycle can verify the exact live pair and atomically update metadata/ledger without repeating the resize. If readback or CAS cannot be proven, the stage remains pending; no blind retry.
- New stage submissions are skipped unless the durable protection-metadata writer is supplied. Existing pending intents continue reconciliation even if the fresh market audit is unavailable.
- Added tests for exact full fill, terminal partial fill and cancellation, unfilled NEW cancellation, stale-audit rejection, position/protection mismatch, open-order blocking, kill-switch gate closure before and after durable claim, ambiguous close/resize outcomes, restart recovery after TP/SL ID replacement, and atomic metadata/ledger CAS.
- Latest tested feature head `2d8a3ac4b039445888ce5f0db3715f3cfe6d1df7` passed:
  - SAMER automated tests `51024029551`: SUCCESS.
  - Toobit regression tests `51024029597`: SUCCESS.
  - Supplementary read-only production safety watch `51024029607`: SUCCESS.
- Production remains on main commit `83279c988cf4ac7db9b99e3c4c8525337228a869`, deployment `761e62a1-3bba-477a-b47a-4e2ad5354d45` SUCCESS, service ONLINE with one running replica, zero crashes, zero warnings/criticals, and zero recent failures.
- The executor file was briefly committed to main without any import or call, then removed; the cleanup deployment above succeeded. Current main contains no reference to the staged executor.
- No live test order was submitted. No staged close has been applied to any production position. The production read-only lifecycle audit endpoint has not yet been invoked.
- Remaining before merge/deploy: perform an authenticated production read-only lifecycle audit and verify all current positions' mapping/accounting/protection results; review any unresolved positions. Keep the staged-profit flag disabled and do not merge/deploy or enable stage mutations until this audit and all remaining regression checks pass.



### 19.10. Final staged-executor hardening and exact-head verification (2026-12-22)
- Added pre-close SL/TP exchange order IDs and client IDs to each durable stage intent. The executor now compares the active exchange protection identities with those saved identities before changing either leg.
- Reworked post-close protection persistence into one SQLite `BEGIN IMMEDIATE` compare-and-swap transaction that updates both `samer_live_order_protection` and `samer_staged_profit_intents` only when both still match the exact pre-close identities. The replacement IDs and protected quantity are committed together; stale identity or partial DB update rolls back both tables.
- Added migration coverage for all pre-close protection identity columns and tests for successful ID replacement, stale-CAS rejection, metadata persistence failure, and no repeated TP/SL mutation after an ambiguous readback.
- The main loop now continues reconciling durable pending stage intents even when the new-stage feature flag is switched off. The feature flag, live readiness and kill switch gate only new staged close submissions. Pending partial fills are still cancelled/reconciled and TP/SL protection read back.
- Pending stage reconciliation runs before the fresh candidate audit. When new submissions are disabled, the expensive candidate audit is skipped; pending close and protection recovery still runs.
- The submission gate is checked before claiming and again immediately before the V1 exchange write. A claim can be released only while still `SUBMITTING`, with no exchange order ID and zero execution.
- Added an independent second default-off arming gate: SAMER_TOOBIT_STAGED_PROFIT_TAKING_ARMED=false. New staged close submissions require both ENABLED and ARMED, plus live strategy readiness and kill-switch checks. Existing pending close intents continue reconciliation while either new-submission gate is off.
- Final implementation head `0fdac75cc202b05493948236940b28eeefcd5874` passed all required CI:
  - SAMER automated tests `51024224943`: SUCCESS.
  - Toobit regression tests `51024224974`: SUCCESS.
  - Supplementary read-only production safety watch `51024224991`: SUCCESS.
- No production merge/deploy or staged feature-flag enablement has occurred. No live staged order has been submitted. After merge/deploy, perform the read-only production lifecycle audit before enabling new staged closes.
- Documentation checkpoint head `0fdac75cc202b05493948236940b28eeefcd5874` also passed all three workflows: automated tests `51024224943`, Toobit regression `51024224974`, and supplementary read-only safety watch `51024224991` — all SUCCESS.
- Latest continuity checkpoint head `bb340e39759a450fe4dc015fa822f78a817f9b28` passed all three workflows: automated tests `51024480678`, Toobit regression `51024480808`, and supplementary read-only production safety watch `51024480676` — all SUCCESS.

- Added a second independent default-off arm gate: SAMER_TOOBIT_STAGED_PROFIT_TAKING_ARMED=false. New staged close submissions require both ENABLED and ARMED, plus live strategy readiness and kill-switch checks. Existing pending close intents continue reconciliation while either new-submission gate is off.
- Latest exact implementation/documentation head 5b19872767570529d6bb3cd36b9bdf7be2810080 passed all required CI:
  - SAMER automated tests 51024752085: SUCCESS.
  - Toobit regression tests 51024752057: SUCCESS.
  - Supplementary read-only production safety watch 51024752080: SUCCESS.
- Safe rollout sequence is now explicit: merge/deploy with both staged-profit gates left false; perform authenticated read-only production lifecycle audit and health checks; review mapped/unresolved positions; only then consider enabling staged closes. Production main still does not contain the staged executor or lifecycle audit endpoint.


## 19.11 Production rollout and read-only verification (2026-12-22)

- PR #189 was squash-merged as main commit e1bca4d1ddafd9480d04db2a5b2524b0b73cefbd.
- Railway production deployment b7534d7e-a928-48fe-8155-0e29d2dcde73 completed SUCCESS for the merged main commit.
- Production service is ONLINE with one running replica, zero crashes, zero warnings, zero critical issues and zero recent failed deployments.
- Startup log explicitly reported STAGED_NET_PROFIT_TAKING_FLAG enabled=False armed=False. Both independent gates for new staged-close submissions are off.
- Railway verifier samer-health-200 (1f37cbe8-2c99-4f65-a512-a7514fb67685) is VERIFIED: GET /health returned HTTP 200 in 164 ms.
- Railway verifier staged-lifecycle-readonly-audit (1d943683-59c7-4311-91a4-2c5084201b94) is VERIFIED. The authenticated read-only lifecycle endpoint returned successfully and satisfied checks for the exact audit mode, live_order_submission=false, positions_closed=false, and profit_trigger_ready_positions=0.
- No staged close order or live test order was submitted. New staged-close execution remains disabled.
- The verifier summary did not expose per-position mapped/unresolved counts. Do not infer that every current position is eligible or fully mapped. Review the audit's detailed per-position results before enabling either staged-profit gate; positions without complete authoritative lifecycle and cost attribution must remain unresolved/HOLD.

## 19.12 Trade-cost report hardening, PR #219 (2026-12-22, not merged or deployed)

- Funding older than Toobit's 90-day balanceFlow history is reported incomplete, never as zero. Windows overlap and are bounded by an operation cap and a total deadline.
- Funding stays account-wide, symbol-level and unattributed. Close reason is null (NOT_PROVIDED_BY_EXCHANGE).
- Report persistence is one SQLite transaction off the event loop; failure returns persistence_complete=false without failing the report.
- PR #219 is rebased onto PR #220 and depends on it. Verified only with mocks and local tests; no live Toobit calls.

## 19.13 Reverse-position lifecycle, PR #223 (2026-12-23, not merged or deployed)

- Added startup recovery, reconciliation, partial-open handling, one-shot replacement TP/SL with readback, and per-symbol position-mode verification. See docs/TOOBIT_REVERSE_LIFECYCLE.md.
- Real reversal execution stays blocked: Toobit exposes no One-Way/Hedge field. No route submits a reversal; only the live scan can, behind default-off gates.
- SAMER_TOOBIT_REVERSE_LIFECYCLE_ENABLED defaults to false.
- Added the funding report elements that static/index.html's script referenced but never had.
- Verified with mocks only; no live Toobit calls. The user has said a separate independent reviewer is not required; hard safety blockers and an explicit production release decision still apply.
- The live scan now calls app/reverse_coordinator.py for gate-approved opposite signals. New gates SAMER_TOOBIT_REVERSE_COORDINATOR_ENABLED and SAMER_TOOBIT_REVERSE_EXECUTION_ENABLED default to false. Position mode remains a hard external blocker.
- Ordinary live-entry filtering now blocks every candidate for a symbol with any positive open position, including opposite-side candidates; unknown side data also blocks. The dedicated reverse coordinator remains the only permitted transition path and stays default-off.
- Reversal candle freshness uses the interval-specific closed-candle age plus a 30-second bounded publication grace. Future, incomplete, misaligned, discontinuous, and genuinely stale candles remain rejected.
- Initial CI on the preceding head exposed two test expectation/fixture issues; both were corrected. All four required workflows passed on code head `497b3e6a07c8b1ddc3064ffaba8a85dc5f5a8dc8`: automated tests, Toobit regression, multi-agent research, and supplementary safety watch.


## 19.14 Reverse-position runbook correction (2026-12-23)

- Updated `docs/TOOBIT_REVERSE_LIFECYCLE.md` to remove obsolete statements about 45s/120s/300s fixed candle freshness and opposite-side ordinary entries.
- Runbook now documents timeframe interval + 30-second publication grace, future/incomplete/stale candle rejection, and fail-closed ordinary-entry blocking for any symbol with an open position.
- Clarified that Toobit `reversePosition` returns an opening `orderId` when acknowledged but accepts no caller-supplied client order ID; if the response is lost, history matching is not deterministic enough to release the symbol.
- Documentation-only commit `48becdc1134a944dd63c2955a1102a6d073a2bcb`; no runtime code changed in this commit. All four required workflows remain green on the latest runtime-code commit above.
- PR #223 remains open, draft, unmerged and undeployed. Production Railway service remains on `main`, with its existing successful deployment online. No live Toobit orders, positions, account settings, or execution gates were changed.
- Position mode remains UNKNOWN: the official `accountLeverage` example exposes `symbolId`, `leverage`, and `marginType`, not a documented One-Way/Hedge field. Real reverse execution remains blocked pending authoritative Toobit evidence.


## 19.15 Per-intent operator approval hardening (2026-12-23)

- Removed implicit coordinator self-approval. A ready reverse plan now waits in `AWAITING_OPERATOR_APPROVAL`; the coordinator no longer turns an environment gate into approval for a specific trade.
- Added durable one-time operator approval to the SQLite reversal ledger. Approval is valid for five minutes and bound to the exact symbol, old/new side, contract quantity, replacement SL/TP prices, trigger type and closed-candle evidence fingerprint.
- Added authenticated `POST /api/private/toobit/reverse/intents/{intent_id}/approve`. The endpoint only records approval; it performs zero exchange mutations. The next live scan must reproduce the same evidence and re-pass current position, margin, protection, account-mode and kill-switch checks before the approval can be consumed once.
- Unsubmitted intents are superseded when evidence changes; expired unsubmitted intents are cancelled by recovery. Approval cannot release or retry an ambiguous submission.
- Regression tests cover exact-phrase matching, missing protection-plan rejection, single-use approval, lifecycle expiry/recovery, coordinator approval flow and kill-switch recheck.
- Latest full CI on documentation head `c9bc9107c947af79cbe14a4ce6e1577b19fd6082`: Toobit regression, multi-agent research and supplementary safety watch passed; SAMER automated tests were still running at the time of this note.
- This is branch-only work. PR #223 remains draft, unmerged and undeployed. Production Railway service remains on `main`; no live Toobit orders, positions, account settings or execution gates were changed.
- Hard release blocker remains unchanged: Toobit has not provided authoritative One-Way/Hedge mode evidence. Even a per-intent approval cannot override UNKNOWN account mode.
- Follow-up documentation head `992d63d610849f91d148da3c0a5a682efafb94e7` completed all four workflows successfully: SAMER automated tests 51358831211, Toobit regression 51358831152, multi-agent research 51358831151, supplementary safety watch 51358831184.


### 19.16 Toobit position-mode enum normalization (2026-12-23)
- Official Toobit error-code documentation distinguishes WHOLE-position and SEPARATE-position modes: -3152 requires SEPARATE; -3153 requires WHOLE; -3151 states separate-position mode is unsupported for the relevant operation.
- The accountLeverage published response still does not expose a documented position-mode field, so this does not remove the live account-mode blocker. However, if a future authoritative symbol row exposes `positionType=WHOLE` or `positionType=SEPARATE`, the mode parser now normalizes those values to ONE_WAY/HEDGE respectively rather than incorrectly returning UNKNOWN.
- Added regression coverage for both documented enum values. The code/test commit d1718f23162a0a33eccc3ba5f17f121bc7d07ddc passed automated tests, Toobit regressions and multi-agent research; its safety-watch run was cancelled when the PR head advanced. All four workflows then passed on documentation/state head ad380c43e10bcbd3440cdfe7cbc32ffb3e5b1613. A subsequent comment-only clarification is at current PR head c58c6cfeb173e9d8ac73fe00c6395f7de5e41255.
- Branch-only; PR #223 remains draft, unmerged and undeployed. No exchange/account mutation performed.

- Updated `docs/TOOBIT_REVERSE_LIFECYCLE.md` at commit a858754dccfd280d4d9e4b38bab49d0470e27820 to reflect current separate-isolated product availability and the WHOLE/SEPARATE enum parser. This is documentation-only; no account-mode API field has been established.

### 19.17 Staged close/open alternative research (2026-12-23)
- Current official Toobit API docs show standard V1 orders return both exchange `orderId` and `clientOrderId`; `GET /api/v1/futures/order` accepts `origClientOrderId` as a lookup key. V1 market orders use `type=LIMIT` plus `priceType=MARKET`. Existing adapter has a caller-ID V1 close submission/readback and client-ID-based opening order support/readback.
- Documented a potential two-stage replacement for the one-click reverse route in `docs/TOOBIT_REVERSE_LIFECYCLE.md`: persist/claim close ID, close once and reconcile, verify old side flat, then persist/claim a separate open ID, open once with attached protection and reconcile. No stage ledger/state machine has yet been implemented; this design is research only and remains disabled.
- The staged approach can reduce unknown-order identity risk but creates a flat-position interval and cannot guarantee the opposite opening order will fill. It still requires verified account mode, crash-safe per-stage atomic claims, partial-fill/recovery handling, and extensive tests.
- Separate isolated margin is now officially live for standard Futures; the account's own mode remains unobservable from the published `accountLeverage` example, so the existing UNKNOWN gate remains mandatory.
- Runbook research commits: 7278c3251bca093d7cf293a647070dbdca7a4cd8 and 2a2816233f8399dc7d8701722e208cd1fc852df8. Branch-only, unmerged, undeployed; no exchange mutation.

### 19.18 Critical correction: WHOLE/SEPARATE are not One-Way/Hedge (2026-12-23)
- A closer read of Toobit's official error-code definitions (-3152 SEPARATE_POSITION_WITH_WRONG_MODE; -3153 WHOLE_POSITION_WITH_WRONG_MODE) shows they distinguish separate vs whole position handling. The docs do not state these are synonyms for One-Way vs Hedge. The previous parser mapping of WHOLE -> ONE_WAY and SEPARATE -> HEDGE was therefore unsupported and unsafe.
- Corrected `app/toobit_position_mode.py`: WHOLE and SEPARATE are no longer accepted as One-Way/Hedge evidence. Added regression test requiring both values to remain UNKNOWN. Updated the runbook accordingly.
- This correction supersedes the earlier 19.16 enum-normalization note. Account mode remains UNKNOWN pending an explicit documented One-Way/Hedge field or written Toobit confirmation.
- Code commit c1e765fc4402d5de9ef35f7d08cc34a3834fba14; regression test commit 87b5815592292368ee331f91a79da6ecee594ccf; runbook correction 9a2ce30ccae73e0dcb8bd4199b90073e22092039. Latest code requires CI verification. No exchange/account mutation.

- Additional V2 docs check: opening orders accept `newClientOrderId` and order queries accept `origClientOrderId`; attached TP/SL orders receive separate IDs and are not linked to the opening order in its response. Toobit warns concurrent openings on the same symbol/direction may make TP/SL-to-entry mapping ambiguous. The staged design now explicitly requires serialized opening and unique protection readback. Source: https://api-docs.toobit.com/api/usdt-m-api-v2.html

### 19.19 Require explicit mode field; positions cannot infer Hedge (2026-12-23)
- Follow-up safety review found the same inference risk in simultaneous LONG+SHORT rows: the newly live Separate Isolated mode creates independent positions, and Toobit does not document that opposite-side rows are equivalent to Hedge mode. The parser previously inferred HEDGE from both sides; that inference is now removed.
- `assess_toobit_position_mode` now accepts only explicit One-Way/Hedge mode fields. Margin type, WHOLE/SEPARATE, one-sided positions, and simultaneous opposite-side positions all remain UNKNOWN. Added regression test and updated runbook.
- Code commit 303c46ff0c8f6a980a93a2b4537b26db0ba96504; test commit 293bb9c82871a892095d61501bd00e55debb1d56; docs b940fd7bf23952108d1512e6c71505b7eae352f5. All four workflows passed on PR head fb5e705bd1680820219e6352793e2e66958e2502.


### 19.20 Per-stage close/open ledger foundation (2026-12-23)
- Added `app/staged_reverse_execution_ledger.py` and mock-only tests `tests/test_staged_reverse_execution_ledger.py`.
- Ledger supports immutable CLOSE/OPEN stage identity, unique client IDs, atomic one-shot submission claims, no-retry ambiguous reconciliation, terminal fill checks, fresh flat-position evidence, opposite-side/same-symbol/exact-quantity validation for OPEN, and exact protection quantity plus distinct SL/TP IDs before reporting completion.
- This is not yet integrated with the reverse coordinator, signed order lookup, startup recovery or Toobit transport. It is not production-operational and must not be used to submit orders.
- Runbook updated to clearly record the implementation boundary and remaining integration tasks.
- PR #223 remains draft, unmerged and undeployed; all execution flags remain off; account mode remains UNKNOWN; no exchange mutation.

- Follow-up: added read-only `get_order_by_client_order_id()` for Toobit V2 regular orders using documented `GET /api/v2/futures/order?origClientOrderId=...&category=USDT`; added MockTransport signature/path/response tests. This is a reconciliation primitive only; it is not connected to a live submission path. Commits 48abc7fe8bea70bf9cff30185a36dfd9039eab09 and 48eb166eb8e4bab479d6482a36b3b560d6bfc236. Official API reference: https://api-docs.toobit.com/api/usdt-m-api-v2.html

- Additional staged-ledger hardening: OPEN submission claim rechecks that the close-side flat-position proof is still within five seconds; a terminal FILLED order must report executed quantity exactly equal to requested quantity; order readback must include an exchange order ID. Regression tests added for stale flat proof and mismatched terminal fill quantity. Commits 3ce890802413e2c26cbb7245e529751def814931 and 61b1ac790afd122e4098a5347bc6175103e77ec8. New-head workflow results have not yet been returned by GitHub; do not treat these changes as CI-verified.
