"""Workstream A (Decisions AI/AK): L20 fallback safety and L21 coverage.

Each test is judged from the fake broker's calls, orders and fills.
"""
import json

import pytest

from bot.reliability import exit_manager as em
from bot.trading.alpaca_client import BrokerSnapshot
from tests.test_exit_manager import FakeAlpaca, keys, make, sells


class StaleHistoryAlpaca(FakeAlpaca):
    """history_stale: after the first cancel, the order-history read returns
    the pre-cancel snapshot for `stale_reads` reads (positions stay live)."""

    def __init__(self, stale_reads=0, **k):
        super().__init__(**k)
        self.stale_reads, self._pre = stale_reads, None

    def symbol_orders_snapshot(self, sym, after_iso=None):
        if self._pre is not None and self.stale_reads > 0:
            self.stale_reads -= 1
            return BrokerSnapshot(True, [dict(o) for o in self._pre], "")
        return super().symbol_orders_snapshot(sym, after_iso)

    def cancel_order_once(self, oid, what):
        if self._pre is None:
            self._pre = [dict(o) for o in sorted(self.orders, key=lambda o: -o["n"])]
        return super().cancel_order_once(oid, what)


def replaces(b):
    return [c for c in b.calls if c[0] == "replace"]


def into_fallback(t):
    t.b.replace_behaviour = ["reject", "reject"]
    t.m.request("AAPL", "time exit")
    t.c.t += 1
    t.m.step("AAPL")
    assert t.m.active()["AAPL"] == em.FALLBACK_CANCEL
    return t.m.exits["AAPL"].cancel_at


# 1. The T6 failure mode: stale history shows the TP still working after the cancel.
def test_stale_history_after_cancel_never_reprices_and_sells_once():
    t = make(StaleHistoryAlpaca(stale_reads=10))
    into_fallback(t)
    n_rep = len(replaces(t.b))
    for _ in range(4):
        t.c.t += 2
        t.m.step("AAPL")
    assert len(replaces(t.b)) == n_rep == 2               # nothing after entering the fallback
    assert len(sells(t.b)) == 1
    t.b.fill_x()
    t.b.stale_reads = 0
    t.c.t += 1
    t.m.step("AAPL")
    assert t.b.qty == 0 and "AAPL" not in t.m.exits and len(sells(t.b)) == 1


# 2. Delayed cancel confirmation: one cancel per leg, deadline never reset.
def test_delayed_cancel_confirmation_single_cancel_deadline_not_reset():
    t = make()
    t.b.cancel_behaviour = ["stuck", "stuck"]
    at = into_fallback(t)
    for _ in range(3):
        t.c.t += 4
        t.m.step("AAPL")
        assert t.m.exits["AAPL"].cancel_at == at
    assert sells(t.b) == []
    for o in t.b.orders:                       # Alpaca finishes the cancels
        if o["status"] == "pending_cancel":
            o["status"] = "canceled"
    t.b.held_for_orders = 0.0
    t.c.t += 2
    t.m.step("AAPL")
    cancels = [c for c in t.b.calls if c[0] == "cancel"]
    assert len(cancels) == 2 and len(sells(t.b)) == 1 and replaces(t.b) == replaces(t.b)[:2]


# 3. A leg fills while cancelling: closed from the fill, no sell.
def test_leg_fills_while_cancelling_closes_without_a_sell():
    t = make()
    t.b.cancel_behaviour = ["stuck", "stuck"]
    into_fallback(t)
    t.b._fill(t.b.tp, 99.8)                      # the pending-cancel leg fills first
    t.c.t += 2
    t.m.step("AAPL")
    assert "AAPL" not in t.m.exits and sells(t.b) == [] and t.closed


