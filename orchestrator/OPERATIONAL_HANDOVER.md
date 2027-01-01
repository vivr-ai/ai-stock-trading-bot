# Operational handover: staging test orchestrator (Phase 4, 1 Jan 2027)

**GATE A: NOT PASSED. GATE B: NOT STARTED. NOTHING IS DEPLOYED.**
Baseline: branch `staging-orchestrator` @ `027a849`. Main (`a88ed0f`) is untouched.

> **Phase 5 update (1 Jan 2027).** A3 (cron probe) was run on Railway and passed tests 1, 2, 3, 5
> and 6; test 4 (ssh TTY) could not be run from Claude's environment (RISK_REGISTER.md, Phase 5).
> The orchestrator service exists **staged, not deployed** (Railway's commit confirmation went
> unanswered). Code 2ab8dc0 adds OAuth read-only auth, the ops checks and the Gate B runner.
> The operator rejected B3; the policy is autonomous containment (OPERATIONS_POLICY.md).
> Remaining steps and the access request are in §10.

This document is the operator's single reference for deploying and running the orchestrator
**once the approvals in §9 are given**. An example setting is not an active deployment: every
item says which of these it is.

| Label | Meaning |
|---|---|
| **IMPLEMENTED** | In the code, covered by local tests and GitHub CI |
| **VALIDATED** | Observed against the real service (read-only), with the date |
| **DOCUMENTED** | Stated by official platform documentation only; not observed |
| **OPERATOR CONFIGURES** | A setting the operator enters; nothing is created yet |
| **APPROVAL REQUIRED** | Must not be done before the §9 approval |

---

## 1. Where things stand

* The code for every protection is **IMPLEMENTED** and CI-green on each commit from 8c98e32 to
  027a849:
  * storage guard;
  * run-state journal;
  * process lock;
  * DB deadline;
  * notification outbox;
  * implied stops;
  * immutable severity;
  * alert cadence;
  * R4 halt;
  * close-batch and ack-alert;
  * heartbeat;
  * recovery guide.
* **Nothing external exists:** no orchestrator service, volume, project token, Healthchecks check,
  Telegram route, OAuth app or database role. This was checked read-only on 1 Jan 2027 (§2, R7).
* **Three platform facts found in this phase change the deployment plan:**
  1. **Railway Config as Code is gone.** Railway stopped reading `railway.toml` on
     2027-01-01, and new services cannot use it. The orchestrator is configured in the dashboard
     (§D). The existing bot services lose any `railway.toml`-only setting at their next deploy
     (§Q, item 1).
  2. **Cron overlap protection is not guaranteed.** A Railway employee said the documented "skip
     the next tick while the previous run is active" "isn't currently happening". Whether cron runs
     can mount a volume, and what happens if two overlap, is undocumented. A probe test is needed
     (§9, A3).
  3. **`close-batch` needs a shell in a running container.** A cron service has none between
     runs, and during a run the lock is held. A workaround is proposed (§K); it is unvalidated.

## 2. Gate A matrix (formal review)

Gate A may pass only on real operational evidence plus explicit operator decisions. Code, CI and
documentation are not enough.

