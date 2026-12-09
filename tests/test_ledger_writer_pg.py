"""Workstream B writers end to end: the resolver + lots + keyed ops against a
throwaway Postgres, through the three exit paths (L24 bot sell, exit
manager, L23 broker bracket fill), delayed fills, a DB outage and competing
writers. Never a real database or broker."""
import uuid
from decimal import Decimal as D

import psycopg2
import pytest

from bot.persistence.db import Recorder
from bot.trading.alpaca_client import BrokerSnapshot
from bot.trading.ledger_writer import LedgerWriter
from tests.pg_fixture import pg_url  # noqa: F401 - fixture
from tests.test_ledger_b_pg import db, new_schema

BOUNDARY_T = 1_796_000_000.0          # 2026-11-30T...Z


class Broker:
    """Raw order dicts (strings, as Alpaca returns them) for GET-by-id; float
    views for the history list, like AlpacaBroker.symbol_orders_snapshot."""
    env_tag = "s"

    def __init__(self):
        self.orders, self.read_ok = {}, True

    def add(self, oid, side, status, qty, fq, px, created, typ="market", role=None, cid="", legs=None,
            filled_at=None):
        self.orders[oid] = {"id": oid, "client_order_id": cid, "symbol": "VZ", "side": side, "type": typ,
                            "group_role": role, "status": status, "qty": qty, "filled_qty": fq,
                            "filled_avg_price": px, "created_at": created, "filled_at": filled_at or created,
                            "legs": legs or []}

    def order_snapshot(self, oid):
        if not self.read_ok or oid not in self.orders:
            return BrokerSnapshot(False, None, "unreadable")
        return BrokerSnapshot(True, dict(self.orders[oid]), "")

    def symbol_orders_snapshot(self, sym, after_iso=None):
        if not self.read_ok:
            return BrokerSnapshot(False, None, "timeout")
        rows = [dict(o, filled_qty=float(o["filled_qty"]), qty=float(o["qty"])) for o in self.orders.values()
                if o["symbol"] == sym and (after_iso is None or o["created_at"] >= after_iso)]
        return BrokerSnapshot(True, rows, "")


@pytest.fixture
def env(pg_url, tmp_path):
    url = db(pg_url, "lw_" + uuid.uuid4().hex[:8])
    with psycopg2.connect(url) as c, c.cursor() as cur:
        cur.execute(new_schema())
    b, r = Broker(), Recorder(url)
    w = LedgerWriter(b, r, "s", str(tmp_path / "ledger.json"), clock=lambda: BOUNDARY_T)
    return b, r, w, url, tmp_path


def rows(url):
    with psycopg2.connect(url) as c, c.cursor() as cur:
        cur.execute("SELECT order_id, price, fill_confirmed, requested_price FROM trades WHERE action='sell' "
                    "ORDER BY id")
        t = cur.fetchall()
        cur.execute("SELECT entry_order_id, qty, entry_price, exit_price, pnl, exit_reason, exit_order_ids "
                    "FROM closed_trades ORDER BY id")
        return t, cur.fetchall()


AFTER = "2026-12-04T15:30:20Z"


def test_l24_bot_sell_already_filled_records_the_broker_fill(env):
    b, r, w, url, _ = env
    b.add("E1", "buy", "filled", "1", "1", "49.16", AFTER)
    b.add("S1", "sell", "filled", "1", "1", "48.53", "2026-12-04T16:30:21Z")
    w.sell_submitted("VZ", "S1", 1, None, "sentiment -6", "sentiment_momentum")
    t, c = rows(url)
    assert t == [("S1", D("48.53"), True, None)]
    assert c == [("E1", D(1), D("49.16"), D("48.53"), D("-0.63"), "sentiment -6", ["S1"])]


def test_l24_delayed_fill_provisional_then_confirmed_by_sync(env):
    b, r, w, url, _ = env
    b.add("E1", "buy", "filled", "1", "1", "49.16", AFTER)
    b.add("S1", "sell", "new", "1", "0", None, "2026-12-04T16:30:21Z")
    w.sell_submitted("VZ", "S1", 1, D("48.60"), "time exit", "sentiment_momentum")
    t, c = rows(url)
    assert t == [("S1", None, False, D("48.60"))] and c == []          # not a trade yet, no guessed price
    b.orders["S1"].update(status="filled", filled_qty="1", filled_avg_price="48.41")
    w.sync()
    t, c = rows(url)
    assert t == [("S1", D("48.41"), True, D("48.60"))] and c[0][3] == D("48.41")
    w.sync()
    assert rows(url) == (t, c)                                          # idempotent


