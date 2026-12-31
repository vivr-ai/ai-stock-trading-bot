import ast
import inspect
import json
from datetime import datetime, timedelta, timezone

import pytest

from orchestrator import alpaca_ro, db_ro, manifest as mf, notify, railway_api, runstate, verify
from orchestrator.specs import SPECS, Spec, Criterion, BROKER
from tests.orchestrator import fixtures as fx

NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)


# ---- manifest ------------------------------------------------------------------------
def _m(**over):
    d = mf.example_manifest()
    d.update(over)
    return d


def test_manifest_hash_must_match_the_approval():
    text = json.dumps(_m())
    m = mf.load(text, now=NOW)
    assert mf.load(text, m.sha256, now=NOW).sha256 == m.sha256
    tampered = json.loads(text)
    tampered["scenarios"][0]["faults"] = "replace_reject:2"
    with pytest.raises(mf.ManifestError):
        mf.load(json.dumps(tampered), m.sha256, now=NOW)


def test_manifest_hash_is_canonical_whitespace_and_key_order_independent():
    d = _m()
    a = mf.load(json.dumps(d), now=NOW).sha256
    b = mf.load(json.dumps(d, indent=4, sort_keys=False), now=NOW).sha256
    assert a == b


@pytest.mark.parametrize("change,msg", [
    (lambda d: d["scenarios"][0]["criteria"].remove("T6-9"), "may not be dropped"),
    (lambda d: d["scenarios"][1].update(request="t13:VZ:20:direct"), "reused"),
    (lambda d: d["scenarios"][0].update(faults="replace_reject:1"), "do not match"),
    (lambda d: d["scenarios"][1].update(request="t14:VZ:20"), "direct flag"),
    (lambda d: d.update(account_suffix="HNQU"), "N70Z"),
    (lambda d: d.update(stop_conditions=[]), "mandatory"),
    (lambda d: d.update(max_scenarios_per_session=3), "1 or 2"),
    (lambda d: d["scenarios"][0].update(request="t13:VZ:20:until=20270104T1545Z"), "no until"),
    (lambda d: d["scenarios"][1].update(accepted_invariant_criteria=["C-GAP"]), "not invariant"),
    (lambda d: d.update(batch_expiry_utc="2026-12-01T00:00:00Z"), "expired"),
])
def test_manifest_rejects_weakening_or_invalid_changes(change, msg):
    d = _m()
    change(d)
    with pytest.raises(mf.ManifestError, match=msg):
        mf.load(json.dumps(d), now=NOW)


def test_manifest_is_immutable():
    m = mf.load(json.dumps(_m()), now=NOW)
    with pytest.raises(Exception):
        m.batch_id = "x"


