# Gate A operational decision brief: R5, R13, R6 (31 Dec 2026, Phase 3B4)

**GATE A: NOT PASSED. GATE B: NOT STARTED.** This brief supports GATE_A_DECISION_REGISTER.md and
does not replace it. **No decision is made here.**

Baseline: `staging-orchestrator` @ `9030a20`.

> **Status update (Phase 4, 1 Jan 2027):** the gaps this brief identified were addressed by the
> remediation plan (rev. 4) and implemented in Phase 3C (decisions D1–D8), Phase 3D and Phase 4.
> Kept as a historical decision record. Current status: RISK_REGISTER.md (Phase 4 section) and
> OPERATIONAL_HANDOVER.md. R5, R6 and R13 remain open.

Every statement is labelled:
* **[V]** verified fact: code read or a test passing locally and/or in CI;
* **[C]** code-level finding, from reading the code (not exercised externally);
* **[P]** platform assumption, not validated;
* **[R]** recommendation;
* **[D]** operator decision.

## 1. Executive summary
* **[C] The current code fits a scheduled (cron) model best.**
  * Each invocation is one session-day run: it sleeps until each slot, runs up to two
    scenarios and exits. Lifetime is about 6 h.
  * There is no multi-day scheduler, so an always-on service would need new code.
* **[C] Four gaps matter for unattended operation** (none is a mutation-safety issue):
  1. **No check that the state folder is on the persistent volume.** If the volume were not
     mounted, the orchestrator would quietly start a blank run state.
  2. **Non-urgent alerts raised overnight are lost.** ACTION_REQUIRED alerts outside 07:00–21:00
     Brisbane are queued in memory only and never flushed. The whole run window is
     00:20–06:10 Brisbane.
  3. **Silent repeats:** after an ordinary (non-R4) stop, later invocations exit quietly. There
     is no alert and no heartbeat.
  4. **No mid-run heartbeat:** Healthchecks receives only a start and an end ping. A crash
     mid-run is noticed only when a long grace period expires.
* **[C] Wake-capable alerting is not provided by the code itself.** Telegram is an ordinary push
  notification. Whether the Healthchecks route can wake the operator depends on configuration
  not yet chosen or tested.
* **[R]** Cron, plus the four gaps fixed, plus a tested wake-capable route (B1). Until B1 is
  implemented and tested end to end, **B3 (attended-only)**.

## 2. Current architecture and verified facts

**A. Invocation [V]:**
* The command is `python -m orchestrator run --manifest FILE --approved-sha256 HEX`.
* It refuses unless:
  * `ORCH_LIVE=1`;
  * all 8 required variables are set;
  * the project id is staging.
* `run_locked` then runs, in order: lock → run state → adapters → `run_today()`, then exits.
* Exit codes:
  * 0: ok, idle or complete;
  * 3: refused;
  * 4: R4 recovery halt;
  * 5: lock held;
  * 6: run state unreadable or lock error.

**B. Scheduler [V]:**
* None beyond in-run waits: `_wait_until` sleeps until the preflight (slot − 10 min) and the slot.
* `run_today` handles **one** NYSE day, then returns.

**C. Always-on without new code [C]: no.** After `run_today` returns, the process exits.
* On non-session days it returns immediately.
* A restart policy would therefore cause either a tight restart loop (if it restarts on exit 0)
  or a stopped service (if it does not).
* Exit 4 would restart into the same R4 halt and re-alert on every restart.

**D. Storage [V]:** everything is under `ORCH_STATE_DIR`:
* `orchestrator.lock` (flock);
* `<batch_id>.jsonl` (append-only; fsync on every event; torn-tail detection);
* `evidence/`.

The code assumes `ORCH_STATE_DIR` is on a persistent volume. **[C]** It does not check this:
`run_locked` calls `os.makedirs(state_dir, exist_ok=True)`.

**E. Behaviour in each situation:**

