"""Phase 3B2A - R16 safety remediation. No network, no Railway, no broker, no database: the
staging world is the in-memory World fake (test_engine.py) and the HTTP layer of the Railway
adapter is replaced by a scripted fake.

Invariants under test:
  1. A successful, well-formed, identity-checked FRESH read immediately precedes every variable
     mutation. Otherwise: no write, durable `mutation_refused`, CRITICAL stop, no retry, no
     cleanup_verified, nothing inferred to be clear.
  2. cleanup_verified needs positive evidence that the running bot has the cleared values.
  3. No no-op mutation is ever sent.
"""
from datetime import timedelta

import pytest

from orchestrator import engine as E
from orchestrator import railway_api as R
from orchestrator.notify import CRITICAL
from orchestrator.railway_api import CLEARED, RailwayReadError
from orchestrator.runstate import RunState
from tests.orchestrator.test_engine import START, World, _engine, _manifest, stub_verify  # noqa: F401

SID = "L24"
ARMED_AFTER_MIN = 30          # well after the activation read-back, before cleanup (~76 min)


def _kinds(st, kind, sid=SID):
    return [e for e in st.events if e["kind"] == kind and e.get("scenario_id") == sid]


def _stopped_critical(st):
    return [e for e in st.events if e["kind"] == "batch_stopped" and e.get("severity") == CRITICAL]


def _fail_reads_after_activation(w, result):
    """verified_test_variables behaves normally until ARMED_AFTER_MIN after activation, then
    returns/raises `result` (a callable)."""
    def read():
        m = w._mins()
        if m is not None and m > ARMED_AFTER_MIN:
            return result()
        return dict(w.vars)
    w.verified_test_variables = read


def _raise(exc):
    def f(*_a):
        raise exc
    return f


# ==== 1. failed / malformed / wrong-target read immediately before a mutation =============

def test_cleanup_read_failure_sends_no_write_records_critical_and_no_cleanup_verified(tmp_path, stub_verify):
    w = World()
    _fail_reads_after_activation(w, _raise(RailwayReadError("read failed: HTTP 500 unclassified")))
    m = _manifest()
    eng, st = _engine(tmp_path, w, m)
    out = eng.run_today()
    assert "cleanup: no variable write sent" in out and "fresh variable read failed" in out
    assert len(w.writes) == 1 and w.writes[0]["STAGING_TEST_ENTRIES_ENABLED"] == "true"   # activation only
    # The earlier activation read-back succeeded (a read failure AFTER a successful read):
    assert _kinds(st, "activation_result")[0]["result"] == "applied" and _kinds(st, "activation_result")[0]["reason"] == ""
    assert [e["purpose"] for e in _kinds(st, "mutation_refused")] == ["cleanup"]
    assert _kinds(st, "cleanup_verified") == [] and _kinds(st, "cleanup_intent") == []
    assert st.scenarios[SID].cleanup_verified_at is None and st.outcome_of(SID) is None
    assert _stopped_critical(st) and any(s == CRITICAL for s, _ in w.sent)
    # No automatic recovery: a restart halts at the R4 gate and still writes nothing.
    eng2, _ = _engine(tmp_path, w, m)
    with pytest.raises(E.IncompleteActivationHalt):
        eng2.run_today()
    assert len(w.writes) == 1


@pytest.mark.parametrize("bad", [
    None,
    {},
    {"STAGING_TEST_ENTRIES_ENABLED": "false", "STAGING_TEST_ENTRY_REQUEST": ""},             # incomplete
    {"STAGING_TEST_ENTRIES_ENABLED": "false", "STAGING_TEST_ENTRY_REQUEST": "", "STAGING_FAULTS": None},
    {**CLEARED, "ALPACA_API_KEY": "x"},                                                       # not the 3-key shape
    "STAGING_TEST_ENTRIES_ENABLED=false",
], ids=["none", "empty", "missing-key", "non-string", "extra-key", "not-a-map"])
def test_malformed_or_incomplete_fresh_read_refuses_cleanup(tmp_path, stub_verify, bad):
    w = World()
    _fail_reads_after_activation(w, lambda: bad)
    eng, st = _engine(tmp_path, w, _manifest())
    out = eng.run_today()
    assert "fresh variable read malformed or incomplete" in out
    assert len(w.writes) == 1 and _kinds(st, "cleanup_verified") == [] and _stopped_critical(st)


