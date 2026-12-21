# SAMER OODA PRO

Mobile-first Persian market-intelligence and automated paper-trading platform.

## Safety state
- Automated strategy remains paper-only. A private Toobit V2 order-lifecycle adapter is present, but source-level release gates keep live submission disabled.
- Withdrawals are not implemented.
- Public market-data adapters do not require exchange API credentials.
- The optional `GROQ_API_KEY` is used only for the configured AI features; never commit secrets.
- Paper state is restored from the free GitHub Actions snapshot. If restoration fails, the paper engine fails closed and stays paused.

## Implemented market intelligence
- Toobit public perpetual-market tickers, contract catalog, candles, order book, funding, open interest, long/short account ratio and recent trade flow.
- Multi-timeframe technical analysis and a conservative confirmation gate.
- Seven official RSS sources: Federal Reserve, ECB, Bank of England, BIS, US Bureau of Labor Statistics, and US Energy Information Administration (press releases and Today in Energy). Fresh relevant high-impact headlines can veto new entries; EIA crude-inventory, natural-gas-storage and energy-outlook headlines are scoped to energy markets. Headlines are not used as a directional signal.
- Public Crypto Fear & Greed sentiment index via Alternative.me, shown as broad context only; it is not used as an entry signal and is not asset-specific.
- BTC unconfirmed mempool observations through mempool.space. This is not wallet attribution, exchange-flow tracking or multi-chain whale intelligence.
- TradingView chart embed in the mobile dashboard. Chart symbols are mapped to Binance USDT perpetual markets where available; prices may differ from Toobit.

## Paper engine and risk controls
- Closed-candle strategy with EMA/RSI, ATR-derived stop, 2R target and reversal monitoring. Historical backtests report both a chronological 70/30 holdout and five expanding-window rolling out-of-sample folds. Strategy parameters remain fixed; this is not parameter optimization. Trades crossing each test-window boundary are excluded from that fold.
- Market confirmation checks order-book freshness, funding, positioning, open-interest trend, trade flow and fresh news risk. Missing critical data blocks new entries.
- Live preflight risk ceilings: 1% per trade and 3% aggregate open risk, owner-approved; the independent 10% single-position notional cap, exchange quantity filters, margin checks, and protective-stop requirements remain enforced. The daily loss lock is disabled by explicit owner approval. Paper/backtest settings remain separate.
- Simulated adverse slippage and trading fees; historical funding is applied where settlement data is available.
- Eight new symbols are scanned per 60-second cycle using a stable symbol-based round-robin cursor; liquidity is ranked within each selected batch. Open positions are monitored each cycle. With roughly 915 contracts, a full new-symbol rotation takes about 115 minutes under a stable universe.
- Thin-history, stale or malformed market data is skipped rather than traded.

## Important limitations
- The RSS sources are a narrow official-source set, not a complete global financial/geopolitical newswire.
- Whale observations cover BTC mempool only and do not identify wallet owners or exchange deposits/withdrawals.
- Funding history can be incomplete. Backtests do not model full historical order-book liquidity, market impact or liquidation mechanics.
- Paper results are not evidence of future profitability. The 70/30 holdout and five rolling out-of-sample folds use fixed EMA/RSI/ATR parameters; they are not walk-forward parameter optimization. Rolling fold samples may be small, boundary-crossing trades are excluded, and incomplete funding/order-book data can materially distort results. A long observation period is still required.
- iOS push notifications and a native iOS app are not implemented.
- Free GitHub snapshot persistence is not a transactional database; backup scheduling can be delayed. The snapshot branch contains public virtual trading state, never secrets.

## Local development

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Open `/` for the responsive Persian dashboard and `/health` for liveness. Useful read-only endpoints include `/api/status`, `/api/market/catalog`, `/api/intelligence/news`, `/api/intelligence/whales`, `/api/paper/status` and `/api/paper/metrics`.

## Verification

GitHub Actions runs automated unit tests, production smoke checks, a production watchdog and a free paper-state backup. Production checks verify paper-only mode, restored state, worker freshness, unique open-position symbols and risk-lock consistency.


### Dashboard historical backtest

The mobile dashboard includes a historical backtest panel. Select a Toobit contract and candle interval, then run a 500/1,000/2,000 closed-candle simulation. The panel displays total metrics, chronological 70/30 holdout, five expanding-window rolling out-of-sample folds, boundary-trade exclusions, and recent simulated trades. Fees (5 bps per side) and adverse slippage (2 bps per side) are included by default; historical funding is included where the public feed provides it. Results are educational only, do not model historical order-book execution impact, and never submit live orders.

## Execution-surface security audit
- Private Toobit V2 order submission, reconciliation, cancellation, kill-switch stop and emergency position-close routes are registered. They require internal bearer authorization and exchange credentials.
- The order adapter includes exchange-filter validation, durable order-state tracking, duplicate-position/open-order checks and native attached TP/SL verification. These code paths are not equivalent to a certified live release.
- Source-code release gates keep live submission disabled. The readiness endpoint reports the gates explicitly; environment flags or dummy credentials cannot override the source constants.
- Toobit confirms that it does not offer a dedicated external API testnet. The application therefore does not require an unavailable testnet certification or a fictional exchange-side kill-switch certification. Its local durable kill switch remains an operational stop control; live submission stays disabled until account-level risk sizing, order lifecycle, and effective protection are implemented and verified in the actual order path.
- No transfer or withdrawal routes are implemented. Do not enable live trading until a separately reviewed release has passed end-to-end execution, partial-fill, timeout/reconciliation, protection and emergency-stop verification.


## Installable mobile web app and offline behavior
- The dashboard registers a root-scoped service worker and can be added to a compatible mobile home screen using the web app manifest.
- The service worker caches only the application shell and same-origin static assets. API, market data, paper account state, health and live-readiness responses are never cached; offline mode therefore does not display stale prices or trading state as current.
- Offline use is limited to opening the cached dashboard shell. Market intelligence, charts, paper trading and alerts still require connectivity. This is a PWA, not a native iOS application, and it does not provide native push notifications.


## Durable SQLite state and iPhone push notifications
The application supports a transactional SQLite store for the paper-state snapshot and web-push subscriptions. Configure `SAMER_SQLITE_PATH=/data/samer.sqlite3` only after attaching a persistent Railway volume mounted at `/data`. Without that volume the SQLite file is not durable across deploys; the existing free GitHub Actions paper snapshot remains the recovery fallback. The app deliberately does not provision paid storage automatically.

For web push, configure `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY_PEM` and `VAPID_SUBJECT` as Railway secrets after generating a fresh key pair with `python scripts/generate_vapid_keys.py`. Never commit the private key. iOS web push requires iOS 16.4 or newer and the web app added to the Home Screen. Push events are limited to simulated position open/close and risk-lock events.

## Native iOS wrapper source
An Xcode SwiftUI project is provided under `ios/SAMERApp`. It wraps the hosted dashboard in WKWebView. The GitHub workflow builds an unsigned iOS Simulator app to validate the source. Installing on a physical iPhone or publishing to the App Store requires macOS/Xcode signing with an Apple Developer team. Native APNs push is not configured; use the documented Home Screen web-push path instead.
