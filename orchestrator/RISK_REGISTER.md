# Security and operational risk register (updated 31 Dec 2026, Phase 3B3; reconciled Phase 4, 1 Jan 2027)

Baseline: staging-orchestrator @ 027a849 (Phase 4). Phase 3B3 baseline was 9030a20 (CI run 52890436532: SUCCESS). The operator-facing summary of
open decisions is **GATE_A_DECISION_REGISTER.md**; this file holds the detail and history. Control classes: **P** platform · **A** application ·
**T** test/CI · **O** operational. Status values: ACCEPTED · FIXED · OPEN — DESIGN ·
OPEN — EXTERNAL VALIDATION · BLOCKED — REQUIRES OPERATOR APPROVAL.

## Gate A decision register
| # | Topic | Status | Blocks Gate B? | Recommended decision (operator decides) |
|---|---|---|---|---|
| R1 | Railway variable-write permission | **OPEN — EXTERNAL VALIDATION** | No for read-only Gate B work. Yes for any mutation | Probe later as below (interpretation consistent with R8); never use a workspace/account token |
| R2 | Staging-wide credential exposure | **ACCEPTED** (operator, 31 Dec 2026; re-audit triggers below) | No | — |
| R3 | Alpaca credential strategy | **BLOCKED — REQUIRES OPERATOR APPROVAL** | **Yes** (decides which credential Gate B provisions) | OAuth read-only preferred. The fallback to the full-access staging N70Z keys is **not** automatically approved; it needs its own explicit decision |
| R4 | Recovery gate | **FIXED** (c8279f6) | No | — |
| R5 | Process lock / single instance | **FIXED** in code (same container); cron model implemented (D7) but **BLOCKED** on platform validation (Phase 4 findings 2–5: overlap, cron+volume, restart policy, TTY) and operator approval | **Yes** | One service, one deployment, one volume, no replicas, restart policy NEVER; validate with a harmless probe service first |
| R6 | Notification configuration | **BLOCKED — REQUIRES OPERATOR APPROVAL** (channels implemented and tested with fakes; nothing configured or sent) | No for Gate B. Yes before unattended tests | Telegram + Healthchecks (email route) + Railway crash notifications; test plan in OPERATIONAL_HANDOVER.md |
| R7 | Live API behaviour | **OPEN — EXTERNAL VALIDATION** | It *is* Gate B work | Read-only validation sequence |
| R8 | Railway error classification | **FIXED** (c8279f6), subject to the R1 consistency correction (3B2A, documentation); real error shapes OPEN — EXTERNAL VALIDATION | No | — |
| R9 | DB least privilege | **BLOCKED — REQUIRES OPERATOR APPROVAL** | Gate B includes only the operator-run **read-only** checks V1–V14 (script fixed in Phase 4 so the pre-role run completes). Role creation and grants are a **separate later step**. No project database has been changed | Role script only; DB-wide changes only if the live checks require them |
| R13 | Human-response policy | **BLOCKED — REQUIRES OPERATOR APPROVAL** (provisional operator preference B3, not approved) | No for Gate B. Yes before unattended tests | B3 now; B1 only after a real night-time wake test |
| R16 | Pre-mutation read, already-cleared shortcut, no-op mutation, activation read-back | **FIXED — IMPLEMENTATION AND CI VALIDATED** (commit 9030a20; CI run 52890436532). Validated against fakes only; live Railway behaviour remains R1/R7 | No | — |

Also retained: T5 log evidence (T5 deferred) · T4 kill_at re-arm (T4 excluded) · volume loss ·
broker-first monitoring · late duplicate-sell detection. None of these blocks Gate B.

**Gate A: NOT PASSED. Gate B: NOT STARTED.** R16 being fixed does not pass Gate A. R1, R3, R5
(model), R6, R7, R9, R13 and the Gate B scope itself still need operator decisions or external
validation.

## Phase 4 reconciliation and findings (1 Jan 2027)

