# Initial unattended batch: scope, timing and evidence classes (Phase 3A, 30 Dec 2026)

**Status: PROPOSED. Not approved, not armed, not scheduled.** No final manifest hash
exists: the batch expiry date and complete manifest still need confirmation.
`manifests/example_batch.json` is an **example** with a placeholder expiry. Its hash
is not an approval.

## Scope
| Scenario | Status in the initial batch |
|---|---|
| T6 | Included, first, activation 10:15 ET |
| L24 | Included, second, activation **13:15 ET** |
| T4 | **Excluded** (reviewer option C). The kill_at re-fire finding and T4 spec are retained; the engine refuses T4 unattended |
| T5 | **Deferred** to a later, separate batch (see below) |
| L21 | Runs in CI only; uses no market session |

## T6 expected path (corrected wording)
* `STAGING_FAULTS=replace_reject:2,sell_lost:1`, request `t13:VZ:20:until=<date>T1545Z`.
* **Two replace_reject events.** Each replace is rejected inside the bot before it
  reaches Alpaca, so **no sR order exists**. FALLBACK_CANCEL cancels both bracket
  legs. The sell_lost attempt never reaches Alpaca, giving UNCERTAIN(sell). The
  client-id lookup returns not found, so FALLBACK_CANCEL is re-entered.
* **Exactly one sX** (the same id, `-1`) is then submitted **and filled**.
  **No sR, no sP, no second sX.**
* The earlier wording "two sR chains" was wrong and is withdrawn. The code never
  allowed it: `specs.py` forbids the sR- and sP- prefixes for T6.

## T6-8 and T6-9: INVARIANT evidence only
These two criteria cannot be observed on d3befa1 at runtime: cancel calls and
`cancel_at` are not journaled, and Alpaca does not record rejected cancels. They count
as PASS only through the reviewer-accepted INVARIANT class, listed in the manifest's
`accepted_invariant_criteria`. Without that listing they are INCONCLUSIVE.

Evidence (deterministic tests on the real `ExitManager` and `FaultInjector`, with the
broker faked):

| Criterion | Test | Assertion |
|---|---|---|
| T6-8 Terminal legs not cancelled again | `tests/test_l21_gap_c_direct.py::test_t6_exact_live_spec_replace_reject_2_sell_lost_1_invariants` (exact live fault string) and `tests/test_l21_coverage.py::test_sell_lost_not_found_reentry_keeps_deadline_no_replace_no_recancel_one_sell` | exactly 2 cancels at the first FALLBACK_CANCEL; 0 later cancel calls over 30 cycles including the re-entry |
| T6-9 Original cancel_at not reset | the same two tests | `cancel_at` equal to its first value on every cycle in FALLBACK_CANCEL / UNCERTAIN / SELLING |

Mutation checks were run on a throwaway copy, never on `bot/`. Re-sending cancels on
re-entry fails both tests. Resetting `cancel_at` in `_in_fallback` fails both tests.

This is supplementary evidence. **The live T6 must still satisfy every BROKER and
JOURNAL criterion independently.**

## L24 timing and the preflight deadline
| Item | T6 (slot 1) | L24 (slot 2) |
|---|---|---|
| Preflight starts | 10:05 ET | **13:05 ET** |
| Activation | 10:15 ET | **13:15 ET** |
| First bot cycle (entry) | 10:30 ET | 13:30 ET |
| Request expiry (`until=`) | 10:45 ET (`T1545Z`) | **13:45 ET (`T1845Z`)** |
| Exit / test_closed / cleanup verified | ~11:30 / 12:00 / ~12:10 ET | ~14:30 / 15:00 / ~15:10 ET |

Enforced by `engine.py` (`_start_gate`) and tested in `tests/orchestrator/test_l24_deadline.py`:
* L24 starts only if T6 is **PASS** and T6's `cleanup_verified` was recorded **no
  later than 13:05 ET**. Otherwise L24 is **deferred** (durably recorded) to the next
  eligible session's 10:15 ET slot.
* The preflight must start within 60 s of slot − 10 min, and activation must happen
  within 60 s of the slot. The old "up to slot + 5 min" allowance is gone. A restart
  cannot bypass either rule, because the checks read the persisted run state and the
  clock.
* A PASS without a recorded cleanup verification stops the batch (ACTION REQUIRED). An
  ambiguous cleanup stops it (CRITICAL). Neither allows L24 to activate.
* The manifest refuses a slot whose first bot cycle after the restart would be at or
  after the request expiry. This is why 13:00 is refused: its first cycle is 13:30,
  which equals `until`, and d3befa1 refuses an entry when `now >= until`. It also
  refuses a slot whose test_closed would need a cycle after 15:30 ET.

## T5: deferred
* T5-6 (DB gate DOWN → RECONCILING → HEALTHY, alerts, pause) is LOG-class evidence. A
  deterministic log collector has been designed but **not implemented or validated**.
* **Observed behaviour on d3befa1:** a *successful* recovery logs `DB health gate:
  DOWN (…)` followed by `DB health gate: HEALTHY (N journal entries copied; …)`, with
  **no successful-path RECONCILING line**. RECONCILING is logged only when
  reconciliation fails. The 4 Dec T5 run showed this too.
* The T5-6 acceptance wording is **unchanged**. Whether and how it should be clarified
  is a reviewer decision.
