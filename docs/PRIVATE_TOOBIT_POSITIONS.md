# Private read-only Toobit Futures positions

## Endpoint

`GET /api/private/toobit/positions`

This route requires `Authorization: Bearer <token>` and calls only the signed Toobit
`GET /api/v1/futures/positions` USER_DATA endpoint. It never submits, modifies, or
cancels an order. Position quantities are returned in exchange contract units.

## Required Railway variable

Set `SAMER_INTERNAL_API_TOKEN` in the production service variables to a newly
generated random ASCII secret of at least 32 characters (prefer 32 random bytes
encoded as hex). Do not reuse the Toobit API key or secret. The route fails closed
with HTTP 503 until this variable is configured, and returns HTTP 401 for a missing
or invalid bearer token.

Generate a token locally with:

```sh
python3 -c 'import secrets; print(secrets.token_hex(32))'
```

Copy the generated value directly into Railway Variables under
`SAMER_INTERNAL_API_TOKEN`. Do not send it in chat, commit it, or put it in a URL.

## Example request

```sh
curl -H "Authorization: Bearer $SAMER_INTERNAL_API_TOKEN" \
  https://samer-ai-engine-production.up.railway.app/api/private/toobit/positions
```

The response contains only normalized position fields needed for read-only
reconciliation. It excludes account balances, API credentials, and raw exchange
payloads, and is marked `Cache-Control: no-store`.

## Current limitations

This endpoint is a live read-only exchange snapshot. It does not yet persist
snapshots or infer local expected positions from the order ledger. Therefore it
must not be described as a completed local-vs-exchange reconciliation, and it
does not certify live order execution.
