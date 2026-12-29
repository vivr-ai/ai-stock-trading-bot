"""L21 automated coverage (design: claude/pre-t2-review-and-l21-test-design-2026-12-23.md §4,
plus the T6 re-entry assertions from §5). TEST-ONLY: no bot code is changed.

Gap A - failing client-ID lookup at exit-manager level.
Gap B - restart while a sell outcome is UNCERTAIN.
Gap C - protection for the remainder after a partial adoption.
T6    - sell_lost -> not found -> second FALLBACK_CANCEL: no replace, no
        re-cancel, cancel_at unchanged, exactly one sell over many cycles.

Every assertion is judged from the fake broker's calls, orders and fills
(or the exit manager's own persisted state), never from log lines.
"""
from bot.reliability import exit_manager as em
from bot.reliability import protection as pm
from bot.trading.alpaca_client import BrokerSnapshot
from tests.test_exit_manager import FakeAlpaca, keys, make, sells
from tests.test_exit_manager_l20 import into_fallback, replaces


class LookupAlpaca(FakeAlpaca):
    """order_by_client_id can be made to fail: lookup_behaviour queue of
    "ok" | "fail" (a failed lookup is an unreadable answer, NOT a not-found)."""

    def __init__(self, **k):
        super().__init__(**k)
        self.lookup_behaviour = []
        self.lookups = []

    def order_by_client_id(self, cid):
        self.lookups.append(cid)
        b = self.lookup_behaviour.pop(0) if self.lookup_behaviour else "ok"
        if b == "fail":
            return BrokerSnapshot(False, None, "timeout")
        return super().order_by_client_id(cid)


def invariants(b):
    """No short, never sold more than held, at most one working sell."""
    sold = sum(q for _, q, _ in b.sells_filled)
    assert b.qty >= -1e-9, "short position"
    assert sold <= 10.0 + 1e-9, "sold more than held"
    working_sells = [o for o in b.orders if o["side"] == "sell" and o["type"] == "market"
                     and o["status"] in ("new", "partially_filled")]
    assert len(working_sells) <= 1, "more than one working sell"


def cancels(b, after=0):
    return [c for c in b.calls[after:] if c[0] == "cancel"]


def x_orders(b):
    return [o for o in b.orders if o["client_order_id"].startswith("sX-")]


def _restart(t, store):
    return em.ExitManager(t.b, t.a, "s", protection=t.prot, clock=t.c, market_open=lambda: True,
                          store=store, journal=lambda k, p: t.journal.append((k, p)),
                          on_closed=lambda s, r, f: t.closed.append((s, r, f)))


def _to_uncertain_sell(t, submit):
    t.b.submit_behaviour = [submit]
    into_fallback(t)
    t.c.t += 1
    t.m.step("AAPL")                                   # sell attempted, outcome lost
    assert t.m.active()["AAPL"] == em.UNCERTAIN
    assert t.m.exits["AAPL"].uncertain["kind"] == "X"


# ---- Gap A ---------------------------------------------------------------------------
def test_l21_lookup_failure_never_sells_and_stays_uncertain():
    for submit in ("unknown_exists", "unknown_missing"):
        t = make(LookupAlpaca())
        t.b.lookup_behaviour = ["fail", "fail", "fail"]
        _to_uncertain_sell(t, submit)
        n_calls = len(t.b.calls)
        for _ in range(3):
            t.c.t += 5
            t.m.step("AAPL")
            assert t.m.active()["AAPL"] == em.UNCERTAIN
            invariants(t.b)
        assert len(sells(t.b)) == 1                        # the original attempt only
        assert [c for c in t.b.calls[n_calls:] if c[0] in ("replace", "cancel", "submit")] == []


def test_l21_lookup_failure_alerts_critical_after_two_checks():
    t = make(LookupAlpaca())
    t.b.lookup_behaviour = ["fail", "fail", "fail"]
    _to_uncertain_sell(t, "unknown_exists")
    t.c.t += 5
    t.m.step("AAPL")                                       # sweep 1
    assert "exit_uncertain:AAPL" not in keys(t.a)
    t.c.t += 5
    t.m.step("AAPL")                                       # sweep 2
    hits = [(k, s, txt) for k, s, txt in t.a.raised if k == "exit_uncertain:AAPL"]
    assert hits and hits[-1][1] == "critical" and "outcome still unknown after 2 checks" in hits[-1][2]
    assert len(sells(t.b)) == 1


