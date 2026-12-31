"""Phase 3A Task 5: the dry run is read-only by construction. No real credentials or
external services: the 'staging' is the in-memory World fake from test_engine."""
import ast
import inspect
import json
import os
import subprocess
import sys
from datetime import datetime, timezone

import pytest

from orchestrator import dryrun as DR
from orchestrator import engine as E
from orchestrator import manifest as mf
from orchestrator.runstate import RunState
from tests.orchestrator.test_engine import START, World

STAGING = "19062fd5-a8e4-474f-9df7-f5828b6db59b"
SAFE_ENV = {"RAILWAY_TOKEN": "fixture", "ORCH_STAGING_PROJECT_ID": STAGING, "ORCH_STAGING_ENV_ID": "e",
            "ORCH_BOT_SERVICE_ID": "s", "ALPACA_API_KEY": "fixture", "ALPACA_SECRET_KEY": "fixture",
            "DATABASE_URL_READONLY": "fixture", "ORCH_STATE_DIR": "/nonexistent",
            "ORCH_VOLUME_ROOT": "/nonexistent-volume", "ORCH_VOLUME_ID": "fixture"}
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _text(**over):
    d = mf.example_manifest()
    d["scenarios"] = [s for s in d["scenarios"] if s["scenario_id"] in ("T6", "L24")]
    d["scenarios"][0]["accepted_invariant_criteria"] = ["T6-8", "T6-9"]
    d["activation_slots_et"] = ["10:15", "13:15"]
    d.update(over)
    return json.dumps(d)


def _sha(text):
    return mf.load(text, now=START).sha256


class Recording(World):
    """World plus a record of every attribute touched, to prove only reads happened."""

    def __init__(self):
        super().__init__()
        object.__setattr__(self, "touched", [])

    def __getattribute__(self, item):
        if not item.startswith("_") and item not in ("touched", "t", "vars", "writes", "sent", "script",
                                                      "activated_at", "dep_n", "epoch", "cleanup_delay",
                                                      "cleanup_ambiguous", "ambiguous_on_activation",
                                                      "dep_created", "ids"):     # fake-internal state
            object.__getattribute__(self, "touched").append(item)
        return object.__getattribute__(self, item)


def _adapters(w):
    return {"alpaca": w, "db": w, "railway": w}


def test_dry_run_reports_everything_and_mutates_nothing(tmp_path):
    w = Recording()
    text = _text()
    state = tmp_path / "state" / "B.jsonl"
    rep = DR.dry_run(text, _sha(text), SAFE_ENV, now=START, adapters=_adapters(w), state_path=str(state))
    assert rep["manifest"]["valid"] and rep["hash"] == "matches approved hash"
    assert rep["config"]["required_missing"] == [] and rep["config"]["staging_project_guard"] == "ok"
    assert rep["config"]["ORCH_LIVE"] == "not set (correct)"
    assert rep["guards"]["account_guard"] == "ok" and rep["guards"]["account"].endswith("N70Z")
    assert rep["preflight"]["scenario"] == "T6" and rep["preflight"]["failures"] == []
    s0, s1 = rep["schedule"]["slots"]
    assert s0["activation"]["et"].endswith("10:15 ET") and s0["request_until"].endswith("T1545Z")
    assert s1["preflight_start"]["et"].endswith("13:05 ET") and s1["request_until"].endswith("T1845Z")
    assert s1["first_bot_cycle"]["et"].endswith("13:30 ET") and s1["enters_before_expiry"]
    assert rep["ok"] is True and rep["blockers"] == []
    # Nothing written anywhere:
    assert w.writes == [] and w.sent == [] and not state.parent.exists()
    allowed = DR.ALPACA_READS | DR.DB_READS | DR.RAILWAY_READS
    assert set(w.touched) <= allowed, set(w.touched) - allowed


def test_dry_run_blockers_hash_mismatch_missing_config_and_wrong_project():
    text = _text()
    env = dict(SAFE_ENV, ORCH_STAGING_PROJECT_ID="465228b8-2212-4cc6-80f3-f7878948a0d2")
    env.pop("RAILWAY_TOKEN")
    rep = DR.dry_run(text, "0" * 64, env, now=START)
    assert rep["ok"] is False and rep["hash"] == "MISMATCH"
    assert any("RAILWAY_TOKEN" in b for b in rep["blockers"])
    assert any("not the staging project" in b for b in rep["blockers"])
    assert rep["guards"].startswith("skipped")


def test_dry_run_reports_invalid_manifest_and_t4_and_log_criteria():
    rep = DR.dry_run(_text(activation_slots_et=["10:15", "13:00"]), None, SAFE_ENV, now=START)
    assert rep["ok"] is False and "at or after the request expiry" in rep["manifest"]["error"]
    d = json.loads(_text())
    d["scenarios"] = mf.example_manifest()["scenarios"]            # includes T4 and T5
    rep = DR.dry_run(json.dumps(d), None, SAFE_ENV, now=START)
    assert any("T4 is not runnable unattended" in b for b in rep["blockers"])
    assert any("T5: LOG criteria ['T5-6']" in b for b in rep["blockers"])


def test_dry_run_ignores_orch_live_and_still_writes_nothing(tmp_path):
    w = World()
    text = _text()
    rep = DR.dry_run(text, _sha(text), dict(SAFE_ENV, ORCH_LIVE="1", ORCH_NOTIFY="1"), now=START,
                     adapters=_adapters(w), state_path=str(tmp_path / "x.jsonl"))
    assert rep["config"]["ORCH_LIVE"].startswith("set (ignored")
    assert w.writes == [] and w.sent == [] and not (tmp_path / "x.jsonl").exists()


