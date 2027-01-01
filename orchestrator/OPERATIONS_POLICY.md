# CRITICAL alert and human-response policy (R13). PROPOSED, Gate A, revised Phase 3B2A, 31 Dec 2026

Status: **proposed, NOT accepted. Every item marked [OPERATOR DECISION] needs explicit approval.**
The R16 events below are implemented and CI-validated (9030a20); the response policy is not approved.
No notification channel is configured yet (R6).

**Reconciled Phase 4 (1 Jan 2027).** Implemented since this policy was drafted (Phase 3C, D1–D8):
the alert cadence (CRITICAL repeats on every run until closure; Category A one silent reminder per
NYSE session day), evidence-based Category A/B classification, `ack-alert` (records only, no
effect on alerts) and `close-batch` (attended, operator-attested). The operator runbook is now
OPERATOR_RECOVERY_GUIDE.md. **R13 is still not decided.** The operator has stated a provisional
preference for B3 (attended only) until wake-capable alerting is configured and tested; that
preference is **not** an approval.

## Phase 5 (1 Jan 2027): autonomous containment policy (operator direction)

The operator rejected B3 (attended-only). The target is unattended routine PAPER operation in
which **safety does not depend on a person responding**. What the implementation does without
any human action (IMPLEMENTED and CI-tested; Railway cron behaviour VERIFIED by the Phase 5 probe):

* **Normal:** scheduled runs execute only an approved manifest's scenarios, one activation each,
  with broker-first monitoring; the bot's own protection, single-use expiring request, 1 share,
  ≤ $100 and paused strategy stay in force.
* **Category A** (fresh, complete broker read: flat): the batch stops; no new scenario; one silent
  reminder per NYSE session day.
* **Category B** (anything unknown or unprotected): the batch stops immediately and permanently
  (exit 8 on every later run); **no further activation is possible**; no order, cancellation or
  variable write is sent on uncertain state; CRITICAL repeats on every scheduled run; no success
  ping is sent, so Healthchecks stays down. A human is **not** needed to prevent further
  automated activity.
* **Both channels down:** the same containment holds; only the notification is missing.
* **R4 (restart after activation):** halts fail-closed. **Automatic recovery was evaluated and
  NOT implemented.** It would have to prove, from fresh authenticated evidence, that the activated
  request can no longer produce an entry and that no exit or order is in flight. The bot's request
  is single-use and expires within 8 hours, but the orchestrator cannot read the bot's internal
  exit state authoritatively, and any recovery action (clearing variables) is itself a mutation
  that triggers a redeploy, which the R16 rules forbid while a position or working order may exist.
  Containment is therefore complete without it; only the *resumption* of testing needs a human
  (close-batch, new batch id).
* **Not claimed:** zero-human recovery from every infrastructure or broker failure. An exceptional
  incident leaves the system halted and safe, awaiting a person.

## Principles (already enforced in code unless marked)
1. Every alert is sent immediately; nothing is queued for waking hours (D3: the queue was removed).
   CRITICAL uses sound and Healthchecks `/fail`; ACTION_REQUIRED (Category A only) is a silent
   Telegram message.
2. A disabled or failed channel is reported as **not delivered**, never as success. The process
   exits non-zero with a FATAL banner when nothing was delivered (runner.py).
3. After an incomplete activation the orchestrator **stops** (R4 recovery gate, exit 4). It does
   not restart the scenario, clear Railway variables, touch the broker, or mark an outcome.
4. The **bot's own protection** (exit manager, ProtectionManager, test hold timer and exit,
   until= expiry, single-use request, 1 share, ≤$100 cap, strategy paused) remains
   responsible for any open test position. The orchestrator never "rescues" a position.
5. Any CRITICAL ends the batch (implemented: later runs exit 8 until `close-batch`). It is **not
   resumed**; work continues only under a new batch id with a new approval.

## 1. What counts as an urgent CRITICAL event
| Event | Raised by | Position risk |
|---|---|---|
| Restart with an activated scenario and no terminal outcome; torn run-state record (R4) | recovery gate | Possible; the bot manages it |
| Run state unreadable or corrupt (exit 6) | runner | Unknown |
| Activation or cleanup outcome ambiguous after read-back | engine | Controls may be armed |
| Position unprotected > 120 s; possible duplicate sell or short; forbidden order prefix (sR/sP in T6) | live monitor | Yes |
| Exit not resolved by its deadline (stall); broker unreadable past the deadline | live monitor | Yes |
| Not flat when cleanup is due (controls deliberately left as they are) | engine | Yes |
| Run-state file changed underneath the process | engine | No new activation |
| R16: fresh read before a write failed / malformed / wrong target (`mutation_refused`); no write sent | engine | Activation: nothing armed. Cleanup: controls may still be set (the broker was confirmed flat just before) |
| R16: activation contradicted by a later read (`activation_contradicted`), or a scenario that would otherwise PASS but whose activation was never verified | engine | Controls state unknown; treat as category B unless the broker line shows flat |
| R16: cleanup not proven to have reached the running bot (`cleanup_unverified`), including variables found already CLEARED by someone else | engine | Broker flat at the check; the running bot's controls are unknown |

**Not CRITICAL** (ACTION_REQUIRED, silent, sent immediately): only when a fresh, complete broker
read taken at the stop shows 0 positions and 0 open orders (Category A), e.g. preflight blocked,
NOT_RUN, FAIL or INCONCLUSIVE with a flat broker. Anything else is CRITICAL/Category B. Deferral
and exit 5 (lock held) raise no alert.