# 4. A replacement Alpaca accepted just before the cancel: adopted, never repriced, never sold.
def test_replacement_accepted_before_cancel_is_adopted_without_reprice_or_sell():
    t = make()
    into_fallback(t)
    tp_id = t.b.tp["id"]
    sr = t.b._add(side="sell", type="limit", status="new", qty=10.0, role="take_profit", group="g1",
                  limit=99.9, cid="sR-AAPL-abcdef123456-1", replaces=tp_id, oclass="bracket")
    t.b.get_override = {tp_id: {"id": tp_id, "status": "replaced", "replaced_by": sr["id"]}}
    t.c.t += 2
    t.m.step("AAPL")
    e = t.m.exits["AAPL"]
    assert e.state == em.EXIT_WORKING and e.no_reprice and e.last_cid == sr["client_order_id"]
    n_rep = len(replaces(t.b))
    t.c.t += em.PRICE_WAIT_S + 1
    t.m.step("AAPL")
    assert t.m.active()["AAPL"] == em.ESCALATED
    assert len(replaces(t.b)) == n_rep and sells(t.b) == []


# 5. Deadline expiry on unreadable confirmations: UNCERTAIN + alert, never a blind sell.
def test_unreadable_confirmation_expires_to_uncertain_never_sells():
    t = make()
    at = into_fallback(t)
    t.b.get_override = {o["id"]: "unreadable" for o in t.b.orders}
    for _ in range(6):
        t.c.t += 5
        t.m.step("AAPL")
    assert sells(t.b) == [] and "exit_uncertain:AAPL" in keys(t.a)
    assert t.m.exits["AAPL"].cancel_at == at


# 6. Contradictory: GET says cancelled but Alpaca still holds the shares.
def test_contradictory_cancelled_but_shares_held_waits_then_uncertain():
    t = make()
    t.b.cancel_behaviour = ["stuck", "stuck"]
    into_fallback(t)
    t.b.get_override = {o["id"]: {"id": o["id"], "status": "canceled"} for o in t.b.orders
                        if o["side"] == "sell"}
    for _ in range(6):
        t.c.t += 5
        t.m.step("AAPL")
    assert sells(t.b) == [] and "exit_uncertain:AAPL" in keys(t.a)


# 7. A leg confirmed still open is re-cancelled at most once.
def test_open_leg_is_recancelled_at_most_once():
    t = make()
    into_fallback(t)
    ids = [c[1] for c in t.b.calls if c[0] == "cancel"]
    t.b.get_override = {i: {"id": i, "status": "new"} for i in ids}
    for _ in range(8):
        t.c.t += 3
        t.m.step("AAPL")
    cancels = [c[1] for c in t.b.calls if c[0] == "cancel"]
    assert sorted(cancels) == sorted(ids * 2) and sells(t.b) == []


# 8. Restart mid-fallback: the deadline survives (not reset), nothing is repriced.
def test_restart_mid_fallback_keeps_the_deadline(tmp_path):
    store = em.ExitStore(str(tmp_path / "exits.json"))
    t = make()
    t.m.store = store
    t.b.cancel_behaviour = ["stuck", "stuck"]
    at = into_fallback(t)
    t.c.t += 5
    t.m.step("AAPL")
    m2 = em.ExitManager(t.b, t.a, "s", protection=t.prot, clock=t.c, market_open=lambda: True,
                        store=store)
    assert m2.exits["AAPL"].state == em.FALLBACK_CANCEL and m2.exits["AAPL"].cancel_at == at
    n_rep = len(replaces(t.b))
    t.c.t += 20                                     # past the ORIGINAL deadline
    m2.step("AAPL")
    assert m2.exits["AAPL"].state == em.UNCERTAIN and sells(t.b) == []
    assert len(replaces(t.b)) == n_rep


def test_stored_fallback_for_an_earlier_position_is_discarded(tmp_path):
    store = em.ExitStore(str(tmp_path / "exits.json"))
    store.save({"AAPL": {"state": em.FALLBACK_CANCEL, "reason": "old", "requested_at": 1.0,
                         "cancel_at": 1.0, "cancel_ids": ["gone"], "ref": "someotherposition"}})
    t = make()
    m2 = em.ExitManager(t.b, t.a, "s", protection=t.prot, clock=t.c, market_open=lambda: True,
                        store=store)
    m2.step("AAPL")
    assert m2.exits["AAPL"].state != em.UNCERTAIN and m2.exits["AAPL"].cancel_at is None


