"""Batch executor. Deterministic; every external effect goes through injected
adapters so the whole lifecycle is testable with fakes.

Per scenario (strictly sequential, never concurrent):
  1 fresh preflight  2 previous scenario cleaned  3 ONE activation
  4 broker-first monitoring  5 broker verification  6 cleanup (one call)
  7 DB/journal verification  8 outcome recorded
Only PASS (+ independently confirmed cleanup) lets the next scenario start.
FAIL / INCONCLUSIVE / NOT_RUN / any CRITICAL stops the batch.

Hard rules: no broker writes exist; never redeploy/restart the bot except
through the single cleanup variable write, and never while an exit is
unresolved (position open, or an exit order working); never retry an
ambiguous write; an intent without a result after a restart is AMBIGUOUS.

R16 invariants (Phase 3B2A):
  * Every variable mutation is immediately preceded by a successful, well-formed, identity-
    checked FRESH read (railway.verified_test_variables). A failed, malformed, incomplete or
    wrong-target read means NO write, a durable "mutation_refused" record and a CRITICAL stop.
    Nothing is retried and nothing is inferred to be clear.
  * No no-op mutation: if the fresh values already equal the intended values, nothing is sent.
  * cleanup_verified is recorded ONLY with positive evidence that the bot is running a NEW
    deployment of the right service/environment created after a clear the orchestrator itself
    performed, paused, with an advanced and fresh lease held by that deployment, broker flat.
    Variables found already CLEARED without such a record (someone else cleared them, at an
    unknown time) cannot be proven to have reached the running bot: CRITICAL, no write.
"""
from __future__ import annotations

import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional

from . import nyse
from .alpaca_ro import AccountGuardError, AlpacaReadError, count_orders
from .db_ro import SCHEMA_OBJECTS, DbReadError, copied_count
from .heartbeat import Heartbeat, PhaseOverrun
from .manifest import Manifest, ScenarioRun
from .notify import ACTION_REQUIRED, CRITICAL, RECOVERY_GUIDE, Message
from .outbox import (Condition, JsonlJournal, Outbox, closure_problems, condition_for_event, deliver,
                     derive_conditions, last_closure_index, message_dict)
from .railway_api import (CLEARED, AmbiguousWrite, RailwayError, RailwayRejected, RefusedLocally,
                          activation_values, is_cleared, well_formed)
from .runstate import RunState
from .specs import CLOSED_BY_MIN, ENTRY_BY_MIN, EXIT_START_MIN, SPECS
from .verify import (FAIL, INCONCLUSIVE, PASS, BrokerData, broker_results, journal_results, ledger_results,
                     outcome, ts)

logger = logging.getLogger(__name__)
WORKING = {"new", "accepted", "held", "partially_filled", "pending_new", "accepted_for_bidding",
           "pending_replace", "pending_cancel", "calculated"}
POLL_FAST_S, POLL_SLOW_S = 5, 30
LIVE_GAP_LIMIT_S = 120.0
STARTUP_TIMEOUT_S = 600
LEASE_FRESH_S = 120
PREFLIGHT_LEAD = timedelta(minutes=10)            # preflight starts at slot - 10 (13:05 for 13:15)
PREFLIGHT_START_GRACE = timedelta(seconds=60)
ACTIVATION_GRACE = timedelta(seconds=60)          # no activation later than slot + 60 s
CLOCK_SKEW = timedelta(seconds=60)                # tolerance between our clock and Railway createdAt


@dataclass
class Deps:
    alpaca: object            # AlpacaReadOnly
    db: object                # StagingDbReader
    railway: object           # RailwayStaging
    notifier: object          # Notifier
    state: RunState
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
    sleep: Callable[[float], None] = lambda s: None
    evidence_sink: Callable[[dict], None] = lambda ev: None
    production_ok: Callable[[], Optional[bool]] = lambda: None   # checked by the Claude reporter; hook only
    lock: Optional[object] = None    # orchestrator.lock.ProcessLock; the CLI always supplies one (R5)


TERMINAL_OUTCOMES = frozenset({PASS, FAIL, INCONCLUSIVE, "NOT_RUN"})


class IncompleteActivationHalt(RuntimeError):
    """R4: a scenario was activated and has no terminal outcome. The process must stop and a
    human must review. Carries whether the CRITICAL notification was actually delivered."""

    def __init__(self, scenarios, delivered: dict, recorded: bool):
        self.scenarios, self.delivered, self.recorded = list(scenarios), dict(delivered), recorded
        super().__init__(f"incomplete activated scenario(s) {self.scenarios}; human review required "
                         f"(notification delivered: {self.delivered}; recorded: {recorded})")


class LockNotHeld(RuntimeError):
    pass


class StopBatch(Exception):
    def __init__(self, severity: str, scenario: str, what: str, safe: bool, broker: str):
        super().__init__(what)
        self.severity, self.scenario, self.what, self.safe, self.broker = severity, scenario, what, safe, broker