def test_l21_lookup_recovers_after_failures_and_adopts_once():
    t = make(LookupAlpaca())
    t.b.lookup_behaviour = ["fail", "fail", "ok"]
    _to_uncertain_sell(t, "unknown_exists")
    for _ in range(3):
        t.c.t += 5
        t.m.step("AAPL")
        invariants(t.b)
    assert t.m.active()["AAPL"] == em.SELLING              # adopted
    assert "exit_uncertain:AAPL" in t.a.resolved
    assert len(sells(t.b)) == 1
    t.b.fill_x(99.5)
    t.c.t += 1
    t.m.step("AAPL")
    assert t.b.qty == 0 and "AAPL" not in t.m.exits and len(sells(t.b)) == 1


def test_l21_lookup_recovers_not_found_sells_once_more_with_the_same_id():
    t = make(LookupAlpaca())
    t.b.lookup_behaviour = ["fail", "fail", "ok"]
    _to_uncertain_sell(t, "unknown_missing")
    for _ in range(6):
        t.c.t += 5
        t.m.step("AAPL")
        invariants(t.b)
    subs = sells(t.b)
    assert len(subs) == 2 and subs[0][1] == subs[1][1]      # same client id, never a new number
    assert len(x_orders(t.b)) == 1                          # only one ever reached the broker
    t.b.fill_x(99.5)
    t.c.t += 1
    t.m.step("AAPL")
    assert t.b.qty == 0 and "AAPL" not in t.m.exits


# ---- Gap B ---------------------------------------------------------------------------
def test_l21_restart_while_sell_uncertain_found_working_adopts(tmp_path):
    store = em.ExitStore(str(tmp_path / "x.json"))
    t = make(LookupAlpaca())
    t.m.store = store
    _to_uncertain_sell(t, "unknown_exists")
    cid = t.m.exits["AAPL"].uncertain["cid"]
    m2 = _restart(t, store)
    e = m2.exits["AAPL"]
    assert e.state == em.UNCERTAIN and e.uncertain["cid"] == cid
    t.c.t += 2
    m2.step("AAPL")
    assert cid in t.b.lookups and m2.active()["AAPL"] == em.SELLING
    assert len(sells(t.b)) == 1
    invariants(t.b)
    t.b.fill_x(99.5)
    t.c.t += 1
    m2.step("AAPL")
    trans = [p["to"] for k, p in t.journal if k == "exit_transition"]
    assert t.b.qty == 0 and "AAPL" not in m2.exits and trans[-2:] == [em.CLOSED, em.RECONCILED]
    assert len(sells(t.b)) == 1


def test_l21_restart_while_sell_uncertain_found_filled_closes_once(tmp_path):
    store = em.ExitStore(str(tmp_path / "x.json"))
    t = make(LookupAlpaca())
    t.m.store = store
    _to_uncertain_sell(t, "unknown_exists")
    t.b.fill_x(99.5)                                        # filled at the broker before the restart
    m2 = _restart(t, store)
    n = len(t.b.calls)
    t.c.t += 2
    m2.step("AAPL")
    assert t.b.qty == 0 and "AAPL" not in m2.exits
    assert [c for c in t.b.calls[n:] if c[0] == "submit"] == [] and len(sells(t.b)) == 1


def test_l21_restart_while_sell_uncertain_not_found_sells_once(tmp_path):
    store = em.ExitStore(str(tmp_path / "x.json"))
    t = make(LookupAlpaca())
    t.m.store = store
    _to_uncertain_sell(t, "unknown_missing")
    cid = t.m.exits["AAPL"].uncertain["cid"]
    m2 = _restart(t, store)
    for _ in range(4):
        t.c.t += 2
        m2.step("AAPL")
        invariants(t.b)
    subs = sells(t.b)
    assert len(subs) == 2 and subs[1][1] == cid and len(x_orders(t.b)) == 1
    trans = [p["to"] for k, p in t.journal if k == "exit_transition"]
    assert em.FALLBACK_CANCEL in trans[trans.index(em.UNCERTAIN):]
    t.b.fill_x(99.5)
    t.c.t += 1
    m2.step("AAPL")
    assert t.b.qty == 0 and "AAPL" not in m2.exits


