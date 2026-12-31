"""Phase 3B1 Task 3 (R5): exclusive process lock, exercised with real OS processes."""
import json
import os
import subprocess
import sys
import time

import pytest

from orchestrator.lock import LOCK_NAME, LockError, LockHeld, ProcessLock
from orchestrator.runner import EXIT_LOCK_HELD, EXIT_OK, EXIT_STATE

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def spawn(mode, state, work, phase=""):
    return subprocess.Popen([sys.executable, "-m", "tests.orchestrator.lock_child", mode, str(state), str(work)]
                            + ([phase] if phase else []), cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True)


def wait_for(path, timeout=30):
    t0 = time.time()
    while not os.path.exists(path):
        if time.time() - t0 > timeout:
            raise AssertionError(f"timed out waiting for {path}")
        time.sleep(0.02)


def activations(work):
    p = os.path.join(work, "writes.log")
    return [json.loads(l) for l in open(p)] if os.path.exists(p) else []


def built(work):
    return [f for f in os.listdir(work) if f.startswith("built.")]


@pytest.fixture
def dirs(tmp_path):
    from tests.orchestrator.volume_fixture import volume_state_dir
    state, work = volume_state_dir(tmp_path), tmp_path / "work"      # Stage 1a: a validated test volume
    work.mkdir()
    return state, work


def test_in_process_second_acquire_is_refused_and_release_allows_reacquire(dirs):
    state, _ = dirs
    a = ProcessLock(str(state)).acquire()
    with pytest.raises(LockHeld):
        ProcessLock(str(state)).acquire()        # separate open file description: flock conflicts
    a.release()
    ProcessLock(str(state)).acquire().release()


def test_two_simultaneous_processes_never_activate_the_same_scenario_twice(dirs):
    state, work = dirs
    procs = [spawn("run", state, work) for _ in range(2)]
    outs = [p.communicate(timeout=120) for p in procs]
    codes = sorted(p.returncode for p in procs)
    assert all(c in (EXIT_OK, EXIT_LOCK_HELD) for c in codes), outs
    reqs = [a["request"].split(":")[0] for a in activations(work)]
    assert sorted(reqs) == ["t13", "t14"], reqs            # each scenario activated exactly once in total
    if codes == [EXIT_OK, EXIT_LOCK_HELD]:
        assert len(built(work)) == 1                        # the refused process never built adapters


@pytest.mark.parametrize("phase", ["activation", "monitoring"])
def test_second_process_during_activation_or_monitoring_is_refused_and_reads_nothing(dirs, phase):
    state, work = dirs
    holder = spawn("engine", state, work, phase)
    wait_for(work / "ready")
    second = spawn("run", state, work)
    out, err = second.communicate(timeout=60)
    assert second.returncode == EXIT_LOCK_HELD, (out, err)
    assert "read no state and activated nothing" in json.loads(out)["status"]
    assert len(built(work)) == 1                            # only the holder built adapters
    assert [a["pid"] for a in activations(work)] == [holder.pid]
    (work / "release").write_text("go")
    holder.communicate(timeout=120)
    assert holder.returncode == EXIT_OK
    reqs = [a["request"].split(":")[0] for a in activations(work)]
    assert reqs == ["t13", "t14"] and {a["pid"] for a in activations(work)} == {holder.pid}


def test_crash_while_holding_does_not_leave_a_stale_lock(dirs):
    state, work = dirs
    holder = spawn("hold_crash", state, work)
    wait_for(work / "ready")
    with pytest.raises(LockHeld):
        ProcessLock(str(state)).acquire()
    (work / "release").write_text("go")
    holder.communicate(timeout=30)
    assert holder.returncode == 9                           # died without calling release()
    assert os.path.exists(state / LOCK_NAME)                # the file stays; the lock does not
    ProcessLock(str(state)).acquire().release()


def test_restart_after_the_holder_exits_acquires_and_resumes_from_state(dirs):
    state, work = dirs
    first = spawn("run", state, work)
    first.communicate(timeout=120)
    assert first.returncode == EXIT_OK
    second = spawn("run", state, work)
    out, _ = second.communicate(timeout=120)
    assert second.returncode == EXIT_OK
    assert json.loads(out)["status"].startswith("batch stopped") or "complete" in json.loads(out)["status"]
    assert sorted(a["request"].split(":")[0] for a in activations(work)) == ["t13", "t14"]   # no re-activation


