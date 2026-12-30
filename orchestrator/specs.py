"""Declarative scenario specifications (acceptance criteria are the reviewer's,
unchanged; this module only encodes them).

Each criterion has an evidence class:
  BROKER     - proven from Alpaca GET data alone (independent of the bot)
  JOURNAL    - proven from the bot's journal_events rows (copied to Postgres
               at the cleanup restart) and/or ledger tables
  INVARIANT  - derived from journal/broker evidence THROUGH a code-path
               invariant of the pinned candidate commit (e.g. "the only code
               that resets cancel_at journals a transition to EXIT_WORKING or
               RESTORE_PROTECTION"). Not independent runtime proof. Such a
               criterion only counts as PASS if the manifest lists it under
               accepted_invariant_criteria (a reviewer decision); otherwise
               it is INCONCLUSIVE, and so is the scenario.
  LOG        - only observable in the bot's Railway logs on d3befa1. Per the
               Railway docs a staging project token CAN read deployment logs
               (it cannot run RailQL observability queries), but no
               deterministic log collector is implemented or validated yet.
               A Claude-written summary is never evidence. Until a validated
               collector supplies raw lines with deterministic checks, the
               criterion - and the scenario - is INCONCLUSIVE, so a batch
               never continues past an unconfirmed LOG criterion.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Tuple

BROKER, JOURNAL, INVARIANT, LOG = "BROKER", "JOURNAL", "INVARIANT", "LOG"

# The bot's 30-minute cycle (cron 0,30 9-15 ET) drives every test; these are
# minutes from ACTIVATION (an activation at hh:15 is 15 min before a cycle).
ENTRY_BY_MIN = 20          # entry at the first cycle (+15)
PROTECTED_BY_MIN = 50      # protected at the next cycle (+45)
EXIT_START_MIN = 75        # hold 20 min -> exit requested at the cycle after protection (+75)
CLOSED_BY_MIN = 105        # test_closed at the following cycle (+105)


@dataclass(frozen=True)
class Criterion:
    cid: str
    text: str
    evidence: str


@dataclass(frozen=True)
class Spec:
    scenario_id: str
    title: str
    direct: bool
    faults_pattern: str                    # regex the manifest's faults must match ("" = none)
    allowed_prefixes: Tuple[str, ...]      # client-id prefixes that may appear at Alpaca (besides bracket legs)
    exactly_one_sell_prefix: str           # the single filled sell must carry this prefix ("" = any one)
    forbidden_prefixes: Tuple[str, ...]
    max_protection_gap_s: float            # Decision Y
    exit_resolve_min: int                  # broker must be flat this many minutes after EXIT_START_MIN
    expects_extra_restart: bool
    criteria: Tuple[Criterion, ...]
    limitations: Tuple[str, ...] = ()
    runnable_unattended: bool = True
    blocker: str = ""

    def criterion_ids(self):
        return tuple(c.cid for c in self.criteria)

    def invariant_criterion_ids(self):
        return tuple(c.cid for c in self.criteria if c.evidence == INVARIANT)


COMMON = (
    Criterion("C-ACCT", "Account is the staging paper account *****N70Z", BROKER),
    Criterion("C-ENTRY", "Exactly one test entry order, filled 1 share", BROKER),
    Criterion("C-FLAT", "Position flat and zero open orders at the end", BROKER),
    Criterion("C-ONESELL", "Exactly one filled sell; no duplicate submission (unique client ids)", BROKER),
    Criterion("C-GAP", "No unprotected interval longer than 120 s (Decision Y), from Alpaca timestamps", BROKER),
    Criterion("C-PNL", "P/L from Alpaca fills equals the ledger P/L (Decimal)", JOURNAL),
    Criterion("C-LEDGER", "Ledger: one buy + one sell trade row, one closed_trade, one allocation; ledger keys and "
                          "exit_order_ids equal the Alpaca order ids; no duplicate keys/entry ids; outstanding 0", JOURNAL),
    Criterion("C-JOURNAL", "Journal: test_entry_submit/fill/protected/test_exit_request/test_closed once each; "
                           "pending 0 and duplicates 0 after cleanup", JOURNAL),
    Criterion("C-HISTORY", "History fingerprint (Query B) unchanged", JOURNAL),
    Criterion("C-CLEANUP", "Controls cleared, paused, lease HELD, candidate commit, flat", BROKER),
)

SPECS: Dict[str, Spec] = {
    "T6": Spec(
        scenario_id="T6", title="Fallback cancel-and-sell with a lost (unsent) sell", direct=False,
        faults_pattern=r"replace_reject:2,sell_lost:1",
        allowed_prefixes=("sTEST-", "sX-"), exactly_one_sell_prefix="sX-",
        forbidden_prefixes=("sR-", "sP-"), max_protection_gap_s=120.0, exit_resolve_min=10,
        expects_extra_restart=False,
        criteria=COMMON + (
            Criterion("T6-1", "Two replace rejections (exit_reprice_rejected x2) before FALLBACK_CANCEL", JOURNAL),
            Criterion("T6-2", "Entry into FALLBACK_CANCEL", JOURNAL),
            Criterion("T6-3", "Both bracket legs cancelled at Alpaca before the sX was submitted", BROKER),
            Criterion("T6-4", "sell_lost produced no broker submission: exactly one sX at Alpaca", BROKER),
            Criterion("T6-5", "UNCERTAIN(sell) entered after SELLING, resolved by client-id lookup", JOURNAL),
            Criterion("T6-6", "Not-found result: UNCERTAIN -> FALLBACK_CANCEL ('confirmed not at Alpaca')", JOURNAL),
            Criterion("T6-7", "No REPRICING transition and no exit_reprice_* event after the first "
                              "FALLBACK_CANCEL (every replace call is preceded by a journaled REPRICING); "
                              "no sR at Alpaca", JOURNAL),
            Criterion("T6-8", "Terminal legs not cancelled again", INVARIANT),
            Criterion("T6-9", "Original cancel_at not reset", INVARIANT),
            Criterion("T6-10", "Exactly one eventual sell submission, same client id as the lost attempt", BROKER),
            Criterion("T6-11", "CLOSED and RECONCILED", JOURNAL),
            Criterion("T6-12", "No duplicate ledger writes, unresolved records or protection anomalies", JOURNAL),
        ),
        limitations=("sell_lost is injected BEFORE the request reaches Alpaca: T6 does not prove recovery "
                     "from an Alpaca-accepted sell whose response was lost, and does not close L21.",
                     "T6-8/T6-9 cannot be observed at runtime on d3befa1 (cancel requests and cancel_at are not "
                     "journaled; Alpaca keeps no record of rejected cancels). They are derived from journal + "
                     "broker evidence through code invariants of d3befa1, and are covered by "
                     "tests/test_l21_coverage.py::test_sell_lost_not_found_reentry_keeps_deadline_no_replace_"
                     "no_recancel_one_sell. INCONCLUSIVE unless the reviewer accepts this evidence class."),
    ),
    "L24": Spec(
        scenario_id="L24", title="Direct (legacy close_position) test exit", direct=True, faults_pattern="",
        allowed_prefixes=("sTEST-",), exactly_one_sell_prefix="", forbidden_prefixes=("sR-", "sP-", "sX-"),
        max_protection_gap_s=120.0, exit_resolve_min=10, expects_extra_restart=False,
        criteria=COMMON + (
            Criterion("L24-1", "Ledger records the ACTUAL fill price and quantity of the direct sell", JOURNAL),
            Criterion("L24-2", "Correct sell-side trade record; P/L from fills; no substitute price", JOURNAL),
        ),
    ),
    "T4": Spec(
        scenario_id="T4", title="Process killed on entering REPRICING; recovery after restart", direct=False,
        faults_pattern=r"kill_at:REPRICING",
        allowed_prefixes=("sTEST-", "sR-"), exactly_one_sell_prefix="", forbidden_prefixes=("sX-", "sP-"),
        max_protection_gap_s=120.0, exit_resolve_min=15, expects_extra_restart=True,
        criteria=COMMON + (
            Criterion("T4-1", "kill_at fired once (exactly one extra restart of the same deployment)", JOURNAL),
            Criterion("T4-2", "Exit restored from the exit store after the restart; deadlines kept", JOURNAL),
            Criterion("T4-3", "No orphan replace; at most one sR chain; exactly one sell", BROKER),
        ),
        runnable_unattended=False,
        blocker=("kill_at is one-shot per PROCESS. After Railway's ON_FAILURE restart the same "
                 "STAGING_FAULTS re-arms kill_at and the restored exit's next REPRICING kills it again "
                 "(tests/orchestrator/test_t4_kill_refire_finding.py), up to the 10-restart limit. The "
                 "orchestrator may not clear the variable (a redeploy) while the exit is unresolved. Needs a "
                 "reviewer decision before T4 can run unattended."),
    ),
    "T5": Spec(
        scenario_id="T5", title="Exit during a recorder-only DB outage; journal replay", direct=False,
        faults_pattern=r"db_outage_recorder:\d{1,3}-\d{1,3}",
        allowed_prefixes=("sTEST-", "sR-"), exactly_one_sell_prefix="", forbidden_prefixes=("sP-",),
        max_protection_gap_s=120.0, exit_resolve_min=10, expects_extra_restart=False,
        criteria=COMMON + (
            Criterion("T5-1", "Position protected before the outage window opens", BROKER),
            Criterion("T5-2", "Exit happened inside the outage window", BROKER),
            Criterion("T5-3", "Failed exit-related writes preserved in the journal, then replayed exactly once "
                              "(trade + closed_trade rows appear once); pending 0, duplicates 0", JOURNAL),
            Criterion("T5-4", "Fill and quantity equal the final ledger", JOURNAL),
            Criterion("T5-5", "Lease HELD throughout (no lease events during the window)", JOURNAL),
            Criterion("T5-6", "DB gate DOWN and blocking during the outage, then RECONCILING, then HEALTHY; "
                              "critical and recovery alerts; pause effective throughout", LOG),
        ),
        limitations=("T5-6 is log-only evidence on d3befa1; no validated deterministic log collector exists yet, "
                     "so T5-6 is INCONCLUSIVE and T5 is deferred from the initial batch.",
                     "On d3befa1 a successful recovery logs DB gate DOWN then HEALTHY with no successful-path "
                     "RECONCILING line (RECONCILING is logged only on a failed reconciliation). The T5-6 wording "
                     "is unchanged pending a reviewer decision."),
    ),
}


def gap_window_start_after(scenario_id: str) -> str:
    """Which broker event opens the 'unprotected' measurement."""
    return "original stop canceled_at"
