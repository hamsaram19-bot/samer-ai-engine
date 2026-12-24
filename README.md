# SAMER OODA PRO

Mobile-first Persian market-intelligence and live-trading platform.

> **Project continuity:** Read [PROJECT_STATE.md](PROJECT_STATE.md) before resuming development. It records the latest verified checkpoint, project rules, completed capabilities, deployment evidence and known history gaps. Update it after every meaningful milestone.

## Safety state
- Production runs in live-only mode only when the explicit operator flag, authenticated Toobit trading credentials, persistent order storage, risk checks and durable emergency-stop controls all pass. If any gate fails, live order submission remains blocked; paper results are never substituted for live account performance.
- Withdrawals are not implemented.
- Public market-data adapters do not require exchange API credentials.
- The optional `GROQ_API_KEY` is used only for the configured AI features; never commit secrets.
- Paper state is restored from the free GitHub Actions snapshot only in paper mode. In live-only mode, paper balances, simulated positions and trades are neither restored nor persisted; public OI history is stored separately in SQLite on the persistent Railway volume and restored across deployments.

## Implemented market intelligence
- Toobit public perpetual-market tickers, contract catalog, candles, order book, funding, open interest, long/short account ratio and recent trade flow.
- Multi-timeframe technical analysis and a conservative confirmation gate.
- Seven official RSS sources: Federal Reserve, ECB, Bank of England, BIS, US Bureau of Labor Statistics, and US Energy Information Administration (press releases and Today in Energy). Fresh relevant high-impact headlines can veto new entries; EIA crude-inventory, natural-gas-storage and energy-outlook headlines are scoped to energy markets. Headlines are not used as a directional signal.
- Public Crypto Fear & Greed sentiment index via Alternative.me, shown as broad context only; it is not used as an entry signal and is not asset-specific.
- BTC unconfirmed mempool observations through mempool.space. This is not wallet attribution, exchange-flow tracking or multi-chain whale intelligence.
- TradingView chart embed in the mobile dashboard. Chart symbols are mapped to Binance USDT perpetual markets where available; prices may differ from Toobit.

## Paper engine, live execution and risk controls
- Closed-candle strategy with EMA/RSI, ATR-derived stop, 2R target and reversal monitoring. Historical backtests report both a chronological 70/30 holdout and five expanding-window rolling out-of-sample folds. Strategy parameters remain fixed; this is not parameter optimization. Trades crossing each test-window boundary are excluded from that fold.
- The live/paper scanner evaluates validated closed 15-minute candles and now applies a dedicated one-candle (15-minute) directional objective before admitting a candidate. The target is bounded to 0.30–0.75 of 15m ATR; this is a screening estimate, not a calibrated probability or guaranteed time-to-profit. The live Toobit preflight uses the exact candidate target and independently recalculates net reward after authenticated opening/closing taker fees, adverse slippage and conservatively modeled funding. Paper entries also reject targets whose modeled reward does not exceed estimated round-trip fees, slippage and adverse funding. A candidate whose modeled net reward is not positive is rejected. The 15-minute horizon is an analysis/target horizon, not a forced liquidation timer: positions may remain open beyond 15 minutes while the thesis remains valid and exchange-confirmed protection remains in place; stop-loss, take-profit and emergency protection remain active. Paper positions use the same objective target. Open live positions are also reassessed by a dedicated background monitor on a near-60-second cadence, independent of the full scanner cycle; no forced loss close is added.
- Market confirmation checks order-book freshness, funding, positioning, open-interest trend, trade flow and fresh news risk. A directional order-book confirmation needs one supporting factor; when the book is neutral or opposed, two net independent context confirmations are required. Missing/invalid order-book data and fresh high-impact news remain hard blocks.
- Live-entry policy (owner-approved 2026-12-24): static local per-trade risk, aggregate open-risk, single-position notional, daily-loss and hard 2.0 net-reward/risk entry caps are not used in live preflight. Quantity is sized dynamically from fresh verified available margin, the exchange-accepted leverage for the exact symbol, Toobit's quantity limits/precision and a 1.20x margin headroom reserve. Modeled net reward must remain positive after fees, funding and slippage; the net reward/risk ratio is measured and reported, not used as a fixed entry floor. Fresh account/position snapshots, duplicate-order checks, kill switch, valid attached TP/SL and adaptive protection remain mandatory. Invalid/unavailable margin continues to fail closed. This increases exposure flexibility and does not guarantee profitability; paper/backtest settings remain separate.
- Simulated adverse slippage and trading fees; historical funding is applied where settlement data is available.
- The live scanner uses a stable symbol-based round-robin cursor, a 32-symbol full market-confirmation batch plus a separate 24-symbol OI-only sampling batch, and liquidity ranking within each selected batch. The larger full-context batch increases public market-data request volume by about 33%; production response errors and scan quality must be monitored after rollout. Current production has roughly 899 contracts and 41–45 valid OI samples per 60-second cycle, giving an observed OI refresh estimate of about 20–22 minutes. The estimate changes with universe size and endpoint availability; contracts without valid OI remain explicitly unavailable.
- Thin-history, stale or malformed market data is skipped rather than traded.