def test_lock_acquisition_failure_is_fatal_and_reads_nothing(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / LOCK_NAME).mkdir()                             # cannot be opened as a lock file
    with pytest.raises(LockError) as ei:
        ProcessLock(str(state)).acquire()
    assert not isinstance(ei.value, LockHeld)


def test_runner_lock_failure_exit_code_without_building_deps(tmp_path):
    from orchestrator.runner import run_locked
    from tests.orchestrator.test_recovery_gate import _m
    from tests.orchestrator.volume_fixture import check_for_state_dir, volume_state_dir
    state = volume_state_dir(tmp_path)
    (state / LOCK_NAME).mkdir()
    code, msg = run_locked(check_for_state_dir(state), _m(), lambda st, lk: pytest.fail("deps must not be built"))
    assert code == EXIT_STATE and "lock" in msg


@pytest.mark.parametrize("content", ["garbage\n", "wrong-manifest"])
def test_stale_or_corrupt_run_state_is_fatal_without_building_deps(tmp_path, content):
    from orchestrator.runner import run_locked
    from orchestrator.runstate import RunState
    from tests.orchestrator.test_recovery_gate import _m
    from tests.orchestrator.volume_fixture import check_for_state_dir, volume_state_dir
    m = _m()
    state = volume_state_dir(tmp_path)
    p = state / f"{m.batch_id}.jsonl"
    if content == "wrong-manifest":
        RunState(str(p), m.batch_id, "0" * 64).append("preflight_ok", scenario_id="T6")   # another manifest
    else:
        p.write_text(content + '{"kind": "x"}\n')
    code, msg = run_locked(check_for_state_dir(state), m, lambda st, lk: pytest.fail("deps must not be built"))
    assert code == EXIT_STATE and "unreadable" in msg


def test_engine_refuses_deps_whose_lock_is_not_held(tmp_path):
    from orchestrator import engine as E
    from orchestrator.runstate import RunState
    from tests.orchestrator.test_engine import World
    from tests.orchestrator.test_recovery_gate import _m
    m, w = _m(), World()
    lk = ProcessLock(str(tmp_path))                         # never acquired
    st = RunState(str(tmp_path / "s.jsonl"), m.batch_id, m.sha256)
    eng = E.Engine(m, E.Deps(alpaca=w, db=w, railway=w, notifier=w, state=st, now=w.now, sleep=w.sleep, lock=lk))
    with pytest.raises(E.LockNotHeld):
        eng.run_today()
    assert w.writes == []


def test_runner_refuses_deps_without_the_held_lock(tmp_path):
    from orchestrator import engine as E
    from orchestrator.runner import EXIT_REFUSED, run_locked
    from tests.orchestrator.test_engine import World
    from tests.orchestrator.test_recovery_gate import _m
    from tests.orchestrator.volume_fixture import storage_check
    w = World()
    code, _ = run_locked(storage_check(tmp_path)[0], _m(),
                         lambda st, lk: E.Deps(alpaca=w, db=w, railway=w, notifier=w, state=st, now=w.now,
                                               sleep=w.sleep, lock=None))
    assert code == EXIT_REFUSED and w.writes == []


def test_activation_refused_if_run_state_changed_underneath(tmp_path):
    """Defence in depth if the lock were ever bypassed: another writer appended to the file."""
    from orchestrator import engine as E
    from orchestrator.runstate import RunState
    from tests.orchestrator.test_engine import World
    from tests.orchestrator.test_recovery_gate import _m
    m, w = _m(), World()
    p = tmp_path / "s.jsonl"
    st = RunState(str(p), m.batch_id, m.sha256, clock=w.now)
    RunState(str(p), m.batch_id, m.sha256, clock=w.now).append("preflight_ok", scenario_id="L24")   # other writer
    eng = E.Engine(m, E.Deps(alpaca=w, db=w, railway=w, notifier=w, state=st, now=w.now, sleep=w.sleep))
    with pytest.raises(E.StopBatch, match="changed underneath"):
        eng._activate("T6", "t13:VZ:20:until=20270104T1545Z", "", {})
    assert w.writes == []
