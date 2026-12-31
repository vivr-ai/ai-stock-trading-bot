"""Stage 4 (plan rev. 4 §5.3, §6; decisions D4, D5, D6): cadence, precedence, exit codes,
close-batch and ack-alert. Real temp volumes and files; fake staging, broker and notifier only."""
import argparse
import inspect
import json
import os
from datetime import timedelta

import pytest

from orchestrator import __main__ as CLI
from orchestrator import admin as AD
from orchestrator import engine as E
from orchestrator import manifest as mf
from orchestrator import outbox as OB
from orchestrator import runner as RN
from orchestrator.lock import ProcessLock
from orchestrator.notify import ACTION_REQUIRED, CRITICAL
from orchestrator.runstate import RunState
from tests.orchestrator.test_engine import START, World, _manifest, stub_verify  # noqa: F401
from tests.orchestrator.volume_fixture import existing_check, make_volume

OK = "CONFIRMED NOW"


# ---- helpers ------------------------------------------------------------------------------------
@pytest.fixture
def vol(tmp_path):
    root, vid, proc = make_volume(tmp_path)
    return existing_check(root, vid, proc), f"{root}/state"


def _state(sd, m, w):
    return RunState(f"{sd}/{m.batch_id}.jsonl", m.batch_id, m.sha256, clock=w.now)


def _eng(sd, m, w):
    st = _state(sd, m, w)
    return E.Engine(m, E.Deps(alpaca=w, db=w, railway=w, notifier=w, state=st, now=w.now, sleep=w.sleep)), st


def _run(eng):
    try:
        return eng.run_today()
    except E.IncompleteActivationHalt as exc:
        return f"R4: {exc.scenarios}"


def _journal(sd, m):
    return OB.JsonlJournal(f"notify-{m.batch_id}.jsonl", directory=sd).load()


def _intents(sd, m, cid=None):
    return [r for r in _journal(sd, m) if r["kind"] == "notify_intent" and (cid is None or r["condition_id"] == cid)]


def _conds(sd, m, w):
    return OB.derive_conditions(m.batch_id, _state(sd, m, w).events)


def _raw(sd, m):
    p = f"{sd}/{m.batch_id}.jsonl"
    return open(p, "rb").read() if os.path.exists(p) else b""


def _close(check, m, conds, acks=(), answers=None, clock=None, tty=True, reason="operator closed after review",
           operator="viv"):
    out, it = [], iter(answers if answers is not None else [OK, "0 positions, 0 orders", OK, "", OK, ""])
    ticks = clock or iter(START + timedelta(seconds=10 * i) for i in range(100))
    code = AD.close_batch(check, m, m.sha256, conds, reason, operator, acks, isatty=lambda: tty,
                          ask=lambda prompt: next(it), out=out.append, clock=lambda: next(ticks),
                          getuser=lambda: "orch")
    return code, "\n".join(out)


def _critical_b(sd, m, w):
    """A CRITICAL/B condition: an implied stop written before StopBatch (crash before batch_stopped)."""
    st = _state(sd, m, w)
    st.append("preflight_blocked", scenario_id="T6", failures=["x"])
    return OB.derive_conditions(m.batch_id, st.events)[0]


def _ids(sd, m, w):
    return ",".join(c.condition_id for c in _conds(sd, m, w))


# ---- precedence (§6.2) --------------------------------------------------------------------------
def test_precedence_order_in_run_today():
    src = inspect.getsource(E.Engine.run_today)
    order = [src.index(x) for x in ("_require_lock()", "_closure_step()", "_outbox_cycle()", "recovery_gate()",
                                    "st.stopped_reason", "batch_expiry_utc")]
    assert order == sorted(order)


def test_r4_then_valid_closure_is_terminal_with_no_more_r4(vol, stub_verify):
    check, sd = vol
    w, m = World(), _manifest(("T6",))
    st = _state(sd, m, w)
    st.append("activation_intent", scenario_id="T6")                    # activated, never finished: R4
    assert _run(_eng(sd, m, w)[0]).startswith("R4")
    code, out = _close(check, m, _ids(sd, m, w), acks=["T6"])
    assert code == 0, out
    before, n = _raw(sd, m), len(_intents(sd, m))
    eng, _ = _eng(sd, m, w)
    assert _run(eng).startswith("batch closed") and eng.exit_kind == "closed"
    assert _raw(sd, m) == before and len(_intents(sd, m)) == n            # nothing written, nothing sent


