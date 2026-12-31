"""Stage 5 (plan rev. 4 §7.2; D7): liveness and progress pings, phases, overrun, schedule.
Fake clock and fake staging only; no Railway Cron or Healthchecks configuration is touched."""
import inspect
import threading
import time as _time
from datetime import date, datetime, time, timedelta, timezone

import pytest

from orchestrator import engine as E
from orchestrator import heartbeat as HB
from orchestrator import outbox as OB
from orchestrator import runner as RN
from orchestrator.lock import ProcessLock
from orchestrator.notify import CRITICAL
from orchestrator.runstate import RunState
from tests.orchestrator.test_engine import START, World, _manifest, stub_verify  # noqa: F401
from tests.orchestrator.volume_fixture import existing_check, make_volume


class PingWorld(World):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.pings = []

    def hc_ping(self, m=""):
        self.pings.append((self.t, m))
        return True


def _eng(tmp_path, w, m):
    st = RunState(str(tmp_path / "s.jsonl"), m.batch_id, m.sha256, clock=w.now)
    return E.Engine(m, E.Deps(alpaca=w, db=w, railway=w, notifier=w, state=st, now=w.now, sleep=w.sleep)), st


def _run(eng):
    try:
        return eng.run_today()
    except E.IncompleteActivationHalt as exc:
        return f"R4: {exc.scenarios}"


# ---- healthy cadence and throttling -----------------------------------------------------------
def test_healthy_run_pings_liveness_then_throttled_progress_in_every_phase(tmp_path, stub_verify):
    w, m = PingWorld(), _manifest(("L24",))
    eng, st = _eng(tmp_path, w, m)
    entered, real_phase = [], eng.hb.phase
    eng.hb.phase = lambda name, deadline: entered.append(name) or real_phase(name, deadline)
    assert eng.run_today() == "batch complete"
    assert set(entered) == set(HB.PHASES)                                     # every bounded phase is entered
    notes = [n for _, n in w.pings]
    assert notes[0] == "liveness" and notes[-1] == "batch idle/complete"
    phases = {n.split()[1] for n in notes if n.startswith("progress ")}
    assert {"wait_preflight", "monitor"} <= phases        # short phases may fall inside the 5-min throttle
    prog = [t for t, n in w.pings if n.startswith("progress ")]
    assert all(b - a >= HB.PROGRESS_EVERY for a, b in zip(prog, prog[1:]))       # at most once per 5 min
    assert len(prog) >= 10


def test_progress_needs_a_completed_iteration_and_no_background_thread():
    src = inspect.getsource(HB) + inspect.getsource(E)
    assert "threading" not in src and "Thread(" not in src
    sent = []
    t = [START]
    hb = HB.Heartbeat(type("N", (), {"hc_ping": lambda self, m: sent.append(m) or True})(), lambda: t[0],
                      lambda: False)
    with hb.phase("monitor", START + timedelta(minutes=30)):
        t[0] += timedelta(minutes=20)                # time passes, but no iteration completed
        assert sent == []
        hb.iteration_completed()
        assert sent == ["progress monitor"]
        t[0] += timedelta(minutes=4)
        hb.iteration_completed()
        assert sent == ["progress monitor"]           # throttled
        t[0] += timedelta(minutes=1)
        hb.iteration_completed()
        assert sent == ["progress monitor"] * 2
    with pytest.raises(ValueError):
        with hb.phase("nonsense", START):
            pass


def test_a_hung_adapter_stops_pings(tmp_path, stub_verify):
    w, m = PingWorld(), _manifest(("L24",))
    gate, entered = threading.Event(), threading.Event()
    real = w.latest_deployment
    calls = {"n": 0}

    def hang():
        calls["n"] += 1
        if calls["n"] == 3:                          # inside await_deployment, after activation
            entered.set()
            gate.wait(5)
            raise RuntimeError("released by the test")
        return real()
    w.latest_deployment = hang
    eng, st = _eng(tmp_path, w, m)
    th = threading.Thread(target=lambda: pytest.raises(Exception, eng.run_today), daemon=True)
    th.start()
    assert entered.wait(5)
    n = len(w.pings)
    _time.sleep(0.3)
    assert len(w.pings) == n                         # nothing pings while the main flow is blocked
    gate.set()
    th.join(5)


# ---- phase overrun ------------------------------------------------------------------------------
def test_phase_overrun_records_an_implied_stop_and_critical_then_pings_stop(tmp_path, stub_verify):
    w, m = PingWorld(), _manifest(("L24",))
    real_sleep = w.sleep
    state = {"jumped": False}

    def sleep(s):
        real_sleep(s)
        if w.activated_at and not state["jumped"]:   # first sleep after activation: stuck for 20 min
            state["jumped"] = True
            w.t += timedelta(minutes=20)
    w.sleep = sleep
    eng, st = _eng(tmp_path, w, m)
    eng.x.sleep = sleep
    assert "overran its deadline" in eng.run_today()
    ov = [e for e in st.events if e["kind"] == "phase_overrun"]
    assert len(ov) == 1 and ov[0]["phase"] == "await_deployment"
    stop = next(e for e in st.events if e["kind"] == "batch_stopped")
    assert stop["severity"] == CRITICAL and stop["stop_of"] == ov[0]["event_id"]
    assert any(s == CRITICAL for s, _ in w.sent) and any(s == "hc_fail" for s, _ in w.sent)
    n = len(w.pings)
    eng2, _ = _eng(tmp_path, w, m)
    assert _run(eng2).startswith("R4")               # activated without an outcome: R4 on the next run
    assert len(w.pings) == n                         # CRITICAL open: no liveness ping


