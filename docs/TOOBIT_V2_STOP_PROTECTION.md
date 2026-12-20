## Toobit V2 live attached TP/SL

- Live entry preflight computes ATR-based stop-loss and take-profit prices, aligns both to the current Toobit contract tick size, and rejects invalid price geometry.
- Before a live entry, the strategy must pass the market-confirmation gate, Toobit contract-open permission, fresh account/margin/leverage reads, exchange quantity filters, and a net reward/risk check using the authenticated account's current open/close taker commission rates. The current minimum net reward/risk ratio is 1.5; funding, spread, and future slippage remain variable and are not represented as guaranteed profit.
- The V2 regular opening order sends both `takeProfit` and `stopLoss` with `MARK_PRICE` triggers and `MARKET` execution. Toobit's documented API supports attached TP/SL on opening orders.
- After execution, the adapter reads Toobit's `open-algo-orders` with `stopCategory=STOP_PROFIT_LOSS` and independently verifies one unique active `ORDER_NEW` take-profit and one unique active `ORDER_NEW` stop-loss with the expected symbol, side, quantity, trigger, and price.
- A successful entry response alone is not considered proof of protection. If the exchange has not yet exposed both effective orders after bounded read-only checks, the API reports `PENDING_EXCHANGE_CONFIRMATION` (HTTP 202); it never resubmits the entry or claims the position is protected.
- The adapter does not change or cancel existing positions or their protection orders. Existing positions with ambiguous protection linkage remain untouched.
- Toobit API reference: https://api-docs.toobit.com/api/usdt-m-api-v2.html (New regular order / Attached TP/SL / Open plan orders) and https://api-docs.toobit.com/api/usdt-m-account-and-trading.html (User Trade Fee Rate).