# 9. SELLING but history doesn't show our sell: look it up by client ID, never reprice.
def test_selling_with_stale_history_looks_up_the_sell_and_never_reprices():
    t = make(StaleHistoryAlpaca(stale_reads=0))
    into_fallback(t)
    t.c.t += 1
    t.m.step("AAPL")                                   # sell sent
    assert t.m.active()["AAPL"] == em.SELLING
    t.b.stale_reads = 5                                # history now hides the sell, shows old legs
    n_rep = len(replaces(t.b))
    t.c.t += 2
    t.m.step("AAPL")
    assert len(replaces(t.b)) == n_rep and len(sells(t.b)) == 1


# 10. L21: lost-reply sell still working is adopted, not resent; partial fill then completes.
def test_l21_lost_reply_sell_adopted_partially_filled_then_completes():
    t = make()
    t.b.submit_behaviour = ["unknown_exists"]
    into_fallback(t)
    t.c.t += 1
    t.m.step("AAPL")                                   # sell sent, reply lost
    t.c.t += 1
    t.m.step("AAPL")                                   # found by client ID -> adopted
    assert len(sells(t.b)) == 1
    x = next(o for o in t.b.orders if o["client_order_id"].startswith("sX-"))
    t.b._fill(x, 99.4, qty=4.0)
    t.c.t += em.SELL_WAIT_S + 5                        # partially filled: not cancelled
    t.m.step("AAPL")
    assert not [c for c in t.b.calls if c == ("cancel", x["id"])]
    t.b._fill(x, 99.4)
    t.c.t += 1
    t.m.step("AAPL")
    assert t.b.qty == 0 and len(sells(t.b)) == 1 and "AAPL" not in t.m.exits


def test_l21_lost_reply_sell_still_working_is_not_resent():
    t = make()
    t.b.submit_behaviour = ["unknown_exists"]
    into_fallback(t)
    for _ in range(4):
        t.c.t += 2
        t.m.step("AAPL")
    assert len(sells(t.b)) == 1 and t.m.active()["AAPL"] == em.SELLING


# 11. The T6 combination: replace_reject:2 + sell_drop_response:1 + stale history.
def test_t6_combination_no_replace_after_fallback_and_one_sell():
    t = make(StaleHistoryAlpaca(stale_reads=6))
    t.b.submit_behaviour = ["unknown_exists"]
    into_fallback(t)
    for _ in range(6):
        t.c.t += 2
        t.m.step("AAPL")
    assert len(replaces(t.b)) == 2 and len(sells(t.b)) == 1
    t.b.fill_x()
    t.b.stale_reads = 0
    t.c.t += 1
    t.m.step("AAPL")
    assert t.b.qty == 0 and "AAPL" not in t.m.exits


# 12. The staging fault itself: history_stale:N, observation path only, one use.
def test_history_stale_fault_freezes_history_after_cancel_then_is_spent():
    from bot.reliability.fault_injection import FaultInjector

    b = FakeAlpaca()
    inj = FaultInjector("history_stale:3,replace_reject:2", allow=True)
    inj.wrap(b)
    t = make(b)
    t.m.faults = inj
    t.m.request("AAPL", "time exit")
    t.c.t += 1
    t.m.step("AAPL")
    assert t.m.active()["AAPL"] == em.FALLBACK_CANCEL
    for _ in range(5):
        t.c.t += 2
        t.m.step("AAPL")
    assert [n for n, _ in inj.fired].count("history_stale") == 3 and inj.counts["history_stale"] == 0
    assert replaces(b) == [] and len(sells(b)) == 1          # both prices rejected by the injector; none after
    live = b.symbol_orders_snapshot("AAPL")                  # spent: live view again
    assert any(o["client_order_id"].startswith("sX-") for o in live.data)


def test_history_stale_refused_outside_staging():
    from bot.reliability.fault_injection import FaultInjector

    with pytest.raises(RuntimeError):
        FaultInjector("history_stale:2", env={"BOT_ENVIRONMENT": "production"})


