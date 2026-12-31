"""Stage 2 (plan rev. 4 §4): notification outbox, conditions, reconciliation, and the complete
implied-stop rule (F9 + F9b). Local and deterministic; the World fake plays staging."""
import ast
import json
import os
import urllib.error

import pytest

from orchestrator import engine as E
from orchestrator import outbox as OB
from orchestrator import runstate as RS
from orchestrator.notify import ACTION_REQUIRED, CRITICAL, Message, Notifier
from orchestrator.runstate import RunState
from tests.orchestrator.test_engine import START, World, _manifest, stub_verify  # noqa: F401
from tests.orchestrator.test_recovery_gate import ARMED, REQ

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _st(tmp_path, m, w):
    return RunState(str(tmp_path / "s.jsonl"), m.batch_id, m.sha256, clock=w.now)


def _eng(tmp_path, m, w, notifier=None):
    st = _st(tmp_path, m, w)
    return E.Engine(m, E.Deps(alpaca=w, db=w, railway=w, notifier=notifier or w, state=st,
                              now=w.now, sleep=w.sleep)), st


def _journal(tmp_path, m):
    return OB.JsonlJournal(f"notify-{m.batch_id}.jsonl", directory=str(tmp_path)).load()


def _intents(tmp_path, m, purpose=None):
    return [r for r in _journal(tmp_path, m) if r["kind"] == "notify_intent"
            and (purpose is None or r["purpose"] == purpose)]


def _run(eng):
    try:
        return eng.run_today()
    except E.IncompleteActivationHalt as exc:
        return f"R4: {exc.scenarios}"


# ---- §4.3 implied stops: every row, simulated crash before batch_stopped -----------------------
APPLIED = [("activation_intent", {"request": REQ, "faults": ""}), ("activation_result", {"result": "applied"})]
ROWS = {
    "mutation_refused_activation": ([("mutation_refused", {"purpose": "activation", "reason": "read failed"})], False),
    "mutation_refused_cleanup": (APPLIED + [("mutation_refused", {"purpose": "cleanup", "reason": "read failed"})], True),
    "cleanup_unverified": (APPLIED + [("cleanup_unverified", {"problems": ["x"]})], True),
    "activation_contradicted": (APPLIED + [("activation_contradicted", {"source": "later read"})], True),
    "activation_result_ambiguous": ([("activation_intent", {"request": REQ, "faults": ""}),
                                     ("activation_result", {"result": "ambiguous"})], True),
    "not_applied_NOT_RUN_F9b": ([("activation_intent", {"request": REQ, "faults": ""}),
                                 ("activation_result", {"result": "not_applied"}),
                                 ("outcome", {"outcome": "NOT_RUN", "reason": "activation definitely not applied"})], False),
    "not_entered_NOT_RUN_F9b": (APPLIED + [("not_entered", {}), ("cleanup_intent", {}), ("cleanup_verified", {}),
                                           ("outcome", {"outcome": "NOT_RUN"})], False),
    "outcome_FAIL": (APPLIED + [("cleanup_verified", {}), ("outcome", {"outcome": "FAIL"})], False),
    "outcome_INCONCLUSIVE": (APPLIED + [("cleanup_verified", {}), ("outcome", {"outcome": "INCONCLUSIVE"})], False),
    "preflight_blocked": ([("preflight_blocked", {"failures": ["x"]})], False),
    "state_conflict": ([("state_conflict", {"reason": "changed underneath"})], False),
    "phase_overrun": ([("phase_overrun", {"phase": "monitor"})], False),
}


@pytest.mark.parametrize("row", sorted(ROWS))
def test_crash_before_batch_stopped_never_allows_another_scenario_or_mutation(tmp_path, stub_verify, row):
    events, r4 = ROWS[row]
    w, m = World(), _manifest(("T6", "L24"))
    st = _st(tmp_path, m, w)
    st.append("preflight_ok", scenario_id="T6", session_date="2027-01-04")
    for kind, extra in events:
        st.append(kind, scenario_id="T6", **extra)
    last = st.events[-1]
    assert RS.is_implied_stop(st.events[-1]) or any(RS.is_implied_stop(e) for e in st.events)
    n_events = len(st.events)
    for _ in range(3):                                         # idempotent over repeated invocations
        eng, st2 = _eng(tmp_path, m, w)
        status = _run(eng)
        new = [e["kind"] for e in st2.events[n_events:]]
        assert w.writes == []                                  # no variable mutation at all
        assert "activation_intent" not in new and "preflight_ok" not in new and "preflight_blocked" not in new
        assert status.startswith("R4") if r4 else status.startswith("batch stopped earlier: implied stop")
        n_events = len(st2.events)
    implied = next(e for e in st2.events if RS.is_implied_stop(e))
    cid = f"{m.batch_id}:{implied['event_id']}"
    assert [r["nid"] for r in _intents(tmp_path, m, "initial") if r["condition_id"] == cid] == [f"{cid}:initial"]
    assert last["kind"] in RS.IMPLIED_STOP_KINDS | {"activation_result", "outcome"}


