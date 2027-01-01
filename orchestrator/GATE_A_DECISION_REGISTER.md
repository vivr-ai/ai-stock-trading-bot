# Gate A decision register (operator review, 31 Dec 2026)

**GATE A: NOT PASSED. GATE B: NOT STARTED.**

Baseline: `staging-orchestrator` @ `9030a20`; CI run 52890436532 **SUCCESS**.

> **Reconciled Phase 4 (1 Jan 2027):** baseline now `027a849` (CI-validated chain 8c98e32 →
> 027a849). The operational remediation (Phase 3C, D1–D8) is implemented but not externally
> validated. Phase 4 research findings and the current Gate A matrix are in RISK_REGISTER.md
> (Phase 4 section) and OPERATIONAL_HANDOVER.md §2. **Statuses below are unchanged: none of R1,
> R3, R5, R6, R7, R9 or R13 could be closed without external tests or operator decisions.**

R16 being fixed and CI-validated does **not** pass Gate A. The open decisions below must be
resolved before Gate B is considered.

**Proposed Gate B scope:** read-only external validation only. That excludes:
* database provisioning;
* any Railway mutation;
* any Alpaca trading action.

The detail and history behind each item are in RISK_REGISTER.md. This file summarises them for a
decision meeting.

**Labels used below:**
* **Verified**: engineering fact, tested locally and/or in CI.
* **Unvalidated**: external behaviour not yet observed.
* **Decision**: needs an explicit operator approval.
* **Recommendation**: a proposal only. Nothing here is approved unless it says "accepted".

## Summary

