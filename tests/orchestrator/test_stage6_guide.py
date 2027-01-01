"""Stage 6 (plan rev. 4 §8; D8): the operator recovery guide exists, is complete, and every alert
and banner names it."""
import glob
import inspect
import os
import re

from orchestrator import __main__ as CLI
from orchestrator import admin as AD
from orchestrator import engine as E
from orchestrator import runner as RN
from orchestrator.notify import ACTION_REQUIRED, CRITICAL, RECOVERY_GUIDE
from orchestrator.railway_api import CLEARED, TEST_VARIABLES
from orchestrator.runstate import RunState
from orchestrator.volume import StorageError
from tests.orchestrator.test_engine import World, _manifest, stub_verify  # noqa: F401

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
GUIDE = open(os.path.join(ROOT, RECOVERY_GUIDE), encoding="utf-8").read()


def test_guide_has_every_section_a_to_l():
    heads = re.findall(r"^## ([A-L])\. ", GUIDE, flags=re.M)
    assert heads == list("ABCDEFGHIJKL")


def test_guide_lists_all_three_variables_with_cleared_and_armed_states():
    assert set(TEST_VARIABLES) == set(CLEARED)
    for var in TEST_VARIABLES:
        assert GUIDE.count(f"`{var}`") >= 2, var
    assert "| `STAGING_TEST_ENTRIES_ENABLED` | `false` | `true` |" in GUIDE
    assert "| `STAGING_TEST_ENTRY_REQUEST` | empty |" in GUIDE and "| `STAGING_FAULTS` | empty |" in GUIDE
    assert "**all three**" in GUIDE


def test_guide_carries_the_exact_attestations_and_the_close_protocol():
    for statement in AD.ATTESTATIONS:
        assert f'"{statement}"' in GUIDE, statement
    assert AD.CONFIRM_PHRASE == "CONFIRMED NOW" and "`CONFIRMED NOW`" in GUIDE
    assert "**10 minutes**" in GUIDE and "accepts no time or date" in GUIDE
    flat = " ".join(GUIDE.split())
    assert "**does not** stop, reduce or downgrade alerts" in flat
    assert "is **not** authenticated" in flat


def test_guide_covers_manual_clear_r4_category_b_pause_and_closure():
    for needle in ("already CLEARED by someone else", "**CRITICAL**", "no** `cleanup_verified`",
                   "ORCHESTRATOR RECOVERY HALT", "Category B", "is_paused", "leave the pause ON",
                   "new batch id", "close-batch", "ack-alert", "adaptable-hope"):
        assert needle in GUIDE, needle


def test_guide_exit_code_table_matches_the_runner():
    rows = dict(re.findall(r"^\| (\d) \| ([^|]+)\|", GUIDE, flags=re.M))
    assert set(rows) == {"0", "1", "2", "3", "4", "5", "6", "7", "8"}      # Phase 3D: 1 and 2 added; no 9
    assert (RN.EXIT_OK, RN.EXIT_REFUSED, RN.EXIT_RECOVERY_HALT, RN.EXIT_LOCK_HELD, RN.EXIT_STATE, RN.EXIT_STORAGE,
            RN.EXIT_STOPPED, RN.EXIT_CLOSED) == (0, 3, 4, 5, 6, 7, 8, 0)
    assert "closed" in rows["0"] and "stopped and not closed" in rows["8"]


def test_no_code_still_points_at_the_old_t1_guide():
    for path in glob.glob(os.path.join(ROOT, "orchestrator", "*.py")):
        src = open(path, encoding="utf-8").read()
        assert "t1-operator-recovery" not in src and "recovery instructions" not in src, path


def test_every_alert_and_banner_names_the_guide(tmp_path, stub_verify, capsys):
    w, m = World(), _manifest(("L24",))
    st = RunState(str(tmp_path / "s.jsonl"), m.batch_id, m.sha256, clock=w.now)
    eng = E.Engine(m, E.Deps(alpaca=w, db=w, railway=w, notifier=w, state=st, now=w.now, sleep=w.sleep))
    msgs = []
    eng._alert = lambda ev, msg: msgs.append(msg) or {}
    eng._stop(E.StopBatch(CRITICAL, "L24", "x", False, ""))
    w.open_orders_strict = lambda: []
    eng._stop(E.StopBatch(ACTION_REQUIRED, "L24", "y", True, ""))
    assert RECOVERY_GUIDE in msgs[0].action_required and "section F" in msgs[0].action_required
    assert RECOVERY_GUIDE in msgs[1].action_required and "close-batch" in msgs[1].action_required
    assert RECOVERY_GUIDE in eng._render(type("C", (), {"severity": CRITICAL, "scenario_id": "-", "what": "w"})()
                                         )["action_required"]
    assert "RECOVERY_GUIDE} (section E, R4)" in inspect.getsource(E.Engine.recovery_gate)
    assert "RECOVERY_GUIDE} (section I)" in inspect.getsource(E.Engine._closure_step)
    assert inspect.getsource(CLI._run).count("{RECOVERY_GUIDE}") == 2           # fatal + emergency alerts
    RN.storage_failure(StorageError("device", "x"), None)
    assert RECOVERY_GUIDE in capsys.readouterr().err
    assert "Follow {RECOVERY_GUIDE} (section E)." in inspect.getsource(RN.r4_banner)
    assert "r4_banner(exc)" in inspect.getsource(RN._run_with_storage)