def test_l21_restart_while_sell_uncertain_store_unreadable_fails_closed(tmp_path):
    t = make(LookupAlpaca())
    _to_uncertain_sell(t, "unknown_exists")                # our sX is working at the broker
    p = tmp_path / "x.json"
    p.write_text("{garbage")
    t.b.open_orders_snapshot = lambda: BrokerSnapshot(
        True, [o for o in t.b.orders if o["status"] in em.WORKING_STATUSES], "")
    m2 = _restart(t, em.ExitStore(str(p)))
    n = len(t.b.calls)
    m2.request("AAPL", "time exit")
    for _ in range(5):
        t.c.t += 30
        m2.step("AAPL")
    assert [c for c in t.b.calls[n:] if c[0] in ("replace", "cancel", "submit")] == []
    assert m2._needs_reconcile
    assert "exit_state_store" in keys(t.a)


# ---- Gap C ---------------------------------------------------------------------------
def _partial_adoption(t):
    """Adopt a lost-reply sX, fill 4/10, then the remainder of the DAY sell is
    cancelled at the broker (filled 4)."""
    _to_uncertain_sell(t, "unknown_exists")
    t.c.t += 1
    t.m.step("AAPL")                                        # found by client id -> adopted
    assert t.m.active()["AAPL"] == em.SELLING
    x = x_orders(t.b)[0]
    t.b._fill(x, 99.4, qty=4.0)
    return x


def test_l21_partial_adoption_remainder_protected_no_over_or_under():
    t = make(LookupAlpaca())
    x = _partial_adoption(t)
    x["status"] = "canceled"                                # remaining 6 cancelled, filled 4
    t.b.held_for_orders = 0.0
    for _ in range(3):
        t.c.t += 2
        t.m.step("AAPL")
        invariants(t.b)
    assert t.m.active()["AAPL"] == em.RESTORE_PROTECTION and t.prot.sweeps >= 1
    assert t.b.qty == 6.0
    # No second sell may be sent before working protection is seen again.
    assert len(sells(t.b)) == 1
    # What the protection manager would see: exactly 6 shares uncovered (neither 10 nor 0).
    pos = t.b.positions_snapshot().data
    orders = t.b.symbol_orders_snapshot("AAPL").data
    state, covered = pm.classify(pos, orders)["AAPL"]
    assert state == pm.UNPROTECTED and covered == 0.0
    assert pos["AAPL"]["qty"] - covered == 6.0
    # The exit manager does not hold protection off for the uncovered remainder.
    assert not t.m.holds_protection("AAPL", pos["AAPL"], orders)
    # Protection restored for exactly 6 (an sP OCO, as the protection manager places it).
    t.b._add(side="sell", type="limit", status="new", qty=6.0, role="take_profit", group="gP",
             limit=130.0, cid="sP-AAPL-abcdef123456-1", oclass="oco")
    t.b._add(side="sell", type="stop", status="new", qty=6.0, role="stop_loss", group="gP",
             stop=90.0, oclass="oco")
    orders = t.b.symbol_orders_snapshot("AAPL").data
    assert pm.classify(t.b.positions_snapshot().data, orders)["AAPL"] == (pm.PROTECTED, 6.0)
    # The exit retry then sells the remaining 6 (via the sP take-profit) -> flat, 10 sold in total.
    for _ in range(3):
        t.c.t += 2
        t.m.step("AAPL")
        invariants(t.b)
    t.b.fill_live_tp(99.3)
    t.c.t += 2
    t.m.step("AAPL")
    assert t.b.qty == 0 and sum(q for _, q, _ in t.b.sells_filled) == 10.0
    assert len(sells(t.b)) == 1                             # still only the original sX submission


