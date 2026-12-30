"""Phase 3A: direct evidence for the two L21 Gap C points, plus the exact-live-
spec T6 invariant test. TEST-ONLY: nothing under bot/ is changed.

A. Real ProtectionManager placement during a partial adoption, wired to the
   real ExitManager exactly as main.py wires them (hold_off / exit_owns).
B. Real ledger path for the partial-adoption fills: SentimentStrategy._record_managed_exit
   -> LedgerWriter.on_exit -> order resolver -> lots.allocate_exit -> keyed ops
   -> ledger_b._allocate_in_txn, against a throwaway local Postgres.
T6. sell_lost re-entry with the exact live STAGING_FAULTS value.

Fakes are used only at external boundaries: the Alpaca broker (FakeAlpaca /
SharedBroker / an Alpaca-shaped order store), the clock and the alert sink.
No production method under test is replaced or patched.
"""
import uuid
from decimal import Decimal as D
from types import SimpleNamespace

import psycopg2
import pytest

from bot.persistence.db import Recorder
from bot.reliability import exit_manager as em
from bot.reliability import protection as pm_mod
from bot.reliability.fault_injection import FaultInjector
from bot.reliability.protection import ProtectionManager
from bot.trading.alpaca_client import BrokerSnapshot
from bot.trading.ledger_writer import LedgerWriter
from bot.trading.strategy import SentimentStrategy
from tests.pg_fixture import pg_url  # noqa: F401 - fixture
from tests.test_exit_manager import Alerts, Clock, make, sells
from tests.test_exit_manager_l20 import replaces
from tests.test_failure_injection import SharedBroker
from tests.test_l21_coverage import LookupAlpaca, cancels, invariants, x_orders
from tests.test_ledger_b_pg import db, new_schema
from tests.test_protection import RISK


# ---- A. real protection placement during a partial adoption ------------------------------
def _real_pair():
    b, c, al = SharedBroker(), Clock(), Alerts()
    pm = ProtectionManager(b, RISK, "s", al, clock=c)
    xm = em.ExitManager(b, al, "s", protection=pm, clock=c, market_open=lambda: True)
    pm.hold_off = xm.holds_protection          # as main.py (the direct-sell hold is not involved here)
    pm.exit_owns = xm.owns_recovery
    return b, c, al, pm, xm


def _ocos(b):
    return [x for x in b.calls if x[0] == "oco"]


def _working_stop_qty(b, sym="AAPL"):
    return sum(o["qty"] - o.get("filled_qty", 0.0) for o in b.orders
               if o["side"] == "sell" and o["type"] == "stop" and o["status"] in ("new", "held", "accepted"))


def _adopt_and_fill_4(b, c, xm):
    b.replace_behaviour = ["reject", "reject"]
    xm.request("AAPL", "TEST exit")
    c.t += 1
    xm.step("AAPL")
    assert xm.active()["AAPL"] == em.FALLBACK_CANCEL
    b.submit_behaviour = ["unknown_exists"]       # sX reaches the broker, reply lost
    c.t += 1
    xm.step("AAPL")
    assert xm.active()["AAPL"] == em.UNCERTAIN
    c.t += 1
    xm.step("AAPL")                               # found by client id -> adopted
    assert xm.active()["AAPL"] == em.SELLING
    x = x_orders(b)[0]
    b._fill(x, 99.4, qty=4.0)
    return x


def test_l21c_real_protection_places_exactly_the_uncovered_remainder_once():
    b, c, al, pm, xm = _real_pair()
    x = _adopt_and_fill_4(b, c, xm)
    assert b.qty == 6.0

    # While the adopted sX still works for the remaining 6, the real sweep places nothing
    # (no duplicate of the adopted order, no over-protection).
    for _ in range(3):
        c.t += 10
        pm.sweep()
        invariants(b)
    assert _ocos(b) == []

    # The DAY sell's remainder is cancelled at the broker (filled 4): 6 shares are uncovered.
    x["status"] = "canceled"
    b.held_for_orders = 0.0
    for _ in range(12):
        c.t += 10
        xm.step("AAPL")
        pm.sweep()
        invariants(b)
        if _ocos(b):
            break
    ocos = _ocos(b)
    assert len(ocos) == 1, ocos                                   # placed once by the REAL manager
    assert ocos[0][2] == 6.0                                      # exactly the uncovered remainder
    assert ocos[0][1].startswith("sP-AAPL-")
    assert _working_stop_qty(b) == 6.0 == b.qty                   # neither under nor over protected
    pos = b.positions_snapshot().data
    assert pm_mod.classify(pos, b.symbol_orders_snapshot("AAPL").data)["AAPL"] == (pm_mod.PROTECTED, 6.0)
    assert len(sells(b)) == 1 and len(x_orders(b)) == 1           # the adopted sX is never re-sent

    # Further sweeps do not add a second protective order.
    for _ in range(6):
        c.t += 10
        pm.sweep()
        invariants(b)
    assert len(_ocos(b)) == 1 and _working_stop_qty(b) == 6.0