| Situation | What happens | Basis |
|---|---|---|
| Process exits unexpectedly | Kernel releases the flock. Run state is intact up to the last fsync'd event; a torn last line is detected | [V] lock and runstate tests (real flock, local disk) |
| Process restarts after activation | R4 halts CRITICAL before any adapter call; alert attempted; exit 4; nothing resumed | [V] test_recovery_gate, test_r16 |
| Deployment replaced mid-run | Container stopped, which counts as a crash; the next invocation hits R4. **Nothing alerts in between** except a Healthchecks dead-man, if configured | [C], [P] (stop signal and timing) |
| Volume unavailable / not mounted | The folder is created on ephemeral disk with an empty history. R4 cannot see a past activation; a past `batch_stopped` is lost. Residual guards: preflight refuses armed controls; single-use request ids | **[C] gap** |
| Two invocations overlap (same container) | The second gets `LockHeld`, exit 5, having read no state and sent nothing | [V] test_lock (45 concurrency runs) |
| Lock held, different containers | Not covered by flock; relies on Railway's documented no-replicas / single-mount rule | [P] |
| Critical halt | `batch_stopped` (durable) plus CRITICAL to Telegram and Healthchecks `/fail` | [V] |
| Next run after an R4 halt | Re-alerts CRITICAL on **every** invocation | [V] |
| Next run after an ordinary stop | Returns "batch stopped earlier", exit 0, **no alert and no Healthchecks ping** | **[C] gap** |

**F. Application vs platform:**
* **Application [V]:**
  * the lock (same container);
  * R4;
  * R16;
  * the start-gate deadlines;
  * run-state durability on a working filesystem;
  * the staging-only guard;
  * the read-only adapters;
  * notification attempts.
* **Platform [P]:**
  * a single active deployment per volume;
  * no replicas with volumes;
  * cron skipping overlapping runs;
  * cron timing accuracy;
  * long cron runtimes being allowed;
  * volumes on cron services;
  * restart-policy semantics;
  * flock working on Railway volumes;
  * Railway failure notifications.

**G. Tested only locally with fakes:**
* the Railway, Alpaca, DB and Notifier HTTP adapters;
* the whole engine timeline (World fake);
* flock and fsync on the local Linux filesystem;
* the DB role on a throwaway local PostgreSQL 16.

**None has been exercised on Railway.**

## 3. R5: cron versus always-on

| Aspect | Option A: Railway cron | Option B: always-on service |
|---|---|---|
| Fit with current code [C] | Direct: one invocation per session day; the run sleeps internally until its slots | Needs a new scheduler loop: sleep to the next session, call `run_today`, repeat |
| Lock per run [V] | Acquired at start, released at exit (or by the kernel on crash) | Held for the life of each `run_today` call |
| State between runs | On the volume [V], **if** the volume is attached to the cron service [P] | On the volume [P, the documented norm] |
| Run longer than the interval | Railway skips a run while the previous one is running [P, documented] | Not applicable |
| Crash mid-run | Detected at the next tick (R4) | Restart policy restarts; R4 halts; [P] the policy may loop |
| Re-alert after a halt | R4: each tick re-alerts (natural escalation, bounded by the schedule). Ordinary stop: silent [C gap] | R4: each restart re-alerts (could loop quickly) |
| Idle outside windows | Nothing runs | The process must sleep safely for days (new code) |
| Implementation needed | The §2 gaps only | A scheduler, plus restart-loop protection, plus the §2 gaps |
| Main risk | The cron service type may not support volumes or 6-hour runs [P] | New, untested scheduling code in the safety path |

**[C] Timing constraints for cron:**
* The run must already be up before the preflight. The start gate refuses a preflight more than
  60 s after slot − 10 min, i.e. after 10:06 ET.
* Railway cron uses UTC, and ET changes on **14 Mar 2027** (DST).
* **[R]** A tick at about 13:20 UTC is 08:20 ET in winter and 09:20 ET in summer. That is safe in
  both seasons, provided Railway allows a run of about 7 hours [P].

**[R] Shorter crash detection:** add further ticks during the session window, e.g. every 30 min
from 13:20 to 20:30 UTC on weekdays.
* While the main run is alive, these ticks are skipped (Railway) [P], or exit 5 with no effect
  (lock) [V].
* After a crash, the next tick hits R4 and alerts within about 30 min. Repeats are bounded to the
  window.
* A tick after a pre-activation crash re-enters the start gate. A missed deadline is then
  durably deferred [V, test_l24_deadline].

