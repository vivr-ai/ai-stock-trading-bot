"""Stage 2 (plan rev. 4 §4): durable notification outbox, kept SEPARATE from the run state.

Records (append-only JSONL, fsync per record, `notify-<batch_id>.jsonl` beside the run state):
  notify_intent {nid, attempt, condition_id, source_event_id, severity, category, channels, message, purpose}
  notify_result {nid, attempt, channel, status, detail}
      status: accepted | failed | unknown | not_attempted
  "accepted" means a provider took the message. It NEVER means a person received, heard, read or
  acknowledged it. detail holds an HTTP status class or an exception type only; never a URL,
  token or response body.

Conditions (§4.1, approach A): one condition per alert-generating source event
(condition_id = "<batch>:<source event_id>"), except
  * repeated recovery_halt events with the SAME key (sorted incomplete scenarios, torn flag)
    belong to the condition of the first such halt (one per invocation is expected);
  * a batch_stopped carrying stop_of=<event_id> belongs to that implied-stop event's condition.

Crash consistency (§4.2): source event (run state) -> intent -> provider call -> result.
  * source without intent -> reconcile() recreates the intent deterministically (same nid);
  * intent without result -> "unknown" -> re-attempted at most once per invocation;
  * a duplicate delivery is possible after "unknown" and is labelled "<nid> attempt <n>".
Duplicates are tolerated; silent loss is not.

A damaged line in THIS journal is skipped (logged). That can only cause a re-created intent
(a duplicate alert) or a re-attempt, never a lost alert, and it can never affect the run state.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from .runstate import is_implied_stop, legacy_event_id

logger = logging.getLogger(__name__)

PENDING_STATUSES = frozenset({"failed", "unknown", "not_attempted"})
CHANNELS_CRITICAL = ("telegram", "healthchecks")
CHANNELS_DEFAULT = ("telegram",)


# ---- append-only journal -------------------------------------------------------------------
class JsonlJournal:
    def __init__(self, name: str, dir_fd: Optional[int] = None, directory: Optional[str] = None):
        if dir_fd is not None and "/" in name:
            raise ValueError("with dir_fd the journal name must be a bare file name")
        self.name, self.dir_fd = name, dir_fd
        self.path = name if dir_fd is not None else os.path.join(directory or ".", name)

    def _open(self, flags: int) -> int:
        if self.dir_fd is not None:
            return os.open(self.name, flags | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=self.dir_fd)
        return os.open(self.path, flags, 0o600)

    def load(self) -> List[dict]:
        try:
            fd = self._open(os.O_RDONLY)
        except FileNotFoundError:
            return []
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            text = f.read()
        out = []
        for n, line in enumerate(text.split("\n"), 1):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                logger.warning("notify journal: skipping an unreadable line %d (torn or damaged)", n)
                continue
            if isinstance(rec, dict):
                out.append(rec)
        return out

    def append(self, rec: dict) -> dict:
        line = json.dumps(rec, sort_keys=True, default=str)
        fd = self._open(os.O_RDWR | os.O_CREAT | os.O_APPEND)
        try:
            size = os.fstat(fd).st_size
            lead = "\n" if size > 0 and os.pread(fd, 1, size - 1) != b"\n" else ""
            data = memoryview((lead + line + "\n").encode("utf-8"))
            while data:
                data = data[os.write(fd, data):]
            os.fsync(fd)
        finally:
            os.close(fd)
        return rec


# ---- conditions -------------------------------------------------------------------------------
@dataclass
class Condition:
    condition_id: str
    source_event_id: str
    kind: str                      # recovery_halt / batch_stopped / <implied-stop kind> / runstate_unreadable ...
    scenario_id: str
    severity: str
    category: Optional[str]        # set by Stage 3 classification; None = unclassified
    what: str
    repeats_each_invocation: bool = False
    message: Dict[str, object] = field(default_factory=dict)


def _eid(ev: dict, index: int) -> str:
    return ev.get("event_id") or legacy_event_id(ev, index)


def r4_key(ev: dict) -> str:
    return json.dumps({"scenarios": sorted(ev.get("scenarios") or []),
                       "torn": any("torn" in str(s) for s in ev.get("scenarios") or [])}, sort_keys=True)


def derive_conditions(batch_id: str, events: List[dict]) -> List[Condition]:
    """Deterministic: the same events always give the same conditions, in event order."""
    conds: Dict[str, Condition] = {}
    by_event: Dict[str, str] = {}              # source event id -> condition id
    r4_first: Dict[str, str] = {}               # r4 key -> condition id
    for i, ev in enumerate(events):
        k, eid = ev.get("kind"), _eid(ev, i)
        if k == "recovery_halt":
            key = r4_key(ev)
            if key in r4_first:
                by_event[eid] = r4_first[key]
                continue
            cid = f"{batch_id}:{eid}"
            r4_first[key] = cid
            conds[cid] = Condition(cid, eid, k, ",".join(ev.get("scenarios") or []), "CRITICAL", "B",
                                   f"orchestrator restarted with activated scenario(s) {ev.get('scenarios')} "
                                   "not finished; test controls may still be armed", repeats_each_invocation=True)
            by_event[eid] = cid
        elif k == "batch_stopped":
            target = ev.get("stop_of")
            if target and target in by_event:
                c = conds[by_event[target]]
                sev, cat = ev.get("severity"), ev.get("category")
                if sev == "ACTION_REQUIRED" and cat == "A":
                    c.severity, c.category = sev, cat          # the stop's own, evidence-based record
                else:
                    c.severity, c.category = "CRITICAL", (cat if cat in ("A", "B") else "B")
                c.what = ev.get("reason") or c.what
                by_event[eid] = c.condition_id
                continue
            cid = f"{batch_id}:{eid}"
            sev, cat = ev.get("severity"), ev.get("category")
            if sev not in ("CRITICAL", "ACTION_REQUIRED") or (sev == "ACTION_REQUIRED" and cat != "A"):
                sev = "CRITICAL"                       # missing/unknown, or not shown flat: Category B
            conds[cid] = Condition(cid, eid, k, str(ev.get("scenario_id") or "-"), sev,
                                   cat if cat in ("A", "B") else "B", ev.get("reason") or "batch stopped")
            by_event[eid] = cid
        elif is_implied_stop(ev):
            cid = f"{batch_id}:{eid}"
            conds[cid] = Condition(cid, eid, k, str(ev.get("scenario_id") or "-"), "CRITICAL", "B",
                                   f"{k} recorded for {ev.get('scenario_id') or '-'}"
                                   + (f" ({ev.get('reason') or ev.get('outcome') or ev.get('result')})"
                                      if (ev.get('reason') or ev.get('outcome') or ev.get('result')) else ""))
            by_event[eid] = cid
    return list(conds.values())


def condition_for_event(batch_id: str, events: List[dict], ev: dict) -> Optional[Condition]:
    idx = next((i for i, e in enumerate(events) if e is ev), None)
    if idx is None:
        idx = next((i for i, e in enumerate(events) if e.get("event_id") and e.get("event_id") == ev.get("event_id")),
                   None)
    if idx is None:
        return None
    eid = _eid(ev, idx)
    conds = derive_conditions(batch_id, events[: idx + 1])
    for c in conds:
        if c.source_event_id == eid:
            return c
    # A repeat (R4 with the same key) or a batch_stopped mapped onto an implied stop:
    target = ev.get("stop_of")
    if ev.get("kind") == "recovery_halt":
        key = r4_key(ev)
        for j, e in enumerate(events[: idx + 1]):
            if e.get("kind") == "recovery_halt" and r4_key(e) == key:
                return next(c for c in conds if c.source_event_id == _eid(e, j))
    if target:
        return next((c for c in conds if c.source_event_id == target), None)
    return None


# ---- delivery adapter -------------------------------------------------------------------------
def _norm(value) -> str:
    if value in ("accepted", "failed", "unknown", "not_attempted"):
        return value
    if value is True or value == "sent":
        return "accepted"
    if value in (False, "fallback"):
        return "failed"
    if value in ("disabled", "queued", "skipped"):
        return "not_attempted"
    return "unknown"


def deliver(notifier, msg, channels: Iterable[str], ref: str, silent: bool = False) -> Dict[str, str]:
    """Per-channel status. Uses Notifier.send_channels when present; minimal test notifiers that
    only offer report()/hc_fail() are mapped conservatively (anything unclear is 'unknown')."""
    channels = list(channels)
    if hasattr(notifier, "send_channels"):
        res = notifier.send_channels(msg, channels, ref=ref, silent=silent)
        return {ch: _norm(res.get(ch)) for ch in channels}
    out: Dict[str, str] = {}
    for ch in channels:
        try:
            if ch == "telegram":
                out[ch] = _norm(notifier.report(msg))
            elif ch == "healthchecks":
                out[ch] = _norm(notifier.hc_fail(f"{msg.scenario_id}: {msg.what}"))
            else:
                out[ch] = "not_attempted"
        except Exception as exc:  # noqa: BLE001 - a raising adapter is an UNKNOWN delivery, never "sent"
            logger.critical("notification adapter raised on %s: %s", ch, type(exc).__name__)
            out[ch] = "unknown"
    return out


def channels_for(severity: str) -> Tuple[str, ...]:
    """Routes (plan rev. 4 §5.2): CRITICAL -> Telegram with sound + Healthchecks /fail;
    ACTION_REQUIRED (only ever Category A) -> Telegram only, silent."""
    return CHANNELS_CRITICAL if severity == "CRITICAL" else CHANNELS_DEFAULT


def is_silent(severity: str) -> bool:
    return severity == "ACTION_REQUIRED"


# ---- the outbox -------------------------------------------------------------------------------
class Outbox:
    def __init__(self, journal: JsonlJournal, batch_id: str, invocation_id: str,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.j, self.batch_id, self.inv, self._clock = journal, batch_id, invocation_id, clock
        self._attempted_now: set = set()

    # records
    def records(self) -> List[dict]:
        return self.j.load()

    def intents(self) -> Dict[str, List[dict]]:
        out: Dict[str, List[dict]] = {}
        for r in self.records():
            if r.get("kind") == "notify_intent":
                out.setdefault(r["nid"], []).append(r)
        return out

    def _latest_status(self, recs: List[dict]) -> Dict[str, Dict[str, object]]:
        """nid -> {"attempt": n, "channels": {ch: status}} for the latest attempt of each nid."""
        latest: Dict[str, Dict[str, object]] = {}
        for r in recs:
            if r.get("kind") == "notify_intent":
                cur = latest.get(r["nid"])
                if cur is None or r["attempt"] >= cur["attempt"]:
                    latest[r["nid"]] = {"attempt": r["attempt"], "intent": r, "has_results": False,
                                        "channels": {ch: "unknown" for ch in r.get("channels", [])}}
        for r in recs:
            if r.get("kind") == "notify_result":
                cur = latest.get(r.get("nid"))
                if cur is not None and r.get("attempt") == cur["attempt"] and r.get("channel") in cur["channels"]:
                    cur["channels"][r["channel"]] = r.get("status", "unknown")
                    cur["has_results"] = True
        return latest

    def has_intent(self, nid: str) -> bool:
        return nid in self.intents()

    def _intent(self, c: Condition, purpose: str, attempt: int, channels: Iterable[str], message: dict) -> dict:
        return self.j.append({"kind": "notify_intent", "t": self._clock().isoformat(), "batch_id": self.batch_id,
                              "nid": f"{c.condition_id}:{purpose}", "attempt": attempt, "purpose": purpose,
                              "condition_id": c.condition_id, "source_event_id": c.source_event_id,
                              "severity": c.severity, "category": c.category, "channels": list(channels),
                              "invocation_id": self.inv, "message": message})

    def _results(self, nid: str, attempt: int, res: Dict[str, str]) -> None:
        for ch, status in res.items():
            self.j.append({"kind": "notify_result", "t": self._clock().isoformat(), "batch_id": self.batch_id,
                           "nid": nid, "attempt": attempt, "channel": ch, "status": status,
                           "invocation_id": self.inv})

    # operations
    def reconcile(self, events: List[dict], render: Callable[[Condition], dict]) -> List[str]:
        """Create the missing `initial` intent of every condition. Idempotent."""
        have = self.intents()
        made = []
        for c in derive_conditions(self.batch_id, events):
            nid = f"{c.condition_id}:initial"
            if nid not in have:
                self._intent(c, "initial", 1, channels_for(c.severity), render(c))
                made.append(nid)
        return made

    def send(self, c: Condition, purpose: str, message: dict, notifier, make_msg) -> Dict[str, str]:
        """Record a new intent for (condition, purpose) and deliver it now."""
        nid = f"{c.condition_id}:{purpose}"
        channels = channels_for(c.severity)
        self._intent(c, purpose, 1, channels, message)
        self._attempted_now.add(nid)
        res = deliver(notifier, make_msg(message), channels, ref=f"{nid} attempt 1", silent=is_silent(c.severity))
        self._results(nid, 1, res)
        return res

    def deliver_pending(self, notifier, make_msg) -> Dict[str, Dict[str, str]]:
        """At most one attempt per nid per invocation, for channels whose latest status is
        failed / unknown / not_attempted (an intent without a result counts as unknown)."""
        done: Dict[str, Dict[str, str]] = {}
        for nid, st in self._latest_status(self.records()).items():
            if nid in self._attempted_now:
                continue
            pend = [ch for ch, s in st["channels"].items() if s in PENDING_STATUSES]
            if not pend:
                continue
            intent = st["intent"]
            if not st["has_results"] and intent.get("invocation_id") == self.inv:
                attempt = int(st["attempt"])              # created by THIS invocation: its first delivery
            else:
                # From an earlier invocation: failed / unknown (incl. a crash mid-delivery). Re-attempt
                # as a new, labelled attempt; a duplicate delivery is possible and acceptable.
                attempt = int(st["attempt"]) + 1
                self.j.append(dict(intent, attempt=attempt, channels=pend, t=self._clock().isoformat(),
                                   invocation_id=self.inv))
            self._attempted_now.add(nid)
            res = deliver(notifier, make_msg(intent["message"]), pend, ref=f"{nid} attempt {attempt}",
                          silent=is_silent(intent.get("severity", "CRITICAL")))
            self._results(nid, attempt, res)
            done[nid] = res
        return done


def message_dict(msg) -> dict:
    return asdict(msg)
