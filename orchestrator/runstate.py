"""Durable run state: an append-only, fsync'd JSONL event log on the
orchestrator's OWN volume (not the bot's, not Postgres).

Why not Postgres: T5 injects a database outage. Its fault is in-process in the
bot (a psycopg2 proxy inside the bot only), so the real database stays up for
other services - but the orchestrator's correctness must not depend on that.
The volume log is the single source of truth; a DB mirror, if ever added, is
best-effort and never read back for decisions.

Safety rules enforced here:
  * every action is recorded BEFORE it is attempted ("intent"), then its
    result; on restart an intent without a result is treated as AMBIGUOUS,
    never as "not done";
  * activation of a scenario is allowed at most once per (batch, scenario),
    ever - even across restarts and even if the first attempt was ambiguous;
  * the log is never rewritten, only appended.
"""
from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional


class RunStateError(RuntimeError):
    pass


# Stage 2 (plan rev. 4 §4.3, F9 + F9b): durable events that mean "this batch has stopped", even if
# the process died before _stop() could write batch_stopped. Every such event is written
# immediately before a StopBatch is raised; tests pin every StopBatch site to a class.
IMPLIED_STOP_KINDS = frozenset({"mutation_refused", "cleanup_unverified", "activation_contradicted",
                                "preflight_blocked", "not_entered", "state_conflict", "phase_overrun"})


def is_implied_stop(ev: dict) -> bool:
    k = ev.get("kind")
    if k in IMPLIED_STOP_KINDS:
        return True
    if k == "activation_result" and ev.get("result") in ("not_applied", "ambiguous"):
        return True
    if k == "outcome" and ev.get("outcome") != "PASS":       # NOT_RUN / FAIL / INCONCLUSIVE (F9b)
        return True
    return False


def legacy_event_id(ev: dict, index: int) -> str:
    """Stable id for events written before event_id existed."""
    return f"legacy:{ev.get('t')}:{ev.get('kind')}:{index}"


@dataclass
class ScenarioState:
    scenario_id: str
    stage: str = "PENDING"          # PENDING, PREFLIGHT_OK, ACTIVATION_INTENT, ACTIVE, CLEANUP_INTENT,
                                    # CLEANED, DONE, BLOCKED
    outcome: Optional[str] = None   # PASS / FAIL / INCONCLUSIVE / NOT_RUN
    activation_attempted: bool = False
    activation_result: Optional[str] = None   # applied / not_applied / ambiguous
    activation_verified: Optional[bool] = None  # True only with read-back evidence of the exact values
    cleanup_attempted: int = 0
    activated_at: Optional[str] = None
    session_date: Optional[str] = None
    cleanup_verified_at: Optional[str] = None
    outcome_at: Optional[str] = None
    deferred_sessions: tuple = ()            # session dates on which this scenario was deferred


