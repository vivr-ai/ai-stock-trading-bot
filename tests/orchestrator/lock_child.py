"""Child process for test_lock.py (real OS processes; not collected by pytest).

usage: python -m tests.orchestrator.lock_child MODE STATE_DIR WORKDIR [PHASE]
  hold        acquire the lock, signal ready, wait for 'release', release
  hold_crash  acquire the lock, signal ready, wait for 'release', then os._exit(9) WITHOUT releasing
  engine      full run_locked() with a fake staging; blocks at PHASE ('activation'|'monitoring')
              after signalling ready, until 'release' exists
  run         full run_locked() with a fake staging, no blocking
Every activation write is appended to WORKDIR/writes.log; building deps touches WORKDIR/built.<pid>.
"""
import json
import os
import sys
import time

sys.path.insert(0, os.getcwd())

from orchestrator import engine as E                     # noqa: E402
from orchestrator import manifest as mf                  # noqa: E402
from orchestrator.lock import ProcessLock                # noqa: E402
from orchestrator.runner import run_locked               # noqa: E402
from tests.orchestrator.test_engine import START, World  # noqa: E402

MODE, STATE, WORK = sys.argv[1], sys.argv[2], sys.argv[3]
PHASE = sys.argv[4] if len(sys.argv) > 4 else ""


def touch(name):
    with open(os.path.join(WORK, name), "w") as f:
        f.write(str(os.getpid()))


def wait_release(timeout=60):
    t0 = time.time()
    while not os.path.exists(os.path.join(WORK, "release")):
        if time.time() - t0 > timeout:
            raise SystemExit("release never came")
        time.sleep(0.02)


def manifest():
    d = mf.example_manifest()
    d["scenarios"] = [s for s in d["scenarios"] if s["scenario_id"] in ("T6", "L24")]
    d["scenarios"][0]["accepted_invariant_criteria"] = ["T6-8", "T6-9"]
    return mf.load(json.dumps(d), now=START)


if MODE in ("hold", "hold_crash"):
    lk = ProcessLock(STATE).acquire()
    touch("ready")
    wait_release()
    if MODE == "hold_crash":
        os._exit(9)                                       # crash while holding: no release() call
    lk.release()
    sys.exit(0)

# engine / run: stub the verifier (tested elsewhere) so the fake run completes
E.broker_results = lambda spec, bd: ([], {})
E.journal_results = lambda *a, **k: []
E.ledger_results = lambda *a, **k: []
E.outcome = lambda *a: ("PASS", {})

w = World()
real_upsert, real_sleep = w.upsert_test_variables, w.sleep
blocked = {"done": False}


def upsert(values):
    if values.get("STAGING_TEST_ENTRIES_ENABLED") == "true":
        with open(os.path.join(WORK, "writes.log"), "a") as f:
            f.write(json.dumps({"pid": os.getpid(), "request": values["STAGING_TEST_ENTRY_REQUEST"]}) + "\n")
        if PHASE == "activation" and not blocked["done"]:
            blocked["done"] = True
            touch("ready")
            wait_release()
    real_upsert(values)


def sleep(s):
    if PHASE == "monitoring" and w.activated_at is not None and not blocked["done"]:
        blocked["done"] = True
        touch("ready")
        wait_release()
    real_sleep(s)


w.upsert_test_variables, w.sleep = upsert, sleep


def build(state, lock):
    touch(f"built.{os.getpid()}")
    return E.Deps(alpaca=w, db=w, railway=w, notifier=w, state=state, now=w.now, sleep=w.sleep, lock=lock)


from tests.orchestrator.volume_fixture import check_for_state_dir  # noqa: E402

code, status = run_locked(check_for_state_dir(STATE), manifest(), build)
print(json.dumps({"code": code, "status": status}))
sys.exit(code)
