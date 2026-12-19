# Toobit USDT-M contract quantity rules

Toobit's V2 order `quantity` is measured in **contracts**. The `LOT_SIZE` filter's `minQty`, `maxQty`, and `stepSize` are measured in the **underlying asset**. The conversion is:

`underlying_quantity = contract_quantity × contractMultiplier`

The order preflight therefore:
1. Floors contract quantity to the exchange's `minTradePrecision` step.
2. Converts contracts to underlying quantity using `contractMultiplier`.
3. Checks the converted amount against underlying `minQty`, `maxQty`, and exact `stepSize` multiple.
4. Applies `PRICE_FILTER.tickSize` to limit prices.
5. Does not apply `MIN_NOTIONAL` to `quantity` orders; Toobit documents that minimum-notional check for `valueQuantity` orders. Quantity-based market orders do not need a client-supplied reference price.

Risk sizing must also convert contracts to underlying units before calculating USDT notional, stop-loss exposure, and required margin.

The read-only endpoint `GET /api/market/contracts/{symbol}` returns these values with explicit units. `ContractFilters.from_toobit_spec()` maps that response to the order preflight. If required metadata or units are missing or inconsistent, preparation fails closed.

This is still a local validation path only. It does not send an order, change leverage, or enable live execution.
