"""Immutable batch manifest.

One reviewer approval authorises one manifest, identified by the SHA-256 of
its canonical JSON. The engine refuses to run a manifest whose hash is not
the approved hash, so nothing in it (order, request ids, faults, criteria,
windows, expiry) can be changed after approval without a new approval.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from .specs import SPECS

REQUEST_RE = re.compile(r"^(?P<id>[a-z][a-z0-9]{1,15}):(?P<sym>VZ|KMI|CSX):(?P<min>\d{1,3})(?P<direct>:direct)?$")
FAULT_RE = re.compile(r"^[a-z_]+(:[A-Za-z0-9_\-]+)?$")


class ManifestError(ValueError):
    pass


@dataclass(frozen=True)
class ScenarioRun:
    scenario_id: str           # e.g. "T6"
    request: str               # "t13:VZ:20" (the until= part is added per session by the engine)
    faults: str                # STAGING_FAULTS value, "" for none
    criteria: Tuple[str, ...]  # criterion ids that must all PASS (subset check vs spec)
    accepted_invariant_criteria: Tuple[str, ...] = ()   # reviewer-accepted journal+invariant evidence

    @property
    def request_id(self) -> str:
        return self.request.split(":", 1)[0]


@dataclass(frozen=True)
class Manifest:
    batch_id: str
    candidate_commit: str
    account_suffix: str
    scenarios: Tuple[ScenarioRun, ...]
    batch_expiry_utc: datetime
    max_sessions: int
    max_scenarios_per_session: int
    activation_slots_et: Tuple[str, ...]     # e.g. ("10:15", "13:15"); slot k = k-th scenario of a session
    stop_conditions: Tuple[str, ...]
    raw: str                                 # canonical JSON

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.raw.encode()).hexdigest()


RESTART_ALLOWANCE = timedelta(seconds=90)   # activation write -> bot running (observed 63 s on 4 Dec)
EXPIRY_AFTER_SLOT = timedelta(minutes=30)    # request until= is slot + 30 min


def slot_enters_before_expiry(slot: str) -> bool:
    """True if the bot's first :00/:30 cycle after slot + restart is strictly before slot + 30 min
    (d3befa1 refuses a request when now >= until). 10:15 -> 10:30 < 10:45 ok; 13:00 -> 13:30 >= 13:30 no."""
    from . import nyse
    s = nyse.slot_dt(date(2027, 1, 5), slot)
    return nyse.next_cycle_after(s + RESTART_ALLOWANCE) < s + EXPIRY_AFTER_SLOT


def slot_finishes_before_last_cycle(slot: str) -> bool:
    from . import nyse
    from .specs import CLOSED_BY_MIN
    s = nyse.slot_dt(date(2027, 1, 5), slot)
    return (s + timedelta(minutes=CLOSED_BY_MIN + 15)).time() <= nyse.LAST_CYCLE


def canonical(d: dict) -> str:
    return json.dumps(d, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def load(text: str, approved_sha256: Optional[str] = None, now: Optional[datetime] = None,
         allow_expired: bool = False) -> Manifest:
    """allow_expired (Stage 4): used ONLY by the cron run and the administrative commands, so an
    open CRITICAL keeps repeating, and a batch can be closed, after its expiry. The engine refuses
    to schedule anything at or after expiry (it records an administrative stop instead)."""
    try:
        d = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ManifestError(f"not JSON: {exc}") from exc
    raw = canonical(d)
    m = _build(d, raw)
    if approved_sha256 is not None and m.sha256 != approved_sha256.lower():
        raise ManifestError("manifest hash does not match the approved hash; refusing to run")
    _validate(m, now or datetime.now(timezone.utc), allow_expired)
    return m


def _build(d: dict, raw: str) -> Manifest:
    need = ("batch_id", "candidate_commit", "account_suffix", "scenarios", "batch_expiry_utc",
            "max_sessions", "max_scenarios_per_session", "activation_slots_et", "stop_conditions")
    missing = [k for k in need if k not in d]
    if missing:
        raise ManifestError(f"missing fields: {missing}")
    runs = []
    for s in d["scenarios"]:
        runs.append(ScenarioRun(
            scenario_id=s["scenario_id"], request=s["request"], faults=s.get("faults", ""),
            criteria=tuple(s["criteria"]),
            accepted_invariant_criteria=tuple(s.get("accepted_invariant_criteria", ()))))
    try:
        exp = datetime.fromisoformat(d["batch_expiry_utc"].replace("Z", "+00:00"))
    except ValueError as exc:
        raise ManifestError(f"bad batch_expiry_utc: {exc}") from exc
    if exp.tzinfo is None:
        raise ManifestError("batch_expiry_utc must carry a timezone")
    return Manifest(batch_id=d["batch_id"], candidate_commit=d["candidate_commit"],
                    account_suffix=d["account_suffix"], scenarios=tuple(runs), batch_expiry_utc=exp,
                    max_sessions=int(d["max_sessions"]),
                    max_scenarios_per_session=int(d["max_scenarios_per_session"]),
                    activation_slots_et=tuple(d["activation_slots_et"]),
                    stop_conditions=tuple(d["stop_conditions"]), raw=raw)


def _validate(m: Manifest, now: datetime, allow_expired: bool = False) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_\-]{3,40}", m.batch_id):
        raise ManifestError("bad batch_id")
    if not re.fullmatch(r"[0-9a-f]{7,40}", m.candidate_commit):
        raise ManifestError("bad candidate_commit")
    if m.account_suffix != "N70Z":
        raise ManifestError("account_suffix must be the staging paper account N70Z")
    if not m.scenarios:
        raise ManifestError("no scenarios")
    if m.batch_expiry_utc <= now and not allow_expired:
        raise ManifestError("batch already expired")
    if not 1 <= m.max_scenarios_per_session <= 2:
        raise ManifestError("max_scenarios_per_session must be 1 or 2 (see duration analysis)")
    if len(m.activation_slots_et) < m.max_scenarios_per_session:
        raise ManifestError("not enough activation slots for max_scenarios_per_session")
    if list(m.activation_slots_et) != sorted(m.activation_slots_et):
        raise ManifestError("activation slots must be in time order")
    for slot in m.activation_slots_et:
        if not re.fullmatch(r"(1[0-3]):(00|15|30|45)", slot):
            raise ManifestError(f"activation slot {slot} outside 10:00-13:45 ET")
        if not slot_finishes_before_last_cycle(slot):
            raise ManifestError(f"activation slot {slot}: test_closed would need a bot cycle after 15:30 ET")
        if not slot_enters_before_expiry(slot):
            raise ManifestError(f"activation slot {slot}: the bot's first cycle after the restart is at or "
                                f"after the request expiry (slot + 30 min); the entry would be refused")
    if "any_fail_or_inconclusive_stops_batch" not in m.stop_conditions:
        raise ManifestError("stop condition any_fail_or_inconclusive_stops_batch is mandatory")
    seen_ids, seen_sc = set(), set()
    for r in m.scenarios:
        if r.scenario_id not in SPECS:
            raise ManifestError(f"unknown scenario {r.scenario_id}")
        if r.scenario_id in seen_sc:
            raise ManifestError(f"scenario {r.scenario_id} listed twice")
        seen_sc.add(r.scenario_id)
        mt = REQUEST_RE.match(r.request)
        if not mt or "until=" in r.request:
            raise ManifestError(f"bad request {r.request!r} (form id:SYM:minutes[:direct]; no until=)")
        if r.request_id in seen_ids:
            raise ManifestError(f"request id {r.request_id} reused")
        seen_ids.add(r.request_id)
        spec = SPECS[r.scenario_id]
        if bool(mt.group("direct")) != spec.direct:
            raise ManifestError(f"{r.scenario_id}: direct flag does not match the scenario spec")
        if spec.faults_pattern and not re.fullmatch(spec.faults_pattern, r.faults):
            raise ManifestError(f"{r.scenario_id}: faults {r.faults!r} do not match the spec")
        if not spec.faults_pattern and r.faults:
            raise ManifestError(f"{r.scenario_id}: this scenario takes no faults")
        missing = set(spec.criterion_ids()) - set(r.criteria)
        if missing:
            raise ManifestError(f"{r.scenario_id}: criteria may not be dropped: {sorted(missing)}")
        unknown = set(r.criteria) - set(spec.criterion_ids())
        if unknown:
            raise ManifestError(f"{r.scenario_id}: unknown criteria {sorted(unknown)}")
        bad_inv = set(r.accepted_invariant_criteria) - set(spec.invariant_criterion_ids())
        if bad_inv:
            raise ManifestError(f"{r.scenario_id}: {sorted(bad_inv)} are not invariant-evidence criteria")


def example_manifest(expiry_iso: str = "2027-01-31T21:00:00Z") -> Dict:
    """The provisional sequence (L21 runs in CI, outside the manifest)."""
    def run(sid, req, faults=""):
        return {"scenario_id": sid, "request": req, "faults": faults,
                "criteria": list(SPECS[sid].criterion_ids()), "accepted_invariant_criteria": []}
    return {
        "batch_id": "B2027-01-A",
        "candidate_commit": "d3befa1",
        "account_suffix": "N70Z",
        "scenarios": [run("T6", "t13:VZ:20", "replace_reject:2,sell_lost:1"),
                      run("L24", "t14:VZ:20:direct"),
                      run("T4", "t15:VZ:20", "kill_at:REPRICING"),
                      run("T5", "t16:VZ:20", "db_outage_recorder:67-87")],
        "batch_expiry_utc": expiry_iso,
        "max_sessions": 4,
        "max_scenarios_per_session": 2,
        "activation_slots_et": ["10:15", "13:15"],
        "stop_conditions": ["any_fail_or_inconclusive_stops_batch", "critical_alert_stops_batch",
                            "production_fingerprint_change_stops_batch"],
    }


def scenario_list(m: Manifest) -> List[str]:
    return [r.scenario_id for r in m.scenarios]