# ---- B. real ledger allocation for the partial-adoption fills ----------------------------
BOUNDARY_T = 1_796_000_000.0
ENTRY_AT = "2026-12-04T15:30:20Z"


class OrderStore:
    """Alpaca-shaped order records (strings, as GET /v2/orders returns them)."""
    env_tag = "s"

    def __init__(self):
        self.orders = {}

    def put(self, oid, **f):
        self.orders.setdefault(oid, {"id": oid, "symbol": "AAPL", "legs": [], "group_role": None})
        self.orders[oid].update(f)

    def order_snapshot(self, oid):
        if oid not in self.orders:
            return BrokerSnapshot(False, None, "unreadable")
        return BrokerSnapshot(True, dict(self.orders[oid]), "")

    def symbol_orders_snapshot(self, sym, after_iso=None):
        rows = [dict(o, filled_qty=float(o["filled_qty"]), qty=float(o["qty"])) for o in self.orders.values()
                if o["symbol"] == sym and (after_iso is None or o["created_at"] >= after_iso)]
        return BrokerSnapshot(True, rows, "")


@pytest.fixture
def ledger_env(pg_url, tmp_path):
    url = db(pg_url, "l21c_" + uuid.uuid4().hex[:8])
    with psycopg2.connect(url) as cn, cn.cursor() as cur:
        cur.execute(new_schema())
    store = OrderStore()
    w = LedgerWriter(store, Recorder(url), "s", str(tmp_path / "ledger.json"), clock=lambda: BOUNDARY_T)
    return store, w, url


def _ledger_rows(url):
    with psycopg2.connect(url) as cn, cn.cursor() as cur:
        cur.execute("SELECT entry_order_id, exit_order_id, qty, avg_price, finalised FROM lot_exit_allocations "
                    "ORDER BY entry_order_id, exit_order_id")
        allocs = cur.fetchall()
        cur.execute("SELECT action, order_id, qty, price, ledger_key FROM trades ORDER BY id")
        trades = cur.fetchall()
        cur.execute("SELECT entry_order_id, qty, entry_price, exit_price, pnl, exit_order_ids FROM closed_trades")
        closed = cur.fetchall()
        cur.execute("SELECT count(*) FROM ledger_outstanding WHERE resolved_at IS NULL")
        outstanding = cur.fetchone()[0]
    return allocs, trades, closed, outstanding


def _record_managed_exit(w, symbol, reason, fill):
    """Call the REAL SentimentStrategy._record_managed_exit (the production on_closed callback).
    Only its non-ledger housekeeping collaborators are inert stand-ins."""
    host = SimpleNamespace(broker=SimpleNamespace(env_tag="s"), ledger=w,
                           state=SimpleNamespace(pop_open=lambda s: None),
                           _after_exit_housekeeping=lambda s, r: None)
    SentimentStrategy._record_managed_exit(host, symbol, reason, fill)