def test_stopped_batch_exits_8_and_closed_batch_exits_0_via_the_runner(vol, stub_verify):
    check, sd = vol
    w, m = World(), _manifest(("T6",))
    _critical_b(sd, m, w)

    def deps(state, lock):
        return E.Deps(alpaca=w, db=w, railway=w, notifier=w, state=state, now=w.now, sleep=w.sleep, lock=lock)
    code, status = RN.run_locked(check, m, deps)
    assert (code, status.startswith("batch stopped earlier")) == (RN.EXIT_STOPPED, True) and code == 8
    assert _close(check, m, _ids(sd, m, w))[0] == 0
    code, status = RN.run_locked(check, m, deps)
    assert code == RN.EXIT_CLOSED == 0 and status.startswith("batch closed")


def test_a_new_stop_in_this_invocation_also_exits_8(vol, stub_verify):
    check, sd = vol
    w, m = World(), _manifest(("L24",))
    stub_verify["v"] = "FAIL"

    def deps(state, lock):
        return E.Deps(alpaca=w, db=w, railway=w, notifier=w, state=state, now=w.now, sleep=w.sleep, lock=lock)
    assert RN.run_locked(check, m, deps)[0] == 8


def test_lock_held_means_exit_5_for_close_batch_and_runner(vol, stub_verify):
    check, sd = vol
    w, m = World(), _manifest(("T6",))
    _critical_b(sd, m, w)
    s = check()
    lk = ProcessLock(s.state_dir, dir_fd=s.state_fd)
    lk.acquire()
    try:
        before = _raw(sd, m)
        assert _close(check, m, _ids(sd, m, w))[0] == 5
        assert RN.run_locked(check, m, lambda st, l: pytest.fail("no deps while locked"))[0] == 5
        assert _raw(sd, m) == before
    finally:
        lk.release()
        s.close()


# ---- close-batch contract (§6.3, D5) ------------------------------------------------------------
def test_close_records_exact_strings_and_clock_timestamps(vol):
    check, sd = vol
    w, m = World(), _manifest(("T6",))
    c = _critical_b(sd, m, w)
    ticks = iter(START + timedelta(minutes=i) for i in (1, 2, 3, 4, 5))
    code, out = _close(check, m, c.condition_id, clock=ticks)
    assert code == 0 and "NOT independently verified" in out
    ev = _state(sd, m, w).events[-1]
    assert ev["kind"] == "batch_closed"
    assert ev["closure_type"] == "ADMINISTRATIVE \u2014 OPERATOR-ATTESTED"
    assert ev["verification"] == "none performed by the orchestrator"
    assert ev["operator"] == {"supplied": "viv", "process_user": "orch", "note": "unauthenticated identifiers"}
    assert [a["basis"] for a in ev["attestations"]] == ["OPERATOR ATTESTATION \u2014 not independently verified"] * 3
    assert [a["statement"] for a in ev["attestations"]] == list(AD.ATTESTATIONS)
    assert [a["confirmed_at"] for a in ev["attestations"]] == [(START + timedelta(minutes=i)).isoformat()
                                                               for i in (1, 2, 3)]
    assert ev["closed_at"] == (START + timedelta(minutes=4)).isoformat()
    assert ev["attestations"][0]["operator_note"] == "0 positions, 0 orders"
    assert ev["closed_conditions"] == [c.condition_id] and ev["acknowledged_incomplete"] == []
    assert "cleanup_verified" not in json.dumps(ev) and "outcome" not in ev


def test_cli_has_no_timestamp_argument():
    seen = {}
    real = argparse.ArgumentParser.parse_args

    def spy(self, args=None, namespace=None):
        for a in self._actions:
            if isinstance(a, argparse._SubParsersAction):
                seen.update({n: [o for act in sp._actions for o in act.option_strings] for n, sp in a.choices.items()})
        raise SystemExit(0)
    argparse.ArgumentParser.parse_args = spy
    try:
        with pytest.raises(SystemExit):
            CLI.main(["close-batch"])
    finally:
        argparse.ArgumentParser.parse_args = real
    opts = seen["close-batch"]
    assert set(opts) == {"-h", "--help", "--manifest", "--approved-sha256", "--close-conditions", "--reason",
                         "--operator", "--acknowledge-incomplete-activation"}
    assert not any(k in o for o in opts for k in ("time", "date", "_at", "-at", "when", "confirmed"))


