"""R5: exclusive orchestrator process lock.

Design (Phase 3B1):
  * flock(LOCK_EX | LOCK_NB) on <state_dir>/orchestrator.lock on the orchestrator's own
    persistent volume, taken BEFORE the run state is read or any adapter is built, and held
    for the whole process. One lock for the whole orchestrator, not per manifest: two
    different batches must not run concurrently either.
  * A crash cannot leave a stale lock. The kernel releases an flock when the holder's file
    descriptor closes, including on SIGKILL or os._exit. The JSON written into the file
    (pid/host/start time) is informational only; it is never used to decide anything.
  * Scope, per Railway documentation: volumes cannot be used with replicas, and Railway
    "prevent[s] multiple deployments from being active and mounted to the same service". So
    two containers never share the volume, and the platform enforces that. flock covers
    every concurrent path INSIDE one container (a manual second launch, `railway ssh`, a
    stray subprocess). flock does NOT coordinate across hosts. If the volume were ever shared
    across containers (it is documented not to be), this lock would not be sufficient.
  * Not used: PostgreSQL advisory locks. They are session-scoped, silently lost when the
    connection drops mid-run, and would make the orchestrator depend on the bot's database
    for its own safety.
"""
from __future__ import annotations

import errno
import fcntl
import json
import os
import socket
from datetime import datetime, timezone
from typing import Optional

LOCK_NAME = "orchestrator.lock"


class LockError(RuntimeError):
    """The lock could not be acquired for a reason other than another holder."""


class LockHeld(LockError):
    """Another process holds the lock. The caller must exit without reading state."""


class ProcessLock:
    def __init__(self, state_dir: str, dir_fd: Optional[int] = None):
        """dir_fd (Stage 1a): the validated state directory's descriptor. When given, the lock file
        is opened relative to it (O_NOFOLLOW), never through the path string."""
        self.path = os.path.join(state_dir, LOCK_NAME)
        self.dir_fd = dir_fd
        self._fd: Optional[int] = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self) -> "ProcessLock":
        if self._fd is not None:
            return self
        try:
            if self.dir_fd is not None:
                fd = os.open(LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
                             dir_fd=self.dir_fd)
            else:
                fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            raise LockError(f"cannot open lock file: {exc.strerror}") from None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            holder = _read_holder(fd)
            os.close(fd)
            if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                raise LockHeld(f"another orchestrator process holds the lock ({holder})") from None
            raise LockError(f"flock failed: {exc.strerror}") from None
        self._fd = fd
        info = json.dumps({"pid": os.getpid(), "host": socket.gethostname(),
                           "acquired_at": datetime.now(timezone.utc).isoformat()}).encode()
        os.ftruncate(fd, 0)
        os.pwrite(fd, info, 0)
        os.fsync(fd)
        return self

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)
            self._fd = None

    def __enter__(self) -> "ProcessLock":
        return self.acquire()

    def __exit__(self, *exc) -> None:
        self.release()


def _read_holder(fd: int) -> str:
    try:
        raw = os.pread(fd, 512, 0).decode("utf-8", "replace")
        d = json.loads(raw) if raw else {}
        return f"pid {d.get('pid')} on {d.get('host')} since {d.get('acquired_at')}"
    except Exception:  # noqa: BLE001 - informational only
        return "holder unknown"
