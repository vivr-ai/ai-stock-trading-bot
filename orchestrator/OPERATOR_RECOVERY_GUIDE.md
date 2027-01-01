# Operator recovery guide (staging orchestrator)

**Status:** Stage 6 of the operational safety remediation plan (rev. 4). It replaces
`claude/t1-operator-recovery-instructions-2026-11-27.md` for the orchestrator. That older guide is
kept for history; it covers only two of the three test variables.

**Scope:** the **staging** project only. Railway project **trading-bot-staging** (id `19062fd5…`),
service **ai-stock-trading-bot**. The Alpaca **paper** account ends in **N70Z**.
**Never change anything in the production project `adaptable-hope`.**

Every alert names this guide. Each section below starts with what you will see, then what to do.

---

## A. The three test variables

The orchestrator arms a test by setting three variables on the staging bot service. It disarms
the test by clearing all three.

| Variable | Cleared (safe) | Armed (a test is allowed) |
|---|---|---|
| `STAGING_TEST_ENTRIES_ENABLED` | `false` | `true` |
| `STAGING_TEST_ENTRY_REQUEST` | empty | `id:SYM:minutes[:direct]:until=…` |
| `STAGING_FAULTS` | empty | a fault description, when the test uses one |

## B. Always check all three

* "Cleared" means **all three** are in the cleared state at the same time. If any one is armed,
  treat the controls as **armed**.
* The running bot only sees a change after a **new deployment** that was created after the change.
  A cleared variable on an old deployment can still be armed inside the running bot.
* To read them: Railway → **trading-bot-staging** → **ai-stock-trading-bot** → **Variables**.
  Do not open, copy or change any other variable; many are secrets.

## C. Clearing the variables by hand

Only when the broker is **flat** (0 positions and 0 open orders on *N70Z) and no exit is in
progress (see F):

1. In the Variables tab, set `STAGING_TEST_ENTRIES_ENABLED` to `false`.
2. Delete the value of `STAGING_TEST_ENTRY_REQUEST` (leave it empty).
3. Delete the value of `STAGING_FAULTS` (leave it empty).
4. If Railway shows **Deploy / Apply changes**, click it **once**. Wait for the new deployment.
5. In the **new** deployment's logs, search `STAGING TEST ENTRIES`: there must be **no results**.

## D. What a manual clear means to the orchestrator

* The orchestrator only counts a cleanup that it performed and verified itself.
* If it later finds the variables "already CLEARED by someone else", it sends a **CRITICAL**
  alert, records **no** `cleanup_verified`, and stops the batch. This is expected after a manual
  clear. It is not a fault in your clear.
* That batch cannot continue. To test again you need a **new batch id** and a new approval (J).

## E. R4: "ORCHESTRATOR RECOVERY HALT" (exit code 4)

**You see:** a CRITICAL alert saying an activated scenario has no recorded result, or the
run-state file ends with a torn record. Test controls **may still be armed**.

**What the orchestrator does:** it records a `recovery_halt` event in its run state and the alert
in its notification journal. Nothing else: it makes no broker, Railway or database call, writes
no variable, marks no outcome, and repeats the CRITICAL alert on every run until the batch is
closed (I).

**What you do:**
1. Treat it as Category B (F): broker first, then the three variables.
2. When everything is safe, close the batch with `close-batch` (I), acknowledging the incomplete
   scenario(s) the alert names with `--acknowledge-incomplete-activation`.

## F. Category B: first steps

**Category B** means the orchestrator could **not** show, from a fresh and complete broker read,
that the account was flat (0 positions, 0 open orders). Every Category B alert is **CRITICAL**,
sent with sound and as a Healthchecks failure, and repeated on every run until the batch is closed.

1. **Look only, first.** In the Alpaca paper dashboard (account ending N70Z), note the positions
   and the open orders. Change nothing yet.
2. **A position with a working stop-loss (protected):** let the bot manage it. Do **not** cancel
   orders, close the position, restart or redeploy the bot, or clear the variables while an exit is
   in progress. Any of these can remove the protection or interrupt an exit.
3. **A position without a working stop-loss (unprotected):** this is the only case for manual
   broker action. Close it in the Alpaca paper dashboard, then re-check positions and orders.
4. **Only when flat:** clear all three variables (C).
5. Record what you saw and when; you will attest to it in `close-batch` (I).

**Category A** (ACTION_REQUIRED, silent) means the orchestrator read the broker flat moments
before it stopped. It is reminded once per trading day, silently. Still review it and close the
batch with `close-batch`.

## G. The bot's pause state

* During a batch the staging bot is **paused** for strategy entries (`bot_control` row id 1,
  `is_paused = true`). The orchestrator requires the pause; test entries still work while paused.
* The pause is set and restored by the operator in Railway → **trading-bot-staging** →
  **Postgres** → Data / Query (never the dashboard, which writes production):
  * read: `SELECT id, is_paused, reason, updated_at, updated_by FROM bot_control;`
  * restore after a **clean** finish:
    `UPDATE bot_control SET is_paused = <original>, reason = <original or NULL>, updated_at = now(), updated_by = 'operator' WHERE id = 1;`
    It must report one row; then read back.
