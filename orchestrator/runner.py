"""One orchestrator run, in the only safe order (storage, then R5, then R4):

  0. validate persistent storage (Stage 1a): nothing else happens if it fails - no lock file,
     no run-state read or creation, no adapter;
  1. take the exclusive process lock, opened through the validated state directory descriptor;
     then re-check that the configured path still resolves to the same mount and directory;
  2. read durable run state (after the lock, so it is current), through the same descriptor;
  3. build adapters (only now, and only if the lock is held);
  4. engine.run_today(), which starts with the R4 recovery gate.

Exit codes (used by __main__; plan rev. 4 §6.2, operator decision D6):
  0 ok / idle / batch complete, and a VALIDLY CLOSED batch (D6: closed = 0; exit 9 is NOT used)
  3 refused (engine wiring)       5 lock held by another process (nothing read, no ping)
  (__main__ adds: 1 dry-run not OK; 2 run refused at start-up configuration; 3 command refusals)
  4 R4 recovery halt (CRITICAL; human review required)            6 run state unreadable / lock error
  7 storage validation failed (CRITICAL; nothing read, written or called)
  8 batch stopped and not closed (a recorded or implied stop; the cadence applies; human action
    required)
"""
from __future__ import annotations

import logging
import os
import sys
from typing import Callable, Optional, Tuple

from .engine import Deps, Engine, IncompleteActivationHalt
from .lock import LockError, LockHeld, ProcessLock
from .manifest import Manifest
from .notify import RECOVERY_GUIDE
from .runstate import RunState, RunStateError
from .volume import StorageError, ValidatedStorage

logger = logging.getLogger(__name__)

EXIT_OK, EXIT_REFUSED, EXIT_RECOVERY_HALT, EXIT_LOCK_HELD, EXIT_STATE, EXIT_STORAGE = 0, 3, 4, 5, 6, 7
EXIT_STOPPED = 8
EXIT_CLOSED = EXIT_OK          # D6: a validly closed batch exits 0


def storage_failure(exc: StorageError, emergency_notify: Optional[Callable[[str], dict]]) -> Tuple[int, str]:
    """Special path: the journal cannot be trusted or reached. One best-effort UNJOURNALLED
    emergency alert may be attempted; its result is printed only, never durably recorded."""
    what = (f"STORAGE VALIDATION FAILED ({exc.step}): {exc.detail}. Prior activations cannot be ruled out; "
            "nothing was read, written or called")
    banner = f"FATAL CRITICAL - {what}\n  Follow {RECOVERY_GUIDE} (sections F and H)."
    if emergency_notify is not None:
        res = _try_notify(emergency_notify, what)
        banner += ("\n  UNJOURNALLED EMERGENCY ALERT attempted - provider accepted: "
                   f"telegram={'yes' if res.get('telegram') in (True, 'accepted') else 'no'}, "
                   f"healthchecks={'yes' if res.get('healthchecks') in (True, 'accepted') else 'no'} "
                   "- NOT durably recorded")
    else:
        banner += "\n  No emergency alert attempted."
    print(banner, file=sys.stderr, flush=True)
    logger.critical(banner)
    return EXIT_STORAGE, f"FATAL: storage validation failed ({exc.step})"


def run_locked(storage_check: Callable[[], ValidatedStorage], m: Manifest,
               build_deps: Callable[[RunState, ProcessLock], Deps],
               fatal_notify: Optional[Callable[[str], dict]] = None,
               emergency_notify: Optional[Callable[[str], dict]] = None) -> Tuple[int, str]:
    if isinstance(storage_check, (str, bytes, os.PathLike)):
        # Fail closed: a bare path would bypass the storage guard (Stage 1a).
        raise TypeError("run_locked requires a storage check, not a path")
    try:
        storage = storage_check()
    except StorageError as exc:
        return storage_failure(exc, emergency_notify)
    try:
        return _run_with_storage(storage, m, build_deps, fatal_notify, emergency_notify)
    finally:
        storage.close()