def test_after_a_recorded_stop_with_stop_of_there_is_one_condition(tmp_path, stub_verify):
    w, m = World(), _manifest(("T6",))
    st = _st(tmp_path, m, w)
    st.append("preflight_ok", scenario_id="T6", session_date="2027-01-04")
    imp = st.append("preflight_blocked", scenario_id="T6", failures=["x"])
    st.append("batch_stopped", reason="T6: preflight blocked", severity=ACTION_REQUIRED, category="A",
              stop_of=imp["event_id"])
    conds = OB.derive_conditions(m.batch_id, st.events)
    assert [c.condition_id for c in conds] == [f"{m.batch_id}:{imp['event_id']}"]
    assert conds[0].severity == ACTION_REQUIRED and conds[0].what == "T6: preflight blocked"
    # Stage 3 rule: ACTION_REQUIRED without Category A evidence is CRITICAL / B.
    st2 = RunState(str(tmp_path / "s2.jsonl"), m.batch_id, m.sha256, clock=w.now)
    imp2 = st2.append("preflight_blocked", scenario_id="T6", failures=["x"])
    st2.append("batch_stopped", reason="r", severity=ACTION_REQUIRED, stop_of=imp2["event_id"])
    c2 = OB.derive_conditions(m.batch_id, st2.events)[0]
    assert (c2.severity, c2.category) == (CRITICAL, "B")


def test_live_stop_records_stop_of_and_alerts_once(tmp_path, stub_verify):
    w, m = World(), _manifest(("L24",))
    w.verified_test_variables = lambda: (_ for _ in ()).throw(E.RailwayError("read failed"))  # F9 trigger
    eng, st = _eng(tmp_path, m, w)
    eng.run_today()
    imp = next(e for e in st.events if e["kind"] == "mutation_refused")
    stop = next(e for e in st.events if e["kind"] == "batch_stopped")
    assert stop["stop_of"] == imp["event_id"] and stop["severity"] == CRITICAL
    assert len(_intents(tmp_path, m, "initial")) == 1
    eng2, _ = _eng(tmp_path, m, w)
    assert _run(eng2).startswith("batch stopped earlier")
    assert len(_intents(tmp_path, m, "initial")) == 1            # no duplicate intent on the next run


# ---- conditions: R4 grouping, new conditions -----------------------------------------------------
def test_repeated_identical_r4_halts_share_one_condition_with_a_repeat_each_invocation(tmp_path, stub_verify):
    w, m = World(), _manifest(("T6",))
    st = _st(tmp_path, m, w)
    st.append("preflight_ok", scenario_id="T6", session_date="2027-01-04")
    for k, x in APPLIED:
        st.append(k, scenario_id="T6", **x)
    for _ in range(3):
        _run(_eng(tmp_path, m, w)[0])
    st = _st(tmp_path, m, w)
    halts = [e for e in st.events if e["kind"] == "recovery_halt"]
    conds = [c for c in OB.derive_conditions(m.batch_id, st.events) if c.kind == "recovery_halt"]
    assert len(halts) == 3 and len(conds) == 1
    purposes = [r["purpose"] for r in _intents(tmp_path, m) if r["condition_id"] == conds[0].condition_id]
    assert purposes[0] == "initial" and len([p for p in purposes if p.startswith("repeat:")]) == 2