def test_wrong_service_or_environment_read_refuses_cleanup(tmp_path, stub_verify):
    w = World()
    _fail_reads_after_activation(
        w, _raise(RailwayReadError("variables map belongs to another service/environment")))
    eng, st = _engine(tmp_path, w, _manifest())
    out = eng.run_today()
    assert "another service/environment" in out
    assert len(w.writes) == 1 and _kinds(st, "cleanup_verified") == [] and _stopped_critical(st)


def test_read_failure_after_successful_preflight_read_blocks_activation(tmp_path, stub_verify):
    w = World()                                         # preflight's test_variables() read succeeds
    w.verified_test_variables = _raise(RailwayReadError("read failed: no response (TimeoutError)"))
    eng, st = _engine(tmp_path, w, _manifest())
    out = eng.run_today()
    assert "activation: no variable write sent" in out
    assert w.writes == [] and _kinds(st, "activation_intent") == []
    assert [e["purpose"] for e in _kinds(st, "mutation_refused")] == ["activation"]
    assert _stopped_critical(st) and eng.run_today().startswith("batch stopped earlier")    # no retry
    assert w.writes == []


def test_controls_changed_between_preflight_and_activation_blocks_activation(tmp_path, stub_verify):
    w = World()
    w.verified_test_variables = lambda: dict(CLEARED, STAGING_FAULTS="read_errors")
    eng, st = _engine(tmp_path, w, _manifest())
    assert "no longer cleared since preflight" in eng.run_today()
    assert w.writes == [] and _stopped_critical(st)


def test_activation_read_back_contradiction_after_true_is_ambiguous_and_not_retried(tmp_path, stub_verify):
    w = World()
    calls = {"n": 0}

    def read():
        calls["n"] += 1
        return dict(CLEARED) if calls["n"] == 1 else dict(CLEARED, STAGING_FAULTS="other")
    w.verified_test_variables = read
    eng, st = _engine(tmp_path, w, _manifest())
    assert "ambiguous" in eng.run_today()
    assert len(w.writes) == 1 and _kinds(st, "activation_result")[0]["result"] == "ambiguous"


# ==== 1b. approved (3B2B): explicit `true` + unavailable activation read-back ==================

UNVERIFIED_REASON = "write returned true; read-back unavailable; activation not verified"


def _reads_fail_after_activation_until(w, until_min, log=None):
    """Every verified read fails from the activation write until `until_min` minutes after it
    (None = for ever). Reads before the activation succeed."""
    def read():
        armed = any(x.get("STAGING_TEST_ENTRIES_ENABLED") == "true" for x in w.writes)
        m = w._mins()
        failing = armed and (until_min is None or m is None or m < until_min)
        if log is not None:
            log.append(("read", "fail" if failing else "ok", m))
        if failing:
            raise RailwayReadError("read failed: no response (TimeoutError)")
        return dict(w.vars)
    w.verified_test_variables = read


def _act_writes(w):
    return [x for x in w.writes if x["STAGING_TEST_ENTRIES_ENABLED"] == "true"]


def test_unavailable_read_back_is_durably_recorded_as_unverified_and_never_resent(tmp_path, stub_verify):
    """Cases 1-3: explicit true + unavailable read-back; durable record; no second activation."""
    w = World()
    _reads_fail_after_activation_until(w, None)
    m = _manifest()
    eng, st = _engine(tmp_path, w, m)
    eng.run_today()
    r = _kinds(st, "activation_result")[0]
    assert (r["result"], r["response"], r["read_back"], r["verified"]) == ("applied", "true", "unreadable", False)
    assert r["reason"] == UNVERIFIED_REASON and _kinds(st, "activation_intent")      # attempted, durably
    # Reload from disk: the unverified state survives a restart record-for-record.
    st2 = RunState(st.path, m.batch_id, m.sha256)
    assert st2.scenarios[SID].activation_result == "applied" and st2.scenarios[SID].activation_verified is False
    assert len(_act_writes(w)) == 1 and _kinds(st, "activation_verified") == []