@pytest.mark.parametrize("case", ["non_tty", "wrong_phrase_first", "abort_mid_protocol", "window", "late_write",
                                  "missing_condition", "unknown_condition", "wrong_ack", "wrong_manifest",
                                  "short_reason", "no_operator"])
def test_close_batch_refusals_write_nothing(vol, case):
    check, sd = vol
    w, m = World(), _manifest(("T6",))
    c = _critical_b(sd, m, w)
    _state(sd, m, w).append("state_conflict", scenario_id="T6")             # a second open condition
    ids = _ids(sd, m, w)
    kw = {}
    if case == "non_tty":
        kw["tty"] = False
    elif case == "wrong_phrase_first":
        kw["answers"] = ["confirmed now"]
    elif case == "abort_mid_protocol":
        kw["answers"] = [OK, "", "yes", ""]
    elif case == "window":
        kw["clock"] = iter([START, START + timedelta(minutes=4), START + timedelta(minutes=10, seconds=1)])
    elif case == "late_write":
        kw["clock"] = iter([START, START + timedelta(minutes=1), START + timedelta(minutes=2),
                            START + timedelta(minutes=10, seconds=1)])
    elif case == "missing_condition":
        ids = c.condition_id
    elif case == "unknown_condition":
        ids += ",nope:1"
    elif case == "wrong_ack":
        kw["acks"] = ["T6"]
    elif case == "short_reason":
        kw["reason"] = "too short"
    elif case == "no_operator":
        kw["operator"] = " "
    before = _raw(sd, m)
    if case == "wrong_manifest":
        out = []
        code = AD.close_batch(check, m, "0" * 64, ids, "operator closed after review", "viv", (),
                              isatty=lambda: True, ask=lambda p: OK, out=out.append)
    else:
        code, out = _close(check, m, ids, **kw)
    assert code == 3, out
    assert _raw(sd, m) == before


def test_idempotent_reclose_prints_and_writes_nothing(vol):
    check, sd = vol
    w, m = World(), _manifest(("T6",))
    c = _critical_b(sd, m, w)
    assert _close(check, m, c.condition_id)[0] == 0
    before = _raw(sd, m)
    code, out = _close(check, m, c.condition_id, answers=[])
    assert code == 0 and "ALREADY CLOSED" in out and _raw(sd, m) == before


def test_close_with_no_open_conditions_requires_explicit_none(vol):
    check, sd = vol
    w, m = World(), _manifest(("T6",))
    assert _close(check, m, "")[0] == 3 and _raw(sd, m) == b""             # an empty list is not explicit
    assert _close(check, m, "none")[0] == 0
    assert _state(sd, m, w).events[-1]["closed_conditions"] == []


def test_torn_closure_is_not_a_closure(vol, stub_verify):
    check, sd = vol
    w, m = World(), _manifest(("T6",))
    _critical_b(sd, m, w)
    with open(f"{sd}/{m.batch_id}.jsonl", "a") as f:
        f.write('{"kind": "batch_closed", "closed_conditions": [')     # crash during the close write
    eng, st = _eng(sd, m, w)
    assert _run(eng).startswith("R4") and eng.exit_kind != "closed"
    assert _close(check, m, _ids(sd, m, w))[0] == 3                   # refuses on a torn record


def test_closed_batch_reuse_is_refused(vol, stub_verify):
    check, sd = vol
    w, m = World(), _manifest(("T6",))
    c = _critical_b(sd, m, w)
    assert _close(check, m, c.condition_id)[0] == 0
    d = json.loads(m.raw)
    d["max_sessions"] = int(d["max_sessions"]) + 1                       # same batch id, new manifest
    m2 = mf.load(json.dumps(d), now=START)
    code, status = RN.run_locked(check, m2, lambda st, lk: pytest.fail("no deps for a reused batch id"))
    assert code == RN.EXIT_STATE
    code, _ = RN.run_locked(check, m, lambda st, lk: E.Deps(alpaca=w, db=w, railway=w, notifier=w, state=st,
                                                              now=w.now, sleep=w.sleep, lock=lk))
    assert code == 0                                                     # the same manifest: closed, nothing runs


