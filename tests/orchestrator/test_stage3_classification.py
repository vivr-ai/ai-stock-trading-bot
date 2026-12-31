"""Stage 3 (plan rev. 4 §5): evidence-based Category A/B, independent immutable severity, routes,
strict broker reads. Local fakes only; no broker is contacted."""
import inspect
import json
import os

import pytest

from orchestrator import alpaca_ro as A
from orchestrator import engine as E
from orchestrator import outbox as OB
from orchestrator.notify import ACTION_REQUIRED, CRITICAL, Message, Notifier
from orchestrator.runstate import RunState
from tests.orchestrator.test_engine import World, _manifest, stub_verify  # noqa: F401

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# ---- strict reads in the real adapter (fake HTTP opener) ------------------------------------------
def _adapter(responses):
    def opener(url, headers):
        for prefix, (status, body) in responses.items():
            if prefix in url:
                return status, body
        raise AssertionError(url)
    a = A.AlpacaReadOnly("k", "s", opener=opener)
    a.account_masked = "*****N70Z"
    return a


@pytest.mark.parametrize("body,err", [("null", "not a list"), ("", "not a list"), ('{"symbol": "VZ"}', "not a list"),
                                      ('[{"symbol": "VZ"}]', "lacks required fields"), ('[1]', "lacks required fields")])
def test_strict_positions_reject_incomplete_bodies(body, err):
    a = _adapter({"/v2/positions": (200, body)})
    with pytest.raises(A.AlpacaReadError, match=err):
        a.positions_strict()
    assert a.positions() == ([] if body in ("null", "") else a.positions())   # the ordinary read is lenient


def test_strict_open_orders_reject_truncation_and_count_legs():
    full = json.dumps([{"id": str(i), "status": "new", "symbol": "VZ"} for i in range(500)])
    with pytest.raises(A.AlpacaReadError, match="truncated"):
        _adapter({"/v2/orders": (200, full)}).open_orders_strict()
    rows = [{"id": "1", "status": "new", "symbol": "VZ", "legs": [{"id": "2"}, {"id": "3"}]}]
    got = _adapter({"/v2/orders": (200, json.dumps(rows))}).open_orders_strict()
    assert A.count_orders(got) == 3
    with pytest.raises(A.AlpacaReadError, match="HTTP 503"):
        _adapter({"/v2/orders": (503, "")}).open_orders_strict()


def test_strict_reads_require_the_account_guard():
    a = A.AlpacaReadOnly("k", "s", opener=lambda u, h: (200, "[]"))
    with pytest.raises(A.AccountGuardError):
        a.positions_strict()


# ---- the classifier -------------------------------------------------------------------------------
def _eng(tmp_path, w, m=None):
    m = m or _manifest(("T6",))
    st = RunState(str(tmp_path / "s.jsonl"), m.batch_id, m.sha256, clock=w.now)
    return E.Engine(m, E.Deps(alpaca=w, db=w, railway=w, notifier=w, state=st, now=w.now, sleep=w.sleep)), st


def test_flat_with_fresh_complete_evidence_is_category_a(tmp_path):
    eng, _ = _eng(tmp_path, World())
    sev, cat, evd = eng._classify_stop(ACTION_REQUIRED)
    assert (sev, cat, evd["complete"], evd["positions"], evd["open_orders"]) == (ACTION_REQUIRED, "A", True, 0, 0)
    assert evd["account"] == "*****N70Z" and evd["read_started"] and evd["read_completed"]


def test_critical_is_never_downgraded_by_flat_evidence(tmp_path):
    eng, _ = _eng(tmp_path, World())
    assert eng._classify_stop(CRITICAL)[:2] == (CRITICAL, "A")


