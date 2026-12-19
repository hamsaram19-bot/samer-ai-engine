## Toobit V2 stop-protection preparation
- Added a transport-free V2 USDT-M opening-order body builder using Toobit's documented `side`, `positionSide`, `quantity`, `stopLoss`, `slTriggerBy`, and `slOrderType` fields.
- Added compact-JSON HMAC signing metadata that signs the exact body bytes expected by Toobit's V2 API.
- Added strict verification for an attached stop-loss row: matching symbol, closing side, position side, quantity, trigger price, `STOP_LOSS`, and `ORDER_NEW`.
- This is preparation and validation only. It has no HTTP transport and does not submit, cancel, or amend exchange orders. Live execution remains locked.
- Toobit documents that attached TP/SL becomes effective only after the open order executes and the corresponding algo order is visible as `ORDER_NEW`; a successful entry response alone is insufficient.