| Risk | Requirement | Current status | Evidence obtained | Evidence still missing | Operator decision required | Recommended resolution | Result |
|---|---|---|---|---|---|---|---|
| R1 | The orchestrator's project token can write exactly the 3 bot variables, with known deploy behaviour | IMPLEMENTED — NOT EXTERNALLY VALIDATED | The code writes only the allowlist and never retries an ambiguous result (CI). Community report of "Not Authorized" on `variableCollectionUpsert` | The probe result (§9, A2): OK / REJECTED / AMBIGUOUS, the read-back, and no deployment within 10 min | Approve the token creation and the probe | Probe on the orchestrator's own service with a harmless variable. If "no" or ambiguous: a human arms each test; never a broader token | **BLOCKED** |
| R2 | No production credentials in staging | OPERATOR ATTESTATION (31 Dec 2026) | Operator audit | — (re-audit triggers apply) | — | Keep | **OPERATOR ATTESTATION** |
| R3 | A genuinely read-only Alpaca credential | OPERATOR APPROVAL REQUIRED | Docs: OAuth without scope is read-only; `trading` is needed for orders; read-only *keys* exist only for the Broker API | An OAuth app and token; every required GET works; trading refused (tested only without placing an order, see §G); expiry, refresh and revocation | Approve the OAuth attempt, and a small Bearer-auth code change | OAuth read-only. The N70Z full-access key fallback stays **not approved** | **BLOCKED** |
| R4 | Restart after activation halts fail-closed | IMPLEMENTED (CI) | Tests; banner corrected 9e8557f | Live restart drill (part of A3) | — | Keep | **IMPLEMENTED — NOT EXTERNALLY VALIDATED** (not a Gate A blocker) |
| R5 | One service, one instance, one volume, no overlap, durable state, correct exit handling | IMPLEMENTED in code (same-container flock); platform model BLOCKED | Volume/replica caveats (docs); cron-skip gap (Railway staff, community); restart-policy conflict (community) | Probe-service results (§9, A3): cron and volume mount, overlap behaviour, restart policy on exit 8, `railway ssh` and TTY, redeploy during a run | Approve the probe service, then the orchestrator service | Cron with restart policy **NEVER** and one replica, only if A3 passes. Otherwise attended runs started by hand (`railway cron run` or dashboard) | **BLOCKED** |
| R6 | Two independent channels; failures reported, never assumed | IMPLEMENTED — NOT EXTERNALLY VALIDATED | Telegram `disable_notification` means sound off, not notification off; Healthchecks `/fail`, cron checks and grace (docs) | The §9 A5 test results, including a real overnight wake test | Approve channel setup and test messages | Telegram (the bot's staging bot or a new one) plus Healthchecks with **email** integration; Railway crash emails as a third, unproven channel | **BLOCKED** |
| R7 | Real API shapes match the code's assumptions | PARTIAL: read-only identity facts VALIDATED 1 Jan 2027 with Claude's account access | Staging project, environment and bot service ids match; no orchestrator service; `createdAt` shape parses | The same reads with the **orchestrator's project token** (`projectToken` identity; whether the variables map contains `RAILWAY_*_ID`; all 3 test keys when cleared); real error shapes | Approve the token (A1) | The dry-run reads with the real token, attended, idle service | **BLOCKED** |
| R8 | Error classification | IMPLEMENTED (CI) | Matches Railway's documented rule: "If you received a 200, the mutation ran" | Real error shapes (R7) | — | Keep | **IMPLEMENTED — NOT EXTERNALLY VALIDATED** |
| R9 | Orchestrator DB access is least-privilege read-only | OPERATOR APPROVAL REQUIRED | Role script and V1–V14 tested on local PG16; the V1–V14 pre-role bug fixed (027a849) | Operator-run V1–V14 on staging (Gate B), then provisioning and a re-run | Approve Gate B (read-only), then provisioning separately | As §3 | **BLOCKED** |
| R13 | Human response policy chosen | OPERATOR APPROVAL REQUIRED | Policy options documented; the operator's provisional preference is B3 | An explicit decision | Approve B3 (interim) now; B1 later, only after a wake test | B3 until A5 passes, including the night test | **BLOCKED** |
| R16 | Mutation safety | IMPLEMENTED — CI validated (9030a20 and later) | 59 tests plus mutation checks | Live behaviour (R1/R7) | — | Keep | **IMPLEMENTED — NOT EXTERNALLY VALIDATED** |

**Gate A result: NOT PASSED.** R1, R3, R5, R6, R7, R9 and R13 are BLOCKED on external tests and
operator decisions. Nothing here is a pass.

## 3. Gate B (read-only database validation): ready to run once approved

* **Defined tests:** V0–V14 in `orchestrator/sql/verify_orchestrator_ro.sql`.
  * V0 (new) says whether the role exists.
  * V1 is the server version.
  * V2–V8 cover role attributes, memberships, table, schema, database and sequence privileges,
    and SECURITY DEFINER functions.
  * V9–V10 cover default privileges and extensions.
  * V11 covers the public schema ACL.
  * V12 covers the database owner and login roles.
  * V13 checks the owners and existence of the 11 tables.
  * V14 checks connection headroom.
* **Prerequisites:**
  * the staging database is identified: Railway project `trading-bot-staging` → service
    `Postgres` (`2a6cb99e-0fdd-44b6-9eaf-13829110e76d`). **Never `adaptable-hope`.**
  * Gate B is approved (§9, A6).
* **Role:** no dedicated role exists yet. Gate B runs **before** provisioning, as the operator's
  existing database user, and is read-only. This is the design:
  * the role is created only in the later R9 provisioning step (A7);
  * after provisioning, V0–V14 are re-run.
* **Operator steps (Claude cannot run them; it has no database credential):**
  1. Railway → confirm the project name reads **trading-bot-staging** → service **Postgres** →
     **Database** → **Data** → **Query**.
  2. Paste the whole of `orchestrator/sql/verify_orchestrator_ro.sql` and run it. It starts with
     `BEGIN TRANSACTION READ ONLY` and ends with `ROLLBACK`, and every statement is a SELECT.
  3. Copy every result grid (V0 to V14) into a text file. Send it to Claude. It contains no
     passwords.
  4. Do **not** run the optional write probe at the bottom of the file.
* **Expected results before provisioning:**
  * V0 = false; V2 and V3 return no rows;
  * V4 lists the tables with NULL privilege columns and `rls_enabled`;
  * V5 = 0; V6 is all NULL; V7 returns no rows;
  * V8 lists any SECURITY DEFINER functions (review each);
  * V9–V14 return data. V13 must list all 11 tables.
* **Failure conditions (stop Gate B):**
  * any V13 table missing;
  * RLS enabled on any of the 11 tables (decision D);
  * an unexpected SECURITY DEFINER function;
  * PUBLIC has CREATE on `public` (decision A; `REVOKE` only in the provisioning step);
  * max_connections headroom below 3;
  * any doubt about which database was queried.

## 4. Schedule and time zones (D7 candidate, checked)

* Railway cron is UTC only and needs at least 5 minutes between runs (DOCUMENTED).
* The candidate expression is `*/30 13-20 * * 1-5`: 16 ticks, 13:00–20:30 UTC, Monday to Friday.
  * Winter (EST): 08:00–15:30 ET. Summer (EDT): 09:00–16:30 ET.
  * It covers the T6 preflight (10:05 ET) and the L24 request expiry (13:45 ET), and the batch
    ends about 15:10 ET in both seasons.
  * DST changes on 14 Mar and 7 Nov 2027 fall on Sundays, so no run spans a change. Tested: 12,
    13 and 15 Mar and 5, 6 and 8 Nov 2027.
  * NYSE holidays are refused by the engine, which still pings liveness.
* **A run is long.** The first tick of a session day (08:00 or 09:00 ET) waits for the slots and
  runs until about 15:10 ET (6–7.5 h). Later ticks should be skipped while it runs. **That skip
  is not guaranteed (finding 2).** If a second run does start in the same container, the flock
  makes it exit 5 with no read and no ping. Other containers are untested (§9, A3).
* **Recommendation:** keep the expression, but only after A3 shows overlapping runs cannot
  corrupt the volume. Until then, run attended (B3): start a run by hand on the test day (§9).

## 5. Handover A–R

### A. Railway service architecture (OPERATOR CONFIGURES, APPROVAL REQUIRED)
* One new service, `staging-orchestrator`, in project **trading-bot-staging**, environment
  `production` (the staging project's only environment).
* Source: repo `vivr-ai/ai-stock-trading-bot`, branch `staging-orchestrator`. Pin an approved
  commit and turn auto-deploy off.
* One replica (volumes forbid more; DOCUMENTED). No public domain, no healthcheck path.
* **Never** reuse the bot's service or its `railway.toml`. Both the bot and production keep their
  own services.

### B. Environment variables (names only; values are entered by the operator in Railway)
| Name | Content | Secret |
|---|---|---|
| `RAILWAY_TOKEN` | Project token scoped to trading-bot-staging / production (A1) | Yes |
| `ORCH_STAGING_PROJECT_ID` | `19062fd5-a8e4-474f-9df7-f5828b6db59b` | No |
| `ORCH_STAGING_ENV_ID` | `9e38c5ee-63e2-4a64-8272-8bc4342219f8` | No |
| `ORCH_BOT_SERVICE_ID` | `7c411650-9c47-46ed-82ff-77255f976b65` | No |
| `ALPACA_API_KEY`, `ALPACA_SECRET_KEY` | Today: the key-header credential. With OAuth (R3), a Bearer token after the code change | Yes |
| `DATABASE_URL_READONLY` | `orchestrator_ro` connection string, after provisioning (A7) | Yes |
| `ORCH_VOLUME_ROOT` | The volume mount path, e.g. `/orch` | No |
| `ORCH_VOLUME_ID` | Printed by `init-volume` | No |
| `ORCH_STATE_DIR` | `<ORCH_VOLUME_ROOT>/state` | No |
| `ORCH_NOTIFY` (`1` to enable), `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `HEALTHCHECK_ORCH_URL` | Notifications (A5); names as read by `__main__.py` | Token and ping URL: yes |
| `ORCH_LIVE` | Leave **unset** until the final go decision; `run` refuses without it (exit 2) | No |

Never copy the bot's variables wholesale. Never put production values here.

### C. Persistent volume (OPERATOR CONFIGURES, APPROVAL REQUIRED)
* One volume attached to the orchestrator service, mounted at `ORCH_VOLUME_ROOT`.
* Initialise it **once**, attended, in a shell inside the running service:
  `python -m orchestrator init-volume --root /orch --confirm-root /orch`. Then set
  `ORCH_VOLUME_ID` to the printed value.
* Check with `python -m orchestrator run --manifest … --dry-run`; its `storage` section must say
  `ok: true`.
* Never delete, replace or hand-edit files on it. A new volume means a new batch id.

### D. Deploy settings (dashboard, because Config as Code is gone)
* Start command:
  `python -m orchestrator run --manifest orchestrator/manifests/<approved>.json --approved-sha256 <hash>`.
  The hash is public data, not a secret.
* No pre-deploy command. Do **not** copy the bot's `apply_schema.py` pre-deploy.
* Restart policy: **Never**. Check that the plan allows it.
* Cron schedule: empty until A3 passes. Then `*/30 13-20 * * 1-5` (UTC).
* Replicas: 1.

### E. Healthchecks (OPERATOR CONFIGURES, APPROVAL REQUIRED)
* One check, `orchestrator-staging`, cron schedule `*/30 13-20 * * 1-5`, time zone **UTC**,
  grace **20 min**.
* Integrations: **email** (required), plus anything else that is independent of Telegram.
* The orchestrator sends success pings (liveness and progress) and `/fail` for CRITICAL. It sends
  no `/start`.
* Expected states:
  * up during a healthy run;
  * down within about 20 min of a missing ping;
  * down immediately on `/fail`;
  * kept down while any CRITICAL is open (no success ping).

### F. Telegram (OPERATOR CONFIGURES, APPROVAL REQUIRED)
* A bot token and chat id (the staging bot's existing chat is acceptable).
* CRITICAL messages are normal, with sound. ACTION_REQUIRED messages use
  `disable_notification` (no sound, still a notification).
* For B1 later: set the phone so this chat can break through Do Not Disturb, and prove it with
  the night test.

### G. Alpaca read-only access (APPROVAL REQUIRED: R3)
1. Alpaca dashboard → OAuth Apps → create a client. Sign the agreement. Whitelist a redirect URI.
   Alpaca's own CLI uses a localhost callback, which suggests localhost works, but this is
   unverified.
2. Authorise once with **no `scope`** and `env=paper`, choosing account **N70Z**. Exchange the code
   on the operator's Mac. Store only the access token in Railway; never the client secret.
3. A small reviewed code change adds Bearer auth to `alpaca_ro.py`. Not made; needs approval.
4. Attended validation with GETs only: account number N70Z; `/v2/orders`; `/v2/positions`;
   `/v2/account/activities/FILL`; the client-order-id lookup.
5. "Trading refused" is **not** tested by placing an order. Only the documented scope rule applies.
6. Expiry and revocation are undocumented. Revoke from the dashboard after the batch, and treat
   any 401 as CRITICAL (the strict reads already do).

### H. Database read-only connection (APPROVAL REQUIRED: A6 then A7)
* After Gate B: apply `sql/proposed_roles.sql`, confirming `VALID UNTIL`.
* Set the password with `\password orchestrator_ro`, typed by the operator. Build
  `DATABASE_URL_READONLY` with the internal hostname. Re-run V0–V14 and expect the post-role
  values.
* The connection is also forced read-only per session, with 15 s statement and 25 s overall
  deadlines (IMPLEMENTED).

### I. Batch manifest and approval
1. Copy `manifests/example_batch.json` to a new file with a **new batch id** and a real expiry.
2. Run `python -m orchestrator validate --manifest <file>` and note the sha256.
3. The reviewer and the operator approve that exact hash. Only then does it go into the start
   command.
4. One manifest per batch. Never edit an approved manifest; a change means a new id and a new
   hash.

### J. Operator recovery
OPERATOR_RECOVERY_GUIDE.md, sections A–L, is authoritative. It covers the three variables,
manual clear, R4, Category B, pause state, exit codes, ack and close, new batch id, the never-do
list and the checklist.

### K. close-batch (APPROVAL REQUIRED to change service settings; unvalidated on Railway)
* **Proposed procedure** (to be proven in A3):
  1. Confirm no run is active (Deployments tab).
  2. Clear the cron schedule.
  3. Change the start command to `sleep 3600` and deploy. The volume is mounted, and `sleep`
     runs nothing.
  4. `railway ssh` into it. Run the `close-batch` command from the guide (section I). Type
     `CONFIRMED NOW` three times within 10 minutes.
  5. Restore the start command, and the cron only if a new approved batch exists. Deploy.
* **Constraint:** the `sleep` deployment must not run the orchestrator. If anything is uncertain,
  leave the batch stopped: alerts repeating is the safe failure mode.

### L. Alert acknowledgement
* `python -m orchestrator ack-alert --manifest … --approved-sha256 … --condition <id> --operator <name> --note <text>`.
* It needs the same shell access as §K.
* It records only; CRITICAL keeps repeating (D4). It is optional.

### M. CRITICAL alert response
* **Under B3** (recommended interim): tests run only on days when the operator is awake for the
  whole window, 08:00/09:00–15:30 ET = about 23:00/00:00–06:30 Brisbane.
* On CRITICAL, follow the guide, sections F then I.
* Never restart the orchestrator to "see what happens".

### N. Restart and redeployment
* A redeploy during a run kills the process. Railway keeps only one deployment mounted, so there
  is a brief gap (DOCUMENTED).
* The next run halts at R4 if an activation had no outcome. That is fail-closed.
* **Rule:** never deploy the orchestrator or the bot during a run. Deploy outside 13:00–21:00
  UTC on weekdays.

### O. Exit codes
* 0 ok/idle/complete/closed · 1 dry run not OK or unexpected error · 2 start-up configuration
  refused · 3 command refused · 4 R4 · 5 lock held · 6 run state unreadable · 7 storage ·
  8 stopped and not closed. 9 is not used.
* Railway shows non-zero exits as CRASHED (DOCUMENTED for `railway cron list`).
* With restart policy **Never**, nothing is re-run automatically. **Whether cron honours that is
  unverified (A3).**

### P. Daily and weekly checks
* **Daily**, on a test day, before the window:
  * Healthchecks shows up;
  * the last run exited 0;
  * the bot is paused, flat and cleared;
  * no open CRITICAL.
* **After the window:**
  * broker 0/0;
  * the three variables cleared;
  * the run state has an outcome for each activated scenario.
* **Weekly:**
  * the token and the OAuth app are still needed (revoke when idle);
  * `VALID UNTIL` is not near;
  * volume usage is small;
  * re-audit R2 on any credential change.

### Q. Incident escalation
1. **Outside this project, for the operator to decide:** check the **bot services' saved
   settings** (staging and production) before their next deploy, now that `railway.toml` is no
   longer read. The root toml set restart On Failure with max 10 retries. Claude changed nothing
   and did not read production.
2. Any Category B: guide section F. If a position is unprotected, the operator acts in Alpaca
   paper only.
3. Both channels failing, or Healthchecks down with no Telegram: treat as Category B until
   checked.
4. Record each incident: timeline, broker evidence, what changed and who changed it.

### R. Safe shutdown
1. Clear the orchestrator's cron schedule. If a run is active and no test is armed, remove that
   deployment. **If a test is armed, let the run finish** (guide, section F).
2. Confirm broker 0/0 and the three variables cleared (guide, section C).
3. `close-batch` if the batch is stopped (§K).
4. Revoke the project token and the OAuth grant. Set `VALID UNTIL` in the past, or drop the role,
   in the provisioning follow-up.
5. Leave the volume in place for evidence; delete it only after the reviewer archives the run
   state.

## 6. Settings summary

| Setting | IMPLEMENTED | VALIDATED | OPERATOR CONFIGURES | APPROVAL REQUIRED |
|---|---|---|---|---|
| Staging ids and production guard | Yes | Yes (ids, 1 Jan 2027, read-only) | Enter as variables | With A4 |
| Volume guard, lock, journal | Yes | No | Volume and init | A4 |
| Cron schedule | Arithmetic tested | No | Dashboard | A3 then A4 |
| Restart policy Never | — | No | Dashboard | A4 |
| Healthchecks and Telegram | Yes (fakes) | No | Check and chat | A5 |
| Alpaca read-only | Key headers only | No | OAuth app | A8 (plus code change) |
| DB role | Script and tests | No | Password | A6, A7 |
| close-batch route | Yes (TTY) | No | `sleep` procedure | A3, A4 |

## 7. External test plans (run only after the matching §9 approval)

### A3. R5 platform probe (a throwaway service, not the orchestrator)
* **Setup:** service `cron-probe` in trading-bot-staging, with a 1 GB volume at `/probe`, restart
  policy Never, no variables other than `PROBE=1`. Its start command is a tiny script (reviewed
  before use). The script writes a timestamp line to `/probe/log`, holds a `flock` on
  `/probe/lock` for a configurable time, and exits with a configurable code. No bot access, no
  Alpaca, no database.
* **Tests (operator and Claude together, outside 13:00–21:00 UTC):**

| # | Test | Pass | Fail → consequence |
|---|---|---|---|
| 1 | Cron every 5 min, run length 12 min | The cron list shows `SKIPPED` ("previous run still running") and only one writer at a time in `/probe/log` | Two overlapping runs → cron is unsafe. Use attended manual runs (B3), or build an always-on scheduler (a new design) |
| 2 | The volume is mounted in every cron run | Each run appends to the same file | Not mounted → cron cannot be used with the volume |
| 3 | A run exits 8 with restart policy Never | One run, status CRASHED, no restart | Restarted → repeated alerts. Cap them or use manual runs |
| 4 | `railway ssh` into the `sleep 3600` variant and run `python -c 'import sys;print(sys.stdin.isatty())'` | Prints `True`, and `/probe` is visible | False or no shell → close-batch cannot run. Needs a new design decision |
| 5 | Redeploy during a run | The old run stops before the new one mounts; the log shows no interleaving | Interleaving → never redeploy during runs (already a rule), plus escalate |
| 6 | `railway cron run` during an active run | Skipped, or lock held (exit 5) | A concurrent writer → manual runs only with a check first |

* **Cleanup:** delete the service and its volume. Check the canvas shows neither.

### A5. R6 notification test (attended; then one night test for B1)
| # | Test | Pass | Fail |
|---|---|---|---|
| 1 | Telegram CRITICAL test message (a test manifest with a fake condition, via the orchestrator's notifier in a dry harness) | Arrives with sound; text has no token | Missing → channel unusable |
| 2 | Telegram ACTION_REQUIRED (silent) | Arrives with no sound | Sound → accept as louder, or fix |
| 3 | Healthchecks success ping, then no ping for 20 min | Up, then down, and an email arrives | No email → fix the integration |
| 4 | Healthchecks `/fail` | Down immediately and an email | — |
| 5 | Telegram disabled (bad chat id) and a CRITICAL | Journal shows telegram failed, healthchecks accepted; email arrives | Both missing → stop |
| 6 | Both disabled | Exit banner "NO NOTIFICATION WAS DELIVERED"; journal shows failed and failed; later runs retry | Silent → defect |
| 7 (B1 only) | One CRITICAL at about 02:00 Brisbane on an agreed night | The operator is woken and responds within the agreed time | Not woken → B1 not available; stay on B3 |

A provider's acceptance is not proof that a person saw the alert. Only step 7 tests waking.

### A2. R1 permission probe
As RISK_REGISTER.md R1 ("Safest eventual probe"):
* target the orchestrator's own idle service, with one `variableCollectionUpsert` of
  `ORCH_PERMISSION_PROBE` and `skipDeploys: true`;
* never retried;
* read-back, plus 10 minutes with no deployment;
* the bot's deployment id and lease epoch unchanged;
* cleanup: the operator deletes the variable in the dashboard, and Claude re-reads to confirm it
  is absent.

It needs a one-off probe script (a reviewed change, not made).

## 8. Readiness statements
* **Ready to deploy?** No. R5 (A3), the token (A1) and the approvals below come first.
* **Ready for unattended staging operation?** No. R6, R13 (B1 needs a night test), R1, R3 and R9
  are all unresolved.
* **Safe to proceed to a future production-readiness review?** Not yet. That review would need
  at least one completed staging batch with evidence, which cannot happen before Gate B and the
  items above.

## 9. Consolidated approvals (nothing below has been done)
| # | Action | Resource | Config change / message / deploy | If declined |
|---|---|---|---|---|
| A9 | Decide R13: **B3 attended-only** as the interim policy | Policy | None | R13 stays open; no runs of any kind |
| A6 | Gate B: operator runs `verify_orchestrator_ro.sql` (read-only) on staging Postgres and shares the output | Staging Postgres | None (read-only transaction, rolled back) | R9 cannot progress |
| A3 | Create the throwaway `cron-probe` service and volume, run the §7 A3 tests, then delete them | trading-bot-staging (new service only) | Creates and deploys the probe; no bot impact | The cron model stays unproven; only manual attended runs remain possible |
| A1 | Create a project token for trading-bot-staging / production and store it only as the orchestrator's `RAILWAY_TOKEN` | Staging | New credential; no deploy | R1/R7 cannot be tested |
| A4 | Create the `staging-orchestrator` service, idle (`ORCH_LIVE` unset, no cron, restart Never), attach the volume, run `init-volume` via the §K `sleep` variant, run the dry run | Staging (new service only) | Creates, deploys, no bot change | Nothing can be validated with the real token |
| A5 | Configure Healthchecks (email) and Telegram for the orchestrator; run §7 A5 tests 1–6 (and 7 later, for B1) | Healthchecks, Telegram | Sends test messages and pings | R6 stays blocked; no unattended use ever |
| A8 | R3: create the Alpaca OAuth app, authorise N70Z read-only, and approve the small Bearer-auth code change (reviewed, tested, CI) | Alpaca paper N70Z; repo | New credential plus a code change | The orchestrator has no approved broker credential (the N70Z key fallback stays unapproved) |
| A7 | R9 provisioning: apply `proposed_roles.sql` (after the A6 review), operator sets the password, re-run V0–V14 | Staging Postgres | Creates a role (grants SELECT on 11 tables) | No least-privilege DB credential; Gate B cannot complete |
| A2 | R1 probe on the orchestrator's own service (after A1 and A4; needs a reviewed probe script) | Orchestrator service variables | One variable write; may deploy the idle orchestrator only | R1 stays open; tests must be armed by a human (option E) |

Rollback for each: delete the created service, volume, token, check, OAuth grant or role. No
bot or production resource is touched by any item.

## 10. Phase 5 continuation runbook (once the access items are done)

Variables already staged on `staging-orchestrator` (values never seen by Claude): staging ids,
`ORCH_VOLUME_ROOT=/orch`, `ORCH_STATE_DIR=/orch/state`, `TELEGRAM_*` (references to the staging
bot's variables), `ORCH_RO_PASSWORD` (Railway-generated), `DATABASE_URL_READONLY` (references).

1. **Commit the staged service** (dashboard "Deploy" / accept-deploy). The first run executes
   `init-volume` only and exits; read `ORCH_VOLUME_ID` from its log and set it.
2. **Push 2ab8dc0 and the docs commit;** repin the service to that commit.
3. **Storage check:** start command `run --dry-run`; `storage.ok` must be true; redeploy once and
   confirm the same volume id (persistence).
4. **Gate B:** a temporary service `gate-b-runner` from the same commit with
   `ADMIN_DATABASE_URL=${{Postgres.DATABASE_URL}}`, `ORCH_RO_PASSWORD=${{staging-orchestrator.ORCH_RO_PASSWORD}}`,
   `ORCH_RO_URL=${{staging-orchestrator.DATABASE_URL_READONLY}}`, restart Never; run
   `python -m orchestrator.gate_b pre`, then `provision` only if `pre` is ok, then `post`;
   delete the service and confirm removal.
5. **R7/R1:** with `RAILWAY_TOKEN` set, start command `python -m orchestrator.ops_checks identity`,
   then `... permission-probe --orch-service-id d9bc4bb3-37bd-4958-8a58-d0b4285d9a33 --confirm-probe`
   once; then delete `ORCH_PERMISSION_PROBE` and re-read.
6. **R6:** `ORCH_NOTIFY=1`, `HEALTHCHECK_ORCH_URL` set; `ops_checks notify-test` for
   `critical`, `silent`, `ping`, `fail`; then confirm Healthchecks goes down after the grace.
7. **R3:** `ALPACA_OAUTH_TOKEN` set (read-only grant); dry run reads N70Z identity, positions,
   orders, activities.
8. **Only if every step passed:** create the manifest (new batch id, exact T6/L24 parameters),
   approve its hash, set the start command, set `ORCH_LIVE=1`, set the cron `*/30 13-20 * * 1-5`.