def test_a_different_r4_key_is_a_new_condition(tmp_path, stub_verify):
    w, m = World(), _manifest(("T6",))
    st = _st(tmp_path, m, w)
    st.append("preflight_ok", scenario_id="T6", session_date="2027-01-04")
    for k, x in APPLIED:
        st.append(k, scenario_id="T6", **x)
    _run(_eng(tmp_path, m, w)[0])
    with open(tmp_path / "s.jsonl", "a") as f:
        f.write('{"kind": "torn')                                   # a torn tail adds a new R4 reason
    _run(_eng(tmp_path, m, w)[0])
    conds = [c for c in OB.derive_conditions(m.batch_id, _st(tmp_path, m, w).events) if c.kind == "recovery_halt"]
    assert len(conds) == 2


def test_a_new_critical_event_gets_its_own_condition_and_immediate_alert(tmp_path, stub_verify):
    w, m = World(), _manifest(("T6",))
    st = _st(tmp_path, m, w)
    a = st.append("preflight_blocked", scenario_id="T6", failures=["x"])
    b = st.append("state_conflict", scenario_id="T6")
    ids = [c.source_event_id for c in OB.derive_conditions(m.batch_id, st.events)]
    assert ids == [a["event_id"], b["event_id"]]


# ---- reconciliation and crash boundaries --------------------------------------------------------
def test_reconcile_is_idempotent(tmp_path):
    w, m = World(), _manifest(("T6",))
    st = _st(tmp_path, m, w)
    st.append("preflight_blocked", scenario_id="T6", failures=["x"])
    ob = OB.Outbox(OB.JsonlJournal("n.jsonl", directory=str(tmp_path)), m.batch_id, "inv1")
    made = [ob.reconcile(st.events, lambda c: {"severity": c.severity}) for _ in range(3)]
    assert [len(x) for x in made] == [1, 0, 0]
    assert len([r for r in ob.records() if r["kind"] == "notify_intent"]) == 1


def test_crash_between_source_event_and_intent_is_reconstructed_and_delivered(tmp_path, stub_verify):
    w, m = World(), _manifest(("T6",))
    st = _st(tmp_path, m, w)
    st.append("mutation_refused", scenario_id="T6", purpose="activation", reason="read failed")   # no intent yet
    assert _journal(tmp_path, m) == []
    _run(_eng(tmp_path, m, w)[0])
    res = [r for r in _journal(tmp_path, m) if r["kind"] == "notify_result"]
    assert {r["channel"]: r["status"] for r in res} == {"telegram": "accepted", "healthchecks": "accepted"}
    assert any("reconstructed" in what for s, what in w.sent if s == CRITICAL)


def _seed_intent(tmp_path, m, w, results=None, inv="old"):
    st = _st(tmp_path, m, w)
    ev = st.append("preflight_blocked", scenario_id="T6", failures=["x"])
    ob = OB.Outbox(OB.JsonlJournal(f"notify-{m.batch_id}.jsonl", directory=str(tmp_path)), m.batch_id, inv)
    c = OB.derive_conditions(m.batch_id, st.events)[0]
    msg = OB.message_dict(Message(CRITICAL, m.batch_id, "T6", "preflight blocked", False, "x", "y", "z"))
    ob._intent(c, "initial", 1, ("telegram", "healthchecks"), msg)
    if results:
        ob._results(f"{c.condition_id}:initial", 1, results)
    return c, ev


def test_intent_without_result_is_unknown_and_retried_as_a_labelled_new_attempt(tmp_path, stub_verify):
    w, m = World(), _manifest(("T6",))
    c, _ = _seed_intent(tmp_path, m, w)                         # crash during the provider call
    sent = []
    n = Notifier("tok", "chat", "https://hc.example/x", enabled=True, post=lambda u, b: sent.append(b) or 200)
    _run(_eng(tmp_path, m, w, notifier=n)[0])
    intents = [r for r in _intents(tmp_path, m) if r["nid"] == f"{c.condition_id}:initial"]
    assert [r["attempt"] for r in intents] == [1, 2]
    import urllib.parse
    texts = [urllib.parse.parse_qs(b.decode()).get("text", [""])[0] for b in sent]
    assert any(f"Ref: {c.condition_id}:initial attempt 2" in t for t in texts)   # labelled duplicate


