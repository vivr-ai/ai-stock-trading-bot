"""Phase 3A Task 4: the L24 start rule. L24 (slot 2, 13:15 ET) may activate only if T6 is
PASS and T6's cleanup was independently verified before L24's 13:05 ET preflight.
Otherwise L24 is deferred to the next eligible session at 10:15 ET. Restarts never
bypass this. Activation stays 13:15, first bot cycle 13:30, request expiry 13:45."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from orchestrator import engine as E
from orchestrator import manifest as mf
from orchestrator.notify import ACTION_REQUIRED, CRITICAL
from orchestrator.runstate import RunState
from tests.orchestrator.test_engine import START, World, stub_verify  # noqa: F401 - fixture

ET_OFFSET = timedelta(hours=5)                       # January: ET = UTC-5
DAY1, DAY2 = "20270104", "20270105"


def _m(slots=("10:15", "13:15")):
    d = mf.example_manifest()
    d["scenarios"] = [s for s in d["scenarios"] if s["scenario_id"] in ("T6", "L24")]
    d["scenarios"][0]["accepted_invariant_criteria"] = ["T6-8", "T6-9"]
    d["activation_slots_et"] = list(slots)
    d["max_sessions"] = 2
    return mf.load(json.dumps(d), now=START)


def _eng(tmp_path, w, m):
    st = RunState(str(tmp_path / "s.jsonl"), m.batch_id, m.sha256, clock=w.now)
    return E.Engine(m, E.Deps(alpaca=w, db=w, railway=w, notifier=w, state=st, now=w.now, sleep=w.sleep)), st


def _acts(w):
    return [x["STAGING_TEST_ENTRY_REQUEST"] for x in w.writes if x["STAGING_TEST_ENTRIES_ENABLED"] == "true"]


def _et(st, sid, field):
    return datetime.fromisoformat(getattr(st.scenarios[sid], field)) - ET_OFFSET


def test_t6_pass_cleanup_before_1305_l24_proceeds_at_1315_with_1345_expiry(tmp_path, stub_verify):
    w = World()
    eng, st = _eng(tmp_path, w, _m())
    assert eng.run_today() == "batch complete"
    assert _acts(w) == [f"t13:VZ:20:until={DAY1}T1545Z", f"t14:VZ:20:direct:until={DAY1}T1845Z"]
    assert _et(st, "T6", "cleanup_verified_at").strftime("%H:%M") < "13:05"
    assert _et(st, "L24", "activated_at").strftime("%H:%M") == "13:15"
    assert st.outcome_of("T6") == st.outcome_of("L24") == "PASS"


def test_t6_pass_but_cleanup_verified_after_1305_defers_l24_to_next_session_1015(tmp_path, stub_verify):
    w = World()
    w.cleanup_delay = timedelta(minutes=70)            # cleanup verified about 13:11 ET
    eng, st = _eng(tmp_path, w, _m())
    out = eng.run_today()
    assert out.startswith("L24 deferred to the next eligible session") and "after the 13:05 ET" in out
    assert _et(st, "T6", "cleanup_verified_at").strftime("%H:%M") > "13:05"
    assert _acts(w) == [f"t13:VZ:20:until={DAY1}T1545Z"]          # L24 never activated on day 1
    assert eng.run_today().startswith("L24 deferred")             # a later call the same day: still nothing
    assert len(_acts(w)) == 1
    # Next eligible session: L24 runs at 10:15 ET with expiry 10:45 ET.
    w.cleanup_delay = timedelta(0)
    w.t = datetime(2027, 1, 5, 14, 0, tzinfo=timezone.utc)
    assert eng.run_today() == "batch complete"
    assert _acts(w)[1] == f"t14:VZ:20:direct:until={DAY2}T1545Z"
    assert _et(st, "L24", "activated_at").strftime("%H:%M") == "10:15"


@pytest.mark.parametrize("verdict", ["FAIL", "INCONCLUSIVE"])
def test_t6_fail_or_inconclusive_l24_never_activates(tmp_path, stub_verify, verdict):
    stub_verify["v"] = verdict
    w = World()
    eng, st = _eng(tmp_path, w, _m())
    assert eng.run_today().startswith(f"stopped: T6 {verdict}")
    assert len(_acts(w)) == 1 and st.batch_stopped
    w.t = datetime(2027, 1, 5, 14, 0, tzinfo=timezone.utc)
    assert eng.run_today().startswith("batch stopped earlier") and len(_acts(w)) == 1


def test_missing_cleanup_evidence_l24_does_not_activate(tmp_path, stub_verify):
    w = World()
    m = _m()
    st = RunState(str(tmp_path / "s.jsonl"), m.batch_id, m.sha256, clock=w.now)
    # A T6 PASS without any recorded cleanup verification (contradictory evidence).
    st.append("preflight_ok", scenario_id="T6", session_date="2027-01-04")
    st.append("activation_intent", scenario_id="T6", request="x", faults="")
    st.append("activation_result", scenario_id="T6", result="applied")
    st.append("outcome", scenario_id="T6", outcome="PASS")
    eng, _ = _eng(tmp_path, w, m)
    out = eng.run_today()
    assert "no recorded cleanup verification" in out and _acts(w) == []
    assert any(s == ACTION_REQUIRED for s, _ in w.sent)


def test_ambiguous_cleanup_stops_and_l24_does_not_activate(tmp_path, stub_verify):
    w = World()
    w.cleanup_ambiguous = True
    eng, st = _eng(tmp_path, w, _m())
    out = eng.run_today()
    assert "cleanup outcome not confirmed" in out and st.batch_stopped
    assert len(_acts(w)) == 1 and st.scenarios["T6"].cleanup_verified_at is None
    assert any(s == CRITICAL for s, _ in w.sent)


def test_restart_after_preflight_deadline_cannot_bypass_it(tmp_path, stub_verify):
    """T6 PASS and cleaned at ~12:10, but the orchestrator restarts at 13:08 ET (past 13:05 + 60 s)."""
    w = World()
    m = _m()
    eng, st = _eng(tmp_path, w, m)
    w.cleanup_delay = timedelta(0)
    # Run T6 only: stop the world right after T6 by making L24's slot unreachable for this engine.
    w_writes_before = len(w.writes)
    eng_t6 = E.Engine(m, eng.x)
    orig = E.Engine._start_gate
    calls = {"n": 0}

    def gate_once(self, run, prev, slot):
        calls["n"] += 1
        if run.scenario_id == "L24":
            raise SystemExit("simulated crash before L24")
        return orig(self, run, prev, slot)
    E.Engine._start_gate = gate_once
    try:
        with pytest.raises(SystemExit):
            eng_t6.run_today()
    finally:
        E.Engine._start_gate = orig
    assert st.outcome_of("T6") == "PASS" and len(_acts(w)) == 1
    w.t = datetime(2027, 1, 4, 18, 8, tzinfo=timezone.utc)          # 13:08 ET
    eng2, st2 = _eng(tmp_path, w, m)                                  # fresh process, state from disk
    out = eng2.run_today()
    assert "preflight start 13:05 ET missed" in out and len(_acts(w)) == 1
    eng3, _ = _eng(tmp_path, w, m)                                    # another restart, same day
    assert eng3.run_today().startswith("L24 deferred") and len(_acts(w)) == 1
    assert w_writes_before == 0


def test_restart_between_preflight_and_activation_defers_instead_of_activating(tmp_path, stub_verify):
    w = World()
    m = _m()
    st = RunState(str(tmp_path / "s.jsonl"), m.batch_id, m.sha256, clock=w.now)
    w.t = datetime(2027, 1, 4, 15, 5, tzinfo=timezone.utc)
    st.append("preflight_ok", scenario_id="T6", session_date="2027-01-04")   # then the process died
    w.t = datetime(2027, 1, 4, 15, 9, tzinfo=timezone.utc)                    # 10:09 ET restart
    eng, _ = _eng(tmp_path, w, m)
    assert "preflight start 10:05 ET missed" in eng.run_today() and _acts(w) == []


def test_late_preflight_completion_never_activates_after_slot_plus_grace(tmp_path, stub_verify, monkeypatch):
    w = World()
    eng, st = _eng(tmp_path, w, _m())
    real = E.Engine.preflight

    def slow_preflight(self, run):
        w.t += timedelta(minutes=12)                                  # preflight finishes 10:17 ET
        return real(self, run)
    monkeypatch.setattr(E.Engine, "preflight", slow_preflight)
    assert eng.run_today().startswith("T6 deferred") and _acts(w) == []


@pytest.mark.parametrize("slots,msg", [
    (("10:15", "13:00"), "at or after the request expiry"),
    (("10:15", "13:45"), "after 15:30"),
    (("13:15", "10:15"), "time order"),
])
def test_manifest_refuses_unsafe_slots(slots, msg):
    with pytest.raises(mf.ManifestError, match=msg):
        _m(slots)
