"""Read-only dry run (Phase 3A).

A dry run validates the manifest and its hash, the configuration, the schedule and (when
read-only adapters are supplied) the account/environment guards and the preflight checks.
It never:
  * requires or honours ORCH_LIVE;
  * writes Railway variables, activates a request, or redeploys anything;
  * submits, cancels or closes broker orders (the Alpaca client has no such calls at all);
  * writes to the database (the DB reader is read-only and SELECT-only);
  * sends Telegram messages or calls Healthchecks (no notifier is ever constructed);
  * creates, writes or changes the persistent run-state file.

Enforcement is structural, not by convention: every adapter handed to the engine is wrapped
in ReadOnlyProxy, which exposes ONLY an explicit allowlist of read methods. Any other
attribute (upsert_test_variables, append, report, hc_*, ...) raises DryRunViolation before
anything reaches the wrapped object, so even an unexpected execution path cannot mutate.
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional

from . import manifest as mf
from . import nyse
from .runstate import RunState, RunStateError, ScenarioState
from .specs import INVARIANT, LOG, SPECS

BRISBANE = timedelta(hours=10)

ALPACA_READS = frozenset({"verify_account", "orders", "open_orders", "position", "positions", "fills",
                          "order_by_client_id", "account_masked"})
DB_READS = frozenset({"state", "schema_objects", "request_events", "buy_decisions_since", "journal",
                      "lease_events", "ledger", "fingerprint_ok"})
RAILWAY_READS = frozenset({"project_token", "latest_deployment", "deployment_status", "deployment_logs",
                           "test_variables", "verified_test_variables", "expected_ids"})
STATE_READS = frozenset({"scenarios", "events", "batch_stopped", "stopped_reason", "implied_stop", "may_activate", "ambiguous_activation",
                         "outcome_of", "deferred_on", "batch_id", "manifest_sha256", "torn_tail"})
MUTATION_WORDS = ("upsert", "append", "write", "report", "hc_", "flush", "send", "submit", "cancel",
                  "replace", "close", "liquidate", "delete", "post", "put", "patch", "redeploy", "restart")


class DryRunViolation(RuntimeError):
    """A dry run tried to reach something that is not an allowlisted read."""


class ReadOnlyProxy:
    def __init__(self, target, allowed: Iterable[str], name: str):
        object.__setattr__(self, "_t", target)
        object.__setattr__(self, "_allowed", frozenset(allowed))
        object.__setattr__(self, "_name", name)

    def __getattr__(self, item):
        if item not in self._allowed:
            raise DryRunViolation(f"dry run: {self._name}.{item} is not an allowlisted read")
        return getattr(self._t, item)

    def __setattr__(self, key, value):
        raise DryRunViolation(f"dry run: setting {self._name}.{key} is not allowed")


class ReadOnlyRunState:
    """Reads an existing run-state log (if any) without creating directories or files."""

    def __init__(self, path: Optional[str], batch_id: str, manifest_sha256: str):
        self.batch_id, self.manifest_sha256 = batch_id, manifest_sha256
        self.events: List[dict] = []
        self.scenarios: Dict[str, ScenarioState] = {}
        self.batch_stopped: Optional[str] = None
        self.torn_tail = False
        self.note = "no run-state file"
        if path and os.path.isfile(path):
            # Reuse RunState's parser on an in-memory copy; RunState itself would makedirs.
            shadow = RunState.__new__(RunState)
            shadow.path, shadow.batch_id, shadow.manifest_sha256 = path, batch_id, manifest_sha256
            shadow.dir_fd = None
            shadow.implied_stop = None
            shadow.events, shadow.scenarios, shadow.batch_stopped, shadow.torn_tail = [], {}, None, False
            shadow._load()                                   # read-only: opens the file for reading
            self.events, self.scenarios, self.batch_stopped = shadow.events, shadow.scenarios, shadow.batch_stopped
            if shadow.batch_stopped is None and shadow.implied_stop:
                self.batch_stopped = RunState.stopped_reason.fget(shadow)
            self.torn_tail = shadow.torn_tail
            self.note = f"read {len(self.events)} events (unchanged)"

    @property
    def stopped_reason(self) -> Optional[str]:
        return self.batch_stopped

    may_activate = RunState.may_activate
    ambiguous_activation = RunState.ambiguous_activation
    outcome_of = RunState.outcome_of
    deferred_on = RunState.deferred_on


def _times(dt: datetime) -> Dict[str, str]:
    utc = dt.astimezone(timezone.utc)
    return {"et": dt.astimezone(nyse.ET).strftime("%Y-%m-%d %H:%M ET"),
            "utc": utc.strftime("%Y-%m-%dT%H:%MZ"),
            "brisbane": (utc + BRISBANE).strftime("%Y-%m-%d %H:%M AEST")}


def next_sessions(start: date, n: int = 5) -> List[date]:
    out, d = [], start
    while len(out) < n:
        if nyse.eligible(d):
            out.append(d)
        d += timedelta(days=1)
    return out


def dry_run(manifest_text: str, approved_sha256: Optional[str], env: Dict[str, str],
            now: Optional[datetime] = None, adapters: Optional[dict] = None,
            state_path: Optional[str] = None) -> dict:
    """Returns a JSON-able report. 'ok' is False if any blocker was found."""
    from .__main__ import FORBIDDEN, REQUIRED, STAGING_PROJECT_ID       # single source of truth for names
    now = now or datetime.now(timezone.utc)
    rep: dict = {"mode": "DRY RUN (read-only)", "at": now.isoformat(), "blockers": [], "notes": []}
    B, N = rep["blockers"], rep["notes"]

    # 1. Manifest + hash ---------------------------------------------------------------
    try:
        m = mf.load(manifest_text, None, now=now)
    except mf.ManifestError as exc:
        rep["manifest"] = {"valid": False, "error": str(exc)}
        B.append(f"manifest invalid: {exc}")
        rep["ok"] = False
        return rep
    rep["manifest"] = {"valid": True, "batch_id": m.batch_id, "sha256": m.sha256,
                       "scenarios": mf.scenario_list(m), "slots_et": list(m.activation_slots_et),
                       "expiry_utc": m.batch_expiry_utc.isoformat()}
    if not approved_sha256:
        rep["hash"] = "no approved hash supplied"
        B.append("no approved manifest hash supplied")
    elif approved_sha256 != m.sha256:
        rep["hash"] = "MISMATCH"
        B.append("manifest hash does not match the approved hash")
    else:
        rep["hash"] = "matches approved hash"

    # 2. Configuration (names only; values are never read into the report) ------------
    missing = [k for k in REQUIRED if not env.get(k)]
    rep["config"] = {"required_missing": missing,
                     "ORCH_LIVE": "set (ignored by dry run)" if env.get("ORCH_LIVE") else "not set (correct)",
                     "ORCH_NOTIFY": "set (ignored by dry run: nothing is sent)" if env.get("ORCH_NOTIFY")
                     else "not set"}
    if missing:
        B.append(f"missing configuration: {missing}")
    forbidden = [k for k in FORBIDDEN if env.get(k)]
    rep["config"]["forbidden_present"] = forbidden
    if forbidden:
        B.append(f"full-access Alpaca key variables present (remove them): {forbidden}")
    pid = env.get("ORCH_STAGING_PROJECT_ID")
    if pid and pid != STAGING_PROJECT_ID:
        B.append("ORCH_STAGING_PROJECT_ID is not the staging project")
    rep["config"]["staging_project_guard"] = ("ok" if pid == STAGING_PROJECT_ID else
                                              "not configured" if not pid else "REFUSED")

    # 3. Schedule ------------------------------------------------------------------------
    today = now.astimezone(nyse.ET).date()
    first_slot = m.activation_slots_et[0]
    sessions = [s for s in next_sessions(today, 10)
                if nyse.slot_dt(s, first_slot) - timedelta(minutes=10) > now          # preflight still ahead
                and nyse.slot_dt(s, "16:00").astimezone(timezone.utc) <= m.batch_expiry_utc][:m.max_sessions + 2]
    rep["schedule"] = {"today_eligible": nyse.eligible(today), "next_sessions": [str(s) for s in sessions],
                       "slots": []}
    first = sessions[0] if sessions else today
    for k, hhmm in enumerate(m.activation_slots_et[:m.max_scenarios_per_session]):
        slot = nyse.slot_dt(first, hhmm)
        until = slot + mf.EXPIRY_AFTER_SLOT
        rep["schedule"]["slots"].append({
            "index": k, "slot": hhmm, "on": str(first),
            "preflight_start": _times(slot - timedelta(minutes=10)), "activation": _times(slot),
            "first_bot_cycle": _times(nyse.next_cycle_after(slot + mf.RESTART_ALLOWANCE)),
            "request_until": "until=" + nyse.until_utc_str(until),
            "enters_before_expiry": mf.slot_enters_before_expiry(hhmm),
            "finishes_before_last_cycle": mf.slot_finishes_before_last_cycle(hhmm)})
    if not sessions:
        B.append("no eligible session before the batch expiry")

    # 4. Scenario plan -------------------------------------------------------------------
    plan = []
    for r in m.scenarios:
        sp = SPECS[r.scenario_id]
        inv = [c.cid for c in sp.criteria if c.evidence == INVARIANT]
        logc = [c.cid for c in sp.criteria if c.evidence == LOG]
        item = {"scenario": r.scenario_id, "request": r.request, "faults": r.faults or "",
                "runnable_unattended": sp.runnable_unattended, "invariant_criteria": inv,
                "invariant_accepted": list(r.accepted_invariant_criteria), "log_criteria": logc}
        if not sp.runnable_unattended:
            B.append(f"{r.scenario_id} is not runnable unattended")
        if set(inv) - set(r.accepted_invariant_criteria):
            N.append(f"{r.scenario_id}: INVARIANT criteria {sorted(set(inv) - set(r.accepted_invariant_criteria))} "
                     "not accepted in the manifest -> they would be INCONCLUSIVE")
        if logc:
            B.append(f"{r.scenario_id}: LOG criteria {logc} have no validated evidence mechanism")
        plan.append(item)
    rep["plan"] = plan

    # 5. Run state (read-only) ---------------------------------------------------------
    try:
        st = ReadOnlyRunState(state_path, m.batch_id, m.sha256)
        rep["run_state"] = {"note": st.note, "batch_stopped": st.batch_stopped,
                            "outcomes": {k: v.outcome for k, v in st.scenarios.items()}}
        if st.batch_stopped:
            B.append(f"batch already stopped: {st.batch_stopped}")
        from .engine import TERMINAL_OUTCOMES
        incomplete = sorted(k for k, v in st.scenarios.items()
                            if v.activation_attempted and v.outcome not in TERMINAL_OUTCOMES)
        rep["run_state"]["incomplete_activations"] = incomplete
        if incomplete:
            B.append(f"R4: activated scenario(s) without terminal outcome {incomplete} - a live run would "
                     "halt CRITICAL; human review required")
        if st.torn_tail:
            B.append("R4: run-state file ends with a torn record - human review required")
    except RunStateError as exc:
        st = None
        rep["run_state"] = {"error": str(exc)}
        B.append(f"run state unreadable: {exc}")

    # 6. Guards + preflight through read-only proxies -------------------------------------
    if adapters is None:
        rep["guards"] = rep["preflight"] = "skipped: no read-only adapters supplied"
        N.append("account/environment guards and preflight not exercised (no adapters)")
    elif st is not None:
        from .engine import Deps, Engine
        alp = ReadOnlyProxy(adapters["alpaca"], ALPACA_READS, "alpaca")
        dbr = ReadOnlyProxy(adapters["db"], DB_READS, "db")
        rwy = ReadOnlyProxy(adapters["railway"], RAILWAY_READS, "railway")
        stp = ReadOnlyProxy(st, STATE_READS, "run_state")
        deny = ReadOnlyProxy(object(), (), "notifier")             # every notifier call is refused
        deps = Deps(alpaca=alp, db=dbr, railway=rwy, notifier=deny, state=stp, now=lambda: now,
                    sleep=_no_sleep, evidence_sink=_no_evidence)
        eng = Engine(m, deps)
        try:
            acct = alp.verify_account()
            rep["guards"] = {"account": acct.get("account"), "account_guard": "ok"}
        except Exception as exc:  # noqa: BLE001 - reported, never retried
            rep["guards"] = {"account_guard": f"FAILED: {exc}"}
            B.append(f"account guard: {exc}")
        nxt = next((r for r in m.scenarios if st.outcome_of(r.scenario_id) is None), None)
        if nxt is None:
            rep["preflight"] = "no pending scenario"
        else:
            pre = eng.preflight(nxt)
            rep["preflight"] = {"scenario": nxt.scenario_id, "failures": pre["failures"],
                                "checks": json.loads(json.dumps(pre["checks"], default=str))}
            B.extend(f"preflight {nxt.scenario_id}: {f}" for f in pre["failures"])
    rep["ok"] = not B
    return rep


def _no_sleep(_s: float) -> None:
    raise DryRunViolation("dry run: waiting/scheduling is not performed")


def _no_evidence(_ev: dict) -> None:
    raise DryRunViolation("dry run: evidence writing is not performed")
