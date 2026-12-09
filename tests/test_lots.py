"""Workstream B2-B4: lots, cumulative exit allocation, confirmed-only closure
(worked examples E1-E4 of the amended design, plus Decision AK §11 cases)."""
from decimal import Decimal as D

from bot.trading import lots as L
from bot.trading.order_resolver import from_order


def order(oid, side="sell", status="filled", qty="100", fq="100", px="50", typ="limit", role=None,
          sym="AAA", at="2026-12-01T15:00:00Z", cid=""):
    return from_order({"id": oid, "client_order_id": cid, "symbol": sym, "side": side, "type": typ,
                       "group_role": role, "status": status, "qty": qty, "filled_qty": fq,
                       "filled_avg_price": px if fq not in ("0", 0) else None, "filled_at": at}, "s")


def lot(oid="B1", qty="100", px="50.0123", at="2026-12-01T14:30:00Z", terminal=True, sym="AAA"):
    return L.Lot(oid, sym, D(qty), D(px), at, terminal)


def apply(existing, res):
    keyed = {a.key: a for a in existing}
    for c in res.changes:
        keyed[c.key] = c
    return list(keyed.values())


def test_e1_partial_tp_then_stop():
    lt, allocs = lot(), []
    allocs = apply(allocs, L.allocate_exit([lt], allocs, order("T1", qty="100", fq="40", px="52.10",
                                                             status="canceled", role="take_profit", at="2026-12-01T15:00:00Z")))
    assert L.closure(lt, allocs) is None                               # 40 of 100
    allocs = apply(allocs, L.allocate_exit([lt], allocs, order("S1", qty="60", fq="60", px="48.95",
                                                             typ="stop", role="stop_loss", at="2026-12-01T16:00:00Z")))
    ct = L.closure(lt, allocs)
    assert ct.exit_price == D("50.21") and ct.pnl == D("19.770") and ct.qty == D(100)
    assert ct.exit_reason == "auto_exit (take_profit(40)+stop_loss(60))" and ct.exit_order_ids == ["S1", "T1"]


def test_e2_cancelled_partial_entry_lot_is_executed_qty():
    f = order("B2", side="buy", typ="market", status="canceled", qty="100", fq="70", px="20")
    lt = L.lot_from_entry(f)
    assert lt.qty == D(70) and lt.entry_terminal
    allocs = apply([], L.allocate_exit([lt], [], order("X", qty="70", fq="70", px="21", typ="market")))
    assert L.closure(lt, allocs).qty == D(70)


def test_e3_replaced_tp_without_fills_never_allocates():
    lt = lot("B3")
    allocs = apply([], L.allocate_exit([lt], [], order("T3", status="replaced", fq="0")))
    assert allocs == []
    allocs = apply(allocs, L.allocate_exit([lt], allocs, order("R1", status="canceled", fq="30", px="47.43",
                                                             cid="sR-AAA-x-1")))
    allocs = apply(allocs, L.allocate_exit([lt], allocs, order("X1", qty="70", fq="70", px="47.38",
                                                             typ="market", cid="sX-AAA-x-1")))
    ct = L.closure(lt, allocs)
    assert ct.exit_price == D("47.395") and ct.exit_reason == "exit_manager"


def test_e4_two_lots_one_sell_fifo_without_duplication():
    a = lot("A", qty="20", px="90", at="2026-11-01T00:00:00Z")
    b = lot("B", qty="10", px="95", at="2026-11-05T00:00:00Z")
    res = L.allocate_exit([b, a], [], order("X", qty="25", fq="25", px="101", typ="market"))
    allocs = apply([], res)
    got = {x.entry_order_id: x.qty for x in allocs}
    assert got == {"A": D(20), "B": D(5)} and res.unallocated == 0
    assert L.closure(a, allocs) is not None and L.closure(b, allocs) is None
    assert sum(x.qty for x in allocs) == D(25)                        # = broker executions


def test_progressive_partials_30_70_100_and_avg_price_progression():
    lt, allocs = lot(), []
    for fq, px, st in (("30", "50.10", "partially_filled"), ("70", "50.05", "partially_filled"),
                       ("100", "50.02", "filled")):
        allocs = apply(allocs, L.allocate_exit([lt], allocs, order("X", fq=fq, px=px, status=st,
                                                                   typ="market")))
        assert [(x.qty, x.avg_price) for x in allocs] == [(D(fq), D(px))]
    assert allocs[0].finalised and L.closure(lt, allocs).exit_price == D("50.02")