def test_an_event_after_a_closure_invalidates_it_and_everything_alerts(vol, stub_verify):
    check, sd = vol
    w, m = World(), _manifest(("T6",))
    c = _critical_b(sd, m, w)
    _run(_eng(sd, m, w)[0])                                                # initial alert for the old condition
    assert _close(check, m, c.condition_id)[0] == 0
    later = _state(sd, m, w).append("state_conflict", scenario_id="T6")   # a condition created after closure
    eng, st = _eng(sd, m, w)
    out = _run(eng)
    assert eng.exit_kind != "closed" and out.startswith("batch stopped earlier")
    kinds = {x.kind: x for x in OB.derive_conditions(m.batch_id, st.events)}
    assert {"preflight_blocked", "state_conflict", "closure_invalid"} <= set(kinds)
    assert any(e["kind"] == "closure_invalid" for e in st.events)
    for k in ("state_conflict", "closure_invalid"):
        assert _intents(sd, m, kinds[k].condition_id), k                  # alerted
    assert any(r["purpose"].startswith("repeat:") for r in _intents(sd, m, c.condition_id))   # old one reopens
    n = len(st.events)
    _run(_eng(sd, m, w)[0])
    assert len(_state(sd, m, w).events) == n                              # closure_invalid recorded once


def test_valid_closure_still_serves_unclosed_journal_deliveries(vol, stub_verify):
    check, sd = vol
    w, m = World(), _manifest(("T6",))
    c = _critical_b(sd, m, w)
    _run(_eng(sd, m, w)[0])
    assert _close(check, m, c.condition_id)[0] == 0
    ob = OB.Outbox(OB.JsonlJournal(f"notify-{m.batch_id}.jsonl", directory=sd), m.batch_id, "old")
    other = OB.Condition(f"{m.batch_id}:runstate_unreadable:x", "runstate_unreadable:x", "runstate_unreadable",
                         "-", CRITICAL, None, "unreadable earlier")
    ob._intent(other, "initial", 1, ("telegram",), {"what": "x"})
    ob._results(f"{other.condition_id}:initial", 1, {"telegram": "failed"})
    ob._intent(OB.Condition(c.condition_id, c.source_event_id, c.kind, "T6", CRITICAL, "B", ""), "late", 1,
               ("telegram",), {"what": "y"})                               # pending, but its condition is closed
    calls = []
    OB_deliver = OB.deliver
    try:
        OB.deliver = lambda n, msg, ch, ref, silent=False: calls.append(ref) or {x: "accepted" for x in ch}
        eng, _ = _eng(sd, m, w)
        eng._make_msg = staticmethod(lambda d: d)
        assert _run(eng).startswith("batch closed")
    finally:
        OB.deliver = OB_deliver
    assert calls == [f"{other.condition_id}:initial attempt 2"]


# ---- ack-alert (§6.4, D4) -----------------------------------------------------------------------
def _ack(check, m, cond, note="seen it"):
    out = []
    return AD.ack_alert(check, m, m.sha256, cond, "viv", note, out=out.append, getuser=lambda: "orch"), "\n".join(out)


def test_ack_is_recorded_only_and_changes_nothing(vol, stub_verify):
    check, sd = vol
    w, m = World(), _manifest(("T6",))
    c = _critical_b(sd, m, w)
    _run(_eng(sd, m, w)[0])
    state_before = _raw(sd, m)
    code, out = _ack(check, m, c.condition_id)
    assert code == 0 and "does NOT" in out
    code, _ = _ack(check, m, c.condition_id)
    acks = [r for r in _journal(sd, m) if r["kind"] == "operator_ack"]
    assert [a["duplicate"] for a in acks] == [False, True] and _raw(sd, m) == state_before   # journal only
    assert acks[0]["operator"]["note"] == "unauthenticated identifiers"
    for _ in range(2):                                                     # CRITICAL keeps repeating (D4)
        eng, st = _eng(sd, m, w)
        assert _run(eng).startswith("batch stopped earlier")
    reps = [r for r in _intents(sd, m, c.condition_id) if r["purpose"].startswith("repeat:")]
    assert len(reps) == 2
    after = {x.condition_id: (x.severity, x.category) for x in _conds(sd, m, w)}
    assert after[c.condition_id] == (CRITICAL, "B")
    assert not any(e["kind"] in ("batch_closed", "batch_resumed") for e in _state(sd, m, w).events)