## Quantitative financial advisory engine
- The deterministic read-only SAMER financial advisor reviews modeled net reward/risk, gross-to-net cost drag, entry/exit taker fees, funding, slippage assumptions, available-margin headroom, per-trade budget headroom, aggregate portfolio-risk headroom and single-position notional headroom for normally sized candidates.
- When the exchange minimum exceeds an independent risk/notional ceiling, it separately evaluates that minimum as a clearly labeled hypothetical scenario. Such advice is marked `executable=false`, includes the sizing blocker, and never changes quantity or the live preflight result.
- It returns a transparent FAVORABLE / CAUTION / UNFAVORABLE opinion, a financial-setup quality score (not a win probability), concerns and actionable recommendations. Opinions are logged for risk-compliant candidates and for hypothetical exchange-minimum cases, and returned with prepared preflight data when a normal preflight succeeds.
- The advisor is strictly best-effort and non-blocking: exceptions or invalid advisory inputs produce an unavailable opinion and cannot reject, approve, delay, resize, create, cancel or otherwise modify a trade. It has no order authority; all existing exchange preflight, risk controls, minimum-size checks, protection verification and execution decisions remain unchanged. No probability of winning or guaranteed return is fabricated; calibrated win probability requires validated out-of-sample strategy statistics.

## Important limitations
- The RSS sources are a narrow official-source set, not a complete global financial/geopolitical newswire.
- Whale observations cover BTC mempool only and do not identify wallet owners or exchange deposits/withdrawals.
- Funding history can be incomplete. Backtests do not model full historical order-book liquidity, market impact or liquidation mechanics.
- Paper results are not evidence of future profitability. The 70/30 holdout and five rolling out-of-sample folds use fixed EMA/RSI/ATR parameters; they are not walk-forward parameter optimization. Rolling fold samples may be small, boundary-crossing trades are excluded, and incomplete funding/order-book data can materially distort results. A long observation period is still required.
- The live Toobit history report is account-wide and includes fully closed and partially closed positions. Realized PnL includes both; unrealized PnL for partial positions is shown separately. Win rate is calculated only from fully closed positions. The report cannot attribute trades to SAMER, is not total account balance change, and excludes transfers and separately reported funding/account flows.
- A native SwiftUI iOS wrapper source is included. The CI job builds an unsigned simulator target only; physical-device installation and App Store distribution still require Apple signing credentials. Native APNs push is not configured.
- Paper-mode GitHub snapshot persistence is not a transactional database; backup scheduling can be delayed. The snapshot branch contains public virtual trading state, never secrets. Live-only OI history uses the separate transactional SQLite table on the persistent Railway volume.

## Local development

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Open `/` for the responsive Persian dashboard and `/health` for liveness. Useful read-only endpoints include `/api/status`, `/api/market/catalog`, `/api/intelligence/news`, `/api/intelligence/whales`, `/api/paper/status` and `/api/paper/metrics`.

## Verification

GitHub Actions runs automated unit tests, production smoke checks, a production watchdog and a free paper-state backup. Production checks verify live-only mode, durable OI-history restore/persistence, worker freshness, live-position protection, and paper-ledger isolation. The free snapshot backup remains for paper mode.

## Execution-surface security audit
- Private Toobit V2 order submission, reconciliation, cancellation, kill-switch stop and emergency position-close routes are registered. They require internal bearer authorization and exchange credentials.
- The order adapter includes exchange-filter validation, durable order-state tracking, duplicate-position/open-order checks and native attached TP/SL verification. These code paths are not equivalent to a certified live release.
- Live submission is implemented and controlled by the explicit `SAMER_LIVE_TRADING_ENABLED` flag plus runtime readiness gates: dedicated Toobit trading credentials, internal authorization, persistent order storage, order/reconciliation routes, live risk controls and durable emergency-stop storage. The readiness endpoint reports each gate; dummy credentials cannot satisfy them.
- Toobit does not offer a dedicated external API testnet. The application therefore does not claim exchange-side testnet certification. Its local durable kill switch remains an operational stop control; live submission is permitted only when the explicit flag and all runtime gates pass. A green readiness result is not a profitability guarantee or exchange certification.
- No transfer or withdrawal routes are implemented. Live trading remains gated by the explicit environment flag and runtime readiness; changes to the execution path require end-to-end partial-fill, timeout/reconciliation, protection and emergency-stop verification. The system is not an exchange-certified product and makes no profitability guarantee.