@pytest.mark.parametrize("breakage", ["position", "order", "unreadable", "guard", "no_strict", "stale"])
def test_anything_but_fresh_complete_flat_evidence_is_category_b_and_critical(tmp_path, monkeypatch, breakage):
    w = World()
    if breakage == "position":
        w.positions_strict = lambda: [{"symbol": "VZ", "qty": "1"}]
    elif breakage == "order":
        w.open_orders_strict = lambda: [{"id": "1", "status": "new", "symbol": "VZ"}]
    elif breakage == "unreadable":
        w.positions_strict = lambda: (_ for _ in ()).throw(A.AlpacaReadError("positions: response is not a list"))
    elif breakage == "guard":
        w.verify_account = lambda: (_ for _ in ()).throw(A.AccountGuardError("not the staging account"))
    elif breakage == "no_strict":
        w = type("NoStrict", (World,), {"positions_strict": property(lambda s: (_ for _ in ()).throw(AttributeError))})()
    elif breakage == "stale":
        ticks = iter([0.0, 61.0])
        monkeypatch.setattr(E.time, "monotonic", lambda: next(ticks))
    eng, _ = _eng(tmp_path, w)
    sev, cat, evd = eng._classify_stop(ACTION_REQUIRED)
    assert (sev, cat) == (CRITICAL, "B")
    if breakage in ("unreadable", "guard", "stale", "no_strict"):
        assert evd["complete"] is False and evd["reason"]


# ---- every stop path uses it; persisted and immutable ------------------------------------------
def test_batch_stopped_is_written_only_by_the_classifying_stop():
    src = inspect.getsource(E)
    assert src.count('append("batch_stopped"') == 1
    assert "self._classify_stop(sb.severity)" in inspect.getsource(E.Engine._stop)


def test_stop_persists_severity_category_and_evidence(tmp_path, stub_verify):
    w, m = World(), _manifest(("L24",))
    stub_verify["v"] = "FAIL"
    eng, st = _eng(tmp_path, w, m)
    eng.run_today()
    stop = next(e for e in st.events if e["kind"] == "batch_stopped")
    assert stop["requested_severity"] == ACTION_REQUIRED and stop["category"] == "A"
    assert stop["severity"] == ACTION_REQUIRED and stop["evidence"]["complete"] is True
    assert stop["evidence"]["source"].startswith("alpaca GET")


def test_unreadable_broker_at_a_preflight_style_stop_is_critical(tmp_path, stub_verify):
    w, m = World(), _manifest(("L24",))
    stub_verify["v"] = "FAIL"
    w.open_orders_strict = lambda: (_ for _ in ()).throw(A.AlpacaReadError("open orders read failed (HTTP 503)"))
    eng, st = _eng(tmp_path, w, m)
    eng.run_today()
    stop = next(e for e in st.events if e["kind"] == "batch_stopped")
    assert (stop["requested_severity"], stop["severity"], stop["category"]) == (ACTION_REQUIRED, CRITICAL, "B")
    assert any(s == CRITICAL for s, _ in w.sent) and any(k == "hc_fail" for k, _ in w.sent)


def test_severity_and_category_never_change_after_they_are_recorded(tmp_path, stub_verify):
    w, m = World(), _manifest(("L24",))
    stub_verify["v"] = "FAIL"
    w.open_orders_strict = lambda: [{"id": "1", "status": "new", "symbol": "VZ"}]     # not flat at the stop
    eng, st = _eng(tmp_path, w, m)
    eng.run_today()
    c1 = OB.derive_conditions(m.batch_id, st.events)
    w.open_orders_strict = lambda: []                                                 # flat afterwards
    for _ in range(2):
        eng2, st2 = _eng(tmp_path, w, m)
        eng2.run_today()
    c2 = OB.derive_conditions(m.batch_id, st2.events)
    assert [(c.condition_id, c.severity, c.category) for c in c1] == \
        [(c.condition_id, c.severity, c.category) for c in c2[:len(c1)]]
    assert (c1[0].severity, c1[0].category) == (CRITICAL, "B")


def test_reconstructed_stops_are_critical_b_and_read_no_broker(tmp_path, stub_verify):
    w, m = World(), _manifest(("T6",))
    reads = []
    for name in ("verify_account", "positions", "open_orders", "positions_strict", "open_orders_strict"):
        real = getattr(w, name)
        setattr(w, name, (lambda n, r: (lambda *a: reads.append(n) or r(*a)))(name, real))
    st = RunState(str(tmp_path / "s.jsonl"), m.batch_id, m.sha256, clock=w.now)
    st.append("preflight_blocked", scenario_id="T6", failures=["x"])
    eng, _ = _eng(tmp_path, w, m)
    assert eng.run_today().startswith("batch stopped earlier")
    c = OB.derive_conditions(m.batch_id, st.events)[0]
    assert (c.severity, c.category) == (CRITICAL, "B") and reads == []


