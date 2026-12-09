"""Decision AL §3: exact broker Decimal for buys - confirmation, delayed and
partial fills, journal and PostgreSQL round trip; requested price kept apart."""
import uuid
from decimal import Decimal as D

import psycopg2
import pytest

from bot.persistence.db import Recorder
from bot.trading.fills import fill_from_order
from bot.trading.ledger_writer import LedgerWriter
from tests.pg_fixture import pg_url  # noqa: F401
from tests.test_ledger_b_pg import db, new_schema
from tests.test_ledger_writer_pg import BOUNDARY_T, Broker

ROW = dict(symbol="VZ", stop_price=44.24, take_profit=58.99, reason="TEST entry t09", rationale="r",
           dry_run=False, order_id="44684d13", sector="TEST", entry_path="TEST", requested_price=49.1)


def order(status, fq, px, qty="100"):
    return {"id": "44684d13", "status": status, "qty": qty, "filled_qty": fq, "filled_avg_price": px}


@pytest.fixture
def env(pg_url, tmp_path):
    url = db(pg_url, "bp_" + uuid.uuid4().hex[:8])
    with psycopg2.connect(url) as c, c.cursor() as cur:
        cur.execute(new_schema())
    r = Recorder(url)
    w = LedgerWriter(Broker(), r, "s", str(tmp_path / "l.json"), clock=lambda: BOUNDARY_T)
    return r, w, url


def buy_row(url):
    with psycopg2.connect(url) as c, c.cursor() as cur:
        cur.execute("SELECT price, qty, notional, requested_price, fill_confirmed, status, ledger_key "
                    "FROM trades WHERE action='buy'")
        return cur.fetchall()


def test_fill_from_order_keeps_the_brokers_exact_strings():
    f = fill_from_order(order("filled", "100", "49.1612345678"), 49.1, 100)
    assert f.price_exact == D("49.1612345678") and f.qty_exact == D(100)
    assert f.notional_exact == D("4916.12345678")
    p = fill_from_order(order("partially_filled", "30", "49.2"), 49.1, 100)
    assert not p.confirmed and p.price_exact is None


def test_confirmed_buy_is_stored_exactly_and_requested_price_kept_apart(env):
    r, w, url = env
    w.buy_recorded(ROW, fill_from_order(order("filled", "100", "49.1612345678"), 49.1, 100))
    assert buy_row(url) == [(D("49.1612345678"), D(100), D("4916.12345678"), D("49.1"), True, "filled",
                             "buy:44684d13")]


def test_delayed_and_partial_buy_provisional_null_then_exact(env):
    r, w, url = env
    w.buy_recorded(ROW, fill_from_order(order("partially_filled", "30", "49.20"), 49.1, 100))
    assert buy_row(url)[0][:5] == (None, D(100), None, D("49.1"), False)       # no decision price as fill
    final = fill_from_order(order("canceled", "70", "49.1785714286"), 49.1, 100)   # cancelled partial
    w.buy_confirmed("44684d13", final)
    w.buy_confirmed("44684d13", fill_from_order(order("filled", "100", "1"), 49.1, 100))  # never downgrade/rewrite
    assert buy_row(url)[0][:5] == (D("49.1785714286"), D(70), D("3442.500000002"), D("49.1"), True)


def test_buy_survives_a_db_outage_exactly(env):
    r, w, url = env
    good = r.database_url
    r.database_url = "postgresql://nobody@127.0.0.1:1/none"
    import uuid as u
    entries = []
    r.journal = type("J", (), {"append": lambda self, k, p: entries.append(
        {"id": str(u.uuid4()), "ts": "2026-12-04T15:30:20Z", "kind": k, "payload": p})})()
    w.buy_recorded(ROW, fill_from_order(order("filled", "1", "49.16"), 49.1, 1))
    assert [e["kind"] for e in entries] == ["ledger_op"]
    assert entries[0]["payload"]["ops"][0]["row"]["price"] == "49.16"         # string in the journal
    r.database_url = good
    r.replay_journal(entries)
    assert buy_row(url)[0][:2] == (D("49.16"), D(1))