**Supported by code now [V]:**
* one-shot invocation;
* the lock;
* durable state;
* R4 on every start;
* overlap refusal;
* deadline enforcement.

**Needs implementation [C], later and separately approved:**
1. A volume sentinel: refuse to run unless a provisioning-time marker file exists in
   `ORCH_STATE_DIR`. Do not create the folder.
2. Ping Healthchecks on **every** invocation, including ineligible days and "batch stopped
   earlier".
3. Progress pings during long waits and monitoring.
4. Persist undelivered ACTION_REQUIRED alerts and flush them at the next waking-hours
   invocation, or send them at once (see R6).
5. Re-alert on later invocations after a stopped batch, not only after R4.
6. A durable record of what each alert's delivery attempt returned.
7. For B only: a scheduler loop and restart-loop protection.

**Needs Railway validation [P]** (read-only docs or Gate B; nothing is assumed):
* volumes on cron services;
* the maximum cron run duration;
* skip-while-running semantics;
* what happens to a running cron job on redeploy;
* cron start-time accuracy;
* restart policy for cron and service types;
* flock and fsync on the volume;
* whether Railway notifies on a non-zero cron exit.

**[R] Safest architecture:**
* one cron service, one attached volume, no replicas;
* a daily first tick at about 13:20 UTC on weekdays, plus 30-minute ticks within the window;
* never a second runner or manual parallel run.

**Conditions before R5 can be approved:**
1. Railway confirms (docs or a read-only check) volumes on cron services and runs of about
   7 hours.
2. Skip-while-running is confirmed.
3. Redeploy-during-run behaviour is understood.
4. Gap fixes 1–3 and 5 are implemented, reviewed and CI-green.
5. The tick schedule is agreed, including the DST behaviour.
6. A written rule: no manual runs while a scheduled run may be alive.

## 4. R13: human response policy
The categories are preserved as proposed.
* **Category A:** flat or protected, shown by a fresh broker read in the alert. Review before
  the next preflight or within about 18 h.
* **Category B:** unknown or unprotected. Respond when seen.
* **[V] Every R4 halt is Category B:** the alert says "broker: not checked".

**[C] What "unknown" really means here:**
* The bot keeps managing its own exits (GTC stop and take-profit) whether or not the orchestrator
  is alive.
* The real dangers are rare:
  * a position without a working stop;
  * a stalled exit;
  * a duplicate sell or short;
  * test controls left armed (an expired request should be refused by the bot).
* Exposure is 1 share, at most $100, paper money. The point is the *procedure*, not the dollars.

**Normal notification vs wake-capable alert [C/P]:**
* A Telegram push is silent under phone Do-Not-Disturb or Focus, does not repeat, and has no
  acknowledgement.
* A wake-capable alert must:
  * get past night-time silencing;
  * repeat until acknowledged (or ring);
  * be proven by a night-time test.
* Which Healthchecks integrations can do this, and on which plan, is **unverified** [P].

| Option | Unknown position at 02:00 Brisbane | Primary channel down | Both channels down | Fits cron? |
|---|---|---|---|---|
| B1 wake-capable | The operator is woken and checks Alpaca within minutes | The second channel still wakes the operator (if independent) | No alert. Only the next morning's review, or the Healthchecks dead-man if its own route works | Yes (ticks give repeat alerts on R4) |
| B2 accept delay | Waits until the operator wakes (hours) | The same, later | The same | Yes |
| B3 attended-only | The operator is awake and watching | The operator sees the logs and dashboard | The same | Yes (the run is started only when attended) |

**[R]** Matching the operator's stated preference:
* B1 only after it is implemented **and** tested end to end at night;
* B3 meanwhile, and as the fallback if B1 cannot be made reliable;
* B2 not recommended as the Category B default.

**[D]** Not selected.

## 5. R6: notification architecture (findings)

**A. What triggers a notification [V]:**

