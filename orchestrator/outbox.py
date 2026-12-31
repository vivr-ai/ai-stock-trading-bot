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

Stage 4 (plan rev. 4 §5.3, §6; operator decisions D4, D5):
  * cadence per OPEN condition and invocation: CRITICAL repeats on EVERY invocation, both channels,
    whatever the providers answered before; ACTION_REQUIRED (Category A only) gets one silent
    Telegram reminder at the first invocation of each NYSE session day;
  * operator_ack {condition_id, operator, note, duplicate} is recorded here only. It has NO effect
    on cadence, severity, category, closure or resumption (D4: recorded, not suppressing);
  * a batch_closed record closes the conditions it lists only while it is VALID (§6.1): the last
    run-state event, no torn tail, the approved manifest, closed_conditions = every condition open
    before it, acknowledged_incomplete = incomplete_activations(). A closure followed by any event
    is invalid and gets its own CRITICAL condition ("closure_invalid"); it closes nothing.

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

from . import nyse
from .runstate import is_implied_stop, legacy_event_id

logger = logging.getLogger(__name__)

PENDING_STATUSES = frozenset({"failed", "unknown", "not_attempted"})
CLOSURE_TYPE = "ADMINISTRATIVE \u2014 OPERATOR-ATTESTED"
CLOSURE_VERIFICATION = "none performed by the orchestrator"
ATTESTATION_BASIS = "OPERATOR ATTESTATION \u2014 not independently verified"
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


def derive_conditions(batch_id: str, events: List[dict], closure_followed_end: bool = False) -> List[Condition]:
    """Deterministic: the same events always give the same conditions, in event order.
    A batch_closed followed by any later event (or, with closure_followed_end, the last event when
    it is a batch_closed) is invalid and yields a CRITICAL/B closure_invalid condition."""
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
        elif k == "batch_closed":
            if i < len(events) - 1 or closure_followed_end:
                cid = f"{batch_id}:{eid}"
                conds[cid] = Condition(cid, eid, "closure_invalid", "-", "CRITICAL", "B",
                                       "administrative closure record is invalid (later run-state events, torn "
                                       "record, or wrong condition/acknowledgement set); it closes nothing",
                                       repeats_each_invocation=True)
                by_event[eid] = cid
        elif k == "closure_invalid":
            target = ev.get("closure_event_id")
            if target in by_event:
                c = conds[by_event[target]]
                if ev.get("problems"):
                    c.what = f"administrative closure record is invalid: {'; '.join(map(str, ev['problems']))}"
                by_event[eid] = c.condition_id
    return list(conds.values())


def last_closure_index(events: List[dict]) -> Optional[int]:
    return next((i for i in range(len(events) - 1, -1, -1) if events[i].get("kind") == "batch_closed"), None)


def required_closure_set(batch_id: str, events_before: List[dict]) -> List[str]:
    """Every condition open before a closure written after `events_before` (none is closed earlier:
    an earlier closure is followed by events, so it is invalid and closes nothing)."""
    return sorted(c.condition_id for c in derive_conditions(batch_id, events_before, closure_followed_end=True))


def closure_problems(batch_id: str, events: List[dict], torn_tail: bool, approved_sha256: str,
                     incomplete: List[str]) -> Optional[List[str]]:
    """None: no closure recorded. []: the last closure is VALID (§6.1). Otherwise the problems."""
    idx = last_closure_index(events)
    if idx is None:
        return None
    c, problems = events[idx], []
    if idx != len(events) - 1:
        problems.append("run-state events follow the closure")
    if torn_tail:
        problems.append("the run-state file ends with a torn record")
    if c.get("manifest") != approved_sha256:
        problems.append("closure manifest does not match the approved manifest")
    if sorted(c.get("closed_conditions") or []) != required_closure_set(batch_id, events[:idx]):
        problems.append("closed_conditions is not exactly the set of conditions open before the closure")
    if sorted(c.get("acknowledged_incomplete") or []) != sorted(incomplete):
        problems.append("acknowledged_incomplete does not equal the incomplete activations")
    att = c.get("attestations") or []
    if (c.get("closure_type") != CLOSURE_TYPE or c.get("verification") != CLOSURE_VERIFICATION or len(att) != 3
            or any(a.get("basis") != ATTESTATION_BASIS or not a.get("confirmed_at") for a in att)):
        problems.append("closure record is not a complete operator-attested closure")
    return problems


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
    target = ev.get("stop_of") or ev.get("closure_event_id")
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

    def deliver_pending(self, notifier, make_msg, exclude: Iterable[str] = ()) -> Dict[str, Dict[str, str]]:
        """At most one attempt per nid per invocation, for channels whose latest status is
        failed / unknown / not_attempted (an intent without a result counts as unknown).
        `exclude`: condition ids closed by a valid closure (no further delivery of any kind)."""
        done: Dict[str, Dict[str, str]] = {}
        excluded = set(exclude)
        for nid, st in self._latest_status(self.records()).items():
            if nid in self._attempted_now or st["intent"].get("condition_id") in excluded:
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


    # ---- Stage 4: cadence (plan rev. 4 §5.3) and acknowledgements (D4) -----------------------
    def apply_cadence(self, conds: Iterable[Condition], notifier, make_msg, render,
                      session_day: Optional[str]) -> Dict[str, Dict[str, str]]:
        """For each OPEN condition: CRITICAL -> a repeat on every invocation, both channels,
        regardless of earlier acceptance (not when its initial was created by this invocation);
        ACTION_REQUIRED/A -> one silent reminder at the first invocation of each NYSE session day
        (`session_day`, ET date; None on non-session days), not on the day of its initial.
        Acknowledgements are deliberately NOT consulted (D4)."""
        intents = self.intents()
        out: Dict[str, Dict[str, str]] = {}
        for c in conds:
            initial = (intents.get(f"{c.condition_id}:initial") or [None])[0]
            message = initial["message"] if initial else render(c)
            if c.severity == "CRITICAL":
                if initial is not None and initial.get("invocation_id") == self.inv:
                    continue
                purpose = f"repeat:{self.inv}"
            elif session_day is not None:
                created = _et_date(initial.get("t")) if initial else None
                purpose = f"reminder:{session_day}"
                if created == session_day or f"{c.condition_id}:{purpose}" in intents:
                    continue
            else:
                continue
            if f"{c.condition_id}:{purpose}" in intents:
                continue
            out[f"{c.condition_id}:{purpose}"] = self.send(c, purpose, message, notifier, make_msg)
        return out

    def acks(self) -> List[dict]:
        return [r for r in self.records() if r.get("kind") == "operator_ack"]

    def record_ack(self, condition_id: str, operator: dict, note: str) -> dict:
        dup = any(a.get("condition_id") == condition_id for a in self.acks())
        return self.j.append({"kind": "operator_ack", "t": self._clock().isoformat(), "batch_id": self.batch_id,
                              "condition_id": condition_id, "operator": operator, "note": note,
                              "duplicate": dup, "invocation_id": self.inv,
                              "effect": "recorded only: no effect on alert cadence, severity, category, "
                                        "closure or resumption (operator decision D4)"})


def _et_date(iso: Optional[str]) -> Optional[str]:
    try:
        return str(datetime.fromisoformat(str(iso)).astimezone(nyse.ET).date())
    except (TypeError, ValueError):
        return None


def message_dict(msg) -> dict:
    return asdict(msg)
