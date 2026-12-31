"""Stage 4 administrative commands (plan rev. 4 §6.3, §6.4; operator decisions D4, D5).

close-batch: ADMINISTRATIVE, OPERATOR-ATTESTED closure. It is not a verification: the orchestrator
checks nothing at the broker, Railway or the database, and makes no adapter call at all.
  * stdin and stdout must be a TTY, otherwise exit 3 with nothing written;
  * storage guard (exit 7), the SAME process lock as the runner (exit 5), run state (exit 6);
  * the operator must list EVERY open condition, and acknowledge exactly the incomplete
    activations; the manifest must match the approved hash;
  * three attestations, each confirmed by typing CONFIRMED NOW; `confirmed_at` is taken from the
    process clock at that moment (no timestamp argument exists); all three within 10 minutes of
    the first, and the closure is written inside the same window;
  * one batch_closed record (fsync); idempotent: an existing valid closure is printed, nothing is
    written, exit 0. Never resumes, never sets cleanup_verified, never changes an outcome,
    severity or category, never closes a condition created after it.

ack-alert: records operator_ack in the NOTIFICATION journal only. Under D4 it has no effect on
the cadence: CRITICAL keeps repeating until a valid closure.
"""
from __future__ import annotations

import getpass
import uuid
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable, List, Optional

from .lock import LockError, LockHeld, ProcessLock
from .manifest import Manifest
from .notify import RECOVERY_GUIDE
from .outbox import (ATTESTATION_BASIS, CLOSURE_TYPE, CLOSURE_VERIFICATION, JsonlJournal, Outbox,
                     closure_problems, derive_conditions, last_closure_index, required_closure_set)
from .runstate import RunState, RunStateError
from .volume import StorageError, ValidatedStorage

EXIT_OK, EXIT_REFUSED, EXIT_LOCK_HELD, EXIT_STATE, EXIT_STORAGE = 0, 3, 5, 6, 7
CONFIRM_PHRASE = "CONFIRMED NOW"
WINDOW = timedelta(minutes=10)
MIN_REASON = 20
OPERATOR_NOTE = "unauthenticated identifiers"

ATTESTATIONS = (
    "I am viewing Alpaca paper account *N70Z now and it shows 0 positions and 0 open orders.",
    "I am viewing the staging bot service variables in Railway now: STAGING_TEST_ENTRIES_ENABLED=false, "
    "STAGING_TEST_ENTRY_REQUEST empty and STAGING_FAULTS empty.",
    "The newest staging bot deployment was created after the last change to those variables, and its logs "
    "show no STAGING TEST ENTRIES enabled line.",
)


def _incomplete(state: RunState) -> List[str]:
    from .engine import TERMINAL_OUTCOMES
    return sorted(s.scenario_id for s in state.scenarios.values()
                  if s.activation_attempted and s.outcome not in TERMINAL_OUTCOMES)


class _Session:
    """Storage guard -> process lock -> post-lock recheck -> run state; always released."""

    def __init__(self, storage_check: Callable[[], ValidatedStorage], m: Manifest, out: Callable[[str], None]):
        self.check, self.m, self.out = storage_check, m, out
        self.storage = self.lock = self.state = None
        self.code: Optional[int] = None

    def __enter__(self):
        try:
            self.storage = self.check()
        except StorageError as exc:
            self.out(f"REFUSED: storage validation failed ({exc.step}): {exc.detail}; nothing was written")
            self.code = EXIT_STORAGE
            return self
        self.lock = ProcessLock(self.storage.state_dir, dir_fd=self.storage.state_fd)
        try:
            self.lock.acquire()
        except LockHeld as exc:
            self.out(f"REFUSED: {exc}; another orchestrator process holds the lock; nothing was read or written")
            self.lock, self.code = None, EXIT_LOCK_HELD
            return self
        except LockError as exc:
            self.out(f"REFUSED: {exc}")
            self.lock, self.code = None, EXIT_STATE
            return self
        try:
            self.storage.recheck()
        except StorageError as exc:
            self.out(f"REFUSED: storage changed after the lock ({exc.step}); nothing was written")
            self.code = EXIT_STORAGE
            return self
        try:
            self.state = RunState(f"{self.m.batch_id}.jsonl", self.m.batch_id, self.m.sha256,
                                  dir_fd=self.storage.state_fd)
        except RunStateError as exc:
            self.out(f"REFUSED: run state unreadable ({exc}); nothing was written")
            self.code = EXIT_STATE
        return self

    def __exit__(self, *exc):
        if self.lock is not None:
            self.lock.release()
        if self.storage is not None:
            self.storage.close()
        return False


def _parse_ids(text: str) -> List[str]:
    if text.strip().lower() == "none":
        return []
    return sorted({x.strip() for x in text.split(",") if x.strip()})