def test_ack_refuses_unknown_and_closed_conditions_and_is_not_inherited(vol, stub_verify):
    check, sd = vol
    w, m = World(), _manifest(("T6",))
    c = _critical_b(sd, m, w)
    assert _ack(check, m, "nope:1")[0] == 3
    assert _ack(check, m, c.condition_id)[0] == 0
    new = _state(sd, m, w).append("state_conflict", scenario_id="T6")
    _run(_eng(sd, m, w)[0])
    _run(_eng(sd, m, w)[0])
    nc = next(x for x in _conds(sd, m, w) if x.source_event_id == new["event_id"])
    assert any(r["purpose"].startswith("repeat:") for r in _intents(sd, m, nc.condition_id))
    assert not [a for a in _journal(sd, m) if a["kind"] == "operator_ack" and a["condition_id"] == nc.condition_id]
    assert _close(check, m, _ids(sd, m, w))[0] == 0
    assert _ack(check, m, c.condition_id)[0] == 3                          # closed


# ---- cadence table (§5.3), row by row ----------------------------------------------------------
def test_row_action_required_a_initial_then_one_silent_reminder_per_session_day(vol, stub_verify):
    check, sd = vol
    w, m = World(), _manifest(("L24",))
    stub_verify["v"] = "FAIL"
    _run(_eng(sd, m, w)[0])                                                # Mon: stop, ACTION_REQUIRED/A
    c = next(x for x in _conds(sd, m, w))
    assert (c.severity, c.category) == (ACTION_REQUIRED, "A")
    for _ in range(3):
        _run(_eng(sd, m, w)[0])                                            # same day: nothing more
    assert [r["purpose"] for r in _intents(sd, m, c.condition_id)] == ["initial"]
    w.t = START + timedelta(days=1)                                        # Tue (session day)
    for _ in range(3):
        _run(_eng(sd, m, w)[0])
    w.t = START + timedelta(days=5)                                        # Sat: not a session day
    _run(_eng(sd, m, w)[0])
    purposes = [r["purpose"] for r in _intents(sd, m, c.condition_id)]
    assert purposes == ["initial", "reminder:2027-01-05"]
    assert all(r["channels"] == ["telegram"] for r in _intents(sd, m, c.condition_id))
    assert not [s for s, _ in w.sent if s == "hc_fail"]


@pytest.mark.parametrize("category", ["A", "B"])
def test_rows_critical_repeat_every_invocation_regardless_of_acceptance(vol, stub_verify, category):
    check, sd = vol
    w, m = World(), _manifest(("L24",))
    eng, st = _eng(sd, m, w)
    if category == "B":
        w.open_orders_strict = lambda: [{"id": "1", "status": "new", "symbol": "VZ"}]
    eng._stop(E.StopBatch(CRITICAL, "L24", "test", False, ""))
    c = _conds(sd, m, w)[0]
    assert (c.severity, c.category) == (CRITICAL, category)
    for _ in range(3):
        _run(_eng(sd, m, w)[0])
    purposes = [r["purpose"] for r in _intents(sd, m, c.condition_id)]
    assert purposes[0] == "initial" and sum(p.startswith("repeat:") for p in purposes) == 3
    assert all(r["channels"] == ["telegram", "healthchecks"] for r in _intents(sd, m, c.condition_id))
    assert _close(check, m, c.condition_id)[0] == 0
    n = len(_intents(sd, m))
    for _ in range(2):
        _run(_eng(sd, m, w)[0])
    assert len(_intents(sd, m)) == n                                       # after closure: none


def test_failed_channel_is_retried_and_repeat_still_sent_in_the_same_invocation(vol, stub_verify):
    check, sd = vol
    w, m = World(), _manifest(("T6",))
    c = _critical_b(sd, m, w)
    w.hc_fail = lambda msg="": False                                        # provider refuses
    _run(_eng(sd, m, w)[0])
    _run(_eng(sd, m, w)[0])
    recs = _intents(sd, m, c.condition_id)
    init = [r for r in recs if r["purpose"] == "initial"]
    assert [r["attempt"] for r in init] == [1, 2] and init[1]["channels"] == ["healthchecks"]
    assert sum(r["purpose"].startswith("repeat:") for r in recs) == 1