**Baseline:** `staging-orchestrator` @ `027a849` (9e8557f CI run 53094009907 SUCCESS; 027a849 CI:
see the Phase 4 report). Evidence classes below: **[V]** verified implementation or test ·
**[O]** official platform documentation · **[X]** actual external observation (read-only) ·
**[C]** community report, not authoritative · **[A]** operator attestation · **[R]** recommendation.

**Read-only external observations [X]** (Claude's account-level Railway access, not the
orchestrator's project token, so they say nothing about that token's permissions):
* staging project `19062fd5-a8e4-474f-9df7-f5828b6db59b` (name `trading-bot-staging`) matches
  the code's hard guard; environment `9e38c5ee-63e2-4a64-8272-8bc4342219f8`; bot service
  `7c411650-9c47-46ed-82ff-77255f976b65` on commit d3befa1; Postgres `2a6cb99e-…`;
* no orchestrator service, volume, token or cron exists;
* deployment `createdAt` is shown as `2026-12-29T17:01:02.731Z` (the MCP tool may reformat it);
  `verify.ts()` parses that shape correctly [V].

**Platform findings that change the plan:**
1. **Config as Code ended today [O].** Railway stopped reading `railway.toml`/`railway.json` on
   2027-01-01 ("hard cutoff"); new services cannot opt in; running deployments are not interrupted
   and the service's saved settings take over. The orchestrator must therefore be configured with
   **dashboard service settings** (OPERATIONAL_HANDOVER.md), not a second toml. **Side effect for
   the existing bot services (staging and production), outside this project's authority:** values
   that existed only in the root `railway.toml` (e.g. `restartPolicyType = "ON_FAILURE"`, max 10)
   are no longer applied at the next deploy unless they are also in the saved settings. The staging
   bot's saved settings show start and pre-deploy commands but no restart policy. **Operator to
   check both services' saved settings before their next deploy. Claude changed nothing.**
2. **Cron overlap is not guaranteed [O]+[C].** Docs: a tick is skipped while the previous run is
   Active. A Railway employee acknowledged "that skip isn't currently happening" (Central Station,
   not stated as fixed). Community: manual runs and redeploys bypass the check.
3. **Cron and volumes: undocumented [O].** No page states that a cron service can mount a volume,
   or what happens to the mount when runs overlap.
4. **Restart policy and cron: conflicting [C].** Several community answers say the restart policy
   applies to a cron run (default On Failure, up to 10 restarts), others say it does not. A
   non-zero exit (4, 6, 7, 8) could therefore be re-run within minutes, re-sending CRITICAL
   alerts. `NEVER` is documented as a restart policy [O] (plan limits apply).
5. **close-batch needs a TTY in a container with the volume [O].** `railway ssh` opens an
   interactive shell in a **running** deployment. A cron container exists only while a run is in
   progress, and during a run the lock is held (close-batch exits 5, by design). There is no
   documented way to open a shell into an idle cron service. A procedure is proposed in the
   handover (temporarily run the service with `sleep` as its command) but it is unvalidated.
6. **Project-token write permission [C].** A community report describes "Not Authorized" for
   `variableCollectionUpsert` and `serviceInstanceRedeploy` with a project token. R1 may resolve
   as "no".
7. **Alpaca [O].** Read-only key permissions exist only for Broker API credentials (page updated
   2026-11-24). OAuth: no scope means read-only; `trading` is required to place, cancel or modify
   orders; "any paper account … associated with the OAuth Client" can connect; redirect URIs must
   be whitelisted; expiry, refresh and revocation remain undocumented. `alpaca_ro.py` currently
   sends API-key headers, so OAuth needs a small reviewed Bearer-auth change (not made).
8. **Telegram [O].** `disable_notification` sends "a notification with no sound". That is not
   the same as no notification; whether it wakes anyone depends on device settings.
9. **Healthchecks [O].** Cron-schedule checks take an expression, time zone and grace; `/fail` and
   non-zero `/<exit>` signal failure; a `/start` without a success ping within grace marks the check
   down (the orchestrator no longer sends `/start`).

