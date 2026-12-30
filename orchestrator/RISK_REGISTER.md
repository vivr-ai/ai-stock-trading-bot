# Security and operational risk register: Gate A decision register (updated 31 Dec 2026, Phases 3B2A/3B2B)

Baseline: staging-orchestrator @ c8279f6, plus the uncommitted Phase 3B2 / 3B2A working-tree changes. Control classes: **P** platform · **A** application ·
**T** test/CI · **O** operational. Status values: ACCEPTED · FIXED · OPEN — DESIGN ·
OPEN — EXTERNAL VALIDATION · BLOCKED — REQUIRES OPERATOR APPROVAL.

## Gate A decision register
| # | Topic | Status | Blocks Gate B? | Recommended decision (operator decides) |
|---|---|---|---|---|
| R1 | Railway variable-write permission | **OPEN — EXTERNAL VALIDATION** | No for read-only Gate B work. Yes for any mutation | Probe later as below (interpretation consistent with R8); never use a workspace/account token |
| R2 | Staging-wide credential exposure | **ACCEPTED** (operator, 31 Dec 2026; re-audit triggers below) | No | — |
| R3 | Alpaca credential strategy | **BLOCKED — REQUIRES OPERATOR APPROVAL** | **Yes** (decides which credential Gate B provisions) | OAuth read-only preferred. The fallback to the full-access staging N70Z keys is **not** automatically approved; it needs its own explicit decision |
| R4 | Recovery gate | **FIXED** (c8279f6) | No | — |
| R5 | Process lock / single instance | **FIXED** in code; deployment model **BLOCKED — REQUIRES OPERATOR APPROVAL** (cron vs always-on worker undecided) | **Yes** (model must be approved before provisioning) | One service, one deployment, one volume, no replicas, no second runner |
| R6 | Notification configuration | **BLOCKED — REQUIRES OPERATOR APPROVAL** | No for Gate B. Yes before unattended tests | Telegram + Healthchecks (email route) + Railway crash notifications |
| R7 | Live API behaviour | **OPEN — EXTERNAL VALIDATION** | It *is* Gate B work | Read-only validation sequence |
| R8 | Railway error classification | **FIXED** (c8279f6), subject to the R1 consistency correction (3B2A, documentation); real error shapes OPEN — EXTERNAL VALIDATION | No | — |
| R9 | DB least privilege | **BLOCKED — REQUIRES OPERATOR APPROVAL** | Gate B includes only the operator-run **read-only** checks V1–V14. Role creation and grants are a **separate later step**. No project database has been changed | Role script only; DB-wide changes only if the live checks require them |
| R13 | Human-response policy | **BLOCKED — REQUIRES OPERATOR APPROVAL** | No for Gate B. Yes before unattended tests | OPERATIONS_POLICY.md (revised 3B2A: category A vs B urgency) |
| R16 | Pre-mutation read, already-cleared shortcut, no-op mutation, activation read-back | **OPEN** — both defects fixed (3B2A); operator-approved read-back behaviour implemented (3B2B); 59 tests passing locally; local commit only, **CI not yet run** | No for Gate B. Yes before any mutation | Remains open until pushed and CI-green |

Also retained: T5 log evidence (T5 deferred) · T4 kill_at re-arm (T4 excluded) · volume loss ·
broker-first monitoring · late duplicate-sell detection. None of these blocks Gate B.

**Gate A is NOT fully passed.** R3, R5 (model), R9, R13, R6, the R16 fixes and the Gate B scope
itself need explicit operator or reviewer decisions.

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

## R16: defects fixed in Phase 3B2A (working tree, uncommitted)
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
3. Reviewer acceptance of the R16 3B2A fixes. They are committed and pass CI before **any**
   mutation, including the R1 probe.
4. Credential handling procedure: secrets entered only in the Railway/Alpaca UIs or with
   `\password`, never pasted to Claude or ChatGPT.
5. The 27 Nov recovery instructions updated to clear all **three** variables before any
   unattended use (not needed for Gate B itself).

The final B2027-01-B manifest hash is not generated.
