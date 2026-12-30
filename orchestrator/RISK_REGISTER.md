# Security and operational risk register, and the Phase 3B2 gate (Phase 3B1, 30 Dec 2026)

Control classes: **P** platform · **A** application · **T** test/CI · **O** operational procedure.

Blocks columns (Y = must be resolved first; n = does not block):
* **Prov**: infrastructure provisioning
* **Cred**: credential entry
* **RO**: live read-only integration
* **Mut**: any variable mutation
* **Unatt**: unattended broker tests

| # | Risk | Impact | Existing mitigation | Residual | Recommended control | Prov | Cred | RO | Mut | Unatt |
|---|---|---|---|---|---|---|---|---|---|---|
| R1 | Project-token permission to write variables is not established. The docs conflict: "deployment-related actions only" vs project-level/variable management; the CLI source sends the mutation with a project token | Activation impossible; temptation to use a broader token | A: forbids account/workspace tokens; schema validated offline (6/6 operations valid) | Unknown | Gate 4: one approved, attended, idempotent probe. Never a workspace/account token (O) | n | n | n | **Y** | **Y** |
| R2 | Staging-wide blast radius: read all staging variables and secrets (including the bot's full-access N70Z keys, DB password, Telegram token), write any variable, redeploy any service | Staging compromise; paper-only money; production is a separate project (P) | P: env-scoped; A: 3-variable allowlist, never logs values, no redeploy calls; T: tests | Medium | Formal risk acceptance; options B, C or E (Phase 3B0); rotate the token after the batch (O) | **Y** (decision) | **Y** | n | n | n |
| R3 | Orchestrator holds full-access Alpaca paper keys | Orchestrator could trade if code changes or is compromised | A: GET-only adapter, N70Z guard; T: static scan | Medium (paper) | Prefer read-only OAuth (env=paper, no scope), subject to the documentation gaps; otherwise accept and record (O) | n | **Y** (decision) | n | n | n |
| R4 | Restart after activation was silent and left controls armed | Silent failure; armed faults | **Fixed (A):** startup recovery gate → immediate CRITICAL, durable `recovery_halt`, exit 4, no writes or calls; a torn record also halts; unreadable state → CRITICAL, exit 6. T: 25 tests | Low; needs a human | Operator recovery runbook (O); notification channels (R6) | n | n | **Y** (verify fix in place: done) | **Y** | **Y** |
| R5 | Concurrent orchestrator processes | Double activation | **Fixed (A):** flock lock before any state read, held for the run; run-state on-disk check before activation. P: Railway single mount per volume, no replicas with volumes; the cron docs say an overlapping run is SKIPPED. T: real multi-process tests | Low | Single-instance service with a volume; keep the lock | n | n | **Y** (done) | **Y** | **Y** |
| R6 | No configured notification path | CRITICAL unseen | A: adapter; undelivered alerts are reported as undelivered; fatal stderr banner, non-zero exit | High until configured | Configure Telegram plus a Healthchecks dead-man under approval; drill (O) | n | n | n | n | **Y** |
| R7 | Live API behaviour unvalidated (permissions, ordering, `meta` contents, log completeness, Alpaca 404 semantics) | Misread state | T: fakes; offline schema validation of every Railway operation | Medium | Read-only validation sequence (gate 3) | n | n | **Y** | **Y** | **Y** |
| R8 | Error classification | Wrong retry or no-retry decision | **Fixed (A):** documented classes (400 request codes or no-data → rejected; 200 + errors → ambiguous; 429 → rejected; 5xx/transport/undocumented → ambiguous); never retried; read-back required. T: 40 cases | Low (semantics of 401/403 undocumented → ambiguous) | Observe real error shapes during read-only validation | n | n | n | **Y** (verify) | n |
| R9 | DB privilege boundaries | Writes via side channels | A: SELECT guard; T: local PG16 role proof | Low–medium until applied | Approve the SQL; run the verification script before and after (O); decide notes A–D | **Y** (decision) | **Y** (role password) | **Y** | n | n |
| R10 | T5 log evidence (DOWN→HEALTHY, no successful RECONCILING line) | T5-6 INCONCLUSIVE | T5 deferred; `deployment_logs` read added with a completeness flag | n/a | Collector design later | n | n | n | n | n (T5 out) |
| R11 | T4 kill_at re-arms on every bot restart | Restart loop | T4 excluded; engine refuses it | n/a | Future decision | n | n | n | n | n (T4 out) |
| R12 | Persistent volume loss | State lost | Bot single-use request ids; preflight "request already used"; R4 gate cannot see lost state | Low | O: volume backup before the batch | n | n | n | n | n |
| R13 | Delayed human response to an overnight CRITICAL | Paper position open longer | P/A: the bot's own protection and exits; 1 share, ≤$100 | Low | Reviewer acceptance; runbook (O) | n | n | n | n | **Y** (acceptance) |
| R14 | Broker-first monitoring (no live view of bot state) | Late detection | A: 5–30 s polling with anomaly rules | Low | none | n | n | n | n | n |
| R15 | A late duplicate sell after the flat check | Detected only at cleanup or verification | A: re-check before cleanup; C-ONESELL | Low | none | n | n | n | n | n |
| R16 | An idempotent variable write may still redeploy (undocumented) | An unplanned bot restart during a probe | none | Unknown | Probe with `skipDeploys: true` (documented on VariableCollectionUpsertInput) in an attended window, with no staged changes pending (O) | n | n | n | **Y** | n |

## Phase 3B2 readiness gate

**1. Before infrastructure provisioning:**
- R2 blast-radius decision (accept, or option B, C or E).
- R9 SQL and notes A–D approved.
- R3 decision: OAuth read-only vs full-access keys. This decides which credential gets provisioned.
- The single-instance model confirmed: one orchestrator service with a volume, no replicas. Cron or worker chosen.

**2. Before credential entry:**
- Items in 1.
- The token is a staging project token only.
- If OAuth: Alpaca Connect app registration approved (an account change), and the redirect and code-exchange procedure written.
- The DB role password is set by the operator with `\password`. No secret ever passes through Claude or ChatGPT.

**3. Before live read-only integration, in this order:**
1. `projectToken` (matches_target).
2. `deployments` / `deployment`.
3. `deploymentLogs` on the existing staging deployment (completeness flag).
4. `variables`, only the 3 names kept (approval needed: the read exposes secrets to the process).
5. Alpaca `GET /v2/account` with the guard, then the other GETs.
6. `verify_orchestrator_ro.sql`.
7. Historical replay of T1–T3 against real rows.
8. `--dry-run` with real read-only adapters.

R4, R5 and R8 are already in place.

**4. Before any variable mutation:**
- Items in 3 passed.
- No staged changes pending in staging.
- One approved, attended, idempotent CLEARED write. Prefer `skipDeploys: true` for the permission probe (R1, R16).
- Error shapes observed (R8).
- The bot is confirmed paused and flat.

**5. Before unattended broker tests:**
- Items in 4.
- R6 configured, with drills: Telegram failure; orchestrator kill before activation; recovery-gate halt with no trade.
- R13 accepted.
- Final manifest and expiry approved; hash generated then, not now.
- One attended T6, or an explicit waiver.

No final B2027-01-B manifest hash is generated or approved here.