class Engine:
    def __init__(self, manifest: Manifest, deps: Deps, symbol: str = "VZ"):
        self.m, self.x, self.symbol = manifest, deps, symbol
        self.invocation_id = uuid.uuid4().hex[:12]
        self._outbox: Optional[Outbox] = None
        self.exit_kind = "ok"            # Stage 4: "ok" | "closed" (valid administrative closure)
        self.hb = Heartbeat(deps.notifier, deps.now, self._critical_open)     # Stage 5 (§7.2)

    # ---- Stage 2: notification outbox (separate journal; never touches the run state) ------
    def _ob(self) -> Outbox:
        if self._outbox is None:
            st = self.x.state
            name = f"notify-{self.m.batch_id}.jsonl"
            if getattr(st, "dir_fd", None) is not None:
                j = JsonlJournal(name, dir_fd=st.dir_fd)
            else:
                j = JsonlJournal(name, directory=os.path.dirname(getattr(st, "path", "") or "") or ".")
            self._outbox = Outbox(j, self.m.batch_id, self.invocation_id, clock=self.x.now)
        return self._outbox

    def _render(self, c: Condition) -> dict:
        """Message for a condition reconstructed from durable state (crash before its alert)."""
        return message_dict(Message(
            severity=c.severity, batch_id=self.m.batch_id, scenario_id=c.scenario_id,
            what=f"{c.what} [reconstructed from durable state]", safely_stopped=False,
            broker_state="not checked (reconstructed alert; no broker call)",
            action_required="Check the position and orders in Alpaca and all three staging test variables "
                            f"now; follow {RECOVERY_GUIDE} (sections F and I)",
            evidence_ref=f"run-state log for {self.m.batch_id}"))

    @staticmethod
    def _make_msg(d: dict) -> Message:
        """Rebuild a journalled message for a retry. Phase 3D: a record missing fields (written by
        an older runner) is completed with safe CRITICAL defaults instead of raising, which used
        to abort the whole outbox cycle (no retries, no CRITICAL repeats) on every later run."""
        d = d if isinstance(d, dict) else {}
        defaults = {"severity": CRITICAL, "batch_id": "-", "scenario_id": "-",
                    "what": "(alert text not recorded)", "safely_stopped": False, "broker_state": "not checked",
                    "action_required": f"Follow {RECOVERY_GUIDE}", "evidence_ref": "notification journal"}
        return Message(**{k: d.get(k, defaults.get(k)) for k in Message.__dataclass_fields__})

    def _critical_open(self) -> bool:
        """True while any open condition is CRITICAL: no success ping may be sent (§5.2)."""
        try:
            return any(c.severity == CRITICAL for c in derive_conditions(self.m.batch_id, self.x.state.events))
        except Exception:  # noqa: BLE001 - if unknown, treat as open: never ping falsely healthy
            return True

    def _tick(self, sid: str) -> None:
        """One bounded-loop iteration completed: progress ping (throttled) or phase overrun."""
        try:
            self.hb.iteration_completed()
        except PhaseOverrun as exc:
            self.x.state.append("phase_overrun", scenario_id=sid, phase=exc.phase,
                                deadline=exc.deadline.isoformat(), at=exc.now.isoformat())
            raise StopBatch(CRITICAL, sid, f"phase {exc.phase} overran its deadline "
                                           f"({exc.deadline.isoformat()}); the orchestrator may be stuck", False,
                            self._broker_line())

    def _session_day(self) -> Optional[str]:
        today = self.x.now().astimezone(nyse.ET).date()
        return str(today) if nyse.eligible(today) else None

    def _outbox_cycle(self) -> None:
        """Every invocation (precedence step 5): recreate missing initial intents, retry
        failed/unknown deliveries, then apply the cadence to every open condition (Stage 4: CRITICAL
        repeats every invocation; ACTION_REQUIRED/A one silent reminder per NYSE session day).
        A notification-journal failure is logged and never blocks the safety flow."""
        try:
            ob = self._ob()
            ob.reconcile(self.x.state.events, self._render)
            ob.deliver_pending(self.x.notifier, self._make_msg)
            ob.apply_cadence(derive_conditions(self.m.batch_id, self.x.state.events), self.x.notifier,
                             self._make_msg, self._render, self._session_day())
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.critical("notification outbox unavailable (%s); alerts this run are NOT journalled",
                            type(exc).__name__)

    def _alert(self, ev: Optional[dict], msg: Message) -> Dict[str, str]:
        """Alert for a durable source event. Returns per-channel status."""
        try:
            ob = self._ob()
            c = condition_for_event(self.m.batch_id, self.x.state.events, ev) if ev is not None else None
            if c is None:
                raise ValueError("no condition for the source event")
            c.severity = msg.severity                # = the severity just persisted (immutable from here)
            if not ob.has_intent(f"{c.condition_id}:initial"):
                purpose = "initial"
            elif c.severity == CRITICAL:
                purpose = f"repeat:{self.invocation_id}"
                nid, init_nid = f"{c.condition_id}:{purpose}", f"{c.condition_id}:initial"
                if ob.has_intent(nid) or ob.intents()[init_nid][0].get("invocation_id") == self.invocation_id:
                    # already alerted for this condition in THIS invocation: at most one alert per run
                    latest = ob._latest_status(ob.records())
                    return dict(latest.get(nid, latest[init_nid])["channels"])
            else:
                return ob.deliver_pending(self.x.notifier, self._make_msg).get(f"{c.condition_id}:initial", {})
            return ob.send(c, purpose, message_dict(msg), self.x.notifier, self._make_msg)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.critical("notification outbox unavailable (%s); sending this alert UNJOURNALLED",
                            type(exc).__name__)
            channels = ("telegram", "healthchecks") if msg.severity == CRITICAL else ("telegram",)
            return deliver(self.x.notifier, msg, channels, ref="unjournalled")

    # ---- entry point -------------------------------------------------------------
    def run_today(self) -> str:
        """Called by the cron run. Returns a short status string.
        Raises IncompleteActivationHalt (R4) before ANY scheduling decision if durable state
        shows an activated scenario without a terminal outcome."""
        self._require_lock()
        closed = self._closure_step()          # precedence step 4 (plan rev. 4 §6.2)
        if closed is not None:
            return closed
        self._outbox_cycle()                   # step 5 (and the cadence for every open condition)
        self.recovery_gate()                   # step 6: R4, exit 4
        self.hb.liveness()                     # Stage 5: suppressed while any CRITICAL is open
        st, now = self.x.state, self.x.now()
        if st.stopped_reason:                  # step 7: no scenario, preflight or mutation; exit 8
            return f"batch stopped earlier: {st.stopped_reason}"
        if now >= self.m.batch_expiry_utc:
            self._admin_stop("batch expired")
            return "batch expired"
        today = now.astimezone(nyse.ET).date()
        if not nyse.eligible(today):
            return "not an eligible NYSE session"
        sessions_used = {s.session_date for s in st.scenarios.values() if s.session_date}
        if str(today) not in sessions_used and len(sessions_used) >= self.m.max_sessions:
            self._admin_stop("max_sessions reached")
            return "max sessions reached"
        prev: Optional[ScenarioRun] = None
        for run in self.m.scenarios:
            out = st.outcome_of(run.scenario_id)
            if out == PASS:
                prev = run
                continue
            if out is not None:
                self._admin_stop(f"{run.scenario_id} {out}")
                return f"stopped: {run.scenario_id} {out}"
            if st.ambiguous_activation(run.scenario_id):
                self._stop(StopBatch(CRITICAL, run.scenario_id,
                                     "activation outcome unknown after an orchestrator restart (intent without "
                                     "result); not retried", False, self._broker_line()))
                return "stopped: ambiguous activation"
            if st.deferred_on(run.scenario_id, str(today)):
                return f"{run.scenario_id} deferred to the next eligible session"
            # Restart-safe: count today's activations from durable state, not a loop variable.
            k = self._activations_on(today)
            if k >= self.m.max_scenarios_per_session:
                return "session quota used"
            slot = nyse.slot_dt(today, self.m.activation_slots_et[k])
            try:
                gate = self._start_gate(run, prev, slot)
            except StopBatch as sb:
                self._stop(sb)
                return f"stopped: {sb.scenario} {sb.what}"
            if gate is not None:
                st.append("deferred", scenario_id=run.scenario_id, session_date=str(today), reason=gate,
                          slot=slot.isoformat())
                return f"{run.scenario_id} deferred to the next eligible session: {gate}"
            try:
                result = self._run_scenario(run, today, slot)
            except StopBatch as sb:
                self._stop(sb)
                return f"stopped: {sb.scenario} {sb.what}"
            if result == "DEFERRED":
                return f"{run.scenario_id} deferred to the next eligible session"
            if result != PASS:
                return f"stopped: {run.scenario_id} {result}"
            prev = run
        self.hb.liveness("batch idle/complete")
        return "batch complete" if all(st.outcome_of(r.scenario_id) == PASS for r in self.m.scenarios) else "idle"

    # ---- Stage 4: administrative closure (plan rev. 4 §6.1, §6.2 step 4) ----------------------
    def _closure_step(self) -> Optional[str]:
        """Valid closure: terminal. Nothing is written to the run state; only deliveries for
        conditions NOT closed by it are served (journal only). Invalid closure: recorded once as a
        closure_invalid event (its own CRITICAL condition) and the run continues; it closes nothing."""
        st = self.x.state
        problems = closure_problems(self.m.batch_id, st.events, getattr(st, "torn_tail", False), self.m.sha256,
                                    self.incomplete_activations())
        if problems is None:
            return None
        idx = last_closure_index(st.events)
        closure = st.events[idx]
        if not problems:
            self.exit_kind = "closed"
            self.hb.liveness("liveness: batch closed")
            try:
                self._ob().deliver_pending(self.x.notifier, self._make_msg,
                                           exclude=closure.get("closed_conditions") or [])
            except (OSError, ValueError, KeyError, TypeError) as exc:
                logger.critical("notification outbox unavailable (%s)", type(exc).__name__)
            return (f"batch closed administratively at {closure.get('closed_at')} "
                    "(OPERATOR-ATTESTED, not independently verified); nothing further is done")
        cid = closure.get("event_id")
        if any(e.get("kind") == "closure_invalid" and e.get("closure_event_id") == cid for e in st.events[idx:]):
            return None                         # already recorded; the cadence repeats its alert
        ev = st.append("closure_invalid", closure_event_id=cid, problems=problems)
        self._alert(ev, Message(severity=CRITICAL, batch_id=self.m.batch_id, scenario_id="-",
                                what=f"administrative closure record is invalid: {'; '.join(problems)}; "
                                     "the batch is NOT closed and every open condition stays open",
                                safely_stopped=False, broker_state="not checked (no broker call at this step)",
                                action_required="Review the run state and re-run close-batch if the batch "
                                                f"should be closed; follow {RECOVERY_GUIDE} (section I)",
                                evidence_ref=f"run-state log for {self.m.batch_id}"))
        return None

    # ---- R5 / R4 -----------------------------------------------------------------------
    def _require_lock(self) -> None:
        lk = self.x.lock
        if lk is not None and not getattr(lk, "held", False):
            raise LockNotHeld("the orchestrator process lock is not held; refusing to run")

    def incomplete_activations(self) -> List[str]:
        return sorted(s.scenario_id for s in self.x.state.scenarios.values()
                      if s.activation_attempted and s.outcome not in TERMINAL_OUTCOMES)

    def recovery_gate(self) -> None:
        """R4. Runs before scheduling, preflight or any new scenario. Makes NO Railway or broker
        call, writes no variable, never marks an outcome, never defers, never waits."""
        bad = self.incomplete_activations()
        if getattr(self.x.state, "torn_tail", False):
            bad.append("<run-state file ends with a torn record>")   # a crash mid-write: review it
        if not bad:
            return
        detail = {sid: {"stage": self.x.state.scenarios[sid].stage,
                        "activation_result": self.x.state.scenarios[sid].activation_result}
                  for sid in bad if sid in self.x.state.scenarios}
        recorded, ev = True, None
        try:
            ev = self.x.state.append("recovery_halt", scenarios=bad, detail=detail,
                                     note="activated scenario without terminal outcome; human review required")
        except Exception as exc:  # noqa: BLE001 - halting matters more than recording
            recorded = False
            logger.critical("could not record recovery_halt: %s", type(exc).__name__)
        msg = Message(severity=CRITICAL, batch_id=self.m.batch_id, scenario_id=",".join(bad),
                      what=f"orchestrator restarted with activated scenario(s) {bad} not finished "
                           f"(stages {detail}); test controls may still be armed",
                      safely_stopped=False, broker_state="not checked (recovery gate makes no external calls)",
                      action_required="Check the position and orders in Alpaca and all three staging test "
                                      f"variables now; follow {RECOVERY_GUIDE} (section E, R4)",
                      evidence_ref=f"run-state log for {self.m.batch_id}")
        status = self._alert(ev, msg)          # each invocation: initial, then a repeat (D4)
        delivered = {ch: status.get(ch) == "accepted" for ch in ("telegram", "healthchecks")}
        logger.critical("RECOVERY HALT: %s (provider acceptance %s)", bad, status)
        raise IncompleteActivationHalt(bad, delivered, recorded)

    # ---- start gate (Phase 3A, L24 preflight deadline) ----------------------------------
    def _activations_on(self, today: date) -> int:
        return sum(1 for s in self.x.state.scenarios.values()
                   if s.activation_attempted and s.session_date == str(today))

    def _start_gate(self, run: ScenarioRun, prev: Optional[ScenarioRun], slot: datetime) -> Optional[str]:
        """None = this scenario may start its preflight for this slot; otherwise the deferral reason.

        * The preflight must START within [slot - 10 min, slot - 10 min + PREFLIGHT_START_GRACE]:
          an orchestrator that arrives late (slow previous test, restart) never activates on that slot.
        * The previous scenario in the batch must be PASS with cleanup independently verified
          (cleanup_verified recorded) no later than this slot's preflight start.
        """
        now, deadline = self.x.now(), slot - PREFLIGHT_LEAD
        if prev is not None:
            ps = self.x.state.scenarios.get(prev.scenario_id)
            if ps is None or ps.outcome != PASS:
                return f"previous scenario {prev.scenario_id} is not PASS"
            if not ps.cleanup_verified_at:
                raise StopBatch(ACTION_REQUIRED, run.scenario_id,
                                f"{prev.scenario_id} is PASS but has no recorded cleanup verification; "
                                "not starting", True, self._broker_line())
            if ts(ps.cleanup_verified_at) > deadline:
                return (f"{prev.scenario_id} cleanup verified at {ts(ps.cleanup_verified_at).astimezone(nyse.ET):%H:%M:%S}"
                        f" ET, after the {deadline.astimezone(nyse.ET):%H:%M} ET preflight deadline")
        if now > deadline + PREFLIGHT_START_GRACE:
            return f"preflight start {deadline.astimezone(nyse.ET):%H:%M} ET missed (now " \
                   f"{now.astimezone(nyse.ET):%H:%M:%S} ET)"
        return None

    def _run_scenario(self, run: ScenarioRun, today: date, slot: datetime) -> str:
        spec, st, sid = SPECS[run.scenario_id], self.x.state, run.scenario_id
        if not spec.runnable_unattended:
            st.append("preflight_blocked", scenario_id=sid, reason=spec.blocker)
            raise StopBatch(ACTION_REQUIRED, sid, f"not runnable unattended: {spec.blocker}", True,
                            self._broker_line())
        self._wait_until(slot - PREFLIGHT_LEAD, "wait_preflight", sid)
        late = self._start_gate(run, None, slot)        # re-check after waiting (clock may have moved)
        if late is not None:
            st.append("deferred", scenario_id=sid, session_date=str(today), reason=late, slot=slot.isoformat())
            return "DEFERRED"
        pre = self.preflight(run)
        if pre["failures"]:
            st.append("preflight_blocked", scenario_id=sid, failures=pre["failures"])
            raise StopBatch(ACTION_REQUIRED, sid, f"preflight blocked: {pre['failures']}", True,
                            self._broker_line())
        st.append("preflight_ok", scenario_id=sid, session_date=str(today), checks=pre["checks"])
        self._wait_until(slot, "wait_slot", sid)
        if self.x.now() > slot + ACTIVATION_GRACE:
            st.append("deferred", scenario_id=sid, session_date=str(today),
                      reason="activation window passed after preflight", slot=slot.isoformat())
            return "DEFERRED"
        expiry = slot + timedelta(minutes=30)
        request = f"{run.request}:until={nyse.until_utc_str(expiry)}"
        before = pre["checks"]
        self._activate(sid, request, run.faults, before)
        t_act = self.x.now()
        facts_extra = {}
        if spec.scenario_id == "T5":
            facts_extra["outage_window"] = self._outage_window(run.faults, t_act)
        self._monitor_in_phase(run, spec, t_act, expiry)
        self._cleanup_in_phase(sid, before)
        return self._verify_and_record(run, spec, t_act, facts_extra)

    # ---- preflight ---------------------------------------------------------------
    def preflight(self, run: ScenarioRun) -> dict:
        f, c = [], {}
        try:
            c["account"] = self.x.alpaca.verify_account()
        except (AccountGuardError, AlpacaReadError) as exc:
            return {"failures": [f"account: {exc}"], "checks": c}
        try:
            dep = self.x.railway.latest_deployment()
            c["deployment"] = {"id": dep and dep.get("id"), "status": dep and dep.get("status"),
                               "commit": ((dep or {}).get("meta") or {}).get("commitHash", "")[:7]}
            if not dep or dep.get("status") != "SUCCESS":
                f.append("bot deployment not SUCCESS")
            if c["deployment"]["commit"] and not self.m.candidate_commit.startswith(c["deployment"]["commit"]):
                f.append(f"bot commit {c['deployment']['commit']} != approved {self.m.candidate_commit}")
            v = self.x.railway.test_variables()
            c["controls_cleared"] = is_cleared(v)
            if not c["controls_cleared"]:
                f.append("test controls/faults not cleared")
        except RailwayError as exc:
            f.append(f"railway: {exc}")
        try:
            s = self.x.db.state()
            c["db"] = {k: (str(v) if isinstance(v, datetime) else v) for k, v in s.items()}
            if s["paused"] is not True:
                f.append("bot not paused")
            age = (s["db_now"] - s["lease_renewed_at"]).total_seconds() if s.get("lease_renewed_at") else 1e9
            if age > LEASE_FRESH_S:
                f.append(f"lease not renewing ({age:.0f}s)")
            dep_id = (c.get("deployment") or {}).get("id") or ""
            if dep_id and not str(s.get("lease_holder") or "").startswith(dep_id[:8]):
                f.append("lease holder is not the current bot deployment")
            if s["outstanding_unresolved"] != 0:
                f.append("unresolved ledger records")
            if self.x.db.schema_objects() != SCHEMA_OBJECTS:
                f.append("schema objects missing")
            if self.x.db.request_events(run.request_id) != 0:
                f.append(f"request id {run.request_id} already has journal events")
        except (DbReadError, KeyError, TypeError) as exc:
            f.append(f"db: {exc}")
        try:
            pos, opn = self.x.alpaca.positions(), self.x.alpaca.open_orders()
            c["broker"] = {"positions": len(pos), "open_orders": len(opn)}
            if pos or opn:
                f.append("broker not flat / open orders present")
        except AlpacaReadError as exc:
            f.append(f"broker: {exc}")
        for other in self.m.scenarios:
            s2 = self.x.state.scenarios.get(other.scenario_id)
            if other.scenario_id != run.scenario_id and s2 and s2.stage not in ("DONE", "PENDING"):
                f.append(f"another scenario ({other.scenario_id}) is not finished")
        return {"failures": f, "checks": c}

    # ---- activation (exactly once) ------------------------------------------------
    def _activate(self, sid: str, request: str, faults: str, before: dict) -> None:
        st = self.x.state
        if not st.may_activate(sid):
            raise StopBatch(CRITICAL, sid, "activation already attempted for this scenario; refusing a second",
                            False, self._broker_line())
        if hasattr(st, "unchanged_on_disk") and not st.unchanged_on_disk():
            st.append("state_conflict", scenario_id=sid, reason="run-state file changed underneath this process")
            raise StopBatch(CRITICAL, sid, "run-state file changed underneath this process (another writer?); "
                                           "refusing to activate", True, self._broker_line())
        values = activation_values(request, faults)
        # R16: fresh read immediately before the write (the preflight read may be minutes old).
        v = self._fresh_read(sid, "activation", safe=True)
        if v == values:
            self._refuse_mutation(sid, "activation", "test controls already hold exactly the requested "
                                  "values (armed outside this run?); no-op write refused", safe=False)
        if not is_cleared(v):
            self._refuse_mutation(sid, "activation", "test controls are no longer cleared since preflight",
                                  safe=False)
        st.append("activation_intent", scenario_id=sid, request=request, faults=faults)
        reason = ""
        response, rb = None, None
        try:
            self.x.railway.upsert_test_variables(values)
            response = "true"
            # Verify through a subsequent read. A contradicting read-back is ambiguous. An
            # unavailable read-back after an explicit `true` (operator-approved, 3B2B) is recorded
            # as applied-but-UNVERIFIED: broker-first monitoring continues, later reads may verify
            # it, and the scenario can never be PASS unless it is verified. Never re-sent.
            rb = self._read_back(values)
            if rb == "applied":
                result = "applied"
            elif rb == "unreadable":
                result, reason = "applied", "write returned true; read-back unavailable; activation not verified"
            else:
                result, reason = "ambiguous", f"write returned true but read-back {rb}"
        except AmbiguousWrite as exc:
            # Applied only if the read-back shows exactly our values; anything else (incl. a
            # cleared read-back, which may be stale) stays ambiguous. Never retried.
            response, rb = "ambiguous", self._read_back(values)
            result, reason = ("applied" if rb == "applied" else "ambiguous"), str(exc)
        except RefusedLocally as exc:
            result, reason = "not_applied", f"refused locally (nothing sent): {exc}"
        except RailwayRejected as exc:
            # Definite API rejection - confirmed by read-back, else treated as ambiguous.
            rb = self._read_back(values)
            result = "not_applied" if rb == "not_applied" else "ambiguous"
            reason = f"rejected by API: {exc}; read-back {rb}"
        except RailwayError as exc:
            result, reason = "ambiguous", f"unclassified error: {exc}"
        st.append("activation_result", scenario_id=sid, result=result, reason=reason[:300],
                  response=response, read_back=rb, verified=(result == "applied" and rb == "applied"))
        self._activation_values = {sid: values}
        if result == "not_applied":
            st.append("outcome", scenario_id=sid, outcome="NOT_RUN", reason="activation definitely not applied")
            raise StopBatch(ACTION_REQUIRED, sid, "activation was not applied; nothing is running", True,
                            self._broker_line())
        if result == "ambiguous":
            raise StopBatch(CRITICAL, sid, "activation outcome ambiguous after read-back; NOT retried; "
                                           "backstops own the controls", False, self._broker_line())
        self._await_new_deployment(sid, before)

    # ---- approved 3B2B: later verification of an unverified activation (reads only) ------
    def _activation_unverified(self, sid: str) -> bool:
        s = self.x.state.scenarios.get(sid)
        return bool(s and s.activation_result == "applied" and s.activation_verified is not True)

    def _check_activation(self, sid: str, v: Optional[Dict[str, str]] = None, source: str = "later read") -> None:
        """While an activation is applied-but-unverified: a well-formed, identity-checked read of the
        exact intended values records activation_verified; any other well-formed values are a
        contradiction (CRITICAL, no write). An unavailable read proves nothing and changes nothing."""
        if not self._activation_unverified(sid):
            return
        values = (getattr(self, "_activation_values", None) or {}).get(sid)
        if values is None:
            return                                    # values unknown: stays unverified (never PASS)
        if v is None:
            try:
                v = self.x.railway.verified_test_variables()
            except RailwayError:
                return
        if not well_formed(v):
            return
        if v == values:
            self.x.state.append("activation_verified", scenario_id=sid, source=source)
            return
        self.x.state.append("activation_contradicted", scenario_id=sid, source=source)
        raise StopBatch(CRITICAL, sid, f"activation outcome AMBIGUOUS: {source} contradicts the values "
                                       "Railway confirmed; no further write", False, self._broker_line())

    def _read_back(self, values: Dict[str, str]) -> str:
        """applied / not_applied / ambiguous / unreadable. 'unreadable' never proves anything."""
        try:
            v = self.x.railway.verified_test_variables()
        except RailwayError:
            return "unreadable"
        if not well_formed(v):
            return "unreadable"
        if all(v.get(k, "") == values[k] for k in values):
            return "applied"
        if is_cleared(v):
            return "not_applied"
        return "ambiguous"

    def _await_new_deployment(self, sid: str, before: dict) -> None:
        old = (before.get("deployment") or {}).get("id")
        old_epoch = (before.get("db") or {}).get("lease_epoch")
        deadline = self.x.now() + timedelta(seconds=STARTUP_TIMEOUT_S)
        with self.hb.phase("await_deployment", deadline):
            while self.x.now() < deadline:
                self.x.sleep(POLL_SLOW_S)
                self._tick(sid)
                try:
                    dep = self.x.railway.latest_deployment()
                    s = self.x.db.state()
                except (RailwayError, DbReadError):
                    continue
                if dep and dep.get("id") != old and dep.get("status") == "SUCCESS" and \
                        old_epoch is not None and s.get("lease_epoch", 0) > old_epoch and \
                        str(s.get("lease_holder") or "").startswith(dep["id"][:8]):
                    self.x.state.append("startup_verified", scenario_id=sid, deployment=dep["id"],
                                        lease_epoch=s.get("lease_epoch"))
                    return
        self.x.state.append("startup_unverified", scenario_id=sid)
        # Not proven running. Broker monitoring still decides whether an entry happened.

    # ---- broker-first monitoring --------------------------------------------------
    def _live(self, since: datetime):
        a = self.x.alpaca
        orders = a.orders(self.symbol, since.isoformat(), (self.x.now() + timedelta(minutes=1)).isoformat())
        pos = a.position(self.symbol)
        return orders, pos

    def _monitor_in_phase(self, run: ScenarioRun, spec, t_act: datetime, expiry: datetime) -> None:
        entry_deadline = expiry + timedelta(minutes=5)
        flat_deadline = t_act + timedelta(minutes=EXIT_START_MIN + spec.exit_resolve_min)
        # Phase deadline: past every deadline the monitor enforces itself (the last is "broker
        # unreadable" at flat_deadline + 10 min), so the monitor's own stops always come first.
        with self.hb.phase("monitor", max(entry_deadline, flat_deadline + timedelta(minutes=10))):
            self._monitor(run, spec, t_act, expiry)

    def _monitor(self, run: ScenarioRun, spec, t_act: datetime, expiry: datetime) -> None:
        sid = run.scenario_id
        entry_cid = f"sTEST-{self.symbol}-{run.request_id}"
        entry_deadline = expiry + timedelta(minutes=5)
        flat_deadline = t_act + timedelta(minutes=EXIT_START_MIN + spec.exit_resolve_min)
        unprotected_since: Optional[datetime] = None
        entered = False
        while True:
            now = self.x.now()
            fast = t_act + timedelta(minutes=EXIT_START_MIN - 2) <= now <= flat_deadline
            self.x.sleep(POLL_FAST_S if fast else POLL_SLOW_S)
            self._tick(sid)
            now = self.x.now()
            self._check_activation(sid)                 # reads only; no-op once verified
            try:
                orders, pos = self._live(t_act - timedelta(minutes=5))
            except AlpacaReadError as exc:
                if now > flat_deadline + timedelta(minutes=10):
                    raise StopBatch(CRITICAL, sid, f"broker unreadable past the exit deadline: {exc}", False,
                                    "unknown (broker unreadable)")
                continue
            qty = float((pos or {}).get("qty") or 0)
            named = [o.get("client_order_id") or "" for o in orders]
            if any(c.startswith(spec.forbidden_prefixes) for c in named):
                raise StopBatch(CRITICAL, sid, f"unexpected broker order {[c for c in named if c.startswith(spec.forbidden_prefixes)]}",
                                False, self._broker_line(pos, orders))
            filled_sells = [o for o in orders if o.get("side") == "sell" and o.get("status") == "filled"]
            working_sells_mkt = [o for o in orders if o.get("side") == "sell" and o.get("type") == "market"
                                 and o.get("status") in WORKING]
            if len(filled_sells) > 1 or len(working_sells_mkt) > 1 or qty < 0:
                raise StopBatch(CRITICAL, sid, "possible duplicate sell / short position", False,
                                self._broker_line(pos, orders))
            if not entered:
                entered = any(o.get("client_order_id") == entry_cid for o in orders)
                if not entered and now > entry_deadline:
                    self.x.state.append("not_entered", scenario_id=sid)
                    self._cleanup_in_phase(sid, {})
                    self.x.state.append("outcome", scenario_id=sid, outcome="NOT_RUN")
                    raise StopBatch(ACTION_REQUIRED, sid, "test did not enter before its expiry (NOT RUN); "
                                                          "controls cleared", True, self._broker_line(pos, orders))
                continue
            stop_working = any(o.get("side") == "sell" and o.get("type") in ("stop", "stop_limit")
                               and o.get("status") in WORKING for o in orders)
            if qty > 0 and not stop_working:
                unprotected_since = unprotected_since or now
                if (now - unprotected_since).total_seconds() > LIVE_GAP_LIMIT_S:
                    raise StopBatch(CRITICAL, sid, "position unprotected for more than 120 s", False,
                                    self._broker_line(pos, orders))
            else:
                unprotected_since = None
            open_ours = [o for o in orders if o.get("status") in WORKING]
            if entered and qty == 0 and not open_ours and filled_sells:
                self.x.state.append("broker_flat", scenario_id=sid, at=now.isoformat())
                # Wait past the bot's next cycle so test_closed is recorded before cleanup.
                self._wait_until(nyse.next_cycle_after(now) + timedelta(seconds=60), "monitor", sid)
                return
            if now > flat_deadline:
                raise StopBatch(CRITICAL, sid, "exit not resolved by its deadline (stalled)", False,
                                self._broker_line(pos, orders))

    # ---- R16 helpers ------------------------------------------------------------------
    def _refuse_mutation(self, sid: str, purpose: str, why: str, safe: bool) -> None:
        """No variable write is sent. Durable record + CRITICAL stop. Never retried."""
        try:
            self.x.state.append("mutation_refused", scenario_id=sid, purpose=purpose, reason=why[:300])
        except Exception as exc:  # noqa: BLE001 - stopping matters more than recording
            logger.critical("could not record mutation_refused: %s", type(exc).__name__)
        raise StopBatch(CRITICAL, sid, f"{purpose}: no variable write sent - {why}", safe, self._broker_line())

    def _fresh_read(self, sid: str, purpose: str, safe: bool) -> Dict[str, str]:
        try:
            v = self.x.railway.verified_test_variables()
        except RailwayError as exc:
            self._refuse_mutation(sid, purpose, f"fresh variable read failed: {exc}", safe)
        if not well_formed(v):
            self._refuse_mutation(sid, purpose, "fresh variable read malformed or incomplete", safe)
        return dict(v)

    def _identity_ok(self, dep: Optional[dict]) -> bool:
        try:
            ids = self.x.railway.expected_ids()
        except Exception:  # noqa: BLE001 - unknown target = not established
            return False
        return bool(dep) and dep.get("serviceId") == ids.get("serviceId") and \
            dep.get("environmentId") == ids.get("environmentId")

    def _bot_baseline(self, sid: str, purpose: str) -> dict:
        """Deployment + lease epoch immediately before a cleanup write; without it the cleanup
        could never be verified, so no write is sent."""
        try:
            dep = self.x.railway.latest_deployment()
            s = self.x.db.state()
        except (RailwayError, DbReadError) as exc:
            self._refuse_mutation(sid, purpose, f"pre-write deployment/lease read failed: {exc}", False)
        epoch = (s or {}).get("lease_epoch")
        if not dep or not dep.get("id") or not self._identity_ok(dep) or ts(dep.get("createdAt")) is None \
                or not isinstance(epoch, int) or isinstance(epoch, bool):
            self._refuse_mutation(sid, purpose, "pre-write deployment/lease evidence incomplete or not the "
                                                "bot service/staging environment", False)
        return {"prior_deployment": dep["id"], "prior_created": str(dep.get("createdAt")), "prior_epoch": epoch}

    def _own_clear(self, sid: str) -> Optional[dict]:
        """The latest durable record of a clear THIS orchestrator performed for sid, if any."""
        for ev in reversed(self.x.state.events):
            if ev.get("kind") == "cleanup_result" and ev.get("scenario_id") == sid and ev.get("result") == "applied":
                return ev
        return None

    def _verify_bot_running_cleared(self, sid: str, base: dict, clear_at: datetime) -> None:
        """Records cleanup_verified only with ALL evidence; otherwise cleanup_unverified + CRITICAL."""
        st = self.x.state
        try:
            v = self.x.railway.verified_test_variables()
            dep = self.x.railway.latest_deployment()
            dep2 = self.x.railway.deployment_status(dep["id"]) if dep and dep.get("id") else None
            s = self.x.db.state()
            pos, opn = self.x.alpaca.positions(), self.x.alpaca.open_orders()
        except (RailwayError, DbReadError, AlpacaReadError) as exc:
            st.append("cleanup_unverified", scenario_id=sid, problems=[f"read failed: {exc}"[:300]])
            raise StopBatch(CRITICAL, sid, f"cleanup unverifiable: {exc}", False, "unknown")
        problems = []
        if not well_formed(v) or v != CLEARED:
            problems.append("test variables not exactly CLEARED")
        if not dep or not dep2:
            problems.append("no bot deployment found")
        else:
            if not self._identity_ok(dep) or not self._identity_ok(dep2) or dep2.get("id") != dep.get("id"):
                problems.append("deployment not the bot service / staging environment")
            if dep.get("id") == base.get("prior_deployment"):
                problems.append("no deployment newer than the one running before the clear")
            if dep2.get("status") != "SUCCESS":
                problems.append(f"new deployment status {dep2.get('status')}")
            created, prior = ts(dep2.get("createdAt") or dep.get("createdAt")), ts(base.get("prior_created"))
            if created is None or prior is None:
                problems.append("deployment creation time unavailable")
            elif created <= prior or created < clear_at - CLOCK_SKEW:
                problems.append("deployment information is stale (created before the clear)")
        if s.get("paused") is not True:
            problems.append("bot not confirmed paused")
        epoch = s.get("lease_epoch")
        if not isinstance(epoch, int) or isinstance(epoch, bool) or epoch <= base.get("prior_epoch", 1 << 62):
            problems.append("lease epoch has not advanced")
        if not dep or not str(s.get("lease_holder") or "").startswith(str(dep.get("id"))[:8]):
            problems.append("lease holder is not the new deployment")
        renewed, db_now = s.get("lease_renewed_at"), s.get("db_now")
        if not renewed or not db_now or (db_now - renewed).total_seconds() > LEASE_FRESH_S:
            problems.append("lease not renewing (stale)")
        if pos or opn:
            problems.append("broker not flat")
        if problems:
            st.append("cleanup_unverified", scenario_id=sid, problems=problems)
            raise StopBatch(CRITICAL, sid, f"cleanup verification failed: {problems}", False, self._broker_line())
        st.append("cleanup_verified", scenario_id=sid, deployment=dep["id"], lease_epoch=epoch)

    # ---- cleanup (one write, evidence-verified) ------------------------------------
    def _cleanup_in_phase(self, sid: str, before: dict) -> None:
        # Bounded by the new-deployment wait (600 s) plus the verification reads.
        with self.hb.phase("cleanup", self.x.now() + timedelta(seconds=STARTUP_TIMEOUT_S, minutes=10)):
            self._cleanup(sid, before)

    def _cleanup(self, sid: str, before: dict) -> None:
        st = self.x.state
        # 1 Never while an exit could be unresolved:
        try:
            pos, opn = self.x.alpaca.positions(), self.x.alpaca.open_orders()
        except AlpacaReadError as exc:
            raise StopBatch(CRITICAL, sid, f"cannot confirm flat before cleanup: {exc}", False, "unknown")
        if pos or opn:
            raise StopBatch(CRITICAL, sid, "not flat at cleanup time; controls left as they are", False,
                            self._broker_line())
        # 2 R16: fresh read; a failed read is never "probably clear" and never leads to a write.
        v = self._fresh_read(sid, "cleanup", safe=False)
        if v != CLEARED:
            self._check_activation(sid, v, source="pre-cleanup fresh read")
        if v == CLEARED:
            # 3a Already exactly CLEARED: no write (no-op refused). Verify only against a clear this
            #    orchestrator performed; any other clear has an unknown time, so the running bot
            #    cannot be shown to have received it.
            own = self._own_clear(sid)
            if own is None:
                st.append("cleanup_unverified", scenario_id=sid,
                          problems=["variables already CLEARED but not by this orchestrator; the time of the "
                                    "clear is unknown, so the running deployment cannot be shown to have it"])
                raise StopBatch(CRITICAL, sid, "test variables found already CLEARED by someone else; cleanup "
                                               "not verified and no write sent", False, self._broker_line())
            self._verify_bot_running_cleared(sid, own, ts(own.get("clear_at")) or ts(own.get("t")))
            return
        # 3b One write.
        base = self._bot_baseline(sid, "cleanup")
        intent = st.append("cleanup_intent", scenario_id=sid, **base)
        clear_at = ts(intent["t"])
        try:
            self.x.railway.upsert_test_variables(dict(CLEARED))
        except (AmbiguousWrite, RailwayRejected) as exc:
            if self._read_back(dict(CLEARED)) != "applied":
                raise StopBatch(CRITICAL, sid, f"cleanup outcome not confirmed (controls may still be set): {exc}",
                                True, self._broker_line())
        except RailwayError as exc:
            raise StopBatch(CRITICAL, sid, f"cleanup refused: {exc}", True, self._broker_line())
        st.append("cleanup_result", scenario_id=sid, result="applied", clear_at=intent["t"], **base)
        self._await_new_deployment(sid, {"deployment": {"id": base["prior_deployment"]},
                                         "db": {"lease_epoch": base["prior_epoch"]}})
        self._verify_bot_running_cleared(sid, base, clear_at)

    # ---- verification + outcome ----------------------------------------------------
    def _verify_and_record(self, run: ScenarioRun, spec, t_act: datetime, facts_extra: dict) -> str:
        sid, since = run.scenario_id, t_act - timedelta(minutes=5)
        until = self.x.now() + timedelta(minutes=1)
        results, evidence = [], {"scenario": sid, "request": run.request, "faults": run.faults,
                                 "activated_at": t_act.isoformat(), "limitations": list(spec.limitations)}
        try:
            a = self.x.alpaca
            bd = BrokerData(account_masked=a.verify_account()["account"],
                            orders=a.orders(self.symbol, since.isoformat(), until.isoformat()),
                            fills=a.fills(t_act.astimezone(nyse.ET).date().isoformat()),
                            position=a.position(self.symbol), open_orders=a.open_orders(),
                            symbol=self.symbol, request_id=run.request_id)
            br, facts = broker_results(spec, bd)
            facts.update(facts_extra)
            if spec.scenario_id == "T5":
                from .verify import _t5_broker
                br = [r for r in br if not r.cid.startswith("T5-")] + _t5_broker(bd.orders, bd, facts)
            results += br
            evidence["broker"] = {"orders": bd.orders, "fills": [f for f in bd.fills if f.get("symbol") == self.symbol],
                                  "gap_s": facts.get("gap_s"), "gaps": facts.get("gaps")}
        except (AlpacaReadError, AccountGuardError) as exc:
            facts = {}
            evidence["broker_error"] = str(exc)
        try:
            rows = self.x.db.journal(since, until)
            lease = self.x.db.lease_events(since, until)
            copied = copied_count(lease)
            mine = [r for r in rows if r["journaled_at"] >= t_act - timedelta(minutes=1)]
            report = None if copied is None else {
                "pending_not_replayed": max(0, len(mine) - copied),
                "db_duplicate_ids": len(rows) - len({r["id"] for r in rows})}
            window = [e for e in lease if ts(e.get("ts")) and ts(e.get("ts")) >= t_act]
            results += journal_results(spec, rows, run.request_id, report, lease_events=window)
            results += ledger_results(spec, self.x.db.ledger(since), facts, self.x.db.fingerprint_ok())
            evidence["journal"] = {"rows": len(rows), "copied": copied}
        except DbReadError as exc:
            evidence["db_error"] = str(exc)
        clean = self.x.state.scenarios[sid].stage == "CLEANED"
        from .verify import Result
        results.append(Result("C-CLEANUP", PASS if clean else INCONCLUSIVE, "", "BROKER"))
        act_ok = self.x.state.scenarios[sid].activation_verified is True
        results.append(Result("C-ACTIVATION", PASS if act_ok else INCONCLUSIVE,
                              "" if act_ok else "activation never independently verified", "BROKER"))
        verdict, final = outcome(spec, run.criteria, run.accepted_invariant_criteria, results)
        if not act_ok and verdict == PASS:
            # Approved condition G: Railway's `true` alone is never enough for PASS.
            verdict = INCONCLUSIVE
            final = dict(final)
            final["C-ACTIVATION"] = Result("C-ACTIVATION", INCONCLUSIVE, "activation never independently verified",
                                           "BROKER")
        evidence["criteria"] = {cid: {"status": r.status, "evidence": r.evidence, "detail": r.detail}
                                for cid, r in final.items()}
        evidence["outcome"] = verdict
        self.x.evidence_sink(evidence)
        self.x.state.append("outcome", scenario_id=sid, outcome=verdict)
        if verdict != PASS:
            failing = [cid for cid, r in final.items() if r.status != PASS]
            sev = CRITICAL if (not act_ok) or any(cid in ("C-GAP", "C-ONESELL", "C-FLAT") and final[cid].status == FAIL
                                                  for cid in final) else ACTION_REQUIRED
            self._stop(StopBatch(sev, sid, f"{verdict}: {failing}", True, self._broker_line()))
        return verdict

    # ---- helpers ---------------------------------------------------------------
    def _outage_window(self, faults: str, t_act: datetime):
        a, b = faults.split(":", 1)[1].split("-")
        start = t_act + timedelta(minutes=1, seconds=0)     # bot start-up ~1 min after the write
        return (start + timedelta(minutes=int(a)), start + timedelta(minutes=int(b)))

    def _wait_until(self, t: datetime, phase: Optional[str] = None, sid: str = "-") -> None:
        if phase is None:
            while self.x.now() < t:
                self.x.sleep(min(60.0, max(1.0, (t - self.x.now()).total_seconds())))
            return
        with self.hb.phase(phase, t):
            while self.x.now() < t:
                self.x.sleep(min(60.0, max(1.0, (t - self.x.now()).total_seconds())))
                self._tick(sid)

    def _broker_line(self, pos=None, orders=None) -> str:
        try:
            if pos is None and orders is None:
                p, o = self.x.alpaca.positions(), self.x.alpaca.open_orders()
                return f"{len(p)} position(s), {len(o)} open order(s)"
            q = (pos or {}).get("qty") or 0
            w = [x for x in (orders or []) if x.get("status") in WORKING]
            return f"{self.symbol} qty {q}, {len(w)} working order(s)"
        except Exception:  # noqa: BLE001
            return "unknown (broker unreadable)"

    # ---- Stage 3: evidence-based stop classification (plan rev. 4 §5.1) -------------------
    EVIDENCE_FRESH_S = 60.0
    EVIDENCE_SOURCE = "alpaca GET /v2/account, /v2/positions, /v2/orders?status=open&nested=true&limit=500"

    def _classify_stop(self, requested: str):
        """(final severity, category, evidence). Category A ONLY with fresh, complete evidence of 0
        positions and 0 open orders read now; everything else is B. Final severity is CRITICAL
        unless the site requested ACTION_REQUIRED AND the category is A. Read-only; no mutation."""
        a = self.x.alpaca
        evd = {"complete": False, "positions": None, "open_orders": None, "account": None,
               "read_started": self.x.now().isoformat(), "read_completed": None, "source": self.EVIDENCE_SOURCE,
               "reason": ""}
        t0 = time.monotonic()
        try:
            acct = a.verify_account()                       # the account guard must pass in THIS invocation
            if not (hasattr(a, "positions_strict") and hasattr(a, "open_orders_strict")):
                raise AlpacaReadError("strict broker reads unavailable")
            pos, orders = a.positions_strict(), a.open_orders_strict()
            elapsed = time.monotonic() - t0
            evd.update(positions=len(pos), open_orders=count_orders(orders), account=(acct or {}).get("account"),
                       read_completed=self.x.now().isoformat())
            if elapsed > self.EVIDENCE_FRESH_S:
                evd["reason"] = f"stale: reads took {elapsed:.0f} s"
            else:
                evd["complete"] = True
        except (AccountGuardError, AlpacaReadError) as exc:
            evd["reason"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        category = "A" if (evd["complete"] and evd["positions"] == 0 and evd["open_orders"] == 0) else "B"
        severity = ACTION_REQUIRED if (requested == ACTION_REQUIRED and category == "A") else CRITICAL
        return severity, category, evd

    @staticmethod
    def _evidence_line(evd: dict) -> str:
        if evd.get("complete"):
            return (f"{evd['positions']} position(s), {evd['open_orders']} open order(s) "
                    f"(read {evd['read_completed']})")
        return f"unknown - {evd.get('reason') or 'no complete evidence'}"

    def _admin_stop(self, reason: str) -> None:
        """Administrative stop (expiry, session limit): classified like every other stop; it is
        ACTION_REQUIRED only with fresh Category A evidence, otherwise CRITICAL."""
        self._stop(StopBatch(ACTION_REQUIRED, "-", reason, True, ""))

    def _stop(self, sb: StopBatch) -> None:
        st = self.x.state
        severity, category, evd = self._classify_stop(sb.severity)
        extra = {}
        imp = getattr(st, "implied_stop", None)
        if imp and not any(e.get("kind") == "batch_stopped" and e.get("stop_of") == imp["event_id"]
                           for e in st.events):
            extra["stop_of"] = imp["event_id"]         # same condition as the implied-stop event
        ev = st.append("batch_stopped", reason=f"{sb.scenario}: {sb.what}", severity=severity,
                       requested_severity=sb.severity, category=category, evidence=evd,
                       scenario_id=sb.scenario, **extra)
        broker = self._evidence_line(evd) + (f"; at the stop: {sb.broker}" if sb.broker else "")
        self._alert(ev, Message(severity=severity, batch_id=self.m.batch_id, scenario_id=sb.scenario,
                                what=sb.what, safely_stopped=sb.safe if severity == CRITICAL else True,
                                broker_state=broker,
                                action_required=(f"Check the position in Alpaca and all three staging test "
                                                 f"variables now; follow {RECOVERY_GUIDE} (section F)"
                                                 if severity == CRITICAL else
                                                 "Review the evidence; the broker was read flat and the batch "
                                                 f"is stopped. Close it with close-batch ({RECOVERY_GUIDE}, "
                                                 "section I)"),
                                evidence_ref=f"run-state log + evidence for {self.m.batch_id}/{sb.scenario}"))