# ---- GET-only Alpaca module ------------------------------------------------------------
def test_alpaca_module_has_no_write_verbs_or_order_functions():
    src = inspect.getsource(alpaca_ro)
    tree = ast.parse(src)
    names = {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    for bad in ("submit", "cancel", "replace", "close", "liquidate", "patch", "delete", "post", "put"):
        assert not [n for n in names if bad in n.lower()], bad
    methods = [kw.value.value for n in ast.walk(tree) if isinstance(n, ast.Call)
               for kw in n.keywords if kw.arg == "method"]
    assert methods == ["GET"]
    for verb in ('"POST"', '"DELETE"', '"PATCH"', '"PUT"', "'POST'", "'DELETE'"):
        assert verb not in src
    assert alpaca_ro.PAPER_BASE == "https://paper-api.alpaca.markets"


def test_alpaca_reads_require_the_account_guard_first():
    calls = []

    def opener(url, headers):
        calls.append(url)
        if url.endswith("/v2/account"):
            return 200, json.dumps({"account_number": "PA3XHNQU", "status": "ACTIVE"})
        return 200, "[]"
    a = alpaca_ro.AlpacaReadOnly("k", "s", opener=opener)
    with pytest.raises(alpaca_ro.AccountGuardError):
        a.positions()
    with pytest.raises(alpaca_ro.AccountGuardError):
        a.verify_account()                        # wrong account (production-like suffix)
    assert all(c.startswith("https://paper-api.alpaca.markets/v2/") for c in calls)


def test_alpaca_failed_lookup_is_never_not_found():
    def opener(url, headers):
        if url.endswith("/v2/account"):
            return 200, json.dumps({"account_number": "PA3XN70Z"})
        return 503, ""
    a = alpaca_ro.AlpacaReadOnly("k", "s", opener=opener)
    a.verify_account()
    assert a.order_by_client_id("sX-VZ-x-1") == (False, None)
    with pytest.raises(alpaca_ro.AlpacaReadError):
        a.position("VZ")                          # 503 is an error, never "flat"


# ---- Railway adapter -----------------------------------------------------------------
def test_railway_refuses_non_staging_project_and_non_allowlisted_writes():
    t = railway_api.Target("465228b8-2212-4cc6-80f3-f7878948a0d2", "e", "s")
    with pytest.raises(railway_api.RailwayError):
        railway_api.RailwayStaging("tok", t, "19062fd5-a8e4-474f-9df7-f5828b6db59b", post=lambda *a: (200, {}))
    ok = railway_api.RailwayStaging("tok", railway_api.Target("19062fd5-a8e4-474f-9df7-f5828b6db59b", "e", "s"),
                                    "19062fd5-a8e4-474f-9df7-f5828b6db59b", post=lambda *a: (200, {"data": {}}))
    with pytest.raises(railway_api.RailwayError):
        ok.upsert_test_variables({"ALPACA_API_KEY": "x"})
    with pytest.raises(railway_api.RailwayError):
        ok.upsert_test_variables({**railway_api.CLEARED, "EXTRA": "1"})


def test_railway_variable_read_returns_only_the_three_test_variables():
    secret_map = {"ALPACA_API_KEY": "SECRET", "TELEGRAM_BOT_TOKEN": "SECRET", "STAGING_FAULTS": "",
                  "STAGING_TEST_ENTRIES_ENABLED": "false", "STAGING_TEST_ENTRY_REQUEST": ""}
    r = railway_api.RailwayStaging("tok", railway_api.Target("p", "e", "s"), "p",
                                   post=lambda *a: (200, {"data": {"variables": secret_map}}))
    v = r.test_variables()
    assert set(v) == set(railway_api.TEST_VARIABLES) and "SECRET" not in json.dumps(v)


def test_railway_no_response_is_ambiguous_not_failed():
    def boom(*a):
        raise TimeoutError()
    r = railway_api.RailwayStaging("tok", railway_api.Target("p", "e", "s"), "p", post=boom)
    with pytest.raises(railway_api.AmbiguousWrite):
        r.upsert_test_variables(dict(railway_api.CLEARED))


# ---- DB reader -----------------------------------------------------------------------
def test_db_reader_refuses_writes_and_parses_copied_count():
    r = db_ro.StagingDbReader(query=lambda sql, p: [])
    for bad in ("UPDATE trades SET x=1", "SELECT 1; DELETE FROM trades", "INSERT INTO x VALUES (1)"):
        with pytest.raises(db_ro.DbReadError):
            r.q(bad)
    assert db_ro.copied_count([{"event": "reconciled", "detail": "16 journal entries copied; 0 positions held"}]) == 16
    assert db_ro.copied_count([{"event": "acquired", "detail": ""}]) is None


def test_fingerprint_compares_exactly():
    rows = [{"tbl": k, "n": n, "h": h} for k, (n, h) in db_ro.FINGERPRINT_BASELINE.items()]
    assert db_ro.StagingDbReader(query=lambda s, p: rows).fingerprint_ok() is True
    rows[0] = {"tbl": "trades", "n": 19, "h": rows[0]["h"]}
    assert db_ro.StagingDbReader(query=lambda s, p: rows).fingerprint_ok() is False


# ---- run state -----------------------------------------------------------------------
def test_runstate_activation_only_once_and_survives_restart(tmp_path):
    p = str(tmp_path / "b.jsonl")
    s = runstate.RunState(p, "B1", "h")
    assert s.may_activate("T6")
    s.append("activation_intent", scenario_id="T6")
    s2 = runstate.RunState(p, "B1", "h")                  # "restart" before the result was written
    assert not s2.may_activate("T6") and s2.ambiguous_activation("T6")


def test_runstate_tolerates_a_torn_last_line_but_not_corruption(tmp_path):
    p = tmp_path / "b.jsonl"
    s = runstate.RunState(str(p), "B1", "h")
    s.append("preflight_ok", scenario_id="T6", session_date="2027-01-04")
    with open(p, "a") as f:
        f.write('{"t": "x", "kind": "activ')            # crash mid-write
    s2 = runstate.RunState(str(p), "B1", "h")
    assert s2.scenarios["T6"].stage == "PREFLIGHT_OK"
    p.write_text('garbage\n' + p.read_text())
    with pytest.raises(runstate.RunStateError):
        runstate.RunState(str(p), "B1", "h")


def test_runstate_refuses_another_manifest(tmp_path):
    p = str(tmp_path / "b.jsonl")
    runstate.RunState(p, "B1", "h1").append("preflight_ok", scenario_id="T6")
    with pytest.raises(runstate.RunStateError):
        runstate.RunState(p, "B1", "h2")


# ---- notifications -------------------------------------------------------------------
def _msg(sev):
    return notify.Message(sev, "B1", "T6", "x", True, "flat", "review", "ref")


def test_pass_never_notifies_and_disabled_never_sends():
    posts = []
    n = notify.Notifier("TOKEN", "CHAT", "https://hc-ping.com/abc", enabled=False,
                        post=lambda u, b: posts.append(u) or 200,
                        now=lambda: datetime(2027, 1, 4, 1, 0, tzinfo=timezone.utc))   # 11:00 Brisbane
    assert n.report(_msg(notify.PASS)) == "skipped"
    assert n.report(_msg(notify.CRITICAL)) == "disabled" and posts == []


def test_action_required_is_sent_immediately_and_silently_overnight_critical_is_loud():
    """Operator decision D3 (plan rev. 4 §5.2) REPLACES the former waking-hours queue, which lost
    overnight alerts (gap 2): ACTION_REQUIRED (Category A only) is sent at once, silently, with no
    Healthchecks /fail; CRITICAL is sent at once with sound and a Healthchecks /fail."""
    posts = []
    t = {"now": datetime(2027, 1, 4, 16, 30, tzinfo=timezone.utc)}          # 02:30 Brisbane
    n = notify.Notifier("TOKEN", "CHAT", "https://hc-ping.com/abc", enabled=True,
                        post=lambda u, b: posts.append((u, b)) or 200, now=lambda: t["now"])
    assert n.report(_msg(notify.ACTION_REQUIRED)) == "sent"
    assert len(posts) == 1 and "api.telegram.org" in posts[0][0] and b"disable_notification=true" in posts[0][1]
    assert not hasattr(n, "queued") and not hasattr(n, "flush_queue")
    posts.clear()
    assert n.report(_msg(notify.CRITICAL)) == "sent"
    tg = [b for u, b in posts if "api.telegram.org" in u]
    assert tg and b"disable_notification" not in tg[0] and any(u.endswith("/fail") for u, _ in posts)


def test_telegram_failure_falls_back_to_healthchecks_and_never_logs_the_token(caplog):
    posts = []

    def post(u, b):
        posts.append(u)
        if "telegram" in u:
            raise OSError("down " + u)
        return 200
    n = notify.Notifier("SECRETTOKEN", "CHAT", "https://hc-ping.com/abc", enabled=True, post=post,
                        now=lambda: datetime(2027, 1, 4, 1, 0, tzinfo=timezone.utc))
    assert n.report(_msg(notify.CRITICAL)) == "fallback"
    assert sum(u.endswith("/fail") for u in posts) >= 1
    assert "SECRETTOKEN" not in caplog.text
    assert "SECRETTOKEN" not in _msg(notify.CRITICAL).text()


# ---- historical replay (accepted T2 / T3 broker evidence) ------------------------------
def test_protection_gap_reproduces_the_accepted_t2_and_t3_values():
    for orders, entry_fill, exit_fill, expected in (
            (fx.T2_ORDERS, "2026-12-28T15:30:21.977054Z", "2026-12-28T16:30:39.542891Z", 7.172009),
            (fx.T3_ORDERS, "2026-12-29T15:30:14.119521Z", "2026-12-29T16:30:29.617233Z", 7.329809)):
        gap, gaps = verify.protection_gaps(orders, verify.ts(entry_fill), verify.ts(exit_fill))
        assert round(gap, 6) == expected and len(gaps) == 1


def _hist_spec(sell_prefix, allowed):
    return Spec("H", "historical", False, "", allowed, sell_prefix, (), 120.0, 10, False,
                tuple(c for c in SPECS["T6"].criteria if c.cid.startswith("C-")))


def test_broker_verifier_reproduces_t3_pass_and_ledger_match():
    bd = verify.BrokerData("*****N70Z", fx.T3_ORDERS, [], None, [], "VZ", "t12")
    res, facts = verify.broker_results(_hist_spec("sR-", ("sTEST-", "sP-", "sR-")), bd)
    st = {r.cid: r.status for r in res}
    assert st == {"C-ACCT": "PASS", "C-ENTRY": "PASS", "C-FLAT": "PASS", "C-ONESELL": "PASS", "C-GAP": "PASS"}
    assert str(facts["broker_pnl"]) == "-0.10"
    lres = verify.ledger_results(_hist_spec("sR-", ()), fx.T3_LEDGER, facts, True)
    assert {r.cid: r.status for r in lres} == {"C-LEDGER": "PASS", "C-PNL": "PASS", "C-HISTORY": "PASS"}


def test_broker_verifier_reproduces_t2_pass():
    bd = verify.BrokerData("*****N70Z", fx.T2_ORDERS, [], None, [], "VZ", "t11")
    res, facts = verify.broker_results(_hist_spec("sX-", ("sTEST-", "sX-")), bd)
    assert all(r.status == "PASS" for r in res) and str(facts["broker_pnl"]) == "0.07"


# ---- T6 evidence classes (synthetic variants on the real T2 order shape) -------------
def _t6(orders):
    bd = verify.BrokerData("*****N70Z", orders, [], None, [], "VZ", "t13")
    t6 = [dict(o, client_order_id="sTEST-VZ-t13") if o["client_order_id"] == "sTEST-VZ-t11" else o for o in orders]
    bd.orders = t6
    res, _ = verify.broker_results(SPECS["T6"], bd)
    return {r.cid: r.status for r in res}


def test_t6_broker_checks_pass_on_one_sx_after_both_legs_cancelled():
    st = _t6(fx.T2_ORDERS)
    assert st["T6-3"] == st["T6-4"] == st["T6-10"] == st["C-ONESELL"] == "PASS"


def test_t6_a_second_sell_attempt_fails():
    extra = dict(fx.T2_ORDERS[3], id="x2", client_order_id="sX-VZ-a032c9d07dcc-2", status="canceled")
    st = _t6(fx.T2_ORDERS + [extra])
    assert st["T6-4"] == "FAIL" and st["T6-10"] == "FAIL"


def test_t6_a_repricing_order_at_alpaca_fails():
    sr = dict(fx.T2_ORDERS[3], id="r1", client_order_id="sR-VZ-a032c9d07dcc-1", status="canceled")
    assert _t6(fx.T2_ORDERS + [sr])["C-ONESELL"] == "FAIL"


def test_outcome_invariant_needs_reviewer_acceptance_and_missing_evidence_is_inconclusive():
    spec = SPECS["T6"]
    allc = [c.cid for c in spec.criteria]
    passing = [verify.Result(c, "PASS", "", "") for c in allc]
    assert verify.outcome(spec, allc, [], passing)[0] == "INCONCLUSIVE"
    assert verify.outcome(spec, allc, ["T6-8", "T6-9"], passing)[0] == "PASS"
    assert verify.outcome(spec, allc, ["T6-8", "T6-9"], passing[:-1])[0] == "INCONCLUSIVE"
    worst = passing + [verify.Result("C-GAP", "FAIL", "", "")]
    assert verify.outcome(spec, allc, ["T6-8", "T6-9"], worst)[0] == "FAIL"


def test_outcome_t5_log_criterion_inconclusive_until_confirmed():
    spec = SPECS["T5"]
    allc = [c.cid for c in spec.criteria]
    passing = [verify.Result(c, "PASS", "", "") for c in allc]
    assert verify.outcome(spec, allc, [], passing)[0] == "INCONCLUSIVE"
    assert verify.outcome(spec, allc, [], passing, log_confirmed=["T5-6"])[0] == "PASS"