def test_existing_monitor_deadlines_come_before_the_phase_deadline():
    src = inspect.getsource(E.Engine._monitor_in_phase)
    assert "flat_deadline + timedelta(minutes=10)" in src and "entry_deadline" in src


# ---- liveness rules -----------------------------------------------------------------------------
def test_holiday_still_pings_liveness_and_runs_nothing(tmp_path, stub_verify):
    w, m = PingWorld(), _manifest(("L24",))
    w.t = datetime(2027, 1, 18, 15, 0, tzinfo=timezone.utc)                    # MLK day
    eng, st = _eng(tmp_path, w, m)
    assert eng.run_today() == "not an eligible NYSE session"
    assert [n for _, n in w.pings] == ["liveness"] and w.writes == []


def test_critical_open_means_no_success_ping_but_action_required_a_allows_it(tmp_path, stub_verify):
    w, m = PingWorld(), _manifest(("L24",))
    stub_verify["v"] = "FAIL"
    eng, st = _eng(tmp_path, w, m)
    eng.run_today()                                                            # ACTION_REQUIRED/A stop
    w.pings.clear()
    _run(_eng(tmp_path, w, m)[0])
    assert [n for _, n in w.pings] == ["liveness"]
    st2 = RunState(str(tmp_path / "s.jsonl"), m.batch_id, m.sha256, clock=w.now)
    st2.append("state_conflict", scenario_id="L24")                            # a CRITICAL/B condition
    w.pings.clear()
    _run(_eng(tmp_path, w, m)[0])
    assert w.pings == []


def test_r4_never_pings(tmp_path, stub_verify):
    w, m = PingWorld(), _manifest(("T6",))
    RunState(str(tmp_path / "s.jsonl"), m.batch_id, m.sha256, clock=w.now).append("activation_intent",
                                                                                   scenario_id="T6")
    assert _run(_eng(tmp_path, w, m)[0]).startswith("R4")
    assert w.pings == []


def test_lock_held_exit_5_never_pings(tmp_path):
    root, vid, proc = make_volume(tmp_path)
    check = existing_check(root, vid, proc)
    s = check()
    lk = ProcessLock(s.state_dir, dir_fd=s.state_fd)
    lk.acquire()
    try:
        code, _ = RN.run_locked(check, _manifest(("T6",)), lambda st, l: pytest.fail("no notifier is built"))
        assert code == 5
    finally:
        lk.release()
        s.close()


def test_unknown_condition_state_is_treated_as_critical_open(tmp_path):
    w, m = PingWorld(), _manifest(("T6",))
    eng, st = _eng(tmp_path, w, m)
    st.events.append({"kind": "batch_stopped", "severity": object()})          # undecodable
    eng.m = None                                                               # forces an exception
    assert eng._critical_open() is True


# ---- schedule arithmetic (DST: 14 Mar and 7 Nov 2027) --------------------------------------------
@pytest.mark.parametrize("day,window", [
    (date(2027, 3, 12), ("08:00", "15:30")),       # Fri, EST
    (date(2027, 3, 13), None),                     # Sat: no invocation
    (date(2027, 3, 15), ("09:00", "16:30")),       # Mon, EDT
    (date(2027, 11, 5), ("09:00", "16:30")),       # Fri, EDT
    (date(2027, 11, 6), None),                     # Sat: no invocation
    (date(2027, 11, 8), ("08:00", "15:30")),       # Mon, EST
])
def test_cron_window_in_new_york_time_across_dst(day, window):
    w = HB.cron_window_et(day)
    if window is None:
        assert w is None and HB.cron_ticks_utc(day) == []
        return
    assert (f"{w[0]:%H:%M}", f"{w[1]:%H:%M}") == window
    ticks = HB.cron_ticks_utc(day)
    assert len(ticks) == 16 and ticks[0].time() == time(13, 0) and ticks[-1].time() == time(20, 30)
    et = [t.astimezone(HB.nyse.ET) for t in ticks]
    t6_preflight = datetime.combine(day, time(10, 5), tzinfo=HB.nyse.ET)
    l24_limit = datetime.combine(day, time(15, 30), tzinfo=HB.nyse.ET)
    assert et[0] <= t6_preflight and et[-1] >= l24_limit                       # both covered either season


def test_schedule_constants_match_decision_d7():
    assert HB.CRON_EXPRESSION == "*/30 13-20 * * 1-5"
    assert HB.HC_GRACE == timedelta(minutes=20) and HB.PROGRESS_EVERY == timedelta(minutes=5)
    assert HB.PHASES == ("wait_preflight", "wait_slot", "await_deployment", "monitor", "cleanup")