def test_l23_broker_bracket_stop_fill_names_the_executed_leg(env):
    b, r, w, url, _ = env
    b.add("E1", "buy", "filled", "1", "1", "49.16", AFTER)
    b.add("SL", "sell", "filled", "1", "1", "44.20", "2026-12-04T15:30:21Z", typ="stop", role="stop_loss")
    b.add("TP", "sell", "canceled", "1", "0", None, "2026-12-04T15:30:21Z", typ="limit", role="take_profit")
    w.broker_side_exit("VZ")
    t, c = rows(url)
    assert c == [("E1", D(1), D("49.16"), D("44.20"), D("-4.96"), "auto_exit (stop_loss)", ["SL"])]


def test_t5_outage_lot_resolves_to_its_real_entry_not_adopted(env):
    """The T5 finding: the bot's own entry must stay the lot after the state
    was lost; entry_time comes from the entry fill, not the adoption time."""
    b, r, w, url, _ = env
    b.add("44684d13", "buy", "filled", "1", "1", "49.16", AFTER, cid="sTEST-VZ-t09",
          filled_at="2026-12-04T15:30:20.329Z")
    b.add("25e24e3d", "sell", "filled", "1", "1", "48.53", "2026-12-04T16:30:20Z", typ="limit",
          cid="sR-VZ-44684d130312-1", filled_at="2026-12-04T16:30:21.360Z")
    w.on_exit("VZ", ["25e24e3d"], hint="TEST exit t09", entry_path="exit_manager")
    w.broker_side_exit("VZ")                                          # the competing detect_exits writer
    t, c = rows(url)
    assert t == [("25e24e3d", D("48.53"), True, None)]
    assert c == [("44684d13", D(1), D("49.16"), D("48.53"), D("-0.63"), "TEST exit t09", ["25e24e3d"])]
    with psycopg2.connect(url) as cn, cn.cursor() as cur:
        cur.execute("SELECT entry_time FROM closed_trades")
        from datetime import timezone
        got = cur.fetchone()[0].astimezone(timezone.utc).isoformat()
        assert got.startswith("2026-12-04T15:30:20.329")


def test_db_outage_defers_durably_then_completes_once(env):
    b, r, w, url, tmp = env
    b.add("E1", "buy", "filled", "1", "1", "49.16", AFTER)
    b.add("S1", "sell", "filled", "1", "1", "48.53", "2026-12-04T16:30:21Z")
    good = r.database_url
    r.database_url = "postgresql://nobody@127.0.0.1:1/none"
    assert w.on_exit("VZ", ["S1"], hint="x")["status"] == "deferred"
    w2 = LedgerWriter(b, r, "s", str(tmp / "ledger.json"), clock=lambda: BOUNDARY_T + 999)   # restart
    assert "S1" in w2.state["pending"] and w2.boundary == w.boundary                       # durable
    r.database_url = good
    w2.sync()
    w2.sync()
    t, c = rows(url)
    assert len(t) == 1 and len(c) == 1 and c[0][3] == D("48.53") and w2.state["pending"] == {}


def test_buys_before_the_boundary_are_not_lots_and_nothing_is_invented(env):
    b, r, w, url, _ = env
    b.add("OLD", "buy", "filled", "1", "1", "40.00", "2026-11-01T15:00:00Z")    # pre-boundary position
    b.add("S1", "sell", "filled", "1", "1", "48.53", "2026-12-04T16:30:21Z")
    res = w.on_exit("VZ", ["S1"], hint="x")
    t, c = rows(url)
    assert c == [] and t == [("S1", D("48.53"), True, None)] and res["outstanding"] == {"S1": "1"}
    assert w.state["pending"]["S1"]["outstanding"] == "1"            # kept, explicitly outstanding
    assert w.entry_blocker()[0] is True                                # flagged, not forced


def test_partial_exits_then_completion_close_once_with_vwap(env):
    b, r, w, url, _ = env
    b.add("E1", "buy", "filled", "100", "100", "50.0123", AFTER)
    b.add("T1", "sell", "canceled", "100", "40", "52.10", "2026-12-05T15:00:00Z", typ="limit",
          role="take_profit")
    b.add("S1", "sell", "partially_filled", "60", "30", "48.97", "2026-12-05T16:00:00Z", typ="stop",
          role="stop_loss")
    w.broker_side_exit("VZ")
    assert rows(url)[1] == []                                           # 70 of 100, S1 still working
    b.orders["S1"].update(status="filled", filled_qty="60", filled_avg_price="48.95")
    w.sync()
    c = rows(url)[1]
    assert len(c) == 1 and c[0][3] == D("50.21") and c[0][4] == D("19.770")
    assert c[0][5] == "auto_exit (take_profit(40)+stop_loss(60))"