def test_broker_first_monitoring_continues_after_unavailable_read_back(tmp_path, stub_verify):
    """Case 4: monitoring is not abandoned; the broker exit is followed to flat."""
    w = World()
    _reads_fail_after_activation_until(w, None)
    eng, st = _engine(tmp_path, w, _manifest())
    eng.run_today()
    assert _kinds(st, "broker_flat"), "monitoring must continue to the broker exit"


def test_persistently_unavailable_read_back_never_passes(tmp_path, stub_verify):
    """Cases 5 + 8: stub verdict PASS, Railway said true, every later read fails -> no PASS, CRITICAL,
    and cleanup still refuses to write without its own fresh read (case 10)."""
    w = World()
    _reads_fail_after_activation_until(w, None)
    eng, st = _engine(tmp_path, w, _manifest())
    out = eng.run_today()
    assert st.outcome_of(SID) != "PASS" and "cleanup: no variable write sent" in out
    assert len(w.writes) == 1 and _kinds(st, "cleanup_verified") == [] and _stopped_critical(st)
    with pytest.raises(E.IncompleteActivationHalt):           # no terminal outcome -> R4 on the next run
        eng.run_today()
    assert len(w.writes) == 1


def test_unverified_activation_at_outcome_is_inconclusive_critical_even_if_all_else_passes(tmp_path, stub_verify):
    """Case 5/G, defence in depth: the outcome step itself refuses PASS for an unverified activation
    (reached directly, because the cleanup path above can never leave it unverified and continue)."""
    w = World()
    m = _manifest()
    st = RunState(str(tmp_path / "s.jsonl"), m.batch_id, m.sha256, clock=w.now)
    st.append("preflight_ok", scenario_id=SID, session_date="2027-01-04")
    st.append("activation_intent", scenario_id=SID, request="r", faults="")
    st.append("activation_result", scenario_id=SID, result="applied", reason=UNVERIFIED_REASON,
              response="true", read_back="unreadable", verified=False)
    st.append("cleanup_verified", scenario_id=SID, deployment="dep00003aaaa", lease_epoch=70)
    eng = E.Engine(m, E.Deps(alpaca=w, db=w, railway=w, notifier=w, state=st, now=w.now, sleep=w.sleep))
    assert stub_verify["v"] == "PASS"
    verdict = eng._verify_and_record(m.scenarios[0], E.SPECS[SID], w.t, {})
    assert verdict == "INCONCLUSIVE" and st.outcome_of(SID) == "INCONCLUSIVE"
    assert _stopped_critical(st) and any(s == CRITICAL for s, _ in w.sent)


def test_later_successful_read_back_verifies_the_exact_values(tmp_path, stub_verify):
    """Case 6: reads recover during monitoring; the exact values verify the activation; PASS allowed."""
    w = World()
    _reads_fail_after_activation_until(w, 10)
    eng, st = _engine(tmp_path, w, _manifest())
    assert eng.run_today() == "batch complete"
    r, v = _kinds(st, "activation_result")[0], _kinds(st, "activation_verified")
    assert r["verified"] is False and len(v) == 1 and v[0]["source"] == "later read"
    assert ts_after(v[0]["t"], r["t"]) and len(_act_writes(w)) == 1


def ts_after(a, b):
    from orchestrator.verify import ts
    return ts(a) > ts(b)