def close_batch(storage_check: Callable[[], ValidatedStorage], m: Manifest, approved_sha256: str,
                close_conditions: str, reason: str, operator: str, acknowledge_incomplete: Iterable[str],
                *, isatty: Callable[[], bool], ask: Callable[[str], str], out: Callable[[str], None],
                clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                getuser: Callable[[], str] = getpass.getuser) -> int:
    if not isatty():
        out("REFUSED: close-batch is interactive; stdin and stdout must be a terminal. Nothing was written.")
        return EXIT_REFUSED
    if (approved_sha256 or "").lower() != m.sha256:
        out("REFUSED: the manifest does not match --approved-sha256. Nothing was written.")
        return EXIT_REFUSED
    if len((reason or "").strip()) < MIN_REASON:
        out(f"REFUSED: --reason must be at least {MIN_REASON} characters. Nothing was written.")
        return EXIT_REFUSED
    if not (operator or "").strip():
        out("REFUSED: --operator is required. Nothing was written.")
        return EXIT_REFUSED
    if not (close_conditions or "").strip():
        out("REFUSED: --close-conditions must list every open condition, or 'none' if there is none. "
            "Nothing was written.")
        return EXIT_REFUSED
    listed, acked = _parse_ids(close_conditions), sorted(set(acknowledge_incomplete or ()))
    with _Session(storage_check, m, out) as s:
        if s.code is not None:
            return s.code
        st = s.state
        incomplete = _incomplete(st)
        problems = closure_problems(m.batch_id, st.events, st.torn_tail, m.sha256, incomplete)
        if problems == []:
            c = st.events[last_closure_index(st.events)]
            out(f"ALREADY CLOSED (valid closure recorded at {c.get('closed_at')}, closure type "
                f"{c.get('closure_type')}); nothing was written.")
            return EXIT_OK
        if st.torn_tail:
            out(f"REFUSED: the run-state file ends with a torn record; review it first ({RECOVERY_GUIDE}, "
                "section E). "
                "Nothing was written.")
            return EXIT_REFUSED
        required = required_closure_set(m.batch_id, st.events)
        unknown, missing = sorted(set(listed) - set(required)), sorted(set(required) - set(listed))
        if unknown:
            out(f"REFUSED: unknown condition(s) {unknown}. Nothing was written.")
            return EXIT_REFUSED
        if missing:
            out(f"REFUSED: open condition(s) missing from --close-conditions: {missing}. Every open condition "
                "must be listed explicitly. Nothing was written.")
            return EXIT_REFUSED
        if acked != incomplete:
            out(f"REFUSED: --acknowledge-incomplete-activation must be exactly {incomplete or 'none'} "
                f"(given {acked or 'none'}). Nothing was written.")
            return EXIT_REFUSED
        out("ADMINISTRATIVE CLOSURE - OPERATOR-ATTESTED. The orchestrator verifies NOTHING; you attest each "
            "statement from your own check, performed now.")
        out(f"Conditions to close: {required or 'none'}")
        attestations, first = [], None
        for i, statement in enumerate(ATTESTATIONS, 1):
            out(f"\nAttestation {i} of 3. Perform this check NOW, then type exactly '{CONFIRM_PHRASE}':\n  "
                f"{statement}")
            if ask("> ").strip() != CONFIRM_PHRASE:
                out("ABORTED: confirmation phrase not entered. Nothing was written.")
                return EXIT_REFUSED
            confirmed_at = clock()
            first = first or confirmed_at
            if confirmed_at - first > WINDOW:
                out("ABORTED: the three confirmations took longer than 10 minutes. Nothing was written; "
                    "re-run and re-check.")
                return EXIT_REFUSED
            note = ask("Optional short note (what you saw), or Enter: ").strip()[:200]
            attestations.append({"statement": statement, "confirmed_at": confirmed_at.isoformat(),
                                 "operator_note": note, "basis": ATTESTATION_BASIS})
        closed_at = clock()
        if closed_at - first > WINDOW:
            out("ABORTED: the 10-minute window has passed. Nothing was written; re-run and re-check.")
            return EXIT_REFUSED
        ev = st.append("batch_closed", closed_at=closed_at.isoformat(), invocation_id=uuid.uuid4().hex[:12],
                       reason=reason.strip(), closed_conditions=required, acknowledged_incomplete=incomplete,
                       operator={"supplied": operator.strip(), "process_user": getuser(), "note": OPERATOR_NOTE},
                       attestations=attestations, closure_type=CLOSURE_TYPE, verification=CLOSURE_VERIFICATION)
        out(f"CLOSED (administrative, operator-attested; NOT independently verified). batch={m.batch_id} "
            f"event={ev['event_id']} conditions={required or 'none'}")
        return EXIT_OK


def ack_alert(storage_check: Callable[[], ValidatedStorage], m: Manifest, approved_sha256: str, condition: str,
              operator: str, note: str, *, out: Callable[[str], None],
              getuser: Callable[[], str] = getpass.getuser) -> int:
    if (approved_sha256 or "").lower() != m.sha256:
        out("REFUSED: the manifest does not match --approved-sha256. Nothing was written.")
        return EXIT_REFUSED
    if not (operator or "").strip() or not (note or "").strip():
        out("REFUSED: --operator and --note are required. Nothing was written.")
        return EXIT_REFUSED
    with _Session(storage_check, m, out) as s:
        if s.code is not None:
            return s.code
        st = s.state
        known = {c.condition_id for c in derive_conditions(m.batch_id, st.events)}
        problems = closure_problems(m.batch_id, st.events, st.torn_tail, m.sha256, _incomplete(st))
        closed = set(st.events[last_closure_index(st.events)].get("closed_conditions") or []) \
            if problems == [] else set()
        if condition in closed:
            out(f"REFUSED: condition {condition} is closed. Nothing was written.")
            return EXIT_REFUSED
        if condition not in known:
            out(f"REFUSED: unknown condition {condition}. Nothing was written.")
            return EXIT_REFUSED
        ob = Outbox(JsonlJournal(f"notify-{m.batch_id}.jsonl", dir_fd=st.dir_fd), m.batch_id, uuid.uuid4().hex[:12])
        rec = ob.record_ack(condition, {"supplied": operator.strip(), "process_user": getuser(),
                                        "note": OPERATOR_NOTE}, note.strip()[:500])
        out(f"ACKNOWLEDGEMENT RECORDED{' (duplicate)' if rec['duplicate'] else ''} for {condition}. It does NOT "
            "stop, reduce or downgrade alerts, close the condition or resume the batch (decision D4).")
        return EXIT_OK