## Installable mobile web app and offline behavior
- The dashboard registers a root-scoped service worker and can be added to a compatible mobile home screen using the web app manifest.
- The service worker caches only the application shell and same-origin static assets. API, market data, paper account state, health and live-readiness responses are never cached; offline mode therefore does not display stale prices or trading state as current.
- Offline use is limited to opening the cached dashboard shell. Market intelligence, charts, paper trading and alerts still require connectivity. This is a PWA, not a native iOS application, and it does not provide native push notifications.

## Durable SQLite state and iPhone push notifications
The application supports a transactional SQLite store for paper-state snapshots (paper mode), web-push subscriptions, and live-only public OI history. Configure `SAMER_SQLITE_PATH=/data/samer.sqlite3` only after attaching a persistent Railway volume mounted at `/data`. Without that volume the SQLite file is not durable across deploys; live-only OI persistence readiness fails closed, while the free GitHub Actions snapshot remains a paper-mode recovery fallback. The app deliberately does not provision paid storage automatically.

For web push, configure `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY_PEM` and `VAPID_SUBJECT` as Railway secrets after generating a fresh key pair with `python scripts/generate_vapid_keys.py`. Never commit the private key. iOS web push requires iOS 16.4 or newer and the web app added to the Home Screen. Push events are limited to simulated position open/close and risk-lock events.

## Native iOS wrapper source
An Xcode SwiftUI project is provided under `ios/SAMERApp`. It wraps the hosted dashboard in WKWebView. The GitHub workflow builds an unsigned iOS Simulator app to validate the source. Installing on a physical iPhone or publishing to the App Store requires macOS/Xcode signing with an Apple Developer team. Native APNs push is not configured; use the documented Home Screen web-push path instead.

## Adaptive live profit protection
- The adaptive manager evaluates closed 15-minute mark-price candles and ATR. It moves an existing fixed stop toward break-even and then trails it; it never loosens a stop or opens a reverse position. New live entries are blocked unless `SAMER_TOOBIT_ADAPTIVE_PROFIT_PROTECTION_ENABLED=true`.
- A live stop change is submitted only against the exact currently active Toobit fixed stop order ID. The worker refreshes position quantity, availability and mark price before submission, persists a protection intent, and verifies the replacement stop plus the unchanged take-profit and full position coverage from fresh exchange reads.
- Unknown amendment outcomes remain ambiguous and are not retried automatically. They require exchange reconciliation. Duplicate, stale, partial-availability, unsupported or inconsistent protection snapshots fail closed.
- The worker is disabled by default. Enable only after reviewing the deployment and completing paper/shadow and exchange-readback validation by setting `SAMER_TOOBIT_ADAPTIVE_PROFIT_PROTECTION_ENABLED=true`. This flag does not enable new-position entry or take-profit amendments. No strategy can guarantee profits.


## Live-entry policy: owner-approved dynamic margin sizing
- Static local per-trade risk %, aggregate open-risk %, daily-loss lock, single-position notional %, and hard 2.0 net reward/risk entry floor are not applied by the live preflight.
- Strategy-owned signal filters remain in control of candidate selection. Modeled net reward must remain positive after taker fees, funding and slippage; the net reward/risk ratio is measured and reported but is not a fixed entry floor.
- Quantity is sized from verified available margin, the exchange-accepted leverage for the exact symbol, Toobit contract limits/precision, and a 1.20x margin headroom reserve. Estimated opening taker fees and entry slippage are reserved before sizing.
- Invalid symbols, contract status/permissions, malformed quantities, stale/unverified account data, insufficient margin, kill switch, duplicate/conflicting orders, and mandatory exchange-confirmed stop-loss/take-profit protection remain fail-closed.
- Every live entry still requires attached stop-loss and take-profit verification; adaptive profit protection remains mandatory. This policy allows larger positions and more entries than the former static caps, so it increases risk and does not guarantee profitability.


### Margin rejection hardening
- Live sizing reserves a 1.20x headroom multiple over initial margin plus estimated opening taker fee and entry slippage. This is a margin-availability sizing reserve, not a per-trade or portfolio risk cap.
- Toobit's explicit `-1131 Balance insufficient` response is recorded as a definitive rejected order, not an ambiguous submission. Transport/timeouts and other uncertain writes remain UNKNOWN and are never blindly retried.
- Strategy-order error logs include the client order ID for safe reconciliation.