def test_l21c_real_ledger_partial_adoption_fills_allocate_once_cumulative_vwap(ledger_env):
    store, w, url = ledger_env
    # 1. The exit-manager scenario: adopted lost-reply sX, filled 4 @ 99.4 then 6 @ 99.6.
    t = make(LookupAlpaca())
    t.b.submit_behaviour = ["unknown_exists"]
    t.b.replace_behaviour = ["reject", "reject"]
    t.m.request("AAPL", "TEST exit")
    for _ in range(3):
        t.c.t += 1
        t.m.step("AAPL")
    assert t.m.active()["AAPL"] == em.SELLING
    x = x_orders(t.b)[0]
    t.b._fill(x, 99.4, qty=4.0)
    t.c.t += 1
    t.m.step("AAPL")

    # Mirror the broker's records in Alpaca's own shape (strings).
    entry_id = "abcdef1234567890"
    store.put(entry_id, client_order_id="sTEST-AAPL-t99", side="buy", type="market", status="filled",
              qty="10", filled_qty="10", filled_avg_price="100.00", created_at=ENTRY_AT, filled_at=ENTRY_AT)
    store.put(x["id"], client_order_id=x["client_order_id"], side="sell", type="market",
              status="partially_filled", qty="10", filled_qty="4", filled_avg_price="99.4",
              created_at="2026-12-04T16:30:20Z", filled_at="2026-12-04T16:30:21Z")

    # 2. An earlier writer sees the PARTIAL state (e.g. a restart or competing sync).
    w.on_exit("AAPL", [x["id"]], hint="TEST exit", entry_path="exit_manager")
    allocs, trades, closed, _ = _ledger_rows(url)
    assert [(a[0], a[1], a[2], a[3], a[4]) for a in allocs] == [(entry_id, x["id"], D(4), D("99.4"), False)]
    assert closed == []                                           # not closed while 6 are unsold

    # 3. The remainder fills; the exit manager closes and calls the real on_closed callback.
    t.b._fill(x, 99.6)
    t.c.t += 1
    t.m.step("AAPL")
    assert t.b.qty == 0 and len(t.closed) == 1
    sym, reason, fill = t.closed[0]
    assert fill["id"] == x["id"] and fill["filled_qty"] == 10.0
    store.put(x["id"], status="filled", filled_qty="10", filled_avg_price="99.52",
              filled_at="2026-12-04T16:30:40Z")                    # broker VWAP of 4@99.4 + 6@99.6
    _record_managed_exit(w, sym, reason, fill)

    # 4. Replays and competing writers must be no-ops.
    w.on_exit("AAPL", [x["id"]], hint="TEST exit", entry_path="exit_manager")
    w.broker_side_exit("AAPL")
    w.sync()
    _record_managed_exit(w, sym, reason, fill)

    allocs, trades, closed, outstanding = _ledger_rows(url)
    assert allocs == [(entry_id, x["id"], D(10), D("99.52"), True)]        # ONE row, cumulative, VWAP
    sells_ = [r for r in trades if r[0] == "sell"]
    assert len(sells_) == 1 and sells_[0][1] == x["id"] and D(sells_[0][2]) == D(10)
    assert D(sells_[0][3]) == D("99.52") and sells_[0][4] == f"sell:{x['id']}"
    assert len(closed) == 1
    eid, qty, entry_px, exit_px, pnl, exit_ids = closed[0]
    assert (eid, qty, entry_px, exit_px, pnl, exit_ids) == (entry_id, D(10), D("100.00"), D("99.52"),
                                                            D("-4.80"), [x["id"]])
    assert outstanding == 0


# ---- T6: exact live fault spec ------------------------------------------------------------
def test_t6_exact_live_spec_replace_reject_2_sell_lost_1_invariants():
    t = make(LookupAlpaca())
    f = FaultInjector("replace_reject:2,sell_lost:1", allow=True)    # the exact STAGING_FAULTS value
    f.wrap(t.b)                                                       # as main.py wires it
    t.m.faults = f
    n_cancel_before = len(cancels(t.b))
    t.m.request("AAPL", "TEST exit")
    t.c.t += 1
    t.m.step("AAPL")
    assert t.m.active()["AAPL"] == em.FALLBACK_CANCEL
    fired = [x[0] for x in f.fired]
    assert fired.count("replace_reject") == 2                       # exactly twice
    assert replaces(t.b) == []                                       # no replace reached the broker
    first_fb_cancels = cancels(t.b)[n_cancel_before:]
    assert len(first_fb_cancels) == 2                                # the two bracket legs, once each
    assert len({c[1] for c in first_fb_cancels}) == 2
    cancel_at, n_cancel = t.m.exits["AAPL"].cancel_at, len(cancels(t.b))

    for _ in range(30):
        t.c.t += 2
        t.m.step("AAPL")
        invariants(t.b)
        e = t.m.exits.get("AAPL")
        if e is not None and e.state in (em.FALLBACK_CANCEL, em.UNCERTAIN, em.SELLING):
            assert e.cancel_at == cancel_at                          # never reset across the re-entry

    fired = [x[0] for x in f.fired]
    assert fired.count("replace_reject") == 2 and fired.count("sell_lost") == 1
    assert len(cancels(t.b)) == n_cancel                             # no later cancel reached the broker
    assert replaces(t.b) == []
    trans = [(p["from"], p["to"]) for k, p in t.journal if k == "exit_transition"]
    path = [to for _, to in trans]
    assert path == [em.EXIT_REQUESTED, em.REPRICING, em.REPRICING, em.FALLBACK_CANCEL, em.SELLING,
                    em.UNCERTAIN, em.FALLBACK_CANCEL, em.SELLING], path
    first_fb = path.index(em.FALLBACK_CANCEL)
    assert em.REPRICING not in path[first_fb:]
    xs = x_orders(t.b)
    assert len(xs) == 1 and xs[0]["client_order_id"].endswith("-1")  # exactly one sX at the broker
    assert len(sells(t.b)) == 1                                       # the lost attempt never arrived
    sell_cids = [o["client_order_id"] for o in t.b.orders if o["side"] == "sell"]   # (the fixture's buy is "sP-entry")
    assert not [c for c in sell_cids if c.startswith(("sR-", "sP-"))]   # no sR, no sP
    t.b.fill_x(99.5)
    t.c.t += 1
    t.m.step("AAPL")
    assert t.b.qty == 0 and "AAPL" not in t.m.exits
    assert len(t.b.sells_filled) == 1 and sum(q for _, q, _ in t.b.sells_filled) == 10.0   # no duplicate sell