def test_pre_cleanup_fresh_read_can_verify_the_activation(tmp_path, stub_verify):
    """Case 6 (variant): reads stay down through monitoring and recover only at cleanup. The
    cleanup's own fresh read shows the exact values: recorded as verification, then strict cleanup."""
    w = World()
    _reads_fail_after_activation_until(w, 77)          # monitoring ends at ~76-77 min after activation
    eng, st = _engine(tmp_path, w, _manifest())
    out = eng.run_today()
    v = _kinds(st, "activation_verified")
    assert out == "batch complete" and v and v[0]["source"] == "pre-cleanup fresh read"
    assert _kinds(st, "cleanup_intent") and _kinds(st, "cleanup_verified") and len(w.writes) == 2


@pytest.mark.parametrize("at_min,source", [(20, "later read"), (None, "pre-cleanup fresh read")])
def test_later_contradictory_read_back_is_critical_with_no_further_write(tmp_path, stub_verify, at_min, source):
    """Case 7: a later well-formed read that differs from the confirmed values -> AMBIGUOUS/CRITICAL."""
    w = World()
    other = dict(CLEARED, STAGING_TEST_ENTRIES_ENABLED="true", STAGING_TEST_ENTRY_REQUEST="someone-else")

    def read():
        if not _act_writes(w):
            return dict(w.vars)
        m = w._mins()
        if at_min is not None:
            return other if m >= at_min else _raise(RailwayReadError("down"))()
        if m < 77:
            raise RailwayReadError("down")
        return other
    w.verified_test_variables = read
    eng, st = _engine(tmp_path, w, _manifest())
    out = eng.run_today()
    assert "activation outcome AMBIGUOUS" in out and _kinds(st, "activation_contradicted")[0]["source"] == source
    assert len(w.writes) == 1 and st.outcome_of(SID) is None and _stopped_critical(st)
    assert _kinds(st, "cleanup_verified") == []


def test_restart_with_unverified_activation_halts_at_r4_and_resumes_nothing(tmp_path, stub_verify):
    """Case 9: restart before a terminal outcome -> R4 CRITICAL halt; no monitoring, no write, no read."""
    w = World()
    m = _manifest()
    st = RunState(str(tmp_path / "s.jsonl"), m.batch_id, m.sha256, clock=w.now)
    st.append("preflight_ok", scenario_id=SID, session_date="2027-01-04")
    st.append("activation_intent", scenario_id=SID, request="r", faults="")
    st.append("activation_result", scenario_id=SID, result="applied", reason=UNVERIFIED_REASON,
              response="true", read_back="unreadable", verified=False)
    touched = []
    w.verified_test_variables = lambda: touched.append("read") or dict(w.vars)
    eng, _ = _engine(tmp_path, w, m)
    with pytest.raises(E.IncompleteActivationHalt):
        eng.run_today()
    assert w.writes == [] and touched == [] and w.activated_at is None


def test_verified_activation_is_recorded_as_verified_immediately(tmp_path, stub_verify):
    w = World()
    eng, st = _engine(tmp_path, w, _manifest())
    assert eng.run_today() == "batch complete"
    r = _kinds(st, "activation_result")[0]
    assert (r["response"], r["read_back"], r["verified"]) == ("true", "applied", True)
    assert st.scenarios[SID].activation_verified is True and _kinds(st, "activation_verified") == []


# ==== 2. already-cleared shortcut needs positive evidence ===================================

def _armed_scenario(tmp_path, w, own_clear=True, clear_offset=timedelta(minutes=80)):
    """State as if L24 was activated and (optionally) this orchestrator cleared the controls.
    The broker is flat (no activation in the World timeline)."""
    m = _manifest()
    st = RunState(str(tmp_path / "s.jsonl"), m.batch_id, m.sha256, clock=w.now)
    st.append("preflight_ok", scenario_id=SID, session_date="2027-01-04")
    st.append("activation_intent", scenario_id=SID, request="t14:VZ:20:direct:until=20270104T1545Z", faults="")
    st.append("activation_result", scenario_id=SID, result="applied", reason="")
    w.t = START + clear_offset
    base = {"prior_deployment": "dep00001aaaa", "prior_created": (START - timedelta(days=1)).isoformat(),
            "prior_epoch": 68}
    if own_clear:
        st.append("cleanup_intent", scenario_id=SID, **base)
        st.append("cleanup_result", scenario_id=SID, result="applied", clear_at=w.t.isoformat(), **base)
    # The bot side after a genuine clear + redeploy (individual tests break one piece):
    clear_at = w.t
    w.vars = dict(CLEARED)
    w.dep_n, w.epoch, w.dep_created = 2, 69, clear_at + timedelta(seconds=40)
    w.t = clear_at + timedelta(minutes=3)
    eng = E.Engine(m, E.Deps(alpaca=w, db=w, railway=w, notifier=w, state=st, now=w.now, sleep=w.sleep))
    return eng, st