| # | Item | Status | Blocks Gate A | Blocks Gate B | Blocks unattended tests |
|---|---|---|---|---|---|
| R1 | Railway write permission | OPEN — EXTERNAL VALIDATION | No (separate later approval) | Read-only work: no. Any mutation: yes | Yes |
| R2 | Staging credential isolation | ACCEPTED — OPERATOR ATTESTATION | No | No | No (re-audit triggers apply) |
| R3 | Alpaca read-only access | OPEN — OPERATOR APPROVAL REQUIRED | Yes | Yes (decides the credential) | Yes |
| R4 | Restart after activation | FIXED | No | No | No |
| R5 | Deployment / single instance | OPEN — OPERATOR APPROVAL REQUIRED | Yes | Yes (before anything is provisioned) | Yes |
| R6 | Notification channels | OPEN — OPERATOR APPROVAL REQUIRED | Yes (decision outstanding) | No | **Yes** |
| R7 | Live API behaviour | OPEN — EXTERNAL VALIDATION | No (it is Gate B's purpose) | It is the Gate B work | Yes |
| R8 | Error classification | FIXED | No | No | No |
| R9 | Database least privilege | OPEN — OPERATOR APPROVAL REQUIRED | Yes (approve the read-only check scope) | Read-only checks only | Yes (role needed) |
| R13 | Human response policy | OPEN — OPERATOR APPROVAL REQUIRED | Yes (decision outstanding) | No | **Yes** |
| R16 | Mutation safety | FIXED — IMPLEMENTATION AND CI VALIDATED | No | No | No (live behaviour is R1/R7) |

"OPERATOR APPROVAL REQUIRED" here is the same as "BLOCKED — REQUIRES OPERATOR APPROVAL" in
RISK_REGISTER.md.

---

## R1: Railway permission validation. OPEN — EXTERNAL VALIDATION
* **Verified:**
  * the orchestrator never retries an ambiguous mutation;
  * HTTP 200 with GraphQL errors, including "Not Authorized", is classified AMBIGUOUS;
  * a read-back showing the value absent is not treated as proof of rejection.
* **Unvalidated:**
  * Read access is documented, but not observed.
  * Variable-mutation permission is **not proven**.
  * `skipDeploys: true` behaviour is **not proven**.
  * Whether a no-op mutation deploys is **not proven**; the code never sends one.
* **The attended permission probe has NOT been performed.**
* **Decision:** approve the probe separately before it is run. It is attended, outside market
  hours, and targets the orchestrator's own service.
* **Safety:** if mutation permission is absent or unclear, the orchestrator cannot arm tests. The
  fallback is a human arming each test, never a broader Railway token.

## R2: Staging credential isolation. ACCEPTED — OPERATOR ATTESTATION
* The operator manually audited the production and staging Railway variables and found no
  production credentials in staging. This is an **operator attestation, not independent
  verification**: Claude never read variable values.
* Production paper credentials remain production credentials and stay out of staging. Live
  production credentials must never be copied into staging.
* **Re-audit:** before production goes live, and whenever relevant credentials change.

## R3: Alpaca read-only access. OPEN — OPERATOR APPROVAL REQUIRED
* **Recommendation:** read-only OAuth.
* **Unvalidated:**
  * application approval for the owner's own paper account;
  * whether all 6 required GET endpoints work with read-only scope;
  * token expiry, refresh and revocation.
* **The full-access N70Z API-key fallback is NOT approved.**
* **Decisions:**
  1. Pursue OAuth?
  2. Separately: is any fallback acceptable?
* **Trade-off:** OAuth makes trading impossible at the platform level. The N70Z keys *can*
  trade; only the orchestrator's code and tests stop it, so a code defect or a leaked key could
  place paper orders.

## R4: Restart after activation. FIXED
* **Verified:**
  * an incomplete activation is detected durably;
  * the recovery gate halts CRITICAL before any adapter call;
  * there is no automatic resume, re-activation, cleanup or continuation.

## R5: Deployment and single-instance model. OPEN — OPERATOR APPROVAL REQUIRED
* **Recommendation:** one service, one active deployment and process, one persistent volume, no
  replicas.
* **Verified:** the same-container process lock (flock) and the durable run state.
* **Undecided:** cron versus always-on worker.
* **To establish before approval** (none of this is assumed verified):
  * whether volumes work with the chosen service type;
  * restart-policy behaviour;
  * re-alert behaviour after a CRITICAL halt (cron ticks or restarts could repeat alerts);
  * platform notification behaviour;
  * that the chosen model reliably keeps the lock and the durable state.
* **Note:** an always-on worker would need an in-process scheduler, which is not built.

## R6: Notification channels. OPEN — OPERATOR APPROVAL REQUIRED
* **Recommendation:** independent Telegram and Healthchecks channels, with Healthchecks alerting by
  a non-Telegram route such as email.
* Railway notifications are supplementary and **not verified** as sufficient.
* If both channels fail, **no alert is delivered**.
* **This blocks unattended testing.**

## R7: Live API behaviour. OPEN — EXTERNAL VALIDATION
* **Unvalidated:**
  * real Railway response shapes;
  * whether identity fields appear in the variables map;
  * deployment `createdAt` format;
  * timing and clock-skew assumptions;
  * real error shapes.
* No external validation has been performed. This is the purpose of read-only Gate B.

## R8: Error classification. FIXED
* **Verified:**
  * documented pre-execution rejections are REJECTED;
  * HTTP 200 with errors, 5xx and no response are AMBIGUOUS;
  * nothing is ever retried.
* This classification and the no-retry rule are preserved.

## R9: Database least privilege. OPEN — OPERATOR APPROVAL REQUIRED
* **No project database has been changed.**
* **Gate B (if separately approved):** only the operator-run, read-only checks V1–V14.
* **Excluded from Gate B:** role creation, grants, revokes, password changes and write probes.
* **Later:** any provisioning work needs its own separate approval, after the V1–V14 results are
  reviewed.

## R13: Human response policy. OPEN — OPERATOR APPROVAL REQUIRED
**Proposed categories:**
* **Category A: flat or verifiably protected.** Review before the next session's first
  preflight, or within about 18 hours.
* **Category B: unknown or unprotected.** Respond as soon as the alert is seen. **Every R4
  recovery halt is Category B**, because the recovery gate makes no broker call. A protected
  position is never assumed without independent evidence.

**Decision required** (no option has been selected):

| Option | What it means | Trade-off |
|---|---|---|
| B1 | Wake-capable alerting | Fastest response; your sleep may be interrupted during the 01:15–06:15 Brisbane test windows |
| B2 | Accept a delayed response | No interruption; a Category B problem may wait until you wake. You must explicitly accept that a paper position could sit unprotected for hours |
| B3 | Attended-only operation | No residual delay risk; tests run only when you are awake and watching |

---

## Separate prerequisite for unattended testing
~~The 27 Nov recovery instructions list only two of the three test variables.~~ **Done:**
OPERATOR_RECOVERY_GUIDE.md covers all three variables, R4, Category B, the pause state,
`ack-alert` and `close-batch`.
