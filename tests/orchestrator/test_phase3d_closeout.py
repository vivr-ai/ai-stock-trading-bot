"""Phase 3D close-out: R4 banner wording, the run-state-unreadable alert lifecycle, exit codes."""
import os
import re

import pytest

from orchestrator import __main__ as CLI
from orchestrator import engine as E
from orchestrator import outbox as OB
from orchestrator import runner as RN
from orchestrator.notify import CRITICAL, RECOVERY_GUIDE
from orchestrator.runstate import RunState
from tests.orchestrator.test_engine import World, _manifest, stub_verify  # noqa: F401
from tests.orchestrator.volume_fixture import existing_check, make_volume

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _deps(w):
    return lambda st, lk: E.Deps(alpaca=w, db=w, railway=w, notifier=w, state=st, now=w.now, sleep=w.sleep, lock=lk)


@pytest.fixture
def vol(tmp_path):
    root, vid, proc = make_volume(tmp_path)
    return existing_check(root, vid, proc), f"{root}/state"


# ---- A. R4 banner ----------------------------------------------------------------------------------
def test_r4_banner_states_what_was_recorded_and_not_done(vol, stub_verify, capsys):
    check, sd = vol
    w, m = World(), _manifest(("T6",))
    RunState(f"{sd}/{m.batch_id}.jsonl", m.batch_id, m.sha256, clock=w.now).append("activation_intent",
                                                                                   scenario_id="T6")
    assert RN.run_locked(check, m, _deps(w))[0] == RN.EXIT_RECOVERY_HALT
    err = capsys.readouterr().err
    assert "Nothing was written" not in err
    assert "A recovery_halt event was recorded in the run state" in err
    assert "no Railway variable, broker order or database was touched" in err and "(section E)" in err
    events = RunState(f"{sd}/{m.batch_id}.jsonl", m.batch_id, m.sha256).events
    assert events[-1]["kind"] == "recovery_halt"                            # the banner matches the record


def test_r4_banner_reports_a_failed_record():
    b = RN.r4_banner(E.IncompleteActivationHalt(["T6"], {"telegram": False, "healthchecks": False}, False))
    assert "Recording the recovery_halt event FAILED" in b and "NO NOTIFICATION WAS DELIVERED" in b
    assert "was recorded in the run state" not in b


# ---- B. run-state-unreadable lifecycle -------------------------------------------------------------
def _intents(sd, m, prefix):
    return [r for r in OB.JsonlJournal(f"notify-{m.batch_id}.jsonl", directory=sd).load()
            if r.get("kind") == "notify_intent" and r["condition_id"].startswith(prefix)]


def test_unreadable_alert_repeats_while_unreadable_then_stops_and_other_alerts_keep_working(vol, stub_verify,
                                                                                            capsys):
    check, sd = vol
    w, m = World(), _manifest(("T6",))
    p = f"{sd}/{m.batch_id}.jsonl"
    open(p, "w").write("not json\nalso not json\n")                         # corrupt, not a torn tail
    failing = lambda what: {"telegram": False, "healthchecks": False}       # noqa: E731 - providers down
    for _ in range(3):
        assert RN.run_locked(check, m, _deps(w), fatal_notify=failing)[0] == RN.EXIT_STATE
    err = capsys.readouterr().err
    assert "nothing was done" not in err and "The run state was not changed" in err
    un = _intents(sd, m, f"{m.batch_id}:runstate_unreadable:")
    assert [r["purpose"].split(":")[0] for r in un] == ["initial", "repeat", "repeat"]
    assert un[0]["message"]["severity"] == CRITICAL and RECOVERY_GUIDE in un[0]["message"]["action_required"]
    os.rename(p, p + ".kept")                                              # readable again (fresh state)
    st = RunState(p, m.batch_id, m.sha256, clock=w.now)
    st.append("preflight_blocked", scenario_id="T6", failures=["x"])        # an unrelated CRITICAL condition
    for _ in range(3):
        assert RN.run_locked(check, m, _deps(w))[0] == RN.EXIT_STOPPED
    un2 = _intents(sd, m, f"{m.batch_id}:runstate_unreadable:")
    later = un2[3:]
    assert later and all(r["attempt"] == 2 for r in later)                  # only RETRIES of undelivered alerts
    assert len(later) == 3 and len({r["nid"] for r in later}) == 3           # each once, accepted, then silent
    c = OB.derive_conditions(m.batch_id, RunState(p, m.batch_id, m.sha256).events)[0]
    purposes = [r["purpose"] for r in _intents(sd, m, c.condition_id)]
    assert purposes[0] == "initial" and sum(x.startswith("repeat:") for x in purposes) == 2   # cadence intact


def test_a_legacy_incomplete_journal_message_no_longer_breaks_the_outbox():
    msg = E.Engine._make_msg({"what": "run state unreadable: x"})
    assert msg.severity == CRITICAL and msg.what == "run state unreadable: x" and RECOVERY_GUIDE in msg.action_required
    assert E.Engine._make_msg(None).severity == CRITICAL


# ---- C. exit codes ---------------------------------------------------------------------------------
def test_exit_code_mapping_is_consistent_and_9_is_unused(monkeypatch, capsys, tmp_path):
    assert (RN.EXIT_OK, RN.EXIT_REFUSED, RN.EXIT_RECOVERY_HALT, RN.EXIT_LOCK_HELD, RN.EXIT_STATE,
            RN.EXIT_STORAGE, RN.EXIT_STOPPED, RN.EXIT_CLOSED) == (0, 3, 4, 5, 6, 7, 8, 0)
    from orchestrator import admin as AD
    assert (AD.EXIT_OK, AD.EXIT_REFUSED, AD.EXIT_LOCK_HELD, AD.EXIT_STATE, AD.EXIT_STORAGE) == (0, 3, 5, 6, 7)
    srcs = "".join(open(os.path.join(ROOT, "orchestrator", f), encoding="utf-8").read()
                   for f in ("runner.py", "__main__.py", "admin.py"))
    assert not re.search(r"return\s+9\b|=\s*9\b|exit\(9\)", srcs)
    guide = open(os.path.join(ROOT, RECOVERY_GUIDE), encoding="utf-8").read()
    assert "Exit code 9 is **not used**" in guide
    mf_path = tmp_path / "m.json"
    import json
    from orchestrator import manifest as mf
    mf_path.write_text(json.dumps(mf.example_manifest()))
    monkeypatch.delenv("ORCH_LIVE", raising=False)
    assert CLI.main(["run", "--manifest", str(mf_path)]) == 2                 # no --approved-sha256
    assert CLI.main(["run", "--manifest", str(mf_path), "--approved-sha256", "0" * 64]) == 2   # ORCH_LIVE unset
