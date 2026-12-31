"""Stage 5 (plan rev. 4 §7.2; operator decision D7): liveness and progress pings, phases with
deadlines, and the candidate cron schedule arithmetic.

Approved schedule (D7 approves the IMPLEMENTATION only; Railway Cron is NOT configured here):
  Railway cron "*/30 13-20 * * 1-5" (UTC) = 13:00-20:30 UTC on weekdays
  = 08:00-15:30 ET in winter (EST) and 09:00-16:30 ET in summer (EDT).
  Healthchecks: a cron check with the same expression, UTC, 20 min grace [P: not validated].

Pings (no background thread; everything happens on the main thread):
  * liveness: one success ping per invocation after the storage guard, the lock and the R4 gate,
    UNLESS a CRITICAL condition is open (§5.2: Healthchecks must stay down while CRITICAL is open).
    Holidays and other ineligible days still ping. Exit 5 (lock held) never reaches this code.
  * progress: at most once per PROGRESS_EVERY, only when an iteration of a bounded phase loop
    completed and now < phase deadline + PHASE_SLACK, and no CRITICAL condition is open.
  * phase overrun: an iteration that completes after deadline + PHASE_SLACK records
    phase_overrun (an implied stop) and raises a CRITICAL StopBatch. A hung call completes no
    iteration, so pings simply stop and Healthchecks notices the silence [P].
"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from typing import Callable, List, Optional

from . import nyse

logger = logging.getLogger(__name__)

CRON_EXPRESSION = "*/30 13-20 * * 1-5"
HC_GRACE = timedelta(minutes=20)
PROGRESS_EVERY = timedelta(minutes=5)
PHASE_SLACK = timedelta(minutes=5)
PHASES = ("wait_preflight", "wait_slot", "await_deployment", "monitor", "cleanup")


def cron_ticks_utc(day: date) -> List[datetime]:
    """UTC ticks of CRON_EXPRESSION on `day` (Monday-Friday only)."""
    if day.weekday() >= 5:
        return []
    return [datetime.combine(day, time(h, m), tzinfo=timezone.utc) for h in range(13, 21) for m in (0, 30)]


def cron_window_et(day: date):
    """(first, last) tick in New York time on `day`, or None on a weekend."""
    ticks = cron_ticks_utc(day)
    if not ticks:
        return None
    return ticks[0].astimezone(nyse.ET), ticks[-1].astimezone(nyse.ET)


class PhaseOverrun(Exception):
    def __init__(self, phase: str, deadline: datetime, now: datetime):
        super().__init__(f"phase {phase} overran its deadline {deadline.isoformat()} (now {now.isoformat()})")
        self.phase, self.deadline, self.now = phase, deadline, now


class Heartbeat:
    def __init__(self, notifier, now: Callable[[], datetime], critical_open: Callable[[], bool]):
        self.n, self.now, self.critical_open = notifier, now, critical_open
        self._stack: List[tuple] = []
        self.last_progress: Optional[datetime] = None
        self.pings: List[str] = []                 # what was sent this invocation (for the report)

    def _ping(self, note: str) -> bool:
        if self.critical_open():
            logger.warning("success ping suppressed: a CRITICAL condition is open (%s)", note)
            return False
        try:
            ok = bool(self.n.hc_ping(note))
        except Exception as exc:  # noqa: BLE001 - a failed ping is logged, never fatal
            logger.warning("liveness/progress ping failed: %s", type(exc).__name__)
            ok = False
        self.pings.append(note)
        return ok

    def liveness(self, note: str = "liveness") -> bool:
        return self._ping(note)

    @property
    def phase_name(self) -> Optional[str]:
        return self._stack[-1][0] if self._stack else None

    @contextmanager
    def phase(self, name: str, deadline: datetime):
        if name not in PHASES:
            raise ValueError(f"unknown phase {name}")
        self._stack.append((name, deadline))
        try:
            yield
        finally:
            self._stack.pop()

    def iteration_completed(self) -> None:
        """Call once per completed loop iteration of a bounded phase. Raises PhaseOverrun."""
        if not self._stack:
            return
        name, deadline = self._stack[-1]
        now = self.now()
        if now >= deadline + PHASE_SLACK:
            raise PhaseOverrun(name, deadline, now)
        if (self.last_progress is None or now - self.last_progress >= PROGRESS_EVERY) and not self.critical_open():
            self.last_progress = now                # throttled whether or not the provider accepted it
            self._ping(f"progress {name}")
