"""One orchestrator run, in the only safe order (storage, then R5, then R4):

  0. validate persistent storage (Stage 1a): nothing else happens if it fails - no lock file,
     no run-state read or creation, no adapter;
  1. take the exclusive process lock, opened through the validated state directory descriptor;
     then re-check that the configured path still resolves to the same mount and directory;
  2. read durable run state (after the lock, so it is current), through the same descriptor;
  3. build adapters (only now, and only if the lock is held);
  4. engine.run_today(), which starts with the R4 recovery gate.

Exit codes (used by __main__):
  0 ok / idle / batch complete    3 refused (configuration)     5 lock held by another process
  4 R4 recovery halt (CRITICAL; human review required)            6 run state unreadable / lock error
  7 storage validation failed (CRITICAL; nothing read, written or called)
"""
from __future__ import annotations

import logging
import os
import sys
from typing import Callable, Optional, Tuple

from .engine import Deps, Engine, IncompleteActivationHalt
from .lock import LockError, LockHeld, ProcessLock
from .manifest import Manifest
from .runstate import RunState, RunStateError
from .volume import StorageError, ValidatedStorage

logger = logging.getLogger(__name__)

EXIT_OK, EXIT_REFUSED, EXIT_RECOVERY_HALT, EXIT_LOCK_HELD, EXIT_STATE, EXIT_STORAGE = 0, 3, 4, 5, 6, 7


def storage_failure(exc: StorageError, emergency_notify: Optional[Callable[[str], dict]]) -> Tuple[int, str]:
    """Special path: the journal cannot be trusted or reached. One best-effort UNJOURNALLED
    emergency alert may be attempted; its result is printed only, never durably recorded."""
    what = (f"STORAGE VALIDATION FAILED ({exc.step}): {exc.detail}. Prior activations cannot be ruled out; "
            "nothing was read, written or called")
    banner = f"FATAL CRITICAL - {what}"
    if emergency_notify is not None:
        res = _try_notify(emergency_notify, what)
        banner += ("\n  UNJOURNALLED EMERGENCY ALERT attempted - provider accepted: "
                   f"telegram={'yes' if res.get('telegram') else 'no'}, "
                   f"healthchecks={'yes' if res.get('healthchecks') else 'no'} - NOT durably recorded")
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
            delivered = _try_notify(fatal_notify, f"run state unreadable: {exc}")
            print(f"FATAL CRITICAL - run state unreadable ({exc}); nothing was done. "
                  f"Notification delivered: {delivered}", file=sys.stderr, flush=True)
            return EXIT_STATE, f"FATAL: run state unreadable: {exc}"
        deps = build_deps(state, lock)
        if deps.lock is not lock:
            return EXIT_REFUSED, "REFUSED: engine dependencies must carry the held process lock"
        try:
            return EXIT_OK, Engine(m, deps).run_today()
        except IncompleteActivationHalt as exc:
            banner = ("FATAL CRITICAL - ORCHESTRATOR RECOVERY HALT\n"
                      f"  {exc}\n"
                      "  Test controls may still be armed. Nothing was written. Human review required.")
            if not any(exc.delivered.values()):
                banner += "\n  NO NOTIFICATION WAS DELIVERED (notifications not configured or failed)."
            print(banner, file=sys.stderr, flush=True)
            logger.critical(banner)
            return EXIT_RECOVERY_HALT, str(exc)
    finally:
        lock.release()


def _try_notify(fatal_notify, what: str) -> dict:
    if fatal_notify is None:
        return {"telegram": False, "healthchecks": False}
    try:
        return dict(fatal_notify(what))
    except Exception:  # noqa: BLE001 - a failed notification is reported, not hidden
        return {"telegram": False, "healthchecks": False}
