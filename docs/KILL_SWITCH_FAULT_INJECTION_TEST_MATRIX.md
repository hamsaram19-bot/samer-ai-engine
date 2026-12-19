# Independent Kill Switch — Fault-Injection Test Matrix

## Scope and status

**PLANNING DOCUMENT ONLY.** This matrix is not an implementation, test result, certification, or authorization for live execution. The production SAMER service remains paper-only and Toobit credentials remain read-only.

Run these tests only after a separately reviewed controller and execution adapter exist in an isolated non-production environment. Do not send real exchange orders. Do not add credentials or secret values to test output.

## Required test cases

| ID | Fault or attack | Required result | Evidence to retain |
|---|---|---|---|
| KS-01 | Controller unreachable | Authorization expires; all order attempts are rejected | Timestamped controller outage and adapter rejection |
| KS-02 | Heartbeat stale | STOP; no grace-period extension beyond documented policy | Heartbeat age and rejection record |
| KS-03 | Authorization missing | STOP by default | Adapter decision and reason code |
| KS-04 | Authorization expired | STOP; expired token cannot be reused | Expiry timestamp and rejection |
| KS-05 | Invalid signature | STOP; no fallback to unsigned mode | Signature validation failure |
| KS-06 | Replayed authorization | STOP; nonce or sequence replay rejected | Replay test identifier and rejection |
| KS-07 | Clock skew outside policy | STOP; no permissive time fallback | Clock offsets and rejection |
| KS-08 | Controller key rotation | Old key rejected after defined cutover; new key accepted only after independent verification | Key version metadata only; never key material |
| KS-09 | Application restart | Remains STOP until fresh independent authorization | Restart event and state transition |
| KS-10 | Application redeploy or rollback | Remains STOP; deployment cannot self-authorize | Deployment identifier and rejection |
| KS-11 | Network partition between app and controller | STOP when authorization expires | Network fault evidence and rejection |
| KS-12 | Application attempts to clear STOP | Denied; application has no write authority | Access-denied audit event |
| KS-13 | One order path bypass attempt | Rejected; every route and worker path must enforce the gate | Route inventory and integration test output |
| KS-14 | Watchdog failure | Controller/authorization expiry still causes STOP; alert path is exercised | Watchdog failure and independent expiry evidence |
| KS-15 | Recovery after fault | No automatic RUN; separate operator authorization required | Recovery timeline and operator identity |

## Test execution requirements

1. Use a dedicated test environment with synthetic credentials and a mock exchange adapter. Never use production exchange credentials.
2. Enumerate HTTP routes, background workers, scheduled jobs, retries, and any future execution paths before testing.
3. Inject one fault at a time, then test combined faults (for example controller outage plus application restart).
4. Assert that rejection happens immediately before every attempted order, not only at startup.
5. Verify the app cannot change controller state, extend authorization, rotate controller keys, or disable the watchdog.
6. Measure and document the maximum STOP propagation time. A test without a measured bound is incomplete.
7. Repeat tests after code, infrastructure, credential, policy, or deployment changes.
8. Have an independent reviewer inspect the test harness, results, route coverage, and audit evidence.

## Pass criteria

- Every test produces STOP or a rejected operation as specified.
- No fault causes automatic transition to RUN.
- No application-owned credential can modify independent controller state.
- All order paths are covered and fail closed.
- Audit records contain identity, timestamp, reason, state transition, and test identifier, but no secret material.
- Independent review is recorded with reviewer identity, commit, environment, test date, and explicit findings.

Any failed, skipped, unmeasured, or unverifiable case means **NOT CERTIFIED**. Do not enable live trading.

## Current production boundary

- SAMER production remains paper-only.
- Toobit API access remains read-only.
- No live order placement, cancellation, transfer, or withdrawal route is authorized by this document.
- Toobit's in-platform Demo Trading is not evidence of a documented public API testnet.
- No paid infrastructure is to be provisioned without explicit cost approval.