def test_accepted_is_never_retried_and_failed_is_retried_once_per_invocation(tmp_path, stub_verify):
    w, m = World(), _manifest(("T6",))
    c, _ = _seed_intent(tmp_path, m, w, results={"telegram": "accepted", "healthchecks": "failed"})
    calls = []
    n = Notifier("tok", "chat", "https://hc.example/x", enabled=True, post=lambda u, b: calls.append(u) or 500)
    eng, _ = _eng(tmp_path, m, w, notifier=n)
    _run(eng)
    eng._ob().deliver_pending(n, eng._make_msg)                    # a second pass in the same invocation
    init = f"{c.condition_id}:initial"
    retries = [r for r in _intents(tmp_path, m) if r["nid"] == init]
    assert [(r["attempt"], r["channels"]) for r in retries] == [(1, ["telegram", "healthchecks"]),
                                                                (2, ["healthchecks"])]   # accepted: not retried
    res = [r for r in _journal(tmp_path, m) if r["kind"] == "notify_result" and r["nid"] == init]
    assert (res[-1]["channel"], res[-1]["status"], res[-1]["attempt"]) == ("healthchecks", "failed", 2)
    # Stage 4 (D4): the CRITICAL condition ALSO repeats once in this invocation, as its own labelled
    # nid on both channels, regardless of the earlier acceptance. Retry and repeat are distinct.
    rep = [r for r in _intents(tmp_path, m) if r["nid"].startswith(f"{c.condition_id}:repeat:")]
    assert len(rep) == 1 and rep[0]["channels"] == ["telegram", "healthchecks"]
    assert sum(1 for u in calls if "hc.example" in u) == 2 and sum(1 for u in calls if "telegram" in u) == 1


def test_torn_or_damaged_notify_journal_lines_are_tolerated(tmp_path, stub_verify):
    w, m = World(), _manifest(("T6",))
    c, _ = _seed_intent(tmp_path, m, w, results={"telegram": "accepted", "healthchecks": "accepted"})
    p = tmp_path / f"notify-{m.batch_id}.jsonl"
    p.write_text("not json at all\n" + p.read_text() + '{"kind": "notify_res')
    _run(_eng(tmp_path, m, w)[0])                                  # must not raise
    assert p.read_text().count("\n") >= 3 and len(_intents(tmp_path, m, "initial")) == 1


def test_notify_journal_failure_never_affects_the_run_state_or_the_stop(tmp_path, stub_verify):
    w, m = World(), _manifest(("T6",))
    os.mkdir(tmp_path / f"notify-{m.batch_id}.jsonl")              # the journal cannot be written
    st = _st(tmp_path, m, w)
    st.append("mutation_refused", scenario_id="T6", purpose="activation", reason="x")
    before = (tmp_path / "s.jsonl").read_text()
    status = _run(_eng(tmp_path, m, w)[0])
    assert status.startswith("batch stopped earlier") and w.writes == []
    assert (tmp_path / "s.jsonl").read_text() == before            # run state untouched by the outbox


def test_r4_with_both_providers_failing_reports_nothing_delivered(tmp_path, stub_verify, capsys):
    from orchestrator.runner import run_locked
    from tests.orchestrator.test_recovery_gate import _m
    from tests.orchestrator.volume_fixture import check_for_state_dir, volume_state_dir
    w, m = World(), _m()
    state_dir = volume_state_dir(tmp_path)
    st = RunState(str(state_dir / f"{m.batch_id}.jsonl"), m.batch_id, m.sha256, clock=w.now)
    st.append("preflight_ok", scenario_id="T6", session_date="2027-01-04")
    for k, x in APPLIED:
        st.append(k, scenario_id="T6", **x)
    n = Notifier("tok", "chat", "https://hc.example/x", enabled=True,
                 post=lambda u, b: (_ for _ in ()).throw(urllib.error.URLError(ConnectionRefusedError())))
    code, _ = run_locked(check_for_state_dir(state_dir), m,
                         lambda s, lk: E.Deps(alpaca=w, db=w, railway=w, notifier=n, state=s, now=w.now,
                                              sleep=w.sleep, lock=lk))
    assert code == 4 and "NO NOTIFICATION WAS DELIVERED" in capsys.readouterr().err
    res = OB.JsonlJournal(f"notify-{m.batch_id}.jsonl", directory=str(state_dir)).load()
    assert {r["status"] for r in res if r["kind"] == "notify_result"} == {"failed"}