def test_uncertain_cancel_releases_protection_ownership_quickly():
    t = make()
    t.b.cancel_behaviour = ["stuck", "stuck"]
    into_fallback(t)
    for _ in range(5):
        t.c.t += 5
        t.m.step("AAPL")
    assert t.m.active()["AAPL"] == em.UNCERTAIN and t.m.owns_recovery("AAPL")
    t.c.t += em.CANCEL_CONFIRM_S + 61
    assert not t.m.owns_recovery("AAPL")          # protection manager may re-assess


# ---- Decision AL §6: after the 80 s ownership release the exit manager still
# never sells blindly; no duplicate sell; never more than the position (no short).
def _sold_qty(b):
    return sum(float(o.get("qty") or 0) for o in b.orders if o["side"] == "sell" and o["type"] == "market")


@pytest.mark.parametrize("override", ["unreadable", "contradictory"])
def test_after_ownership_release_unknown_state_still_never_sells(override):
    t = make()
    t.b.cancel_behaviour = ["stuck", "stuck"]
    into_fallback(t)
    if override == "unreadable":
        t.b.get_override = {o["id"]: "unreadable" for o in t.b.orders}
    else:
        t.b.get_override = {o["id"]: {"id": o["id"], "status": "canceled"} for o in t.b.orders
                            if o["side"] == "sell"}            # GET says cancelled, shares still held
    for _ in range(40):                                        # well past the 80 s release
        t.c.t += 5
        t.m.step("AAPL")
    assert not t.m.owns_recovery("AAPL") and sells(t.b) == [] and _sold_qty(t.b) == 0


def test_after_release_delayed_cancel_then_exactly_one_sell_no_short():
    t = make()
    t.b.cancel_behaviour = ["stuck", "stuck"]
    into_fallback(t)
    for _ in range(25):
        t.c.t += 5
        t.m.step("AAPL")
    assert t.m.active()["AAPL"] == em.UNCERTAIN and not t.m.owns_recovery("AAPL")
    for o in t.b.orders:                                       # the cancels finally land
        if o["status"] == "pending_cancel":
            o["status"] = "canceled"
    t.b.held_for_orders = 0.0
    for _ in range(4):
        t.c.t += 2
        t.m.step("AAPL")
    assert len(sells(t.b)) == 1 and _sold_qty(t.b) <= 10


def test_after_release_existing_working_sell_is_never_duplicated():
    t = make()
    t.b.submit_behaviour = ["unknown_exists"]                  # our sell exists, reply lost
    into_fallback(t)
    for _ in range(30):
        t.c.t += 5
        t.m.step("AAPL")
    assert len(sells(t.b)) == 1 and _sold_qty(t.b) <= 10


def test_after_release_partial_execution_never_oversells():
    t = make()
    into_fallback(t)
    t.c.t += 1
    t.m.step("AAPL")                                           # sell sent
    x = next(o for o in t.b.orders if o["client_order_id"].startswith("sX-"))
    t.b._fill(x, 99.4, qty=6.0)
    for _ in range(30):
        t.c.t += 5
        t.m.step("AAPL")
    assert len(sells(t.b)) == 1 and _sold_qty(t.b) <= 10


# ---- Decision AM §1 ----
@pytest.mark.parametrize("st", ["done_for_day", "stopped"])
def test_am1_not_final_statuses_never_confirm_a_cancel(st):
    t = make()
    into_fallback(t)
    t.b.get_override = {o["id"]: {"id": o["id"], "status": st} for o in t.b.orders if o["side"] == "sell"}
    t.b.held_for_orders = 0.0
    for _ in range(8):
        t.c.t += 5
        t.m.step("AAPL")
    assert sells(t.b) == [] and t.m.active()["AAPL"] == em.UNCERTAIN


def test_am1_no_per_order_read_fails_closed():
    class NoGet(FakeAlpaca):
        order_snapshot = None
    t = make(NoGet())
    into_fallback(t)
    for o in t.b.orders:
        if o["status"] == "pending_cancel":
            o["status"] = "canceled"
    for _ in range(8):
        t.c.t += 5
        t.m.step("AAPL")
    assert sells(t.b) == [] and t.m.active()["AAPL"] == em.UNCERTAIN       # history alone never enough