* **If a test failed or left a position, leave the pause ON** until recovery is complete.

## H. Exit codes and what is still unresolved

| Code | Meaning | Unresolved? |
|---|---|---|
| 0 | Normal, idle, batch complete, or a validly **closed** batch | No |
| 1 | `--dry-run` found a problem (dry run only), or an unexpected program error | Read the output |
| 2 | The run refused to start: configuration (`ORCH_LIVE`, missing variables, not the staging project, no `--approved-sha256`); nothing read | Fix the configuration |
| 3 | A command refused (`init-volume`, `close-batch`, `ack-alert`, manifest check); nothing written | Fix the input |
| 4 | R4 recovery halt (E) | **Yes**: CRITICAL repeats |
| 5 | Another orchestrator process holds the lock; this run did nothing | Usually no |
| 6 | Run state unreadable; CRITICAL | **Yes** |
| 7 | Storage check failed; nothing read, written or called; CRITICAL | **Yes** |
| 8 | Batch **stopped and not closed** | **Yes**, until `close-batch` |

Exit code 9 is **not used**. A closed batch exits 0 (decision D6).

**Exit 6 (run state unreadable):** the CRITICAL alert repeats on every run while the file stays
unreadable. `close-batch` cannot run on it (it needs a readable run state), and the file must not
be edited. Do the Category B checks (F), then stop the orchestrator's schedule or point it at a new
batch id (J); the alerts stop when no run uses this batch. If the file becomes readable again (for
example, a wrong approved hash was corrected), the repeats stop by themselves; a delivery that had
failed is still retried until a provider accepts it.

While any CRITICAL condition is open, the orchestrator sends no "healthy" ping, so Healthchecks
stays down. Whether Railway treats non-zero exits as failures, or retries them, is not yet
validated.

## I. `ack-alert` versus `close-batch`

**`ack-alert`** records that you have seen an alert. It **does not** stop, reduce or downgrade
alerts, close anything or resume the batch. CRITICAL alerts keep repeating.

```
python -m orchestrator ack-alert --manifest <file> --approved-sha256 <hash> \
  --condition <condition id> --operator "<your name>" --note "<what you are doing>"
```

**`close-batch`** ends the alerts for a stopped batch. It is an **administrative closure, attested
by you**. The orchestrator checks nothing at Alpaca, Railway or the database; it records what you
confirm. It never resumes the batch and never marks a cleanup as verified.

```
python -m orchestrator close-batch --manifest <file> --approved-sha256 <hash> \
  --close-conditions <id>[,<id>...] --reason "<at least 20 characters>" --operator "<your name>" \
  [--acknowledge-incomplete-activation <scenario> ...]
```

* It must run **interactively** in a terminal where the orchestrator's volume is mounted (an
  interactive shell in the orchestrator container, via `railway ssh`). A cron service has no
  running container between runs, so follow the procedure in OPERATIONAL_HANDOVER.md §K. It is
  not yet validated on Railway.
* List **every** open condition id from the alerts (`Ref:` lines name them). Use `none` only if
  there are none.
* It accepts no time or date. It asks for three confirmations, one at a time. For each, do the
  check **now**, then type exactly `CONFIRMED NOW`. Anything else stops with nothing written.
  All three must be done within **10 minutes**. The time recorded is the moment you type each
  confirmation; it does not prove the check was done.

The three statements you confirm:

1. "I am viewing Alpaca paper account *N70Z now and it shows 0 positions and 0 open orders."
2. "I am viewing the staging bot service variables in Railway now: STAGING_TEST_ENTRIES_ENABLED=false, STAGING_TEST_ENTRY_REQUEST empty and STAGING_FAULTS empty."
3. "The newest staging bot deployment was created after the last change to those variables, and its logs show no STAGING TEST ENTRIES enabled line."

The bot does **not** need to be stopped. Your name is recorded as typed and is **not**
authenticated.

## J. Testing again: a new batch id

A stopped or closed batch never runs again. To continue testing, prepare a new manifest with a
**new batch id**, have it approved, and start from the beginning.

## K. Never do

* Never change anything in the production project `adaptable-hope`, or use the dashboard pause
  (it writes production).
* Never clear the variables, restart or redeploy the bot while an exit is in progress.
* Never cancel or edit orders, or close a position, while it is protected by a working stop-loss.
* Never edit, delete or "tidy" the orchestrator's run-state or notification files.
* Never type `CONFIRMED NOW` for a check you have not just done.
* Never paste a token, key or password into Claude, ChatGPT or a chat.

## L. Safe-to-proceed checklist (before any new batch)

* [ ] Alpaca paper *N70Z: 0 positions and 0 open orders.
* [ ] All three variables cleared (A, B), on a deployment created after the clear, and its logs
      show no `STAGING TEST ENTRIES enabled` line.
* [ ] The previous batch is closed (`close-batch` succeeded) or ended normally.
* [ ] The bot's pause state is what the new batch needs (G).
* [ ] A new batch id, with its manifest approved.
