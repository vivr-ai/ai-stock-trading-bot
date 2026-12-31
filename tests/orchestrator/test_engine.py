"""Engine lifecycle with fake adapters and a simulated clock. Verification
functions are tested separately (test_units.py); here they are stubbed so the
tests isolate orchestration behaviour: ordering, one activation, stop rules,
cleanup safety and resume."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from orchestrator import engine as E
from orchestrator import manifest as mf
from orchestrator.notify import CRITICAL, ACTION_REQUIRED
from orchestrator.railway_api import CLEARED, AmbiguousWrite
from orchestrator.runstate import RunState
from orchestrator.verify import Result

START = datetime(2027, 1, 4, 14, 0, tzinfo=timezone.utc)        # Mon 4 Jan 2027 09:00 ET


class World:
    """One simulated staging world. Broker timeline is driven by minutes since activation."""

    def __init__(self, script="normal"):
        self.t = START
        self.script = script
        self.vars = dict(CLEARED)
        self.dep_n, self.epoch = 1, 68
        self.activated_at = None
        self.writes = []
        self.sent = []
        self.ambiguous_on_activation = False
        self.cleanup_delay = timedelta(0)      # simulated slow cleanup verification
        self.cleanup_ambiguous = False
        self.dep_created = START - timedelta(days=1)   # creation time of the latest bot deployment
        self.ids = {"projectId": "19062fd5-a8e4-474f-9df7-f5828b6db59b",
                    "environmentId": "9e38c5ee-63e2-4a64-8272-8bc4342219f8",
                    "serviceId": "7c411650-9c47-46ed-82ff-77255f976b65"}

    # clock
    def now(self):
        return self.t

    def sleep(self, s):
        self.t += timedelta(seconds=s)

    # railway
    def latest_deployment(self):
        return {"id": f"dep{self.dep_n:05d}aaaa", "status": "SUCCESS", "meta": {"commitHash": "d3befa1"},
                "createdAt": self.dep_created.isoformat(), "serviceId": self.ids["serviceId"],
                "environmentId": self.ids["environmentId"]}

    def deployment_status(self, dep_id):
        d = self.latest_deployment()
        assert d["id"] == dep_id
        return {k: d[k] for k in ("id", "status", "serviceId", "environmentId", "createdAt")}

    def expected_ids(self):
        return dict(self.ids)

    def test_variables(self):
        return dict(self.vars)

    def verified_test_variables(self):
        return self.test_variables()        # tests override test_variables / this to inject failures

    def upsert_test_variables(self, values):
        self.writes.append(dict(values))
        if values.get("STAGING_TEST_ENTRIES_ENABLED") == "true" and self.ambiguous_on_activation:
            raise AmbiguousWrite("no response")
        if values.get("STAGING_TEST_ENTRIES_ENABLED") == "false":
            if self.cleanup_ambiguous:
                raise AmbiguousWrite("no response")
            self.t += self.cleanup_delay
        self.vars.update(values)
        self.dep_n += 1
        self.epoch += 1
        self.dep_created = self.t
        if values.get("STAGING_TEST_ENTRIES_ENABLED") == "true":
            self.activated_at = self.t

    # db
    def state(self):
        return {"paused": True, "db_now": self.t, "lease_renewed_at": self.t - timedelta(seconds=20),
                "lease_holder": f"dep{self.dep_n:05d}", "lease_epoch": self.epoch, "outstanding_unresolved": 0}

    def schema_objects(self):
        return 11

    def request_events(self, rid):
        return 0

    def journal(self, a, b):
        return []

    def lease_events(self, a, b):
        return []

    def ledger(self, since):
        return {}

    def fingerprint_ok(self):
        return True

    # alpaca
    def verify_account(self):
        return {"account": "*****N70Z"}

    def _mins(self):
        return None if self.activated_at is None else (self.t - self.activated_at).total_seconds() / 60

    def _broker(self):
        m = self._mins()
        if m is None or self.script == "no_entry" or m < 16:
            return [], None
        acts = [x for x in self.writes if x.get("STAGING_TEST_ENTRIES_ENABLED") == "true"]
        rid = acts[-1]["STAGING_TEST_ENTRY_REQUEST"].split(":")[0] if acts else "t14"
        entry = {"client_order_id": f"sTEST-VZ-{rid}", "side": "buy", "status": "filled", "type": "market"}
        stop = {"client_order_id": "leg", "side": "sell", "type": "stop", "status": "new"}
        if self.script == "stall":
            return [entry, stop], {"qty": "1"}
        if self.script == "unprotected" and m > 30:
            return [entry], {"qty": "1"}
        if self.script == "dup_sell" and m >= 76:
            s1 = {"client_order_id": "c1-close", "side": "sell", "type": "market", "status": "filled"}
            s2 = {"client_order_id": "c2-close", "side": "sell", "type": "market", "status": "filled"}
            return [entry, s1, s2], None
        if m < 76:
            return [entry, stop], {"qty": "1"}
        sx = {"client_order_id": "9f1c2e-close", "side": "sell", "type": "market", "status": "filled"}
        return [entry, dict(stop, status="canceled"), sx], None

    def orders(self, sym, a, b):
        return self._broker()[0]

    def position(self, sym):
        return self._broker()[1]

    def positions(self):
        p = self._broker()[1]
        return [p] if p else []

    def open_orders(self):
        return [o for o in self._broker()[0] if o["status"] in E.WORKING]

    # Stage 3 strict reads (the real adapter validates completeness; the fake returns its own rows)
    def positions_strict(self):
        return self.positions()

    def open_orders_strict(self):
        return self.open_orders()

    def fills(self, d):
        return []

    # notifier
    def hc_start(self):
        pass

    def hc_ping(self, m=""):
        pass

    def hc_fail(self, m=""):
        self.sent.append(("hc_fail", m))
        return True                     # provider accepted (Stage 2 records per-channel status)

    def report(self, msg):
        self.sent.append((msg.severity, msg.what))
        return "sent"


def _manifest(scenarios=("L24",)):
    d = mf.example_manifest()
    d["scenarios"] = [s for s in d["scenarios"] if s["scenario_id"] in scenarios]
    return mf.load(json.dumps(d), now=START)


@pytest.fixture
def stub_verify(monkeypatch):
    verdict = {"v": "PASS"}
    monkeypatch.setattr(E, "broker_results", lambda spec, bd: ([], {}))
    monkeypatch.setattr(E, "journal_results", lambda *a, **k: [])
    monkeypatch.setattr(E, "ledger_results", lambda *a, **k: [])
    monkeypatch.setattr(E, "outcome", lambda spec, crit, acc, res: (verdict["v"], {}))
    return verdict


def _engine(tmp_path, w, m):
    st = RunState(str(tmp_path / "s.jsonl"), m.batch_id, m.sha256, clock=w.now)
    deps = E.Deps(alpaca=w, db=w, railway=w, notifier=w, state=st, now=w.now, sleep=w.sleep)
    return E.Engine(m, deps), st


def test_happy_path_one_activation_one_cleanup_then_pass(tmp_path, stub_verify):
    w = World()
    m = _manifest()
    eng, st = _engine(tmp_path, w, m)
    assert eng.run_today() == "batch complete"
    acts = [x for x in w.writes if x["STAGING_TEST_ENTRIES_ENABLED"] == "true"]
    assert len(acts) == 1 and acts[0]["STAGING_TEST_ENTRY_REQUEST"] == "t14:VZ:20:direct:until=20270104T1545Z"
    assert w.writes[-1] == CLEARED and len(w.writes) == 2
    assert st.outcome_of("L24") == "PASS" and w.sent == []
    # Activation happened at the 10:15 ET slot and cleanup only after the bot's next cycle.
    assert w.activated_at == datetime(2027, 1, 4, 15, 15, tzinfo=timezone.utc)


def test_fail_stops_the_batch_and_the_next_scenario_never_starts(tmp_path, stub_verify):
    stub_verify["v"] = "FAIL"
    w = World()
    m = _manifest(("T6", "L24"))
    eng, st = _engine(tmp_path, w, m)
    w_script_entry = "sTEST-VZ-t13"
    World._broker_orig = World._broker

    def b(self):
        o, p = World._broker_orig(self)
        return [dict(x, client_order_id=w_script_entry) if x["client_order_id"].startswith("sTEST") else x
                for x in o], p
    World._broker = b
    try:
        out = eng.run_today()
    finally:
        World._broker = World._broker_orig
    assert out.startswith("stopped: T6 FAIL")
    assert sum(1 for x in w.writes if x["STAGING_TEST_ENTRIES_ENABLED"] == "true") == 1
    assert st.batch_stopped and any(s == ACTION_REQUIRED for s, _ in w.sent)
    assert eng.run_today().startswith("batch stopped earlier")      # no skipping, ever


def test_no_entry_is_not_run_controls_cleared_and_batch_stops(tmp_path, stub_verify):
    w = World("no_entry")
    eng, st = _engine(tmp_path, w, _manifest())
    out = eng.run_today()
    assert "did not enter" in out and w.vars == CLEARED and st.outcome_of("L24") == "NOT_RUN"


def test_stalled_exit_is_critical_and_controls_are_not_touched(tmp_path, stub_verify):
    w = World("stall")
    eng, st = _engine(tmp_path, w, _manifest())
    out = eng.run_today()
    assert "stalled" in out
    assert len(w.writes) == 1                     # activation only: no cleanup/redeploy while exit unresolved
    assert (CRITICAL, "exit not resolved by its deadline (stalled)") in w.sent
    assert any(k == "hc_fail" for k, _ in w.sent)


def test_unprotected_position_alerts_critical_within_the_limit(tmp_path, stub_verify):
    w = World("unprotected")
    eng, _ = _engine(tmp_path, w, _manifest())
    assert "unprotected" in eng.run_today()
    assert len(w.writes) == 1
    assert w._mins() < 30 + 2 + E.LIVE_GAP_LIMIT_S / 60 + 1


def test_duplicate_sell_is_critical(tmp_path, stub_verify):
    w = World("dup_sell")
    eng, _ = _engine(tmp_path, w, _manifest())
    assert "duplicate sell" in eng.run_today() and len(w.writes) == 1


def test_ambiguous_activation_is_never_retried_and_survives_restart(tmp_path, stub_verify):
    w = World()
    w.ambiguous_on_activation = True
    # After the unanswered write, read-back shows neither the requested values nor a cleared state.
    w.test_variables = lambda: dict(CLEARED) if not w.writes else {
        "STAGING_TEST_ENTRIES_ENABLED": "true", "STAGING_TEST_ENTRY_REQUEST": "", "STAGING_FAULTS": "other"}
    m = _manifest()
    eng, st = _engine(tmp_path, w, m)
    assert "ambiguous" in eng.run_today()
    assert len(w.writes) == 1
    eng2, _ = _engine(tmp_path, w, m)                 # orchestrator restarts
    with pytest.raises(E.IncompleteActivationHalt):    # R4: CRITICAL halt, not a quiet status
        eng2.run_today()
    assert len(w.writes) == 1


def test_crash_after_intent_before_result_is_ambiguous_on_resume(tmp_path, stub_verify):
    w = World()
    m = _manifest()
    st = RunState(str(tmp_path / "s.jsonl"), m.batch_id, m.sha256, clock=w.now)
    st.append("preflight_ok", scenario_id="L24", session_date="2027-01-04")
    st.append("activation_intent", scenario_id="L24", request="x", faults="")
    eng, _ = _engine(tmp_path, w, m)
    with pytest.raises(E.IncompleteActivationHalt):    # R4: halts before any scheduling decision
        eng.run_today()
    assert w.writes == []


def test_t4_is_refused_unattended(tmp_path, stub_verify):
    w = World()
    eng, st = _engine(tmp_path, w, _manifest(("T4",)))
    assert "not runnable unattended" in eng.run_today() and w.writes == []


def test_preflight_blocks_when_not_flat_or_controls_set(tmp_path, stub_verify):
    w = World()
    w.vars["STAGING_FAULTS"] = "read_errors"
    eng, st = _engine(tmp_path, w, _manifest())
    assert "preflight blocked" in eng.run_today() and w.writes == []


def test_weekend_and_holiday_do_nothing(tmp_path, stub_verify):
    w = World()
    w.t = datetime(2027, 1, 2, 15, 0, tzinfo=timezone.utc)          # Saturday
    eng, _ = _engine(tmp_path, w, _manifest())
    assert eng.run_today() == "not an eligible NYSE session"
    w.t = datetime(2027, 1, 18, 15, 0, tzinfo=timezone.utc)         # MLK day
    assert eng.run_today() == "not an eligible NYSE session"


def test_two_scenarios_per_session_and_third_waits_for_next_session(tmp_path, stub_verify):
    w = World()
    m = _manifest(("L24", "T5"))
    eng, st = _engine(tmp_path, w, m)

    def b(self):
        o, p = World._broker_orig(self)
        rid = "t16" if self.vars.get("STAGING_TEST_ENTRY_REQUEST", "").startswith("t16") or \
            any(x.get("STAGING_TEST_ENTRY_REQUEST", "").startswith("t16") for x in self.writes) else "t14"
        return [dict(x, client_order_id=f"sTEST-VZ-{rid}") if x["client_order_id"].startswith("sTEST") else x
                for x in o], p
    World._broker_orig = World._broker
    World._broker = b
    try:
        assert eng.run_today() == "batch complete"
    finally:
        World._broker = World._broker_orig
    acts = [x for x in w.writes if x["STAGING_TEST_ENTRIES_ENABLED"] == "true"]
    assert len(acts) == 2 and acts[1]["STAGING_TEST_ENTRY_REQUEST"].endswith("until=20270104T1845Z")
