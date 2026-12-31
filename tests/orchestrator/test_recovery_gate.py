"""Phase 3B1 Task 2 (R4): a restart after activation, before a terminal outcome, must halt
CRITICAL at once. No scheduling, no deferral, no waiting, no variable write, no broker call,
no automatic outcome, no retry."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from orchestrator import engine as E
from orchestrator import manifest as mf
from orchestrator.notify import CRITICAL, Notifier
from orchestrator.railway_api import CLEARED
from orchestrator.runner import EXIT_RECOVERY_HALT, run_locked
from orchestrator.runstate import RunState
from tests.orchestrator.test_engine import START, World, stub_verify  # noqa: F401

REQ = "t13:VZ:20:until=20270104T1545Z"
ARMED = {"STAGING_TEST_ENTRIES_ENABLED": "true", "STAGING_TEST_ENTRY_REQUEST": REQ,
         "STAGING_FAULTS": "replace_reject:2,sell_lost:1"}


def _m():
    d = mf.example_manifest()
    d["scenarios"] = [s for s in d["scenarios"] if s["scenario_id"] in ("T6", "L24")]
    d["scenarios"][0]["accepted_invariant_criteria"] = ["T6-8", "T6-9"]
    return mf.load(json.dumps(d), now=START)


class Spy(World):
    """World that records every adapter call, so the gate can be shown to make none."""

    def __init__(self):
        super().__init__()
        self.calls = []

    def __getattribute__(self, name):
        attr = object.__getattribute__(self, name)
        if callable(attr) and not name.startswith("_") and name not in ("now", "sleep", "report", "hc_fail",
                                                                         "hc_start", "hc_ping"):
            object.__getattribute__(self, "calls").append(name)
        return attr


# Each stage: the events durably recorded before the crash.
STAGES = {
    "after_intent":               [("activation_intent", {})],
    "applied_before_readback":    [("activation_intent", {})],         # write applied, result never recorded
    "during_entry":               [("activation_intent", {}), ("activation_result", {"result": "applied"})],
    "protection_establishing":    [("activation_intent", {}), ("activation_result", {"result": "applied"}),
                                   ("startup_verified", {"deployment": "dep2", "lease_epoch": 69})],
    "exit_management":            [("activation_intent", {}), ("activation_result", {"result": "applied"}),
                                   ("startup_verified", {"deployment": "dep2", "lease_epoch": 69})],
    "flat_before_ledger":         [("activation_intent", {}), ("activation_result", {"result": "applied"}),
                                   ("broker_flat", {"at": "2027-01-04T16:30:40Z"})],
    "test_closed_before_cleanup_verified": [("activation_intent", {}), ("activation_result", {"result": "applied"}),
                                   ("broker_flat", {"at": "x"}), ("cleanup_intent", {})],
    "cleaned_before_outcome":     [("activation_intent", {}), ("activation_result", {"result": "applied"}),
                                   ("broker_flat", {"at": "x"}), ("cleanup_intent", {}),
                                   ("cleanup_verified", {"lease_epoch": 70})],
}


def _seed(path, m, w, events, armed=True):
    st = RunState(str(path), m.batch_id, m.sha256, clock=w.now)
    st.append("preflight_ok", scenario_id="T6", session_date="2027-01-04")
    for kind, extra in events:
        payload = {"request": REQ, "faults": ARMED["STAGING_FAULTS"]} if kind == "activation_intent" else {}
        st.append(kind, scenario_id="T6", **payload, **extra)
    if armed:
        w.vars.update(ARMED)
    return st


def _engine(path, m, w, notifier=None):
    st = RunState(str(path), m.batch_id, m.sha256, clock=w.now)
    return E.Engine(m, E.Deps(alpaca=w, db=w, railway=w, notifier=notifier or w, state=st,
                              now=w.now, sleep=w.sleep)), st


def _assert_halted_safely(exc, st, w, writes_before, t_before):
    assert "T6" in exc.scenarios
    assert w.writes == writes_before                         # no cleanup / variable write
    assert w.t == t_before                                   # no waiting at all
    kinds = [e["kind"] for e in st.events]
    assert kinds.count("recovery_halt") >= 1 and "deferred" not in kinds
    assert st.scenarios["T6"].outcome is None                # never auto PASS/FAIL/INCONCLUSIVE
    assert "activation_intent" not in kinds[kinds.index("recovery_halt"):]   # no new activation / retry


@pytest.mark.parametrize("stage", sorted(STAGES))
def test_every_incomplete_stage_halts_critical_immediately(tmp_path, stub_verify, stage):
    w, m = Spy(), _m()
    w.t = datetime(2027, 1, 4, 16, 0, tzinfo=timezone.utc)        # 11:00 ET
    p = tmp_path / "s.jsonl"
    _seed(p, m, w, STAGES[stage])
    eng, st = _engine(p, m, w)
    before, t0 = list(w.writes), w.t
    w.calls.clear()
    with pytest.raises(E.IncompleteActivationHalt) as ei:
        eng.run_today()
    _assert_halted_safely(ei.value, st, w, before, t0)
    assert w.calls == []                                      # no Railway / broker / DB call at all
    assert sorted(s for s, _ in w.sent) == [CRITICAL, "hc_fail"]   # CRITICAL + /fail, not ACTION REQUIRED


@pytest.mark.parametrize("et_hhmm", ["11:00", "13:10"])
def test_restart_at_1100_and_1310_et_halts_instead_of_waiting_or_deferring(tmp_path, stub_verify, et_hhmm):
    """The two Phase 3B0 scratch-simulation cases (previously: wait until 13:05 / silent deferral)."""
    w, m = World(), _m()
    h, mm = map(int, et_hhmm.split(":"))
    w.t = datetime(2027, 1, 4, h + 5, mm, tzinfo=timezone.utc)
    p = tmp_path / "s.jsonl"
    _seed(p, m, w, STAGES["during_entry"])
    eng, st = _engine(p, m, w)
    before, t0 = list(w.writes), w.t
    with pytest.raises(E.IncompleteActivationHalt) as ei:
        eng.run_today()
    _assert_halted_safely(ei.value, st, w, before, t0)
    assert w.vars == {**CLEARED, **ARMED}                     # still armed: not touched by the gate
    assert sorted(s for s, _ in w.sent) == [CRITICAL, "hc_fail"]


def test_repeated_restarts_halt_every_time_and_never_write(tmp_path, stub_verify):
    w, m = World(), _m()
    p = tmp_path / "s.jsonl"
    _seed(p, m, w, STAGES["exit_management"])
    for i in range(4):
        w.t += timedelta(minutes=7)
        eng, st = _engine(p, m, w)
        with pytest.raises(E.IncompleteActivationHalt):
            eng.run_today()
    assert w.writes == [] and [s for s, _ in w.sent].count(CRITICAL) == 4
    assert [e["kind"] for e in st.events].count("recovery_halt") == 4
    # A later calendar day changes nothing either.
    w.t = datetime(2027, 1, 5, 14, 0, tzinfo=timezone.utc)
    with pytest.raises(E.IncompleteActivationHalt):
        _engine(p, m, w)[0].run_today()


def test_previously_stopped_batch_with_incomplete_scenario_is_still_critical(tmp_path, stub_verify):
    """Before R4, a batch_stopped record made run_today return quietly."""
    w, m = World(), _m()
    p = tmp_path / "s.jsonl"
    st = _seed(p, m, w, STAGES["exit_management"])
    st.append("batch_stopped", reason="T6: exit not resolved by its deadline (stalled)")
    with pytest.raises(E.IncompleteActivationHalt):
        _engine(p, m, w)[0].run_today()


def test_torn_activation_result_line_halts(tmp_path, stub_verify):
    w, m = World(), _m()
    p = tmp_path / "s.jsonl"
    _seed(p, m, w, [("activation_intent", {})])
    with open(p, "a") as f:
        f.write('{"kind": "activation_result", "scenario_id": "T6", "res')       # crash mid-write
    eng, st = _engine(p, m, w)
    assert st.torn_tail
    with pytest.raises(E.IncompleteActivationHalt) as ei:
        eng.run_today()
    assert "T6" in ei.value.scenarios and w.writes == []
    # The recovery_halt record was written on a NEW line, so it is not lost, and later
    # restarts still load the file and still halt (they do not fail as "unreadable").
    st2 = RunState(str(p), m.batch_id, m.sha256)
    assert [e["kind"] for e in st2.events][-1] == "recovery_halt" and st2.torn_tail
    with pytest.raises(E.IncompleteActivationHalt):
        _engine(p, m, w)[0].run_today()
    assert w.writes == []


def test_unacknowledged_corruption_in_the_middle_is_fatal_and_notified(tmp_path, stub_verify, capsys):
    w, m = World(), _m()
    from tests.orchestrator.volume_fixture import check_for_state_dir, volume_state_dir
    state_dir = volume_state_dir(tmp_path)
    p = state_dir / f"{m.batch_id}.jsonl"
    _seed(p, m, w, STAGES["during_entry"])
    p.write_text("garbage\n" + p.read_text())
    sent = []
    code, msg = run_locked(check_for_state_dir(state_dir), m, lambda st, lk: pytest.fail("deps must not be built"),
                           fatal_notify=lambda what: sent.append(what) or {"telegram": True, "healthchecks": True})
    assert code == 6 and "unreadable" in msg and sent and w.writes == []
    assert "FATAL CRITICAL" in capsys.readouterr().err


def test_torn_record_without_any_activation_still_halts_for_review(tmp_path, stub_verify):
    w, m = World(), _m()
    p = tmp_path / "s.jsonl"
    RunState(str(p), m.batch_id, m.sha256, clock=w.now).append("preflight_ok", scenario_id="T6",
                                                                 session_date="2027-01-04")
    with open(p, "a") as f:
        f.write('{"kind": "activation_inte')                  # the intent itself was torn: no write was sent
    with pytest.raises(E.IncompleteActivationHalt) as ei:
        _engine(p, m, w)[0].run_today()
    assert ei.value.scenarios == ["<run-state file ends with a torn record>"] and w.writes == []


def test_terminal_outcomes_do_not_trigger_the_gate(tmp_path, stub_verify):
    for outcome in ("PASS", "FAIL", "INCONCLUSIVE", "NOT_RUN"):
        w, m = World(), _m()
        p = tmp_path / f"{outcome}.jsonl"
        st = _seed(p, m, w, STAGES["cleaned_before_outcome"], armed=False)
        st.append("outcome", scenario_id="T6", outcome=outcome)
        eng, _ = _engine(p, m, w)
        eng.recovery_gate()                                    # no exception


def test_definite_rejection_records_not_run_so_it_is_terminal(tmp_path, stub_verify):
    from orchestrator.railway_api import RailwayRejected
    w, m = World(), _m()

    def reject(values):
        w.writes.append(dict(values))
        raise RailwayRejected("HTTP 400 ['BAD_USER_INPUT']")
    w.upsert_test_variables = reject
    p = tmp_path / "s.jsonl"
    eng, st = _engine(p, m, w)
    assert "activation was not applied" in eng.run_today()
    assert st.outcome_of("T6") == "NOT_RUN"
    eng.recovery_gate()                                        # terminal: no halt


def test_disabled_notifier_is_not_treated_as_delivered_and_runner_exits_nonzero(tmp_path, stub_verify, capsys):
    w, m = World(), _m()
    from tests.orchestrator.volume_fixture import check_for_state_dir, volume_state_dir
    state_dir = volume_state_dir(tmp_path)
    _seed(state_dir / f"{m.batch_id}.jsonl", m, w, STAGES["during_entry"])
    disabled = Notifier("", "", "", enabled=False)

    def build(state, lock):
        return E.Deps(alpaca=w, db=w, railway=w, notifier=disabled, state=state, now=w.now, sleep=w.sleep,
                      lock=lock)
    code, msg = run_locked(check_for_state_dir(state_dir), m, build)
    err = capsys.readouterr().err
    assert code == EXIT_RECOVERY_HALT and "FATAL CRITICAL" in err and "NO NOTIFICATION WAS DELIVERED" in err
    assert w.writes == []


def test_configured_notifier_sends_telegram_and_healthchecks_fail(tmp_path, stub_verify):
    w, m = World(), _m()
    p = tmp_path / "s.jsonl"
    _seed(p, m, w, STAGES["during_entry"])
    posts = []
    n = Notifier("TOKEN", "CHAT", "https://hc-ping.com/abc", enabled=True,
                 post=lambda u, b: posts.append(u) or 200,
                 now=lambda: datetime(2027, 1, 4, 16, 30, tzinfo=timezone.utc))      # 02:30 Brisbane
    with pytest.raises(E.IncompleteActivationHalt) as ei:
        _engine(p, m, w, notifier=n)[0].run_today()
    assert ei.value.delivered == {"telegram": True, "healthchecks": True}             # not queued overnight
    assert any("api.telegram.org" in u for u in posts) and any(u.endswith("/fail") for u in posts)


def test_failing_notifier_is_reported_as_not_delivered(tmp_path, stub_verify):
    w, m = World(), _m()
    p = tmp_path / "s.jsonl"
    _seed(p, m, w, STAGES["during_entry"])

    class Broken:
        def critical(self, msg):
            raise OSError("down")
    with pytest.raises(E.IncompleteActivationHalt) as ei:
        _engine(p, m, w, notifier=Broken())[0].run_today()
    assert ei.value.delivered == {"telegram": False, "healthchecks": False}


def test_dry_run_reports_the_incomplete_activation_as_a_blocker(tmp_path, stub_verify):
    from orchestrator import dryrun as DR
    w, m = World(), _m()
    p = tmp_path / "s.jsonl"
    _seed(p, m, w, STAGES["during_entry"])
    d = mf.example_manifest()
    d["scenarios"] = [s for s in d["scenarios"] if s["scenario_id"] in ("T6", "L24")]
    d["scenarios"][0]["accepted_invariant_criteria"] = ["T6-8", "T6-9"]
    rep = DR.dry_run(json.dumps(d), m.sha256, {}, now=START, state_path=str(p))
    assert rep["run_state"]["incomplete_activations"] == ["T6"]
    assert any(b.startswith("R4:") for b in rep["blockers"])