def _expect_critical_no_verify(eng, st, w, text):
    with pytest.raises(E.StopBatch) as ei:
        eng._cleanup(SID, {})
    assert ei.value.severity == CRITICAL and text in ei.value.what, ei.value.what
    assert w.writes == [] and _kinds(st, "cleanup_verified") == []
    assert st.scenarios[SID].cleanup_verified_at is None
    assert _kinds(st, "cleanup_unverified")
    return ei.value


def test_already_cleared_by_someone_else_is_critical_without_write(tmp_path):
    w = World()
    eng, st = _armed_scenario(tmp_path, w, own_clear=False)
    _expect_critical_no_verify(eng, st, w, "found already CLEARED by someone else")


def test_already_cleared_but_no_newer_bot_deployment(tmp_path):
    w = World()
    eng, st = _armed_scenario(tmp_path, w)
    w.dep_n, w.dep_created = 1, START - timedelta(days=1)       # still the pre-clear deployment
    _expect_critical_no_verify(eng, st, w, "no deployment newer than the one running before the clear")


@pytest.mark.parametrize("field,value", [("serviceId", "another-service"), ("environmentId", "prod-env"),
                                         ("serviceId", None)])
def test_newer_deployment_of_the_wrong_service_or_environment(tmp_path, field, value):
    w = World()
    eng, st = _armed_scenario(tmp_path, w)
    real = World.latest_deployment
    w.latest_deployment = lambda: dict(real(w), **{field: value})
    _expect_critical_no_verify(eng, st, w, "not the bot service / staging environment")


def test_newer_deployment_but_bot_not_confirmed_paused(tmp_path):
    w = World()
    eng, st = _armed_scenario(tmp_path, w)
    for paused in (False, None):
        real = World.state
        w.state = lambda p=paused: dict(real(w), paused=p)
        _expect_critical_no_verify(eng, st, w, "bot not confirmed paused")


def test_newer_deployment_but_lease_epoch_unchanged(tmp_path):
    w = World()
    eng, st = _armed_scenario(tmp_path, w)
    w.epoch = 68
    _expect_critical_no_verify(eng, st, w, "lease epoch has not advanced")


def test_all_required_evidence_present_records_cleanup_verified_without_a_write(tmp_path):
    w = World()
    eng, st = _armed_scenario(tmp_path, w)
    eng._cleanup(SID, {})
    v = _kinds(st, "cleanup_verified")
    assert w.writes == [] and len(v) == 1 and v[0]["deployment"] == "dep00002aaaa" and v[0]["lease_epoch"] == 69
    assert st.scenarios[SID].cleanup_verified_at is not None


@pytest.mark.parametrize("break_it,text", [
    (lambda w: setattr(w, "dep_created", w.t - timedelta(minutes=10)), "stale (created before the clear)"),
    (lambda w: setattr(w, "dep_created", START - timedelta(days=2)), "stale (created before the clear)"),
    (lambda w: setattr(w, "latest_deployment",
                       lambda: dict(World.latest_deployment(w), createdAt=None)), "creation time unavailable"),
    (lambda w: setattr(w, "state", lambda: dict(World.state(w), lease_renewed_at=w.t - timedelta(minutes=10))),
     "lease not renewing (stale)"),
    (lambda w: setattr(w, "state", lambda: dict(World.state(w), lease_holder="dep00001")),
     "lease holder is not the new deployment"),
], ids=["created-before-clear", "older-than-prior", "no-createdAt", "stale-lease", "old-lease-holder"])
def test_stale_deployment_or_lease_information(tmp_path, break_it, text):
    w = World()
    eng, st = _armed_scenario(tmp_path, w)
    break_it(w)
    _expect_critical_no_verify(eng, st, w, text)


