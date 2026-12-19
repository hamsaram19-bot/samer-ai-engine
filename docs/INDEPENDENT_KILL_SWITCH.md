# Independent Kill Switch — Design and Certification Runbook

## Status

**DESIGN ONLY — NOT IMPLEMENTED, NOT CONNECTED, AND NOT CERTIFIED.**

The production application remains paper-only. This document does not add an order route, execution adapter, exchange permission, or runtime switch. A passing paper test is not authorization for live orders.

## Required safety properties

1. Independent control plane: the stop authority runs outside the SAMER application process and does not share its credentials, deployment lifecycle, or failure domain.
2. Default deny: missing, expired, malformed, or unverifiable heartbeat/control state means STOP.
3. No self-restart: the trading process cannot clear a stop, renew its own authorization, or change external policy.
4. Short-lived authorization: any future execution authorization expires automatically and requires independently authenticated renewal.
5. Exchange-side restriction: exchange permissions and available account-level controls remain the final boundary. No withdrawal permission.
6. Auditable transitions: record controller identity, timestamp, reason, previous state, new state, and a tamper-evident event identifier. Never log credentials.
7. Fail-closed recovery: restart, deployment, restore, network partition, or controller outage must not silently return to enabled state.

## Proposed architecture

- A separately administered controller owns the authoritative STOP/RUN state and signing key.
- The SAMER process may only read a short-lived signed authorization. It cannot write or renew it.
- A separate watchdog checks controller health and authorization expiry. On failure it revokes or withholds authorization and alerts the operator.
- Any future execution adapter must validate signed authorization immediately before every order and reject orders when validation fails.
- Controller and watchdog must not depend on the same Railway service, SQLite file, environment variables, or deploy pipeline as SAMER.
- A free scheduled GitHub Actions workflow may provide supplementary checks and notifications only. It is not a real-time kill switch.

## Certification gates

All gates are mandatory; no bypass flags or environment-variable override may skip them.

- [ ] Select and document an independently controlled hosting/control-plane provider and its cost.
- [ ] Establish separate operator identities, MFA, least-privilege access, and credential rotation.
- [ ] Specify signed authorization format, expiry, replay protection, clock-skew policy, and key rotation.
- [ ] Implement STOP behavior and prove it blocks every order path in a separately reviewed execution adapter.
- [ ] Prove controller outage, network loss, stale heartbeat, invalid signature, replay, clock skew, restart, and deployment all result in STOP.
- [ ] Prove the application cannot clear STOP or mint/renew authorization.
- [ ] Complete exchange-side permission review and document available account-level emergency controls.
- [ ] Complete testnet certification only if the exchange provides a documented API test environment. Do not infer API support from a web demo.
- [ ] Complete independent code/security review and retain test evidence.
- [ ] Obtain explicit operator approval before any live execution is considered.

## Current operational rules

- Keep Toobit API permissions read-only.
- Keep live order execution disabled.
- Do not create or deploy an assumed Toobit testnet endpoint.
- Do not add order-placement, cancellation, transfer, or withdrawal routes as part of this design task.
- Do not provision paid infrastructure without explicit cost approval.
- Do not store API secrets in GitHub files, issues, workflow logs, or this repository.
- If any required safety state is unknown, treat it as STOP.

## Operator verification checklist

Before declaring this control implemented, verify all of the following from evidence, not configuration intent:

1. Controller is deployed in a separate failure domain and owned by a separate access boundary.
2. SAMER cannot mutate controller state.
3. The execution adapter rejects absent, expired, invalid, and revoked authorization.
4. Every order path is covered by automated route-inventory and integration tests.
5. Fault-injection tests demonstrate fail-closed behavior.
6. Logs and alerts prove STOP propagation within the documented maximum time.
7. An independent reviewer signs off on implementation and test report.

**Until every gate is evidenced and reviewed, the independent kill switch is missing and live trading remains blocked.**