def test_stale_cumulative_observation_never_reduces():
    lt = lot()
    allocs = apply([], L.allocate_exit([lt], [], order("X", fq="70", px="50.05", status="partially_filled")))
    res = L.allocate_exit([lt], allocs, order("X", fq="30", px="50.10", status="partially_filled"))
    assert res.stale and res.changes == []


def test_finalised_allocation_is_immutable():
    lt = lot()
    allocs = apply([], L.allocate_exit([lt], [], order("X", fq="100", px="50")))
    res = L.allocate_exit([lt], allocs, order("X", fq="100", px="51"))
    assert res.stale and res.changes == []


def test_excess_execution_is_reported_not_forced():
    lt = lot(qty="10")
    res = L.allocate_exit([lt], [], order("X", qty="12", fq="12", px="50", typ="market"))
    assert res.unallocated == D(2) and [x.qty for x in res.changes] == [D(10)] and res.problem


def test_working_partial_entry_prevents_closure():
    f = order("B9", side="buy", typ="market", status="partially_filled", qty="100", fq="60", px="20")
    lt = L.lot_from_entry(f)
    allocs = apply([], L.allocate_exit([lt], [], order("X", qty="60", fq="60", px="21", typ="market")))
    assert not lt.entry_terminal and L.closure(lt, allocs) is None


def test_unfilled_or_unknown_exit_allocates_nothing():
    lt = lot()
    assert L.allocate_exit([lt], [], order("X", status="new", fq="0")).changes == []
    assert L.allocate_exit([lt], [], order("X", status="weird")).changes == []


def test_unresolved_lot_takes_nothing_and_never_closes():
    lt = L.Lot("adopt:AAA:o1", "AAA", None, None, adopted=True)
    res = L.allocate_exit([lt], [], order("X", fq="5", px="50", typ="market"))
    assert res.unallocated == D(5) and res.changes == [] and L.closure(lt, []) is None


def test_adopted_identity_is_deterministic_across_restarts():
    hist = [{"id": "o2", "side": "buy", "filled_qty": "1", "filled_at": "2026-12-04T15:30:20Z"},
            {"id": "o1", "side": "buy", "filled_qty": "2", "filled_at": "2026-12-01T15:30:20Z"},
            {"id": "o0", "side": "buy", "filled_qty": "0", "created_at": "2026-11-01"}]
    assert L.adopted_lot_id("VZ", hist) == L.adopted_lot_id("VZ", list(reversed(hist))) == "adopt:VZ:o1"
    assert L.adopted_lot_id("VZ", []) is None


def test_t5_vz_exact_values():
    """E5 core: entry 1 @ 49.16, sR fills 1 @ 48.53 -> -0.63 exactly (not -0.6299999999999955)."""
    lt = L.lot_from_entry(order("44684d13", side="buy", typ="market", qty="1", fq="1", px="49.16", sym="VZ"))
    allocs = apply([], L.allocate_exit([lt], [], order("25e24e3d", qty="1", fq="1", px="48.53", sym="VZ",
                                                       cid="sR-VZ-44684d130312-1")))
    ct = L.closure(lt, allocs)
    assert (ct.exit_price, ct.pnl) == (D("48.53"), D("-0.63")) and str(ct.pnl) == "-0.63"


def test_exit_reason_keeps_consumer_semantics():
    lt = lot()
    st = apply([], L.allocate_exit([lt], [], order("S", typ="stop", role="stop_loss", px="45")))
    assert L.closure(lt, st).exit_reason == "auto_exit (stop_loss)"        # pattern discovery: auto_exit
    bs = apply([], L.allocate_exit([lt], [], order("X", typ="market", px="51")))
    assert L.closure(lt, bs, "sentiment -6").exit_reason == "sentiment -6"  # bot's decided reason


# ---- Decision AL §4: allocation verification (order-level VWAP convention) ----
def _proceeds(allocs, exit_id):
    return sum(a.qty * a.avg_price for a in allocs if a.exit_order_id == exit_id)