@pytest.mark.parametrize("which", ["latest_deployment", "deployment_status"])
def test_failed_deployment_status_read(tmp_path, which):
    w = World()
    eng, st = _armed_scenario(tmp_path, w)
    setattr(w, which, _raise(RailwayReadError("read failed: HTTP 502 with a non-JSON body")))
    with pytest.raises(E.StopBatch) as ei:
        eng._cleanup(SID, {})
    assert ei.value.severity == CRITICAL and "cleanup unverifiable" in ei.value.what
    assert w.writes == [] and _kinds(st, "cleanup_verified") == [] and _kinds(st, "cleanup_unverified")


def test_deployment_not_success_is_not_verified(tmp_path):
    w = World()
    eng, st = _armed_scenario(tmp_path, w)
    w.latest_deployment = lambda: dict(World.latest_deployment(w), status="CRASHED")
    _expect_critical_no_verify(eng, st, w, "new deployment status CRASHED")


def test_successful_cleanup_write_followed_by_evidence_verification(tmp_path, stub_verify):
    w = World()
    eng, st = _engine(tmp_path, w, _manifest())
    assert eng.run_today() == "batch complete"
    intent, result = _kinds(st, "cleanup_intent")[0], _kinds(st, "cleanup_result")[0]
    verified = _kinds(st, "cleanup_verified")[0]
    assert intent["prior_deployment"] == "dep00002aaaa" and intent["prior_epoch"] == 69   # the activation deployment
    assert result["result"] == "applied" and verified["deployment"] == "dep00003aaaa" and verified["lease_epoch"] == 70
    assert w.writes[-1] == CLEARED and len(w.writes) == 2


def test_cleanup_write_applied_but_no_new_deployment_is_not_verified(tmp_path, stub_verify):
    """E.g. a write that did not trigger a deploy: variables read CLEARED, running bot unchanged."""
    w = World()
    real = World.upsert_test_variables

    def no_deploy_on_clear(values):
        if values.get("STAGING_TEST_ENTRIES_ENABLED") == "false":
            w.writes.append(dict(values))
            w.vars.update(values)                      # value stored, nothing redeployed
            return
        real(w, values)
    w.upsert_test_variables = no_deploy_on_clear
    eng, st = _engine(tmp_path, w, _manifest())
    out = eng.run_today()
    assert "cleanup verification failed" in out and "no deployment newer" in out
    assert _kinds(st, "cleanup_verified") == [] and _stopped_critical(st) and len(w.writes) == 2


def test_cleanup_pre_write_baseline_unavailable_sends_no_write(tmp_path, stub_verify):
    w = World()
    real = World.state

    def state():
        m = w._mins()
        if m is not None and m > ARMED_AFTER_MIN and not _kinds(st, "cleanup_intent"):
            from orchestrator.db_ro import DbReadError
            raise DbReadError("db read failed")
        return real(w)
    w.state = state
    eng, st = _engine(tmp_path, w, _manifest())
    out = eng.run_today()
    assert "pre-write deployment/lease read failed" in out and len(w.writes) == 1
    assert _kinds(st, "cleanup_verified") == [] and _stopped_critical(st)


# ==== 3. no no-op mutation, fresh read before every write ===================================

def test_no_op_cleanup_is_refused_even_with_full_evidence(tmp_path):
    w = World()
    eng, st = _armed_scenario(tmp_path, w)
    w.upsert_test_variables = _raise(AssertionError("a no-op write must never be sent"))
    eng._cleanup(SID, {})
    assert _kinds(st, "cleanup_verified")