class BrokenStore(em.ExitStore):
    def __init__(self, path):
        super().__init__(path)
        self.broken = False

    def save(self, recs):
        if self.broken:
            raise OSError("disk full")
        super().save(recs)


def test_am1_persistence_failure_blocks_submissions(tmp_path):
    t = make()
    t.m.store = BrokenStore(str(tmp_path / "x.json"))
    t.b.replace_behaviour = ["reject", "reject"]
    t.m.request("AAPL", "time exit")
    t.m.store.broken = True
    n0 = len(t.b.calls)
    for _ in range(6):
        t.c.t += 5
        t.m.step("AAPL")
    sent = [c for c in t.b.calls[n0:] if c[0] in ("replace", "cancel", "submit")]
    assert sent == [] and sells(t.b) == [] and "exit_state_store" in keys(t.a)
    t.m.store.broken = False                                                # store works again
    for _ in range(3):
        t.c.t += 2
        t.m.step("AAPL")
    assert [c for c in t.b.calls[n0:] if c[0] == "replace"]                # resumes only now


def _restart(t, store):
    return em.ExitManager(t.b, t.a, "s", protection=t.prot, clock=t.c, market_open=lambda: True, store=store)


def test_am1_restart_keeps_adopted_replacement_no_reprice(tmp_path):
    store = em.ExitStore(str(tmp_path / "x.json"))
    t = make()
    t.m.store = store
    into_fallback(t)
    tp_id = t.b.tp["id"]
    sr = t.b._add(side="sell", type="limit", status="new", qty=10.0, role="take_profit", group="g1",
                  limit=99.9, cid="sR-AAPL-abcdef123456-1", replaces=tp_id, oclass="bracket")
    t.b.get_override = {tp_id: {"id": tp_id, "status": "replaced", "replaced_by": sr["id"]}}
    t.c.t += 2
    t.m.step("AAPL")
    assert t.m.exits["AAPL"].no_reprice
    m2 = _restart(t, store)
    assert m2.exits["AAPL"].no_reprice and m2.exits["AAPL"].state == em.EXIT_WORKING
    n = len(replaces(t.b))
    t.c.t += em.PRICE_WAIT_S + 1
    m2.step("AAPL")
    assert m2.active()["AAPL"] == em.ESCALATED and len(replaces(t.b)) == n and sells(t.b) == []


def test_am1_restart_never_extends_hold_off_or_ownership(tmp_path):
    store = em.ExitStore(str(tmp_path / "x.json"))
    t = make()
    t.m.store = store
    t.b.cancel_behaviour = ["stuck", "stuck"]
    into_fallback(t)
    pos, orders = {"qty": 10.0}, t.b.symbol_orders_snapshot("AAPL").data
    assert t.m.holds_protection("AAPL", pos, orders)
    t.c.t += em.CANCEL_CONFIRM_S + 61                     # window over
    m2 = _restart(t, store)                               # restart AFTER the window
    assert not m2.holds_protection("AAPL", pos, orders) and not m2.owns_recovery("AAPL")


def test_am1_restart_keeps_uncertain_cancel_and_recancel_record(tmp_path):
    store = em.ExitStore(str(tmp_path / "x.json"))
    t = make()
    t.m.store = store
    into_fallback(t)
    ids = [c[1] for c in t.b.calls if c[0] == "cancel"]
    t.b.get_override = {i: {"id": i, "status": "new"} for i in ids}
    for _ in range(3):
        t.c.t += 3
        t.m.step("AAPL")                                  # re-cancelled once
    m2 = _restart(t, store)
    assert sorted(m2.exits["AAPL"].cancel_reissued) == sorted(ids)
    for _ in range(10):
        t.c.t += 3
        m2.step("AAPL")
    cancels = [c[1] for c in t.b.calls if c[0] == "cancel"]
    assert sorted(cancels) == sorted(ids * 2)             # still at most once each, across the restart
    assert m2.active()["AAPL"] == em.UNCERTAIN and sells(t.b) == []