def test_al4_partial_execution_across_two_lots_with_vwap_progression_conserves_qty_and_proceeds():
    a = lot("A", qty="60", px="10", at="2026-11-01T00:00:00Z")
    b = lot("B", qty="40", px="11", at="2026-11-02T00:00:00Z")
    allocs = apply([], L.allocate_exit([a, b], [], order("X", qty="100", fq="30", px="10.00",
                                                         status="partially_filled", typ="market")))
    assert [(x.entry_order_id, x.qty, x.avg_price) for x in allocs] == [("A", D(30), D("10.00"))]
    # executions continue at different prices: cumulative 100 @ VWAP 10.30
    allocs = apply(allocs, L.allocate_exit([a, b], allocs, order("X", qty="100", fq="100", px="10.30",
                                                                 typ="market")))
    got = sorted((x.entry_order_id, x.qty, x.avg_price, x.finalised) for x in allocs)
    assert got == [("A", D(60), D("10.30"), True), ("B", D(40), D("10.30"), True)]   # A re-priced, not stale
    assert sum(x.qty for x in allocs) == D(100)                                      # qty conserved
    assert _proceeds(allocs, "X") == D(100) * D("10.30")                             # proceeds conserved
    ca, cb = L.closure(a, allocs), L.closure(b, allocs)
    assert ca.pnl + cb.pnl == D(100) * D("10.30") - (D(60) * D(10) + D(40) * D(11))  # total P/L exact


def test_al4_no_closure_while_the_average_can_still_move():
    a = lot("A", qty="30", px="10")
    allocs = apply([], L.allocate_exit([a], [], order("X", qty="100", fq="30", px="10.0",
                                                      status="partially_filled", typ="market")))
    assert sum(x.qty for x in allocs) == a.qty and L.closure(a, allocs) is None      # qty complete, not final


def test_al4_finalised_order_is_immutable_even_if_a_later_read_differs():
    a, b = lot("A", qty="60", px="10"), lot("B", qty="40", px="11", at="2026-12-01T14:45:00Z")
    allocs = apply([], L.allocate_exit([a, b], [], order("X", qty="100", fq="100", px="10.30", typ="market")))
    res = L.allocate_exit([a, b], allocs, order("X", qty="100", fq="100", px="10.99", typ="market"))
    assert res.stale and res.changes == [] and _proceeds(allocs, "X") == D("1030.00")


def test_al4_two_exit_orders_two_lots_conservation_without_double_counting():
    a = lot("A", qty="50", px="20", at="2026-11-01T00:00:00Z")
    b = lot("B", qty="50", px="21", at="2026-11-02T00:00:00Z")
    allocs = apply([], L.allocate_exit([a, b], [], order("X1", qty="70", fq="70", px="22.10", typ="market")))
    allocs = apply(allocs, L.allocate_exit([a, b], allocs, order("X2", qty="30", fq="30", px="19.90",
                                                                 typ="market")))
    per = {(x.entry_order_id, x.exit_order_id): x.qty for x in allocs}
    assert per == {("A", "X1"): D(50), ("B", "X1"): D(20), ("B", "X2"): D(30)}
    assert _proceeds(allocs, "X1") == D(70) * D("22.10") and _proceeds(allocs, "X2") == D(30) * D("19.90")
    total_pnl = L.closure(a, allocs).pnl + L.closure(b, allocs).pnl
    assert total_pnl == (D(70) * D("22.10") + D(30) * D("19.90")) - (D(50) * D(20) + D(50) * D(21))
    # re-observing either order changes nothing (no double counting)
    for oid, fq, px in (("X1", "70", "22.10"), ("X2", "30", "19.90")):
        assert L.allocate_exit([a, b], allocs, order(oid, qty=fq, fq=fq, px=px, typ="market")).changes == []


# ---- Decision AM §2: chronological eligibility (reproduced defect) ----
def test_am2_sell_at_1500_is_never_allocated_to_a_buy_at_1600():
    b = lot("B16", qty="10", px="50", at="2026-12-01T16:00:00Z")
    res = L.allocate_exit([b], [], order("S15", qty="10", fq="10", px="51", typ="market",
                                         at="2026-12-01T15:00:00Z"))
    assert res.changes == [] and res.unallocated == D(10) and "OUTSTANDING" in res.problem


def test_am2_order_ids_do_not_decide_chronology():
    early = lot("zzz-late-id", qty="5", px="10", at="2026-12-01T14:00:00Z")
    late = lot("aaa-early-id", qty="5", px="12", at="2026-12-01T15:00:00Z")
    allocs = apply([], L.allocate_exit([late, early], [], order("X", qty="5", fq="5", px="13", typ="market",
                                                                at="2026-12-01T16:00:00Z")))
    assert [x.entry_order_id for x in allocs] == ["zzz-late-id"]        # earliest EXECUTION first


