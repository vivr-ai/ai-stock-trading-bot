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
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional

from . import nyse
from .alpaca_ro import AccountGuardError, AlpacaReadError
from .db_ro import SCHEMA_OBJECTS, DbReadError, copied_count
from .manifest import Manifest, ScenarioRun
from .notify import ACTION_REQUIRED, CRITICAL, Message
from .railway_api import (CLEARED, AmbiguousWrite, RailwayError, RailwayRejected, RefusedLocally,
                          activation_values, is_cleared)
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

    # ---- entry point -------------------------------------------------------------
    def run_today(self) -> str:
        """Called by the cron run. Returns a short status string.
        Raises IncompleteActivationHalt (R4) before ANY scheduling decision if durable state
        shows an activated scenario without a terminal outcome."""
        self._require_lock()
        self.recovery_gate()
        st, now = self.x.state, self.x.now()
        if st.batch_stopped:
            return f"batch stopped earlier: {st.batch_stopped}"
        if now >= self.m.batch_expiry_utc:
            st.append("batch_stopped", reason="batch expired")
            return "batch expired"
        today = now.astimezone(nyse.ET).date()
        if not nyse.eligible(today):
            return "not an eligible NYSE session"
        sessions_used = {s.session_date for s in st.scenarios.values() if s.session_date}
        if str(today) not in sessions_used and len(sessions_used) >= self.m.max_sessions:
            st.append("batch_stopped", reason="max_sessions reached")
            return "max sessions reached"
        self.x.notifier.hc_start()
        prev: Optional[ScenarioRun] = None
        for run in self.m.scenarios:
            out = st.outcome_of(run.scenario_id)
            if out == PASS:
                prev = run
                continue
            if out is not None:
                st.append("batch_stopped", reason=f"{run.scenario_id} {out}")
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
        self.x.notifier.hc_ping("batch idle/complete")
        return "batch complete" if all(st.outcome_of(r.scenario_id) == PASS for r in self.m.scenarios) else "idle"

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
        recorded = True
        try:
            self.x.state.append("recovery_halt", scenarios=bad, detail=detail,
                                note="activated scenario without terminal outcome; human review required")
        except Exception as exc:  # noqa: BLE001 - halting matters more than recording
            recorded = False
            logger.critical("could not record recovery_halt: %s", type(exc).__name__)
        delivered = {"telegram": False, "healthchecks": False}
        n = self.x.notifier
        msg = Message(severity=CRITICAL, batch_id=self.m.batch_id, scenario_id=",".join(bad),
                      what=f"orchestrator restarted with activated scenario(s) {bad} not finished "
                           f"(stages {detail}); test controls may still be armed",
                      safely_stopped=False, broker_state="not checked (recovery gate makes no external calls)",
                      action_required="Check the position and orders in Alpaca and the staging test "
                                      "variables now; follow the operator recovery instructions",
                      evidence_ref=f"run-state log for {self.m.batch_id}")
        try:
            if hasattr(n, "critical"):
                delivered = dict(n.critical(msg))
            else:                                           # minimal notifier interface
                delivered["telegram"] = n.report(msg) == "sent"
                delivered["healthchecks"] = bool(n.hc_fail(f"recovery halt {bad}"))
        except Exception as exc:  # noqa: BLE001 - a missing/failed adapter is NOT a notification
            logger.critical("CRITICAL notification failed: %s", type(exc).__name__)
        logger.critical("RECOVERY HALT: %s (delivered %s)", bad, delivered)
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
        self._wait_until(slot - PREFLIGHT_LEAD)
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
        self._wait_until(slot)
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
        self._monitor(run, spec, t_act, expiry)
        self._cleanup(sid, before)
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
            raise StopBatch(CRITICAL, sid, "run-state file changed underneath this process (another writer?); "
                                           "refusing to activate", True, self._broker_line())
        values = activation_values(request, faults)
        st.append("activation_intent", scenario_id=sid, request=request, faults=faults)
        reason = ""
        try:
            self.x.railway.upsert_test_variables(values)
            result = "applied"
        except AmbiguousWrite as exc:
            # Applied only if the read-back shows exactly our values; anything else (incl. a
            # cleared read-back, which may be stale) stays ambiguous. Never retried.
            result, reason = ("applied" if self._read_back(values) == "applied" else "ambiguous"), str(exc)
        except RefusedLocally as exc:
            result, reason = "not_applied", f"refused locally (nothing sent): {exc}"
        except RailwayRejected as exc:
            # Definite API rejection - confirmed by read-back, else treated as ambiguous.
            rb = self._read_back(values)
            result = "not_applied" if rb == "not_applied" else "ambiguous"
            reason = f"rejected by API: {exc}; read-back {rb}"
        except RailwayError as exc:
            result, reason = "ambiguous", f"unclassified error: {exc}"
        st.append("activation_result", scenario_id=sid, result=result, reason=reason[:300])
        if result == "not_applied":
            st.append("outcome", scenario_id=sid, outcome="NOT_RUN", reason="activation definitely not applied")
            raise StopBatch(ACTION_REQUIRED, sid, "activation was not applied; nothing is running", True,
                            self._broker_line())
        if result == "ambiguous":
            raise StopBatch(CRITICAL, sid, "activation outcome ambiguous after read-back; NOT retried; "
                                           "backstops own the controls", False, self._broker_line())
        self._await_new_deployment(sid, before)

    def _read_back(self, values: Dict[str, str]) -> str:
        try:
            v = self.x.railway.test_variables()
        except RailwayError:
            return "ambiguous"
        if all(v.get(k, "") == values[k] for k in values):
            return "applied"
        if is_cleared(v):
            return "not_applied"
        return "ambiguous"

    def _await_new_deployment(self, sid: str, before: dict) -> None:
        old = (before.get("deployment") or {}).get("id")
        old_epoch = (before.get("db") or {}).get("lease_epoch")
        deadline = self.x.now() + timedelta(seconds=STARTUP_TIMEOUT_S)
        while self.x.now() < deadline:
            self.x.sleep(POLL_SLOW_S)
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
            now = self.x.now()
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
                    self._cleanup(sid, {})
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
                self._wait_until(nyse.next_cycle_after(now) + timedelta(seconds=60))
                return
            if now > flat_deadline:
                raise StopBatch(CRITICAL, sid, "exit not resolved by its deadline (stalled)", False,
                                self._broker_line(pos, orders))

    # ---- cleanup (idempotent, one write) -------------------------------------------
    def _cleanup(self, sid: str, before: dict) -> None:
        st = self.x.state
        try:
            if is_cleared(self.x.railway.test_variables()):
                st.append("cleanup_verified", scenario_id=sid, note="already clear")
                return
        except RailwayError:
            pass
        # Never while an exit could be unresolved:
        try:
            pos, opn = self.x.alpaca.positions(), self.x.alpaca.open_orders()
        except AlpacaReadError as exc:
            raise StopBatch(CRITICAL, sid, f"cannot confirm flat before cleanup: {exc}", False, "unknown")
        if pos or opn:
            raise StopBatch(CRITICAL, sid, "not flat at cleanup time; controls left as they are", False,
                            self._broker_line())
        before_state = None
        try:
            before_state = self.x.db.state()
        except DbReadError:
            pass
        st.append("cleanup_intent", scenario_id=sid)
        try:
            self.x.railway.upsert_test_variables(dict(CLEARED))
        except (AmbiguousWrite, RailwayRejected) as exc:
            if self._read_back(dict(CLEARED)) != "applied":
                raise StopBatch(CRITICAL, sid, f"cleanup outcome not confirmed (controls may still be set): {exc}",
                                True, self._broker_line())
        except RailwayError as exc:
            raise StopBatch(CRITICAL, sid, f"cleanup refused: {exc}", True, self._broker_line())
        self._await_new_deployment(sid, {"deployment": before.get("deployment") if before else None,
                                         "db": {"lease_epoch": (before_state or {}).get("lease_epoch")}})
        try:
            v = self.x.railway.test_variables()
            s = self.x.db.state()
            pos, opn = self.x.alpaca.positions(), self.x.alpaca.open_orders()
        except (RailwayError, DbReadError, AlpacaReadError) as exc:
            raise StopBatch(CRITICAL, sid, f"cleanup unverifiable: {exc}", True, "unknown")
        ok = is_cleared(v) and s.get("paused") is True and not pos and not opn
        if not ok:
            raise StopBatch(CRITICAL, sid, "cleanup verification failed", True, self._broker_line())
        st.append("cleanup_verified", scenario_id=sid, lease_epoch=s.get("lease_epoch"))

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
        verdict, final = outcome(spec, run.criteria, run.accepted_invariant_criteria, results)
        evidence["criteria"] = {cid: {"status": r.status, "evidence": r.evidence, "detail": r.detail}
                                for cid, r in final.items()}
        evidence["outcome"] = verdict
        self.x.evidence_sink(evidence)
        self.x.state.append("outcome", scenario_id=sid, outcome=verdict)
        if verdict != PASS:
            failing = [cid for cid, r in final.items() if r.status != PASS]
            sev = CRITICAL if any(cid in ("C-GAP", "C-ONESELL", "C-FLAT") and final[cid].status == FAIL
                                  for cid in final) else ACTION_REQUIRED
            self._stop(StopBatch(sev, sid, f"{verdict}: {failing}", True, self._broker_line()))
        return verdict

    # ---- helpers ---------------------------------------------------------------
    def _outage_window(self, faults: str, t_act: datetime):
        a, b = faults.split(":", 1)[1].split("-")
        start = t_act + timedelta(minutes=1, seconds=0)     # bot start-up ~1 min after the write
        return (start + timedelta(minutes=int(a)), start + timedelta(minutes=int(b)))

    def _wait_until(self, t: datetime) -> None:
        while self.x.now() < t:
            self.x.sleep(min(60.0, max(1.0, (t - self.x.now()).total_seconds())))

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

    def _stop(self, sb: StopBatch) -> None:
        self.x.state.append("batch_stopped", reason=f"{sb.scenario}: {sb.what}", severity=sb.severity)
        self.x.notifier.report(Message(severity=sb.severity, batch_id=self.m.batch_id, scenario_id=sb.scenario,
                                       what=sb.what, safely_stopped=sb.safe, broker_state=sb.broker,
                                       action_required=("Check the position in Alpaca now; follow "
                                                        "claude/t1-operator-recovery-instructions-2026-11-27.md"
                                                        if sb.severity == CRITICAL else
                                                        "Review the evidence; the batch is stopped and safe"),
                                       evidence_ref=f"run-state log + evidence for {self.m.batch_id}/{sb.scenario}"))
        if sb.severity == CRITICAL:
            self.x.notifier.hc_fail(f"{sb.scenario}: {sb.what}")