def test_no_op_activation_is_refused(tmp_path, stub_verify):
    w = World()
    expected = {"STAGING_TEST_ENTRIES_ENABLED": "true",
                "STAGING_TEST_ENTRY_REQUEST": "t14:VZ:20:direct:until=20270104T1545Z", "STAGING_FAULTS": ""}
    w.verified_test_variables = lambda: dict(expected)          # someone armed exactly our request
    eng, st = _engine(tmp_path, w, _manifest())
    out = eng.run_today()
    assert "no-op write refused" in out and w.writes == [] and _stopped_critical(st)
    assert _kinds(st, "activation_intent") == []


def test_semantically_clear_but_not_exactly_cleared_values_are_written_once(tmp_path, stub_verify):
    """Exact comparison: ENABLED='' differs from the intended 'false', so it is not a no-op."""
    w = World()
    real = World.upsert_test_variables

    def clear_externally_then_write(values):
        real(w, values)
        if values.get("STAGING_TEST_ENTRIES_ENABLED") == "true":
            w.vars = {"STAGING_TEST_ENTRIES_ENABLED": "", "STAGING_TEST_ENTRY_REQUEST": "", "STAGING_FAULTS": ""}
    w.upsert_test_variables = clear_externally_then_write
    w.verified_test_variables = lambda: dict(w.vars) if not w.writes or w._mins() else \
        {"STAGING_TEST_ENTRIES_ENABLED": "true", "STAGING_TEST_ENTRY_REQUEST": w.writes[0]["STAGING_TEST_ENTRY_REQUEST"],
         "STAGING_FAULTS": ""}
    eng, st = _engine(tmp_path, w, _manifest())
    assert eng.run_today() == "batch complete"
    assert w.writes[-1] == CLEARED and len(w.writes) == 2


def test_every_variable_write_is_immediately_preceded_by_a_fresh_read(tmp_path, stub_verify):
    w = World()
    log = []
    real_read, real_write = World.verified_test_variables, World.upsert_test_variables

    def read():
        log.append("read")
        return real_read(w)

    def write(values):
        log.append("write")
        real_write(w, values)
    w.verified_test_variables, w.upsert_test_variables = read, write
    eng, _ = _engine(tmp_path, w, _manifest(("T6", "L24")))
    assert eng.run_today() == "batch complete"
    writes = [i for i, x in enumerate(log) if x == "write"]
    assert len(writes) == 4                                       # 2 activations + 2 cleanups, no more
    assert all(i > 0 and log[i - 1] == "read" for i in writes)
    assert all(i + 1 < len(log) and log[i + 1] == "read" for i in writes)     # verified by a later read


def test_engine_has_exactly_two_variable_write_call_sites():
    """Every mutation path is one of the two guarded call sites (activation, cleanup)."""
    import inspect
    src = inspect.getsource(E)
    assert src.count("upsert_test_variables(") == 2
    act, clean = inspect.getsource(E.Engine._activate), inspect.getsource(E.Engine._cleanup)
    assert act.index("_fresh_read(") < act.index("upsert_test_variables(")
    assert clean.index("_fresh_read(") < clean.index("upsert_test_variables(")


# ==== adapter: the verified read itself ======================================================

P = "19062fd5-a8e4-474f-9df7-f5828b6db59b"
T = R.Target(P, "9e38c5ee-63e2-4a64-8272-8bc4342219f8", "7c411650-9c47-46ed-82ff-77255f976b65")
TOKEN = "tok_SECRET_value_0123456789abcdef"
PT_OK = (200, {"data": {"projectToken": {"projectId": P, "environmentId": T.environment_id}}})


def _adapter(*responses):
    calls = []
    rs = list(responses)

    def post(url, token, body):
        calls.append(body)
        r = rs.pop(0)
        if isinstance(r, BaseException):
            raise r
        return r
    return R.RailwayStaging(TOKEN, T, P, post=post), calls


def _vars(m):
    return (200, {"data": {"variables": m}})