def test_am2_repeated_round_trips_each_sell_closes_its_own_preceding_buy():
    b1 = lot("B1", qty="10", px="50", at="2026-12-01T14:30:00Z")
    b2 = lot("B2", qty="10", px="60", at="2026-12-03T14:30:00Z")
    allocs = apply([], L.allocate_exit([b1, b2], [], order("S1", qty="10", fq="10", px="55", typ="market",
                                                           at="2026-12-02T15:00:00Z")))
    allocs = apply(allocs, L.allocate_exit([b1, b2], allocs, order("S2", qty="10", fq="10", px="58",
                                                                   typ="market", at="2026-12-04T15:00:00Z")))
    got = {(x.entry_order_id, x.exit_order_id) for x in allocs}
    assert got == {("B1", "S1"), ("B2", "S2")}
    assert L.closure(b1, allocs).pnl == D(50) and L.closure(b2, allocs).pnl == D(-20)


def test_am2_delayed_discovery_of_an_earlier_sell_stays_outstanding_not_forced():
    b1 = lot("B1", qty="10", px="50", at="2026-12-01T14:30:00Z")
    b2 = lot("B2", qty="10", px="60", at="2026-12-03T14:30:00Z")
    # the LATER sell is discovered first and (validly) takes B1 ...
    allocs = apply([], L.allocate_exit([b1, b2], [], order("S2", qty="10", fq="10", px="58", typ="market",
                                                           at="2026-12-04T15:00:00Z")))
    # ... then the earlier sell (2 Dec) appears: only B1 existed then and it is full -> outstanding
    res = L.allocate_exit([b1, b2], allocs, order("S1", qty="10", fq="10", px="55", typ="market",
                                                  at="2026-12-02T15:00:00Z"))
    assert res.changes == [] and res.unallocated == D(10)
    assert sum(x.qty for x in allocs) == D(10)                          # nothing double counted


def test_am2_out_of_order_exits_processed_chronologically_conserve_qty_and_proceeds():
    lots_ = [lot("B1", qty="10", px="50", at="2026-12-01T14:30:00Z"),
             lot("B2", qty="10", px="52", at="2026-12-01T15:30:00Z")]
    exits = [order("S2", qty="10", fq="10", px="53", typ="market", at="2026-12-01T17:00:00Z"),
             order("S1", qty="10", fq="10", px="51", typ="market", at="2026-12-01T16:00:00Z")]
    allocs = []
    for x in sorted(exits, key=lambda f: L.when(f.filled_at)):          # the writer sorts by execution time
        allocs = apply(allocs, L.allocate_exit(lots_, allocs, x))
    assert {(a.entry_order_id, a.exit_order_id) for a in allocs} == {("B1", "S1"), ("B2", "S2")}
    assert sum(a.qty * a.avg_price for a in allocs) == D(10) * D(51) + D(10) * D(53)


def test_am2_missing_timestamps_are_ineligible():
    b = lot("B", qty="1", px="10", at=None)
    assert L.allocate_exit([b], [], order("S", qty="1", fq="1", px="11", typ="market")).unallocated == D(1)


def test_am2_partial_entry_terminal_after_allocations_finalised():
    working = L.lot_from_entry(order("E", side="buy", typ="market", status="partially_filled", qty="100",
                                     fq="60", px="20", at="2026-12-01T14:30:00Z"))
    allocs = apply([], L.allocate_exit([working], [], order("X", qty="60", fq="60", px="21", typ="market",
                                                            at="2026-12-01T15:00:00Z")))
    assert allocs[0].finalised and L.closure(working, allocs) is None   # entry still working
    done = L.lot_from_entry(order("E", side="buy", typ="market", status="canceled", qty="100", fq="60",
                                  px="20", at="2026-12-01T14:30:00Z"))
    assert L.closure(done, allocs).pnl == D(60)                          # closes once the entry is terminal


# ---- Decision AN §1 (reproduced): outstanding must not be cleared by a repeat observation ----
def test_an1_outstanding_survives_repeat_observation_of_a_finalised_exit():
    one = lot("B", qty="1", px="10", at="2026-12-01T14:00:00Z")
    sell2 = order("S", qty="2", fq="2", px="11", typ="market", at="2026-12-01T15:00:00Z")
    r1 = L.allocate_exit([one], [], sell2)
    assert r1.unallocated == D(1) and [c.qty for c in r1.changes] == [D(1)]
    allocs = apply([], r1)
    r2 = L.allocate_exit([one], allocs, sell2)                 # repeat / restart / replay
    assert r2.stale and r2.unallocated == D(1) and "OUTSTANDING" in r2.problem
