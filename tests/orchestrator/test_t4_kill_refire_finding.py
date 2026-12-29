"""FINDING (Phase 2, 30 Dec): kill_at is one-shot per PROCESS, not per test.

On staging, Railway restarts the killed bot with the SAME variables, so a new
FaultInjector is built from the same STAGING_FAULTS=kill_at:REPRICING and the
restored exit's next REPRICING transition kills the process again - a restart
loop until Railway's ON_FAILURE limit (10). This test documents the current
behaviour of the unchanged candidate (d3befa1) with a fake kill; it is
evidence for the T4 design decision, not a bot change.
"""
import pytest

from bot.reliability import exit_manager as em
from bot.reliability.fault_injection import FaultInjector
from tests.test_exit_manager import make


class Killed(Exception):
    pass


def _kill(code):
    raise Killed(code)


def test_kill_at_repricing_refires_after_a_restart_with_the_same_faults(tmp_path):
    store = em.ExitStore(str(tmp_path / "x.json"))
    t = make()
    t.m.store = store
    f1 = FaultInjector("kill_at:REPRICING", allow=True, kill=_kill)
    t.m.faults = f1
    with pytest.raises(Killed):
        t.m.request("AAPL", "TEST exit")                 # EXIT_REQUESTED -> REPRICING -> kill
    assert [c for c in t.b.calls if c[0] == "replace"] == []   # killed before the replace was sent

    # "Railway restart": same store, same broker, a NEW injector from the same variable.
    m2 = em.ExitManager(t.b, t.a, "s", protection=t.prot, clock=t.c, market_open=lambda: True, store=store)
    assert m2.exits["AAPL"].state == em.REPRICING
    m2.faults = FaultInjector("kill_at:REPRICING", allow=True, kill=_kill)
    t.c.t += em.PRICE_WAIT_S + 1
    with pytest.raises(Killed):
        m2.step("AAPL")                                   # re-prices -> REPRICING again -> killed again
    # The original stop is still in place throughout (the kill precedes any replace).
    assert len(t.b.working_stop()) == 1