def _run_with_storage(storage: ValidatedStorage, m: Manifest, build_deps, fatal_notify,
                      emergency_notify) -> Tuple[int, str]:
    lock = ProcessLock(storage.state_dir, dir_fd=storage.state_fd)
    try:
        lock.acquire()
    except LockHeld as exc:
        return EXIT_LOCK_HELD, f"REFUSED: {exc}; this process read no state and activated nothing"
    except LockError as exc:
        return EXIT_STATE, f"FATAL: {exc}"
    try:
        try:
            storage.recheck()
        except StorageError as exc:
            return storage_failure(exc, emergency_notify)
        try:
            state = RunState(f"{m.batch_id}.jsonl", m.batch_id, m.sha256, dir_fd=storage.state_fd)
        except RunStateError as exc:
            # Unreadable state may hide an activation: treat as CRITICAL, never as "unstarted".
            delivered = _journalled_fatal(storage.state_fd, m, f"run state unreadable: {exc}", fatal_notify)
            print(f"FATAL CRITICAL - run state unreadable ({exc}). The run state was not changed; the alert "
                  "was recorded in the notification journal; no Railway, broker or database call was made "
                  f"and no scenario ran. Provider acceptance: {delivered}\n"
                  f"  Follow {RECOVERY_GUIDE} (section H, exit 6).", file=sys.stderr, flush=True)
            return EXIT_STATE, f"FATAL: run state unreadable: {exc}"
        deps = build_deps(state, lock)
        if deps.lock is not lock:
            return EXIT_REFUSED, "REFUSED: engine dependencies must carry the held process lock"
        try:
            eng = Engine(m, deps)
            status = eng.run_today()
            if eng.exit_kind == "closed":
                return EXIT_CLOSED, status
            if state.stopped_reason:
                return EXIT_STOPPED, status
            return EXIT_OK, status
        except IncompleteActivationHalt as exc:
            banner = r4_banner(exc)
            print(banner, file=sys.stderr, flush=True)
            logger.critical(banner)
            return EXIT_RECOVERY_HALT, str(exc)
    finally:
        lock.release()


def r4_banner(exc: IncompleteActivationHalt) -> str:
    """Phase 3D: say exactly what was recorded and what was not done (the recovery gate appends a
    recovery_halt event and journals the alert before it halts)."""
    recorded = ("A recovery_halt event was recorded in the run state, and the alert in the notification "
                "journal." if exc.recorded else
                "Recording the recovery_halt event FAILED; the run state may not show this halt.")
    banner = ("FATAL CRITICAL - ORCHESTRATOR RECOVERY HALT\n"
              f"  {exc}\n"
              f"  {recorded}\n"
              "  Nothing else was done: no Railway variable, broker order or database was touched, no outcome "
              "was marked and no scenario ran.\n"
              "  Test controls may still be armed. Human review required.\n"
              f"  Follow {RECOVERY_GUIDE} (section E).")
    if not any(exc.delivered.values()):
        banner += "\n  NO NOTIFICATION WAS DELIVERED (notifications not configured or failed)."
    return banner


def _journalled_fatal(state_fd: int, m: Manifest, what: str, fatal_notify) -> dict:
    """Stage 2: the run-state-unreadable alert is recorded in the notification journal (a
    separate file on the validated volume), keyed by a fingerprint of the unreadable file, and
    re-sent on every invocation while the condition persists."""
    import hashlib
    import uuid

    from .notify import CRITICAL, Message
    from .outbox import Condition, JsonlJournal, Outbox, message_dict

    try:
        fd = os.open(f"{m.batch_id}.jsonl", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=state_fd)
        with os.fdopen(fd, "rb") as f:
            raw = f.read()
        fp = hashlib.sha256(raw[: raw.rfind(b"\n") + 1]).hexdigest()[:16]
    except OSError:
        fp = "unopenable"
    ob = Outbox(JsonlJournal(f"notify-{m.batch_id}.jsonl", dir_fd=state_fd), m.batch_id, uuid.uuid4().hex[:12])
    c = Condition(f"{m.batch_id}:runstate_unreadable:{fp}", f"runstate_unreadable:{fp}", "runstate_unreadable",
                  "-", "CRITICAL", None, what, repeats_each_invocation=True)
    try:
        purpose = "initial" if not ob.has_intent(f"{c.condition_id}:initial") else f"repeat:{ob.inv}"
        nid = f"{c.condition_id}:{purpose}"
        # Phase 3D: a COMPLETE message, so a later retry by the engine can rebuild it.
        ob._intent(c, purpose, 1, ("telegram", "healthchecks"), message_dict(Message(
            CRITICAL, m.batch_id, "-", what, False, "not checked (run state unreadable)",
            f"Check Alpaca and all three staging test variables now; follow {RECOVERY_GUIDE} (section H, exit 6)",
            f"notification journal for {m.batch_id}")))
    except OSError as exc:
        logger.critical("notification journal unavailable (%s); fatal alert NOT journalled", type(exc).__name__)
        return _try_notify(fatal_notify, what)
    res = _try_notify(fatal_notify, what)
    status = {ch: ("accepted" if v is True else v if isinstance(v, str) else "failed") for ch, v in res.items()}
    try:
        ob._results(nid, 1, status)
    except OSError as exc:
        logger.critical("could not record the fatal alert result (%s)", type(exc).__name__)
    return res


def _try_notify(fatal_notify, what: str) -> dict:
    if fatal_notify is None:
        return {"telegram": False, "healthchecks": False}
    try:
        return dict(fatal_notify(what))
    except Exception:  # noqa: BLE001 - a failed notification is reported, not hidden
        return {"telegram": False, "healthchecks": False}