def test_l21_partial_adoption_working_remainder_holds_protection_off_quantity_based():
    t = make(LookupAlpaca())
    _partial_adoption(t)                                    # 4 filled, 6 still working
    pos = t.b.positions_snapshot().data["AAPL"]
    orders = t.b.symbol_orders_snapshot("AAPL").data
    assert pos["qty"] == 6.0
    assert t.m.holds_protection("AAPL", pos, orders)        # working sell covers the remaining 6
    # If the working remainder drops below the position qty, protection is NOT held off.
    x = x_orders(t.b)[0]
    x["qty"] = 9.0                                          # unfilled now 5 < position 6
    orders = t.b.symbol_orders_snapshot("AAPL").data
    assert not t.m.holds_protection("AAPL", pos, orders)


def test_l21_partial_adoption_final_reconciliation():
    t = make(LookupAlpaca())
    x = _partial_adoption(t)
    t.c.t += em.SELL_WAIT_S + 5                             # partially filled: never cancelled
    t.m.step("AAPL")
    assert not [c for c in t.b.calls if c == ("cancel", x["id"])]
    t.b._fill(x, 99.6)                                      # remaining 6 at a second price
    t.c.t += 1
    t.m.step("AAPL")
    assert t.b.qty == 0 and "AAPL" not in t.m.exits
    assert [(q, p) for _, q, p in t.b.sells_filled] == [(4.0, 99.4), (6.0, 99.6)]
    assert len(t.closed) == 1                               # exactly one ledger close callback
    sym, reason, fill = t.closed[0]
    assert fill["client_order_id"] == x["client_order_id"] and fill["filled_qty"] == 10.0
    assert len(sells(t.b)) == 1 and len(x_orders(t.b)) == 1  # one sell, one allocation source


# ---- T6 re-entry (23 Dec §5 gaps a-d) -------------------------------------------------
def test_sell_lost_not_found_reentry_keeps_deadline_no_replace_no_recancel_one_sell():
    from bot.reliability.fault_injection import FaultInjector

    t = make(LookupAlpaca())
    f = FaultInjector("sell_lost:1", allow=True)
    f.wrap(t.b)                                             # as the staging bot wires it
    t.m.faults = f
    t.b.replace_behaviour = ["reject", "reject"]
    t.m.request("AAPL", "TEST exit")
    t.c.t += 1
    t.m.step("AAPL")
    assert t.m.active()["AAPL"] == em.FALLBACK_CANCEL
    cancel_at = t.m.exits["AAPL"].cancel_at
    n_rep, n_cancel = len(replaces(t.b)), len(cancels(t.b))
    assert n_rep == 2 and n_cancel >= 1
    trace = []
    for _ in range(30):                                     # many cycles after the not-found
        t.c.t += 2
        t.m.step("AAPL")
        invariants(t.b)
        e = t.m.exits.get("AAPL")
        if e is not None:
            trace.append(e.state)
            if e.state in (em.FALLBACK_CANCEL, em.UNCERTAIN, em.SELLING):
                assert e.cancel_at == cancel_at             # (c) never reset across the re-entry
    trans = [(p["from"], p["to"]) for k, p in t.journal if k == "exit_transition"]
    assert (em.UNCERTAIN, em.FALLBACK_CANCEL) in trans      # the second FALLBACK_CANCEL happened
    first_fb = next(i for i, (_, to) in enumerate(trans) if to == em.FALLBACK_CANCEL)
    assert all(to != em.REPRICING for _, to in trans[first_fb:])
    assert len(replaces(t.b)) == n_rep                       # (a) zero replace calls after the first fallback
    assert len(cancels(t.b)) == n_cancel                     # (b) no cancel re-sent
    assert len(x_orders(t.b)) == 1                           # (d) exactly one sell reached the broker
    assert [x for x in f.fired if x[0] == "sell_lost"]       # the fault really fired
    subs = sells(t.b)
    assert len(subs) == 1                                    # the lost attempt never reached the fake broker
    t.b.fill_x(99.5)
    t.c.t += 1
    t.m.step("AAPL")
    assert t.b.qty == 0 and "AAPL" not in t.m.exits