**Defect found and fixed [V]:** `sql/verify_orchestrator_ro.sql` could not complete its documented
pre-provisioning run (the Gate B run): V4 raised "role does not exist", aborting V5–V14. Fixed in
027a849 with a regression test; meanings after provisioning are unchanged.


## Phase 5 (1 Jan 2027): external validation performed

**R5 cron probe: VERIFIED on Railway (staging project, service `cron-probe`, 1 GB volume,
restart policy Never, `*/5` schedule, 18 runs, 06:35–08:20 UTC; then deleted, removal verified).**

| # | Test | Observed | Result |
|---|---|---|---|
| 1 | Tick while a run is active (12-min and 2.5-min runs) | "Starting Container" logged, no execution; the next run began only after the previous one ended; the shared log never interleaved | **PASS**: no overlap in 18 runs |
| 2 | Volume in every cron run | Each run read all earlier runs' lines from `/probe/log`, across 9 different deployment ids | **PASS** |
| 3 | Exit 8 with restart Never | Deployment CRASHED; **no restart**; the next scheduled tick still ran (on a new deployment id, 0.5–3 min after the tick) | **PASS** (a stopped batch keeps being re-invoked on schedule; no rapid retries) |
| 4 | `railway ssh` with a TTY | Not testable from Claude's environment (no Railway CLI or SSH key) | **NOT TESTED** |
| 5 | Redeploy during a run | Active run stopped ("Stopping Container"; its END never written); the new deployment waited for the next tick | **PASS**: no interleaving; an orchestrator run killed this way halts at R4 next time (fail-closed) |
| 6 | Manual `run-cron` during a run | No second process started | **PASS** |

Observed start latency: 0.5–3 minutes after the tick; after a crash some `*/5` ticks were
skipped. Not material for a `*/30` schedule. The Railway-staff-acknowledged overlap gap (Phase 4
finding 2) did **not** reproduce here; one probe session is evidence, not a guarantee, so the
in-container flock and the R4 gate remain the backstops.

**Orchestrator service:** created **staged only** (`staging-orchestrator`, pinned to 2521e13,
restart Never, no cron, 1 GB volume at `/orch`, region sfo, ORCH_LIVE unset). Railway's commit
step asked for a confirmation that received no answer, so nothing is deployed yet.

**Code (2ab8dc0):** Alpaca OAuth Bearer mode and refusal of key variables (R3); network errors
become `AlpacaReadError` (defect fix); one-off ops checks for R7/R1/R6; Gate B runner for R9.

**R13 decision (operator, Phase 5 instruction):** B3 (attended-only) is **rejected** as the
operating model. The policy is autonomous containment (OPERATIONS_POLICY.md, Phase 5 section).
Wake-capable alerting is **not** tested and is not relied on for safety.

**Status changes in Phase 4:** none of R1, R3, R5, R6, R7, R9, R13 can be closed without
external tests or operator decisions (Gate A matrix: OPERATIONAL_HANDOVER.md §2). R5's cron model
now carries specific platform risks (items 2–5) that must be tested before Gate B.


## R2: ACCEPTED BY OPERATOR, SUBJECT TO AUDIT AT FUTURE CREDENTIAL CHANGES
1. The operator manually audited the Railway environment variables of production
   (`adaptable-hope`) and staging (`trading-bot-staging`) (reported 31 Dec 2026).
2. The operator reports that no production credentials were found in staging.
3. This is an **operator attestation**. Claude did not, and cannot, verify it independently;
   variable values were never read by Claude.
4. **Residual risk remains.** A staging project token may be able to read every staging
   variable, including the staging bot's full-access N70Z paper keys, the staging DB password
   and the staging Telegram token. It may also write variables and redeploy services in staging.
5. The operator has consciously accepted that residual risk.
6. **Re-audit triggers:** before production moves to LIVE trading, and whenever production
   credentials or any shared infrastructure credential change (Alpaca, database, Telegram,
   Healthchecks, Railway tokens).