def test_existing_run_state_is_read_but_never_changed(tmp_path):
    text = _text()
    m = mf.load(text, now=START)
    p = tmp_path / "B.jsonl"
    RunState(str(p), m.batch_id, m.sha256).append("preflight_ok", scenario_id="T6", session_date="2027-01-04")
    before = p.read_bytes()
    mtime = p.stat().st_mtime_ns
    rep = DR.dry_run(text, m.sha256, SAFE_ENV, now=START, adapters=_adapters(World()), state_path=str(p))
    assert rep["run_state"]["note"].startswith("read 1 events")
    assert p.read_bytes() == before and p.stat().st_mtime_ns == mtime


# ---- structural proofs: mutation methods are unreachable --------------------------------
@pytest.mark.parametrize("allowed", [DR.ALPACA_READS, DR.DB_READS, DR.RAILWAY_READS, DR.STATE_READS])
def test_allowlists_contain_no_mutation_names(allowed):
    assert not [a for a in allowed for w in DR.MUTATION_WORDS if w in a.lower()]


def test_proxy_refuses_every_mutation_before_it_reaches_the_target():
    w = World()
    rw = DR.ReadOnlyProxy(w, DR.RAILWAY_READS, "railway")
    with pytest.raises(DR.DryRunViolation):
        rw.upsert_test_variables({"STAGING_TEST_ENTRIES_ENABLED": "true"})
    with pytest.raises(DR.DryRunViolation):
        rw.vars = {}
    notifier = DR.ReadOnlyProxy(w, (), "notifier")
    for name in ("report", "hc_start", "hc_ping", "hc_fail", "flush_queue"):
        with pytest.raises(DR.DryRunViolation):
            getattr(notifier, name)
    st = DR.ReadOnlyProxy(DR.ReadOnlyRunState(None, "B", "h"), DR.STATE_READS, "run_state")
    with pytest.raises(DR.DryRunViolation):
        st.append("activation_intent", scenario_id="T6")
    assert w.writes == [] and w.sent == []


def test_even_the_full_live_engine_path_cannot_mutate_under_dry_run_deps():
    """Unexpected path: someone calls run_today()/_activate()/_cleanup() with the dry-run deps."""
    w = World()
    text = _text()
    m = mf.load(text, now=START)
    deps = E.Deps(alpaca=DR.ReadOnlyProxy(w, DR.ALPACA_READS, "alpaca"),
                  db=DR.ReadOnlyProxy(w, DR.DB_READS, "db"),
                  railway=DR.ReadOnlyProxy(w, DR.RAILWAY_READS, "railway"),
                  notifier=DR.ReadOnlyProxy(object(), (), "notifier"),
                  state=DR.ReadOnlyProxy(DR.ReadOnlyRunState(None, m.batch_id, m.sha256), DR.STATE_READS, "rs"),
                  now=w.now, sleep=DR._no_sleep, evidence_sink=DR._no_evidence)
    eng = E.Engine(m, deps)
    for call in (eng.run_today,
                 lambda: eng._activate("T6", "t13:VZ:20:until=20270104T1545Z", "", {}),
                 lambda: eng._cleanup("T6", {}),
                 lambda: eng._stop(E.StopBatch("CRITICAL", "T6", "x", True, "flat"))):
        with pytest.raises(DR.DryRunViolation):
            call()
    assert w.writes == [] and w.sent == [] and w.vars["STAGING_TEST_ENTRIES_ENABLED"] == "false"


def test_dry_run_module_builds_no_notifier_and_no_write_capable_objects():
    src = inspect.getsource(DR)
    tree = ast.parse(src)
    called = {n.func.id if isinstance(n.func, ast.Name) else getattr(n.func, "attr", "")
              for n in ast.walk(tree) if isinstance(n, ast.Call)}
    assert not called & {"Notifier", "RailwayStaging", "AlpacaReadOnly", "StagingDbReader", "file_sink"}
    assert "RunState(" not in src.replace("ReadOnlyRunState(", "")


def test_cli_dry_run_needs_no_credentials_and_creates_no_files(tmp_path):
    mpath = tmp_path / "m.json"
    text = _text()
    mpath.write_text(text)
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("ORCH_", "ALPACA_", "RAILWAY_", "TELEGRAM_", "DATABASE_URL", "HEALTHCHECK"))}
    env["ORCH_STATE_DIR"] = str(tmp_path / "state")
    before = sorted(os.listdir(tmp_path))
    r = subprocess.run([sys.executable, "-m", "orchestrator", "run", "--manifest", str(mpath),
                        "--approved-sha256", _sha(text), "--dry-run"], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=60)
    rep = json.loads(r.stdout)
    assert rep["mode"].startswith("DRY RUN") and rep["hash"] == "matches approved hash"
    assert r.returncode == 1 and any("missing configuration" in b for b in rep["blockers"])
    assert sorted(os.listdir(tmp_path)) == before                 # no state dir, no files
    r2 = subprocess.run([sys.executable, "-m", "orchestrator", "run", "--manifest", str(mpath),
                         "--approved-sha256", _sha(text)], cwd=ROOT, env=env, capture_output=True, text=True,
                        timeout=60)
    assert r2.returncode == 2 and "ORCH_LIVE=1 is not set" in r2.stdout