def test_am1_restart_keeps_restore_protection_state(tmp_path):
    store = em.ExitStore(str(tmp_path / "x.json"))
    t = make()
    t.m.store = store
    t.b.submit_behaviour = ["reject"]
    into_fallback(t)
    t.c.t += 1
    t.m.step("AAPL")                                      # sell rejected -> RESTORE_PROTECTION
    assert t.m.active()["AAPL"] == em.RESTORE_PROTECTION
    m2 = _restart(t, store)
    e = m2.exits["AAPL"]
    assert e.state == em.RESTORE_PROTECTION and e.failed_exits == t.m.exits["AAPL"].failed_exits


# ---- Decision AN §3: unreadable exit-state file fails closed until broker reconciliation ----
def _unreadable_restart(t, tmp_path):
    p = tmp_path / "x.json"
    p.write_text("{garbage")
    store = em.ExitStore(str(p))
    t.b.open_orders_snapshot = lambda: __import__("bot.trading.alpaca_client", fromlist=["x"]).BrokerSnapshot(True, [o for o in t.b.orders
                                                               if o["status"] in em.WORKING_STATUSES], "")
    m2 = _restart(t, store)
    return m2, p


def test_an3_unreadable_store_blocks_exit_orders_while_our_exit_order_is_working(tmp_path):
    t = make()
    t.m.request("AAPL", "time exit")
    t.c.t += 1
    t.m.step("AAPL")                                      # our sR replacement is now working
    assert any(o["client_order_id"].startswith("sR-") for o in t.b.orders)
    m2, p = _unreadable_restart(t, tmp_path)
    assert list(tmp_path.glob("x.json.unreadable-*"))    # preserved for review
    n = len(t.b.calls)
    m2.request("AAPL", "time exit")
    for _ in range(5):
        t.c.t += 30
        m2.step("AAPL")
    assert [c for c in t.b.calls[n:] if c[0] in ("replace", "cancel", "submit")] == []
    assert "exit_state_store" in keys(t.a)


def test_an3_unreadable_store_resumes_after_clean_broker_reconciliation(tmp_path):
    t = make()
    m2, p = _unreadable_restart(t, tmp_path)              # only the original bracket legs are working
    m2.request("AAPL", "time exit")
    t.c.t += 1
    m2.step("AAPL")
    assert not m2._needs_reconcile and replaces(t.b)       # reconciled, store rewritten, exit proceeds


# ---- Decision AO §1: recovery requirement survives repeated restarts ----
def test_ao1_two_restarts_before_reconciliation_stay_fail_closed(tmp_path):
    t = make()
    t.m.request("AAPL", "time exit")
    t.c.t += 1
    t.m.step("AAPL")                                      # our sR working -> reconciliation must wait
    m2, p = _unreadable_restart(t, tmp_path)              # restart 1: unreadable -> marker written
    assert p.exists() and em.RECOVERY_KEY in json.loads(p.read_text())
    m2.request("AAPL", "time exit")
    t.c.t += 5
    m2.step("AAPL")                                       # still blocked; persisting keeps the marker
    assert em.RECOVERY_KEY in json.loads(p.read_text())
    m3 = _restart(t, em.ExitStore(str(p)))                # restart 2 BEFORE reconciliation
    assert m3._needs_reconcile and not m3._persist_ok
    n = len(t.b.calls)
    m3.request("AAPL", "time exit")
    for _ in range(4):
        t.c.t += 30
        m3.step("AAPL")
    assert [c for c in t.b.calls[n:] if c[0] in ("replace", "cancel", "submit")] == []
    m4 = _restart(t, em.ExitStore(str(p)))                # restart 3 - still marked
    assert m4._needs_reconcile
    for o in t.b.orders:                                  # our exit order ends -> clean reconciliation
        if o["client_order_id"].startswith("sR-"):
            o["status"] = "canceled"
    m4.request("AAPL", "time exit")
    t.c.t += 1
    m4.step("AAPL")
    assert not m4._needs_reconcile and em.RECOVERY_KEY not in json.loads(p.read_text())