def test_verified_read_returns_only_the_three_variables():
    r, calls = _adapter(PT_OK, _vars({**CLEARED, "ALPACA_SECRET_KEY": "s3cr3t", "RAILWAY_SERVICE_ID": T.bot_service_id}))
    out = r.verified_test_variables()
    assert out == CLEARED and "s3cr3t" not in repr(out) and len(calls) == 2
    assert calls[1]["query"] == ("query($p:String!,$e:String!,$s:String!){variables(projectId:$p,"
                                 "environmentId:$e,serviceId:$s)}")


def test_verified_read_refuses_a_token_for_another_project_or_environment():
    for pt in ({"projectId": "465228b8-prod", "environmentId": T.environment_id},
               {"projectId": P, "environmentId": "other-env"}):
        r, calls = _adapter((200, {"data": {"projectToken": pt}}))
        with pytest.raises(R.RailwayReadError, match="not scoped to the target"):
            r.verified_test_variables()
        assert len(calls) == 1                                  # variables never queried


@pytest.mark.parametrize("m,msg", [
    ({}, "empty map"), (None, "no map"), ([], "no map"),
    ({**CLEARED, "X": None}, "malformed"), ({**CLEARED, "X": 5}, "malformed"),
    ({**CLEARED, "RAILWAY_SERVICE_ID": "another-service"}, "another service/environment"),
    ({**CLEARED, "RAILWAY_ENVIRONMENT_ID": "prod-env"}, "another service/environment"),
    ({**CLEARED, "RAILWAY_PROJECT_ID": "465228b8-prod"}, "another service/environment"),
])
def test_verified_read_rejects_unusable_or_foreign_maps(m, msg):
    r, _ = _adapter(PT_OK, _vars(m))
    with pytest.raises(R.RailwayReadError, match=msg) as ei:
        r.verified_test_variables()
    assert "prod" not in str(ei.value) and "another-service" not in str(ei.value)     # no values echoed


def test_verified_read_failure_is_a_read_error_never_empty():
    r, _ = _adapter(PT_OK, (200, {"errors": [{"message": "Not Authorized"}], "data": None}))
    with pytest.raises(R.RailwayReadError):
        r.verified_test_variables()


def test_latest_deployment_requires_positive_identity():
    node = {"id": "d1", "status": "SUCCESS", "createdAt": "2027-01-04T15:00:00Z",
            "serviceId": T.bot_service_id, "environmentId": T.environment_id}
    r, _ = _adapter((200, {"data": {"deployments": {"edges": [{"node": node}]}}}))
    assert r.latest_deployment()["id"] == "d1"
    for missing in ("serviceId", "environmentId"):
        r, _ = _adapter((200, {"data": {"deployments": {"edges": [{"node": {k: v for k, v in node.items()
                                                                              if k != missing}}]}}}))
        with pytest.raises(R.RailwayReadError):
            r.latest_deployment()
    assert R.RailwayStaging(TOKEN, T, P, post=None).expected_ids()["serviceId"] == T.bot_service_id


# ==== broker flatness at cleanup (added 3B2B after mutation check found it unasserted) =========

def test_not_flat_before_cleanup_is_critical_and_sends_nothing(tmp_path):
    w = World()
    eng, st = _armed_scenario(tmp_path, w)
    reads = []
    w.verified_test_variables = lambda: reads.append(1) or dict(w.vars)
    w.positions = lambda: [{"symbol": "VZ", "qty": "1"}]
    with pytest.raises(E.StopBatch) as ei:
        eng._cleanup(SID, {})
    assert ei.value.severity == CRITICAL and "not flat at cleanup time" in ei.value.what
    assert w.writes == [] and reads == [] and _kinds(st, "cleanup_verified") == []   # flat check comes first


def test_broker_not_flat_at_final_verification_is_not_verified(tmp_path):
    w = World()
    eng, st = _armed_scenario(tmp_path, w)
    calls = {"n": 0}

    def open_orders():
        calls["n"] += 1
        return [] if calls["n"] == 1 else [{"client_order_id": "x", "status": "new"}]
    w.open_orders = open_orders
    _expect_critical_no_verify(eng, st, w, "broker not flat")