7. **Production LIVE credentials must never be copied into staging.**
8. **Production PAPER credentials are production credentials too.** They belong to the
   production paper account and stay segregated from staging. Only the staging paper account
   (`*****N70Z`) credentials may exist in staging.

The R2 acceptance does **not** prove the token's actual permissions. R1 stays open.

## R1: outstanding questions (none proven server-side)
| Q | Question | What is known | Status |
|---|---|---|---|
| A | Can the project token READ staging variables? | Documented (a Railway guide: project tokens "access all the environment variables"); the CLI reads them | Documented, not observed |
| B | Can it EXECUTE `variableCollectionUpsert`? | The CLI sends it with a project token; the docs conflict ("deployment-related actions only") | **Unproven** |
| C | Does `skipDeploys: true` work on that mutation (no deployment)? | Field present in the public schema; CLI `--skip-deploys` documented | **Unproven** |
| D | Does a no-op write with `skipDeploys: false` trigger a deployment? | Undocumented | Unproven; **avoid by design (R16)** rather than test |

**The permission probe has NOT been performed.**

**Safest eventual probe** (Gate B, separate approval, attended, never during an NYSE session):
* **Prerequisites:**
  * the R7 read-only validation has passed (`projectToken` matches staging; deployments and
    variables read OK);
  * the orchestrator service exists **idle** (ORCH_LIVE unset);
  * no staged changes are pending in staging (operator checks the dashboard);
  * the bot is paused, flat and has 0 open orders;
  * the bot's current deployment id and lease epoch are recorded.
* **Preferred target: the orchestrator's OWN service, not the bot.** One `variableCollectionUpsert`
  with `skipDeploys: true`, `replace: false`, setting a single harmless variable
  `ORCH_PERMISSION_PROBE=<UTC timestamp>`.
  * If permitted, this answers B and C without touching the bot.
  * It needs a one-off probe script outside the engine, because the engine allowlist only
    writes the bot's three variables. That script is a separate reviewed change.
* **Verify:**
  * classify the response (R8);
  * read the variable back;
  * no new deployment of the orchestrator **or** the bot within 10 minutes;
  * the bot's deployment id and lease epoch unchanged.
* **Interpretation** (consistent with R8; 3B2A correction):
  * **OK** (HTTP 200, explicit `true`), the value read back and no deployment: B = yes, C = yes.
  * **OK with a deployment:** B = yes, C = no. Impact: an idle orchestrator restart only.
  * **REJECTED** (definitely pre-execution under R8: HTTP 400 parse/validation/BAD_USER_INPUT,
    an error body with no `data` key, or 429): the mutation did not run. A read-back that shows
    the value absent is *consistent* with that, but the classification rests on the response,
    not on the read-back. B is not proven either way by a 429. A 400 needs reading: an
    authorisation failure would normally not appear as a validation error.
  * **AMBIGUOUS** (HTTP 200 with errors, **including "Not Authorized"**; 5xx; no response): by R8
    the mutation **may have run** ("If you received a 200, the mutation ran"). The probe result is
    **INCONCLUSIVE** and is handled as a CRITICAL finding:
    * a read-back showing the value **absent does not prove rejection**. The read may be stale,
      the write may be delayed, or it may have executed partly;
    * a read-back showing the value **present** means the write took effect: B = yes;
    * if it cannot be resolved, R1 stays OPEN and is escalated to the reviewer.
  * "Not Authorized" is treated as a definite rejection **only** if authoritative evidence shows
    the mutation could not have executed, e.g. written Railway confirmation that authorisation is
    checked before any execution for this mutation. No such statement is currently known.
  * **Never** automatically retried. The operator must **not** repeat the probe simply because
    the first result was ambiguous. A repeat needs a new, separately approved plan that says
    what it will learn that the first could not.
  * If B is shown to be "no", or remains inconclusive, stop and choose option E (a human arms
    each test) or another design. **Never** fall back to a workspace or account token.