def test_runstate_unreadable_alert_is_journalled_and_repeats(tmp_path):
    from orchestrator.runner import run_locked
    from tests.orchestrator.test_recovery_gate import _m
    from tests.orchestrator.volume_fixture import check_for_state_dir, volume_state_dir
    m = _m()
    state_dir = volume_state_dir(tmp_path)
    (state_dir / f"{m.batch_id}.jsonl").write_text('garbage\n{"kind": "x"}\n')
    for _ in range(2):
        code, _ = run_locked(check_for_state_dir(state_dir), m, lambda s, lk: pytest.fail("never"),
                             fatal_notify=lambda what: {"telegram": True, "healthchecks": False})
        assert code == 6
    recs = OB.JsonlJournal(f"notify-{m.batch_id}.jsonl", directory=str(state_dir)).load()
    purposes = [r["purpose"] for r in recs if r["kind"] == "notify_intent"]
    assert purposes[0] == "initial" and purposes[1].startswith("repeat:")
    assert {(r["channel"], r["status"]) for r in recs if r["kind"] == "notify_result"} == \
        {("telegram", "accepted"), ("healthchecks", "failed")}


# ---- notifier statuses and secrets --------------------------------------------------------------
@pytest.mark.parametrize("post,expect", [
    (lambda u, b: 200, "accepted"),
    (lambda u, b: 500, "failed"),
    (lambda u, b: (_ for _ in ()).throw(urllib.error.HTTPError(u, 400, "x", {}, None)), "failed"),
    (lambda u, b: (_ for _ in ()).throw(urllib.error.URLError(ConnectionRefusedError())), "failed"),
    (lambda u, b: (_ for _ in ()).throw(TimeoutError()), "unknown"),
    (lambda u, b: (_ for _ in ()).throw(urllib.error.URLError(TimeoutError())), "unknown"),
])
def test_notifier_channel_statuses(post, expect):
    n = Notifier("tok", "chat", "https://hc.example/x", enabled=True, post=post)
    msg = Message(CRITICAL, "B", "T6", "x", False, "y", "z", "e")
    assert n.send_channels(msg, ["telegram", "healthchecks"]) == {"telegram": expect, "healthchecks": expect}


def test_disabled_or_unconfigured_channels_are_not_attempted():
    msg = Message(CRITICAL, "B", "T6", "x", False, "y", "z", "e")
    assert Notifier(enabled=False).send_channels(msg, ["telegram", "healthchecks"]) == \
        {"telegram": "not_attempted", "healthchecks": "not_attempted"}
    assert Notifier(enabled=True, post=lambda u, b: 200).send_channels(msg, ["telegram", "healthchecks"]) == \
        {"telegram": "not_attempted", "healthchecks": "not_attempted"}


def test_journal_records_contain_no_secrets(tmp_path, stub_verify):
    w, m = World(), _manifest(("T6",))
    st = _st(tmp_path, m, w)
    st.append("mutation_refused", scenario_id="T6", purpose="activation", reason="x")
    n = Notifier("SECRET-TOKEN-123", "chat", "https://hc.example/SECRET-UUID", enabled=True, post=lambda u, b: 200)
    _run(_eng(tmp_path, m, w, notifier=n)[0])
    text = (tmp_path / f"notify-{m.batch_id}.jsonl").read_text()
    assert "SECRET" not in text and "api.telegram.org" not in text and "hc.example" not in text