## 2–4. Channel failure
| Situation | What happens | Residual |
|---|---|---|
| Telegram unavailable | Healthchecks `/fail` is still sent. Healthchecks alerts through its own integrations, which the operator configures (e.g. email). `delivered.telegram=false` is recorded | Alert arrives by the second channel |
| Healthchecks unavailable | Telegram is still sent. The dead-man cannot work while Healthchecks is down | Alert arrives by Telegram |
| Both fail | Exit non-zero, FATAL banner in the service logs, `recovery_halt` recorded with delivered={false,false}. Possible third channel: Railway's own crash/failure notifications and project webhooks (Deployment.crashed / failed). **UNVERIFIED** whether a non-zero exit of this service type triggers them; must be tested in a drill | The operator may not learn of it until they check. Exposure is bounded by principle 4 |
| Orchestrator hangs or dies silently | The Healthchecks dead-man fires when the expected ping is missing (grace period set at configuration) | Depends on Healthchecks being up |

[OPERATOR DECISION] Recommended:
* Configure both Telegram and Healthchecks. Healthchecks should alert by at least one
  non-Telegram route (email).
* Enable Railway deploy-crash notifications for the orchestrator service as a third,
  best-effort channel.

## 5. Operator actions after a CRITICAL (runbook outline)
1. Read the alert: scenario, stage, delivered channels. Do **not** restart the orchestrator to
   "see what happens". A restart only re-raises the halt; it is safe, but it is not a fix.
2. Read-only first, checking the staging account `*****N70Z`:
   * Alpaca positions and open orders (dashboard, or the GET-only reconcile scripts);
   * staging test variables (Railway dashboard);
   * the bot's latest deployment and logs; the bot paused; the lease renewing.
3. If a test position is open and protected, let the bot manage it. Do nothing at the broker.
4. If a position is open and **unprotected** or stuck, follow OPERATOR_RECOVERY_GUIDE.md
   (section F). Any broker action is manual, by the operator only.
5. Only when flat with 0 open orders: clear the **three** test variables manually
   (`STAGING_TEST_ENTRIES_ENABLED=false`, `STAGING_TEST_ENTRY_REQUEST` empty,
   `STAGING_FAULTS` empty) in one change that redeploys the bot. Confirm the bot restarted
   paused with the controls cleared.
   (Done: OPERATOR_RECOVERY_GUIDE.md covers all three variables.)
6. Record the incident: timeline, broker evidence, what was changed and by whom.

## 6. Conditions before any further unattended work
All must be true and evidenced:
* the broker is flat and there are 0 open orders on N70Z;
* the three test variables are cleared **and** the bot is running a deployment created after
  the clear (paused; lease fresh);
* the journal is copied (lease "N journal entries copied"); ledger outstanding is 0; there are
  no duplicates;
* production is unchanged;
* the reviewer has decided the incomplete scenario's outcome (FAIL or INCONCLUSIVE) and the
  incident report;
* [OPERATOR DECISION] a **new batch id and manifest approval**. The halted batch's run-state
  file is kept, not edited. There is still no "resume" command. `ack-alert` only records that an
  alert was seen; `close-batch` ends the alerts of a stopped batch (guide section I).

## Human response urgency: two categories [OPERATOR DECISION]
The 18-hour expectation proposed at Gate A is **not** a universal rule. Urgency depends on what
is **independently known** about the position.

**Important limits:**
* The R4 recovery gate deliberately makes **no** broker or database call. A recovery-halt alert
  therefore says "broker: not checked". It **never** shows that a position is safe.
* "Protected" is never assumed. It means evidence of a working stop order covering the full
  quantity: a fresh broker read in the alert, or the operator's own check.
* If both channels fail, **no alert was delivered**. The operator learns of it only by looking
  (service logs, run-state, dashboard). Nothing in this policy assumes otherwise.
* Railway's own notifications remain an **unverified, supplementary** channel.

### Category A: orchestrator halt; bot independently confirmed flat (or verifiably protected)
**Examples:**
* the alert's broker line comes from a fresh read showing 0 positions and 0 open orders, e.g.:
  * activation refused before anything was armed;
  * a cleanup refused or unverified after the flat check;
  * preflight blocked;
* or the operator has personally confirmed flat, or a working protective stop, in Alpaca.

**Urgency:**
* No overnight response required.
* Respond before the **next eligible NYSE session's first preflight** (10:05 ET next session,
  about 01:05 Brisbane), or within about 18 h, whichever comes first.
* No further test can start meanwhile (batch stopped; R4 halts restarts).

**Caveat:** a cleanup that was refused or unverified may leave test controls set. The request has
expired and is single-use, so the bot should refuse it. Fault flags may still be set, so the
response must still come before the next session.

### Category B: position or protection status unknown, or an unprotected position exists
**Examples:**
* every R4 recovery halt (broker not checked by design);
* broker unreadable;
* position unprotected > 120 s;
* stalled exit;
* possible duplicate sell or short;
* not flat at cleanup;
* run state unreadable (exit 6);
* any alert whose broker line says "unknown".

**Urgency:** as soon as the operator sees it. Step 1 of the runbook (read-only Alpaca check)
moves the event to category A, or confirms a live problem. Category B can occur during the test
windows (01:15–06:15 Brisbane), when the operator may be asleep.

[OPERATOR DECISION] Choose one, explicitly:
* **(B1) Wake-capable alerting:** a Telegram or Healthchecks route the operator lets wake them.
  Unattended runs are allowed only while it is configured and tested.
* **(B2) Accept delayed response:** the operator accepts that a category B event may wait until
  they wake. Exposure is then bounded only by the bot's own protection (principle 4), 1 share,
  ≤ $100, paper money. Residual: a paper position held longer than planned. An *unprotected*
  position could move without limit until checked.
* **(B3) Attended only:** no unattended runs while the operator cannot respond.

**If the operator expects to be unreachable** for longer than the chosen option allows, the batch
must not be armed.