| Event | Notification |
|---|---|
| R4 recovery halt | CRITICAL to both channels |
| Run state unreadable (`fatal_notify`) | CRITICAL to both |
| Any `StopBatch` (`_stop`) | Its severity via `report()`. CRITICAL adds Healthchecks `/fail` |
| Non-PASS outcome (INCONCLUSIVE or FAIL) | Via `_stop`: CRITICAL when activation is unverified or C-GAP/C-ONESELL/C-FLAT failed; otherwise ACTION_REQUIRED |
| PASS | None |
| Each eligible run | Healthchecks `/start`; a plain ping only at the normal end |

**B. Distinct handling [V/C]:**
* CRITICAL and ACTION_REQUIRED are distinct.
* INCONCLUSIVE is carried inside the message text, not as its own level.
* The R4 halt is distinct: its own message, exit 4, and the stderr banner.

**C. Independence [C]:**
* Telegram and Healthchecks are separate services.
* But both alerts are sent **by the same process over the same network**. They are not
  independent of an orchestrator crash or a network fault.
* The only process-independent path is Healthchecks' dead-man (absence of pings). It is
  independent of Telegram only if its route is not Telegram.

**D. Healthchecks role [V]:** both:
* dead-man (`/start` and the final ping);
* alert channel (`/fail`; also the fallback when Telegram fails).

**E. Delivery in each failure:**

| Failure | Result |
|---|---|
| Orchestrator crashes | No message from the process. Only the Healthchecks dead-man (after grace, which must currently exceed about 6 h, gap 3), or the R4 alert at the next tick |
| Database unreachable | The stop alert is still sent (notifications do not use the DB) [V] |
| Telegram down | Healthchecks `/fail` fallback [V] |
| Healthchecks down | Telegram still sent [V] |
| Both down | Nothing delivered. R4 records `delivered={false,false}` and prints the banner. `_stop` does **not** record the result durably [C gap] |

**F. Retries [V]:**
* One attempt per channel, with an 8 s timeout; no retry. So there are no duplicate Telegram
  messages.
* A CRITICAL from `_stop` sends Healthchecks `/fail` 2–3 times. That is harmless if Healthchecks
  alerts once per state change [P].

**G. Re-alert after a restart:**
* R4 halt: yes, on every invocation [V].
* Ordinary stop: no [C gap].

**H. Acknowledgement:**
* Attempted only. HTTP 200 means the service accepted it, not that a human saw it [V].
* There is no acknowledgement loop.

**I. Wake-capable support [C]:**
* Not built in. It is possible only through the Healthchecks route chosen.
* Telegram alone is not wake-capable.

**[R] Recommended architecture** (to be configured and tested later, separately approved):
1. **Channel 1, Telegram:** full message text for every CRITICAL and ACTION_REQUIRED alert.
2. **Channel 2, Healthchecks:** one check for the orchestrator:
   * schedule matched to the cron ticks;
   * short grace once progress pings exist;
   * a **non-Telegram, wake-capable route**, plus email as a record.
   It provides both `/fail` and the dead-man.