* **Rollback:** delete or ignore the probe variable later, through the dashboard (operator). There
  is no bot impact by construction.
* **Fallback probe on the bot service** (only if the orchestrator-service probe is impossible):
  CLEARED → CLEARED with identical values and `skipDeploys: true`. Even a surprise deployment
  would be equivalent to a routine cleanup redeploy. Verify that the bot restarts paused and
  cleared and that the lease is re-acquired.

## R16: FIXED — IMPLEMENTATION AND CI VALIDATED

**Evidence:**
* Commit `9030a20f5b5c5a65d266fc78a284ef8f480399f6` ("Harden orchestrator mutation safety and
  finalize Gate A review"; parent c8279f6).
* GitHub Actions workflow `tests`, run 52890436532 (event push, tested SHA 9030a20): **SUCCESS**,
  no failed jobs. https://github.com/vivr-ai/ai-stock-trading-bot/actions/runs/52890436532

| CI step | Result |
|---|---|
| L21 dedicated coverage step (`test_l21_coverage.py`) | 12 passed |
| Orchestrator suite | 218 passed (includes the 59 R16, 5 T6 and 12 L24 tests) |
| Full repository suite | 930 passed, 1 skipped |
| Example manifest validation | SUCCESS |

* The 3 L21 Gap C direct tests (`test_l21_gap_c_direct.py`) run in the full suite, which is why
  the local L21 total was 15 and the dedicated step shows 12.
* The one skip matches local runs: `tests/test_ledger_apply.py:123`, "export not present".
  Pre-existing.

**Scope of the validation:** the code and its tests against in-memory fakes. Real Railway API
behaviour is **not** validated: the permission probe is R1; response shapes, identity fields and
`createdAt`/skew are R7. This is not an approval to deploy the orchestrator.

### History: defects fixed in Phase 3B2A/3B2B
**Correction kept from Gate A:** the `skipDeploys: true` probe answers B and C only. It cannot
show whether a no-op write with the default `skipDeploys: false` deploys (D). D is avoided by
design and **not tested**.

**Mutation paths inspected.** There are exactly two variable-write call sites, both in
`engine.py`: `_activate` and `_cleanup`. `_cleanup` is reached from the end of a scenario and
from the not-entered path in `_monitor`. No other module writes variables, and no new path or
probe script was added. A test pins the count at two.

**Defect 1 (fixed): a failed pre-cleanup read fell through to a write.** Now, for both
activation and cleanup:
* a fresh `railway.verified_test_variables()` read immediately precedes the write. It checks:
  * `projectToken` matches the staging project **and** environment;
  * the variables map is non-empty and all strings;
  * any Railway-provided `RAILWAY_PROJECT_ID`, `RAILWAY_ENVIRONMENT_ID` or `RAILWAY_SERVICE_ID`
    equals the target;
  * exactly the three test keys are returned, as strings.
* If the read fails, is malformed or incomplete, or identifies the wrong target:
  * no write is sent;
  * a durable `mutation_refused` record is written;
  * the batch stops with a CRITICAL `batch_stopped`;
  * nothing is retried, nothing is inferred to be clear, and `cleanup_verified` is not recorded.
* After an activation, a restart halts at the R4 gate, because the scenario has no terminal
  outcome.
* Cleanup also refuses to write when the pre-write deployment or lease baseline is unavailable,
  because the cleanup could then never be verified.
* Activation also refuses when the fresh values are no longer CLEARED since preflight.
* **Order change:** cleanup now confirms the broker is flat **before** its fresh read. The old
  shortcut ran before the flat check.

**Defect 2 (fixed): the already-cleared shortcut recorded `cleanup_verified` without proof.**
* **Finding from the state machine:** the orchestrator never clears variables except in its own
  cleanup write, and the R4 gate stops any re-entry after a restart. So in the current flow,
  "already CLEARED at cleanup time" means **someone else cleared them, at an unknown time**.
* The existing signals (deployment id, `createdAt`, status, lease epoch and holder, paused) cannot
  date a clear made by someone else. For example: a manual redeploy with armed values, then a
  clear with `skipDeploys`, gives a "newer" deployment that still runs armed.
* No new signal was invented. That case is therefore now **always CRITICAL, with no write and
  no `cleanup_verified`**.
* The shortcut verifies only against a durable `cleanup_result: applied` record of the
  orchestrator's **own** clear. That record holds the pre-write deployment id, its `createdAt`,
  the lease epoch and the clear time.
* **Verification rule** (one function, used after every cleanup write and by the shortcut).
  `cleanup_verified` is recorded only if **all** of the following hold:
  * the fresh read is exactly CLEARED;
  * the latest bot deployment differs from the pre-write deployment, and is the bot service in
    the staging environment (checked by both the list read and `deployment(id)`);
  * its status is SUCCESS;
  * its `createdAt` is after the pre-write deployment's and not earlier than the clear time minus
    60 s of clock-skew tolerance;
  * the bot is paused (`paused is True`);
  * the lease epoch is greater than the pre-write epoch;
  * the lease is held by the new deployment and is fresh (≤ 120 s);
  * the broker is flat.

  Anything unavailable, stale, contradictory or ambiguous gives `cleanup_unverified` plus a
  CRITICAL stop.
* **Previously unnoticed and also fixed:** after its own write, cleanup used to record
  `cleanup_verified` even when no new deployment appeared (startup unverified). It now fails
  closed.

**General invariant (no no-op mutation).** The fresh values are compared exactly with the
intended values:
* if equal, nothing is sent (cleanup goes to evidence verification; activation stops CRITICAL as
  "armed outside this run");
* if different, one write is sent and then verified by a read.

Values that are semantically clear but not exact (e.g. `ENABLED=""`) differ from CLEARED, so
they get one write. That is never a no-op.

**Activation read-back after an explicit `true`: APPROVED by the operator (3B2B), with conditions
A–I, all enforced in code:**
* **A, C. Never re-sent.** One activation write per scenario (`may_activate`). No other scenario
  starts: the outcome cannot be PASS, and any CRITICAL stops the batch.
* **B. Durable record.**
  * `activation_intent` records the attempt.
  * `activation_result` records `result=applied`, `response=true`, `read_back=unreadable`,
    `verified=false` and the reason "read-back unavailable; activation not verified".
  * The run state reloads this as `activation_verified=False`.
* **D. Broker-first monitoring continues.**
* **E. Later verification (reads only).**
  * While unverified, each monitoring cycle tries one identity-checked read.
  * The exact intended values give `activation_verified` with source "later read".
  * The pre-cleanup fresh read can also serve as this evidence (source "pre-cleanup fresh read").
  * An unavailable read changes nothing.
* **F. Contradiction.** A later well-formed read that differs from the confirmed values gives
  `activation_contradicted`, a CRITICAL "AMBIGUOUS" stop and no further write.
* **G. Never PASS while unverified.** The outcome step adds `C-ACTIVATION` and turns any PASS into
  INCONCLUSIVE, with a CRITICAL stop, unless the activation was verified.
  * If reads never recover, cleanup's own fresh read also fails. The cleanup is refused (CRITICAL)
    and no outcome is recorded.
* **H. Cleanup is unchanged.** It keeps the strict R16 rules: fresh read, no no-op, one write and
  evidence verification.
* **I. Restart.** The scenario has no terminal outcome, so R4 halts CRITICAL. Nothing is resumed,
  read or written.

**Residual risks:**
* someone else redeploys in the seconds between the pre-write read and the write (requires a
  human acting during a batch, against the operating rule);
* the identity variables and the exact variables-map shape are unverified against the live API
  (Gate B read-only checks below);
* the `createdAt` format and Railway clock skew are unverified.

**Tests:** `tests/orchestrator/test_r16_mutation_safety.py` (59 cases: 48 from 3B2A, minus one
superseded and replaced by 10 for the read-back conditions, plus 2 for broker flatness).

Targeted mutation check: each safeguard, removed on its own, makes at least one test fail.

| Safeguard removed | Failures |
|---|---|
| Old already-cleared shortcut | 17 |
| Write after a failed read | 8 |
| Cleanup fresh read bypassed | 29 |
| Own-clear evidence bypassed | 5 |
| Newer-deployment check | 2 |
| Deployment identity check | 3 |
| Stale-`createdAt` check | 2 |
| Epoch check | 1 |
| Paused check | 1 |
| Lease freshness | 1 |
| Pre-cleanup flat check | 1 |
| Final flat check | 1 |
| No-op activation allowed | 1 |
| PASS override (G) | 1 |
| Later check in monitoring | 2 |
| Pre-cleanup activation check | 2 |
| Unverified recorded as verified (B) | 5 |
| Contradiction ignored (F) | 2 |

The two flat checks were unasserted until 3B2B added their tests.

## R3: Alpaca OAuth readiness (documented vs unverified)
| Item | Documented | Unverified |
|---|---|---|
| App registration and approval | Dashboard OAuth Apps / Alpaca Connect; "Sign the agreement to create an OAuth client"; Connect lists an Application Review; approval is required "to allow live trading for other users" | Whether the owner's own **paper** account can use the app before the review completes (an older page says the developer may trade live without approval) |
| Authorise | /oauth/authorize with response_type=code, client_id, redirect_uri, state, scope (omitted = read-only by default), env=paper | — |
| Redirect URI | Must match between authorize and token calls | Whether localhost or a non-reachable URI is accepted |
| Token exchange | POST https://api.alpaca.markets/oauth/token (grant_type, code, client_id, client_secret, redirect_uri), returning access_token, token_type bearer, scope | — |
| Storage | — | Proposed: exchange once on the operator's Mac; store only the access token as an orchestrator service variable. Never store the client secret in Railway |
| Expiry, refresh, revocation | No expiry, refresh token or revocation endpoint documented (a forum question on expiry is unanswered); the deprecated docs mention the dashboard listing the apps you have authorised | All three |
| Endpoint coverage (read-only default) | "read-only endpoint access is assumed by default"; the trading scope is "Place, cancel or modify orders" | Which of GET /v2/account, /v2/orders, /v2/orders:by_client_order_id, /v2/positions, /v2/positions/{symbol}, /v2/account/activities/FILL are allowed. It must be checked by GETs after approval |
| Trading refused without scope | — | Not documented; **must not be tested by placing an order** |

**Recommendation [OPERATOR DECISION]:** attempt OAuth read-only as the primary (preferred)
credential.
* Proceed with it only if every required GET works with the read-only token.
* **Fallback (NOT automatically approved):** the existing full-access staging N70Z paper keys
  with code and CI GET-only controls. Choosing this needs a **separate explicit operator
  decision** accepting the residual risk: those keys can trade, and only code prevents it.
  Under R2 they are already exposed to the project token.
* Adding a Bearer-auth mode to `alpaca_ro.py` is a small reviewed code change in Gate B.

## R5: single-instance model (for approval)
* **Agreed proposed architecture:** **one** orchestrator service; **one** active deployment and
  process; **one** attached volume; **no** replicas; no independent second runner.
* **Platform (Railway docs):**
  * replicas cannot be used with volumes;
  * Railway prevents multiple deployments being active and mounted to the same service;
  * cron skips a run while the previous one is still running.
* **Application (flock, same container only).**
  * Protects against: a second process in the same container (manual launch, `railway ssh`,
    `railway cron run` landing in the same container, a stray subprocess). A crash releases it
    automatically.
  * Does **not** protect against: processes on different hosts or containers (that relies on the
    platform single-mount rule); a run whose volume or state file was replaced or deleted
    (mitigated only by the bot's single-use request id and preflight); a human changing staging
    variables directly.

**Remaining decision [OPERATOR DECISION]: Cron service vs always-on worker.** Not decided here.
Platform compatibility still to verify (Railway docs or Gate B, read-only):

| Item | Cron service | Always-on worker |
|---|---|---|
| Volume attached to the service type | **Unverified** for cron services | Supported (the documented norm) |
| No overlap | Railway skips a run while the previous one is running (documented); flock as backup | One process; flock as backup |
| Behaviour after a CRITICAL / R4 halt (non-zero exit) | The next scheduled run re-halts and re-alerts each tick. Needs an alert-repeat limit or acceptance | The restart policy may restart it in a loop and re-alert. Needs restart policy "never" (or a limited count) to be **verified** |
| Scheduling | Railway cron (UTC) starts the run; the engine waits for slots | Needs an in-process scheduler (not built) |
| Platform crash/failure notifications | Unverified for cron exits | Documented for crashed deployments; unverified here |

## Gate B scope (3B2A correction: read-only only)
**Gate B may include (all read-only):**
* operator-run V1–V14 (`sql/verify_orchestrator_ro.sql`, SELECT-only) against the **staging**
  database, results shared with Claude;
* review of the existing schema, ownership, privileges and grants, database version, RLS
  (V4), SECURITY DEFINER functions (V8/V10) and PUBLIC privileges (V11);
* review of the exact 11-table allowlist against V13;
* the R7 read-only Railway and Alpaca validation, including the 3B2A items:
  * whether the `variables` map includes `RAILWAY_*_ID` identity keys;
  * whether all three test keys are present when cleared;
  * the deployment `createdAt` format and plausible clock skew.

**Gate B must NOT include:**
* `CREATE ROLE`, `ALTER ROLE`, `GRANT`, `REVOKE`, password changes or schema changes;
* any write probe, database or Railway (the R1 probe included);
* any variable mutation.

**Later, separately approved step: "R9 provisioning".** Covers:
* applying the approved `proposed_roles.sql`;
* the conditional PUBLIC `REVOKE`, if the V11–V13 results justify it;
* setting the password (operator, `\password`);
* re-running V1–V14;
* the optional rolled-back write probe.

The executable SQL in `proposed_roles.sql` is unchanged; no defect was found.

R9 checklist split:

| Step | Phase |
|---|---|
| 1. Operator runs V1–V14 on staging before the role exists; shares the results | **Gate B (read-only)** |
| 2. Decide A (PUBLIC CREATE) from V11/V12/V13; C from V8/V10; confirm D from V4 | Gate B review → operator decision |
| 3. Approve the role script and its `VALID UNTIL` date | Operator decision |
| 4. Apply the role script; set the password with `\password` | **R9 provisioning step (separate approval)** |
| 5. Optional conditional `REVOKE CREATE ON SCHEMA public FROM PUBLIC` | R9 provisioning step (own approval) |
| 6. Re-run V1–V14; optional rolled-back write probe as `orchestrator_ro` | R9 provisioning step |

## Gate B prerequisites (all must be true before Gate B starts)
1. Operator approvals:
   * R3 credential path (OAuth attempt; the fallback, if wanted, as a separate decision);
   * R5 single-instance model, plus cron vs always-on;
   * the Gate B scope above: read-only only, with **no** role creation, grant or mutation;
   * the R1 probe and R9 provisioning as separately approved later steps.
2. The operator-run read-only DB checks V1–V14 planned.
3. R16 fixes committed and CI-green: **done** (9030a20, run 52890436532). They are the
   precondition for any later mutation, including the R1 probe.
4. Credential handling procedure: secrets entered only in the Railway/Alpaca UIs or with
   `\password`, never pasted to Claude or ChatGPT.
5. ~~The 27 Nov recovery instructions updated to clear all **three** variables~~ **Done:**
   OPERATOR_RECOVERY_GUIDE.md (Stage 6, 4cc169e; exit table corrected 9e8557f).

The final B2027-01-B manifest hash is not generated.