# ---- static: every StopBatch site is classified --------------------------------------------------
# class: IMPLIED:<event kind written immediately before>, R4 (an activation was attempted and has no
# terminal outcome at that point), STATE (re-derived from durable state on every invocation).
SITES = {
    ("_start_gate", " is PASS but has no recorded cleanup verification"): "STATE",
    ("_run_scenario", "not runnable unattended: "): "IMPLIED:preflight_blocked",
    ("_run_scenario", "preflight blocked: "): "IMPLIED:preflight_blocked",
    ("_activate", "activation already attempted for this scenario"): "STATE",
    ("_activate", "run-state file changed underneath this process"): "IMPLIED:state_conflict",
    ("_activate", "activation was not applied; nothing is running"): "IMPLIED:outcome",
    ("_activate", "activation outcome ambiguous after read-back"): "IMPLIED:activation_result",
    ("_check_activation", "activation outcome AMBIGUOUS: "): "IMPLIED:activation_contradicted",
    ("_monitor", "broker unreadable past the exit deadline: "): "R4",
    ("_monitor", "unexpected broker order "): "R4",
    ("_monitor", "possible duplicate sell / short position"): "R4",
    ("_monitor", "test did not enter before its expiry (NOT RUN)"): "IMPLIED:outcome",
    ("_monitor", "position unprotected for more than 120 s"): "R4",
    ("_monitor", "exit not resolved by its deadline (stalled)"): "R4",
    ("_refuse_mutation", ": no variable write sent - "): "IMPLIED:mutation_refused",
    ("_verify_bot_running_cleared", "cleanup unverifiable: "): "IMPLIED:cleanup_unverified",
    ("_verify_bot_running_cleared", "cleanup verification failed: "): "IMPLIED:cleanup_unverified",
    ("_cleanup", "cannot confirm flat before cleanup: "): "R4",
    ("_cleanup", "not flat at cleanup time; controls left as they are"): "R4",
    ("_cleanup", "test variables found already CLEARED by someone else"): "IMPLIED:cleanup_unverified",
    ("_cleanup", "cleanup outcome not confirmed (controls may still be set): "): "R4",
    ("_cleanup", "cleanup refused: "): "R4",
    ("run_today", "activation outcome unknown after an orchestrator restart"): "STATE",
    ("_verify_and_record", None): "IMPLIED:outcome",
    ("_tick", "phase "): "IMPLIED:phase_overrun",   # Stage 5: phase_overrun written first
    ("_admin_stop", None): "STATE",          # expiry / session limit / recorded outcome: re-derived each run
}


def _stop_sites():
    tree = ast.parse(open(os.path.join(ROOT, "orchestrator", "engine.py")).read())
    found = set()
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef):
            continue
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "StopBatch":
                frag = None
                if len(node.args) > 2:
                    for n in ast.walk(node.args[2]):
                        if isinstance(n, ast.Constant) and isinstance(n.value, str):
                            frag = n.value
                            break
                key = next((k for k in SITES if k[0] == fn.name and (k[1] is None or (frag or "").startswith(k[1])
                                                                     or (k[1] or "") in (frag or ""))), None)
                found.add(key or (fn.name, frag))
    return found


def test_every_stopbatch_site_is_classified():
    found = _stop_sites()
    unclassified = [k for k in found if k not in SITES]
    assert not unclassified, f"new StopBatch site(s) need a stop classification: {unclassified}"
    assert found == set(SITES), f"classification table lists sites that no longer exist: {set(SITES) - found}"


def test_implied_classes_name_events_the_runstate_recognises():
    for cls in SITES.values():
        if cls.startswith("IMPLIED:"):
            kind = cls.split(":", 1)[1]
            sample = {"kind": kind, "result": "ambiguous", "outcome": "NOT_RUN"}
            assert RS.is_implied_stop(sample), kind


def test_pass_and_progress_events_are_not_implied_stops():
    for ev in ({"kind": "outcome", "outcome": "PASS"}, {"kind": "activation_result", "result": "applied"},
               {"kind": "preflight_ok"}, {"kind": "deferred"}, {"kind": "cleanup_verified"}, {"kind": "broker_flat"}):
        assert not RS.is_implied_stop(ev), ev


def test_every_new_runstate_event_has_a_stable_event_id(tmp_path):
    w, m = World(), _manifest(("T6",))
    st = _st(tmp_path, m, w)
    a = st.append("preflight_ok", scenario_id="T6")
    b = st.append("preflight_ok", scenario_id="T6")
    assert a["event_id"] != b["event_id"] and len(a["event_id"]) == 32
    reloaded = _st(tmp_path, m, w)
    assert [e["event_id"] for e in reloaded.events] == [a["event_id"], b["event_id"]]


def test_state_conflict_is_recorded_so_a_crash_cannot_reverse_the_stop(tmp_path, stub_verify):
    """The 'changed underneath' stop writes state_conflict BEFORE raising; a later invocation stops."""
    w, m = World(), _manifest(("T6",))
    eng, st = _eng(tmp_path, m, w)
    RunState(str(tmp_path / "s.jsonl"), m.batch_id, m.sha256, clock=w.now).append("deferred", scenario_id="X")
    with pytest.raises(E.StopBatch, match="changed underneath"):
        eng._activate("T6", REQ, "", {})
    assert [e["kind"] for e in st.events][-1] == "state_conflict" and w.writes == []
    eng2, _ = _eng(tmp_path, m, w)                     # simulated crash: _stop never wrote batch_stopped
    assert _run(eng2).startswith("batch stopped earlier: implied stop: state_conflict")