def test_administrative_stop_is_classified_too(tmp_path, stub_verify):
    w, m = World(), _manifest(("L24",))
    w.t = m.batch_expiry_utc
    eng, st = _eng(tmp_path, w, m)
    assert eng.run_today() == "batch expired"
    stop = next(e for e in st.events if e["kind"] == "batch_stopped")
    assert stop["category"] == "A" and stop["severity"] == ACTION_REQUIRED and stop["evidence"]["complete"]


# ---- routes -----------------------------------------------------------------------------------
def _posting_notifier():
    posts = []
    return Notifier("TOKEN", "CHAT", "https://hc.example/x", enabled=True,
                    post=lambda u, b: posts.append((u, b)) or 200), posts


def test_category_a_is_silent_telegram_only_without_healthchecks_fail(tmp_path, stub_verify):
    w, m = World(), _manifest(("L24",))
    stub_verify["v"] = "FAIL"
    n, posts = _posting_notifier()
    st = RunState(str(tmp_path / "s.jsonl"), m.batch_id, m.sha256, clock=w.now)
    E.Engine(m, E.Deps(alpaca=w, db=w, railway=w, notifier=n, state=st, now=w.now, sleep=w.sleep)).run_today()
    assert [u for u, _ in posts if u.endswith("/fail")] == []      # liveness pings are separate (Stage 5)
    tg = [b for u, b in posts if "api.telegram.org" in u]
    assert len(tg) == 1 and b"disable_notification=true" in tg[0]


def test_critical_with_flat_evidence_is_loud_and_fails_healthchecks(tmp_path, stub_verify):
    w, m = World(), _manifest(("L24",))
    n, posts = _posting_notifier()
    st = RunState(str(tmp_path / "s.jsonl"), m.batch_id, m.sha256, clock=w.now)
    eng = E.Engine(m, E.Deps(alpaca=w, db=w, railway=w, notifier=n, state=st, now=w.now, sleep=w.sleep))
    eng._stop(E.StopBatch(CRITICAL, "L24", "test critical", False, ""))
    stop = next(e for e in st.events if e["kind"] == "batch_stopped")
    assert (stop["severity"], stop["category"]) == (CRITICAL, "A")
    assert any(u.endswith("/fail") for u, _ in posts)
    tg = [b for u, b in posts if "api.telegram.org" in u]
    assert tg and b"disable_notification" not in tg[0]


def test_retry_of_a_category_a_alert_stays_silent(tmp_path):
    w, m = World(), _manifest(("T6",))
    st = RunState(str(tmp_path / "s.jsonl"), m.batch_id, m.sha256, clock=w.now)
    imp = st.append("preflight_blocked", scenario_id="T6", failures=["x"])
    st.append("batch_stopped", reason="r", severity=ACTION_REQUIRED, category="A", stop_of=imp["event_id"])
    ob = OB.Outbox(OB.JsonlJournal("n.jsonl", directory=str(tmp_path)), m.batch_id, "old")
    c = OB.derive_conditions(m.batch_id, st.events)[0]
    msg = OB.message_dict(Message(ACTION_REQUIRED, m.batch_id, "T6", "x", True, "flat", "y", "z"))
    ob._intent(c, "initial", 1, OB.channels_for(c.severity), msg)
    ob._results(f"{c.condition_id}:initial", 1, {"telegram": "failed"})
    n, posts = _posting_notifier()
    OB.Outbox(ob.j, m.batch_id, "new").deliver_pending(n, E.Engine._make_msg)
    assert len(posts) == 1 and b"disable_notification=true" in posts[0][1]


def test_the_in_memory_queue_is_gone():
    n = Notifier()
    assert not hasattr(n, "queued") and not hasattr(n, "flush_queue")


@pytest.mark.parametrize("cat", [None, "B", "weird"])
def test_a_standalone_stop_without_category_a_evidence_is_critical_b(tmp_path, cat):
    w, m = World(), _manifest(("T6",))
    st = RunState(str(tmp_path / "s.jsonl"), m.batch_id, m.sha256, clock=w.now)
    extra = {} if cat is None else {"category": cat}
    st.append("batch_stopped", reason="legacy or unclassified", severity=ACTION_REQUIRED, **extra)
    c = OB.derive_conditions(m.batch_id, st.events)[0]
    assert (c.severity, c.category) == (CRITICAL, "B")
    st.append("batch_stopped", reason="no severity at all")
    assert OB.derive_conditions(m.batch_id, st.events)[1].severity == CRITICAL