class RunState:
    def __init__(self, path: str, batch_id: str, manifest_sha256: str, clock=None, dir_fd: Optional[int] = None):
        """dir_fd (Stage 1a): when given, `path` is a bare file name opened relative to the validated
        state directory descriptor (O_NOFOLLOW); no directory is ever created."""
        self.path = path
        self.dir_fd = dir_fd
        self.batch_id = batch_id
        self.manifest_sha256 = manifest_sha256
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        if dir_fd is None:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        elif "/" in path:
            raise RunStateError("with dir_fd the run-state path must be a bare file name")
        self.events: List[dict] = []
        self.torn_tail = False                 # True if the file ended with an incomplete line
        self.scenarios: Dict[str, ScenarioState] = {}
        self.batch_stopped: Optional[str] = None
        self.implied_stop: Optional[dict] = None   # first implied-stop event (F9/F9b), if any
        self.closure_recorded = False          # Stage 4: any batch_closed (valid or not) ends scheduling
        self._load()

    # ---- file access (path or validated dir_fd) -------------------------------------------
    def _exists(self) -> bool:
        try:
            os.stat(self.path, dir_fd=self.dir_fd, follow_symlinks=self.dir_fd is None)
            return True
        except FileNotFoundError:
            return False

    def _open(self, flags: int, mode: int = 0o600) -> int:
        if self.dir_fd is not None:
            return os.open(self.path, flags | os.O_NOFOLLOW | os.O_CLOEXEC, mode, dir_fd=self.dir_fd)
        return os.open(self.path, flags, mode)

    def _read_text(self) -> str:
        fd = self._open(os.O_RDONLY)
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            return f.read()

    def _load(self) -> None:
        if not self._exists():
            return
        lines = self._read_text().split("\n")
        last = max((i for i, l in enumerate(lines) if l.strip()), default=-1)
        for n, line in enumerate(lines):
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError as exc:
                # A torn line (crash mid-write) is tolerated at the very end, or in the middle
                # ONLY when the next record was written by append() as an acknowledged repair.
                if n == last:
                    self.torn_tail = True
                    break
                nxt = next((l for l in lines[n + 1:] if l.strip()), "")
                try:
                    ok = bool(json.loads(nxt).get("after_torn_record"))
                except ValueError:
                    ok = False
                if not ok:
                    raise RunStateError(f"corrupt run-state log at line {n + 1}") from exc
                self.torn_tail = True          # stays visible to the R4 gate on every load
                continue
            if ev.get("batch_id") != self.batch_id or ev.get("manifest") != self.manifest_sha256:
                raise RunStateError("run-state log belongs to a different batch/manifest; refusing")
            self._apply(ev, len(self.events))
            self.events.append(ev)

    def append(self, kind: str, **data) -> dict:
        ev = {"t": self._clock().isoformat(), "batch_id": self.batch_id, "manifest": self.manifest_sha256,
              "kind": kind, "event_id": uuid.uuid4().hex, **data}
        line = json.dumps(ev, sort_keys=True, default=str)
        lead = ""
        fd = self._open(os.O_RDWR | os.O_CREAT | os.O_APPEND)
        try:
            size = os.fstat(fd).st_size
            if size > 0 and os.pread(fd, 1, size - 1) != b"\n":
                lead = "\n"                   # never glue a new event onto a torn line
                ev["after_torn_record"] = True
                line = json.dumps(ev, sort_keys=True, default=str)
            data = (lead + line + "\n").encode("utf-8")
            view = memoryview(data)
            while view:
                n = os.write(fd, view)
                view = view[n:]
            os.fsync(fd)
        finally:
            os.close(fd)
        self._apply(ev, len(self.events))
        self.events.append(ev)
        return ev

    # ---- state machine -------------------------------------------------------------
    def _sc(self, sid: str) -> ScenarioState:
        return self.scenarios.setdefault(sid, ScenarioState(sid))

    def _apply(self, ev: dict, index: int = 0) -> None:
        k, sid = ev["kind"], ev.get("scenario_id")
        if self.implied_stop is None and is_implied_stop(ev):
            self.implied_stop = {"event_id": ev.get("event_id") or legacy_event_id(ev, index), "kind": k,
                                 "scenario_id": sid}
        if k == "batch_stopped":
            self.batch_stopped = ev.get("reason")
            return
        if k == "batch_closed":
            self.closure_recorded = True
            return
        if sid is None:
            return
        s = self._sc(sid)
        if k == "preflight_ok":
            s.stage, s.session_date = "PREFLIGHT_OK", ev.get("session_date")
        elif k == "preflight_blocked":
            s.stage = "BLOCKED"
        elif k == "activation_intent":
            s.stage, s.activation_attempted = "ACTIVATION_INTENT", True
        elif k == "activation_result":
            s.activation_result = ev.get("result")
            s.stage = "ACTIVE" if ev.get("result") == "applied" else "BLOCKED"
            s.activated_at = ev.get("t")
            s.activation_verified = ev.get("verified") is True
        elif k == "activation_verified":
            s.activation_verified = True
        elif k == "cleanup_intent":
            s.stage, s.cleanup_attempted = "CLEANUP_INTENT", s.cleanup_attempted + 1
        elif k == "cleanup_verified":
            s.stage, s.cleanup_verified_at = "CLEANED", ev.get("t")
        elif k == "outcome":
            s.stage, s.outcome, s.outcome_at = "DONE", ev.get("outcome"), ev.get("t")
        elif k == "deferred":
            # Not started (no activation): back to PENDING for a later session.
            s.stage = "PENDING"
            s.deferred_sessions = tuple(s.deferred_sessions) + (ev.get("session_date"),)

    # ---- queries used by the engine -------------------------------------------------
    @property
    def stopped_reason(self) -> Optional[str]:
        """Why the batch is stopped: a recorded batch_stopped, or an implied stop (F9/F9b)."""
        if self.batch_stopped:
            return self.batch_stopped
        if self.implied_stop:
            return (f"implied stop: {self.implied_stop['kind']} recorded for "
                    f"{self.implied_stop['scenario_id'] or '-'} (batch_stopped was never written)")
        if self.closure_recorded:
            return "an administrative closure is recorded (no scenario may run again in this batch)"
        return None

    def may_activate(self, sid: str) -> bool:
        s = self.scenarios.get(sid)
        return self.stopped_reason is None and (s is None or not s.activation_attempted)

    def ambiguous_activation(self, sid: str) -> bool:
        s = self.scenarios.get(sid)
        return bool(s and s.activation_attempted and s.activation_result is None)

    def disk_event_count(self) -> int:
        """Complete, parseable events currently in the file (a torn last line is not counted)."""
        if not self._exists():
            return 0
        n = 0
        for line in self._read_text().split("\n"):
            if not line.strip():
                continue
            try:
                json.loads(line)
                n += 1
            except ValueError:
                pass
        return n

    def unchanged_on_disk(self) -> bool:
        """False if anything else has written to the run-state file since this process read it."""
        return self.disk_event_count() == len(self.events)

    def deferred_on(self, sid: str, session_date: str) -> bool:
        s = self.scenarios.get(sid)
        return bool(s and session_date in s.deferred_sessions)

    def outcome_of(self, sid: str) -> Optional[str]:
        s = self.scenarios.get(sid)
        return s.outcome if s else None