3. **Code changes:**
   * every invocation pings;
   * progress pings;
   * persisted or immediate ACTION_REQUIRED;
   * re-alert on stopped batches;
   * durable delivery results;
   * an optional cap on repeated R4 alerts (only if B1's repeats prove too noisy).
4. **Railway notifications:** supplementary only, until verified.
5. **Never claim delivery:** messages and reports must say "attempted / delivered: false" when
   both channels fail. Already true for R4; to be extended to `_stop`.

**To configure and test later:**
* the Telegram bot and chat;
* the Healthchecks check (schedule, grace, route);
* a night-time end-to-end test of each channel and of the dead-man;
* a test with each channel deliberately disabled.

## 6. Recovery-instructions prerequisite
* **Exact variables** (from `railway_api.py`):

  | Variable | Cleared value | Armed value |
  |---|---|---|
  | `STAGING_TEST_ENTRIES_ENABLED` | `"false"` | `"true"` |
  | `STAGING_TEST_ENTRY_REQUEST` | `""` | `id:SYM:min[:direct]:until=…` |
  | `STAGING_FAULTS` | `""` | Fault spec when used |

* **Instructions found:** `claude/t1-operator-recovery-instructions-2026-11-27.md` (project doc).
  The engine's CRITICAL messages point to it by name.

**Findings:**

| Check | Result |
|---|---|
| All three variables covered? | **No.** Section 3 is "Clear the two variables": ENABLED to `false`, REQUEST emptied. `STAGING_FAULTS` is missing. Later T2 backstops cleared all three; the instructions were never updated |
| Clear and armed states correct? | Correct for the two covered: `false` / empty |
| Consistent with R16? | Partly. Its step 5 (one deployment) matches the need for a new deployment, and section 5 (do nothing while an exit is unresolved) matches policy. But it does **not** say that a manual clear means the orchestrator will find "already CLEARED by someone else": CRITICAL, no `cleanup_verified`, batch ended. A new batch id and approval are needed to continue |
| Outdated content | Written for T1: request `t05`, "test_closed for t05", backstop tasks that are not part of the orchestrator design, "Tell Claude". It has no section for an R4 halt (Category B checks), for the pause state, or for how a halted batch is closed |

The instructions are **not modified** in this phase.

## 7. Integrated recommendation
1. **Model for the response policy [R]:** cron with in-window ticks. It gives automatic,
   bounded re-alerting after a crash or R4, and runs nothing outside windows.
2. **Genuinely unattended today? [C]:** no. It needs:
   * the §3 gap fixes;
   * configured and tested channels;
   * the R5 platform checks;
   * the updated recovery instructions.
3. **Minimum before unattended tests [R]:**
   * two channels, at least one wake-capable;
   * a dead-man with a short grace and pings on every invocation;
   * a night-time end-to-end test of both channels and of the dead-man;
   * delivery results recorded.
4. **Halt with a possible unknown position:**
   * the orchestrator changes nothing; the bot keeps managing exits; controls may stay armed but
     expired;
   * the operator must check Alpaca (Category B);
   * under B1 that happens within minutes; under B3 the operator is already present.
5. **Residual risk even with both channels [C/P]:**
   * a shared failure (orchestrator, network or phone off);
   * the human not responding;
   * a crash between ticks (up to about 30 min undetected);
   * the bot's own protection failing while unobserved;
   * platform behaviour not yet validated.
6. **Tests before unattended operation:**
   * the R5 platform validations;
   * a full attended rehearsal on Railway (B3);
   * forced-failure drills: kill mid-run (R4 at the next tick), each channel disabled, both
     disabled (no false "delivered");
   * a volume-missing refusal;
   * a night-time wake test.

## 8. Outstanding external validation [P]
* **Railway:**
  * cron with a volume;
  * cron maximum runtime;
  * skip-while-running;
  * redeploy during a run;
  * cron start accuracy;
  * restart policies;
  * flock and fsync on the volume;
  * notification on non-zero exit;
  * plus R1 and R7 (API permission and shapes).
* **Healthchecks:**
  * start/grace semantics;
  * alert-once-per-state-change;
  * which integrations are wake-capable, and on which plan.
* **Telegram:** delivery behaviour under the operator's night-time phone settings.

## 9. Exact operator decisions required [D]
1. **R5:** cron or always-on. Also the tick schedule, if cron.
2. **R5:** approve the gap-fix implementation phase (items 1–6 in §3) as a separate later phase.
3. **R13:** B1, B2 or B3. If B1, which wake-capable route to evaluate.
4. **R13:** whether a Category B event at night must wake you, or may wait (that is B1 versus B2).
5. **R6:** channel set and routes: Telegram plus Healthchecks with a non-Telegram wake-capable
   route?
6. **R6:** approve a later configuration-and-test phase. No services are configured now.
7. **Recovery instructions:** approve rewriting them for the orchestrator: all three variables,
   R4 handling, batch closure.

## 10. Conditions before unattended testing
1. All R5 conditions (§3) met and R5 approved.
2. R13 decided. If B1: the route implemented and night-tested.
3. R6 channels configured. Both channels and the dead-man tested, including each one failing.
4. Gap fixes merged and CI-green:
   * volume sentinel;
   * ping on every invocation;
   * progress pings;
   * ACTION_REQUIRED delivery;
   * re-alert on stopped batches;
   * durable delivery results.
5. Recovery instructions rewritten and accepted.
6. At least one attended rehearsal on Railway passed.
7. Gate A passed, and the Gate B read-only validation passed.