def test_r4_repeat_is_sent_once_per_invocation(vol, stub_verify):
    check, sd = vol
    w, m = World(), _manifest(("T6",))
    _state(sd, m, w).append("activation_intent", scenario_id="T6")
    for _ in range(3):
        _run(_eng(sd, m, w)[0])
    c = next(x for x in _conds(sd, m, w) if x.kind == "recovery_halt")
    purposes = [r["purpose"] for r in _intents(sd, m, c.condition_id)]
    assert purposes[0] == "initial" and len(purposes) == 3                # initial + one repeat per later run


def test_expired_manifest_still_loads_for_run_but_not_for_validate():
    d = mf.example_manifest("2027-01-02T21:00:00Z")
    text = json.dumps(d)
    with pytest.raises(mf.ManifestError, match="expired"):
        mf.load(text, now=START)
    assert mf.load(text, now=START, allow_expired=True).batch_id == d["batch_id"]


def test_expired_batch_with_open_critical_keeps_repeating(vol, stub_verify):
    check, sd = vol
    w, m = World(), _manifest(("T6",))
    c = _critical_b(sd, m, w)
    w.t = m.batch_expiry_utc + timedelta(days=1)
    for _ in range(3):                                                     # initial, then a repeat per run
        _run(_eng(sd, m, w)[0])
    assert sum(r["purpose"].startswith("repeat:") for r in _intents(sd, m, c.condition_id)) == 2


# ---- runner-side validity of a closure record written by anything other than close-batch ------
def _valid_record(sd, m, w, check):
    assert _close(check, m, _ids(sd, m, w))[0] == 0
    return _state(sd, m, w).events[-1]


@pytest.mark.parametrize("tamper", ["subset", "superset", "ack", "manifest_field", "type", "two_attestations",
                                    "basis"])
def test_engine_rejects_a_closure_record_that_breaks_any_validity_rule(tmp_path, stub_verify, tamper):
    root, vid, proc = make_volume(tmp_path, "a")
    check, sd = existing_check(root, vid, proc), f"{root}/state"
    w, m = World(), _manifest(("T6",))
    _critical_b(sd, m, w)
    _state(sd, m, w).append("state_conflict", scenario_id="T6")
    good = _valid_record(sd, m, w, check)
    # rebuild the file without the valid closure, then append a tampered copy
    p = f"{sd}/{m.batch_id}.jsonl"
    lines = open(p).read().splitlines()[:-1]
    open(p, "w").write("\n".join(lines) + "\n")
    rec = {k: v for k, v in good.items() if k not in ("t", "batch_id", "manifest", "kind", "event_id")}
    if tamper == "subset":
        rec["closed_conditions"] = rec["closed_conditions"][:1]
    elif tamper == "superset":
        rec["closed_conditions"] = rec["closed_conditions"] + ["x:y"]
    elif tamper == "ack":
        rec["acknowledged_incomplete"] = ["T6"]
    elif tamper == "type":
        rec["closure_type"] = "VERIFIED"
    elif tamper == "two_attestations":
        rec["attestations"] = rec["attestations"][:2]
    elif tamper == "basis":
        rec["attestations"] = [dict(a, basis="verified") for a in rec["attestations"]]
    st = _state(sd, m, w)
    if tamper == "manifest_field":
        assert OB.closure_problems(m.batch_id, st.events + [dict(good, manifest="f" * 64)], False, m.sha256, [])
        return
    st.append("batch_closed", **rec)
    eng, st = _eng(sd, m, w)
    assert _run(eng).startswith("batch stopped earlier") and eng.exit_kind != "closed"
    assert any(e["kind"] == "closure_invalid" for e in st.events)


def test_an_invalid_closure_on_an_unstopped_batch_never_allows_a_scenario(vol, stub_verify):
    check, sd = vol
    w, m = World(), _manifest(("L24",))
    _state(sd, m, w).append("batch_closed", closed_conditions=[], acknowledged_incomplete=[],
                            closure_type="something else", attestations=[])
    eng, st = _eng(sd, m, w)
    assert _run(eng).startswith("batch stopped earlier") and w.writes == []
    assert not any(e["kind"] in ("preflight_ok", "activation_intent") for e in st.events)
