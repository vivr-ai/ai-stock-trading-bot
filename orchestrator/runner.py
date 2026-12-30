"""One orchestrator run, in the only safe order (R5 then R4):

  1. take the exclusive process lock (nothing else has happened yet);
  2. read durable run state (after the lock, so it is current);
  3. build adapters (only now, and only if the lock is held);
  4. engine.run_today(), which starts with the R4 recovery gate.

Exit codes (used by __main__):
  0 ok / idle / batch complete    3 refused (configuration)     5 lock held by another process
  4 R4 recovery halt (CRITICAL; human review required)            6 run state unreadable / lock error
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

logger = logging.getLogger(__name__)

EXIT_OK, EXIT_REFUSED, EXIT_RECOVERY_HALT, EXIT_LOCK_HELD, EXIT_STATE = 0, 3, 4, 5, 6


def run_locked(state_dir: str, m: Manifest,
               build_deps: Callable[[RunState, ProcessLock], Deps],
               fatal_notify: Optional[Callable[[str], dict]] = None) -> Tuple[int, str]:
    os.makedirs(state_dir, exist_ok=True)
    lock = ProcessLock(state_dir)
    try:
        lock.acquire()
    except LockHeld as exc:
        return EXIT_LOCK_HELD, f"REFUSED: {exc}; this process read no state and activated nothing"
    except LockError as exc:
        return EXIT_STATE, f"FATAL: {exc}"
    try:
        try:
            state = RunState(os.path.join(state_dir, f"{m.batch_id}.jsonl"), m.batch_id, m.sha256)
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
