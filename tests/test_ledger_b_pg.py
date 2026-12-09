"""Workstream B: migration, idempotency, no-downgrade and Decimal round trip
against a throwaway Postgres (never a real database). Decision AK §10/§11."""
import subprocess
from decimal import Decimal as D

import psycopg2
import pytest

from bot.persistence import ledger_b as LB
from bot.trading import lots as L
from tests.pg_fixture import ROOT, pg_url  # noqa: F401 - fixture


def db(url, name):
    c = psycopg2.connect(url)
    c.autocommit = True
    with c.cursor() as cur:
        cur.execute(f"DROP DATABASE IF EXISTS {name}")
        cur.execute(f"CREATE DATABASE {name}")
    c.close()
    return url.rsplit("/", 1)[0] + f"/{name}"


def new_schema():
    return open(f"{ROOT}/db/schema.sql").read()


def legacy_schema():
    return subprocess.run(["git", "-C", ROOT, "show", "763df3e:db/schema.sql"], check=True,
                          capture_output=True, text=True).stdout


LEGACY_TRADE = ("INSERT INTO trades (action, symbol, qty, price, notional, order_id, status, dry_run) "
                "VALUES ('buy','VZ',1,49.16,49.16,'44684d13','filled',false)")
LEGACY_CLOSED = ("INSERT INTO closed_trades (symbol, qty, entry_price, exit_price, pnl, pnl_pct, exit_reason) "
                 "VALUES ('VZ',1,49.16,48.45,-0.71,-1.44,'auto_exit (stop_loss) (reconstructed)')")


def fingerprint(cur):
    out = {}
    for t, k in (("trades", "id"), ("closed_trades", "id")):
        cur.execute(f"SELECT count(*), md5(coalesce(string_agg(x::text, '|' ORDER BY x.{k}), '')) FROM {t} x")
        out[t] = cur.fetchone()
    return out


def test_migration_preserves_legacy_rows_and_is_idempotent(pg_url):
    url = db(pg_url, "mig1")
    with psycopg2.connect(url) as c, c.cursor() as cur:
        cur.execute(legacy_schema())
        cur.execute(LEGACY_TRADE); cur.execute(LEGACY_TRADE); cur.execute(LEGACY_CLOSED)
        cur.execute("SELECT md5(string_agg(x::text,'|' ORDER BY id)) FROM "
                    "(SELECT id, action, symbol, qty, price, order_id FROM trades) x")
        before_t = cur.fetchone()
        cur.execute("SELECT md5(string_agg(x::text,'|' ORDER BY id)) FROM "
                    "(SELECT id, symbol, entry_price, exit_price, pnl FROM closed_trades) x")
        before_c = cur.fetchone()
    for _ in range(2):                                          # apply twice: idempotent
        with psycopg2.connect(url) as c, c.cursor() as cur:
            cur.execute(new_schema())
    with psycopg2.connect(url) as c, c.cursor() as cur:
        cur.execute("SELECT md5(string_agg(x::text,'|' ORDER BY id)) FROM "
                    "(SELECT id, action, symbol, qty, price, order_id FROM trades) x")
        assert cur.fetchone() == before_t
        cur.execute("SELECT md5(string_agg(x::text,'|' ORDER BY id)) FROM "
                    "(SELECT id, symbol, entry_price, exit_price, pnl FROM closed_trades) x")
        assert cur.fetchone() == before_c
        cur.execute("SELECT count(*) FROM trades WHERE ledger_key IS NOT NULL")
        assert cur.fetchone()[0] == 0                         # no inferred identities on history
        cur.execute("SELECT count(*) FROM closed_trades WHERE entry_order_id IS NOT NULL")
        assert cur.fetchone()[0] == 0
        # Legacy code (no keys) still writes freely: NULL keys bypass the partial unique indexes.
        cur.execute(LEGACY_TRADE); cur.execute(LEGACY_CLOSED); cur.execute(LEGACY_CLOSED)
        cur.execute("SELECT count(*) FROM closed_trades")
        assert cur.fetchone()[0] == 3


def test_trade_upsert_is_idempotent_and_never_downgrades(pg_url):
    url = db(pg_url, "b1t")
    with psycopg2.connect(url) as c, c.cursor() as cur:
        cur.execute(new_schema())
        base = dict(action="sell", symbol="VZ", order_id="25e24e3d", qty=D(1), requested_price=D("48.48"))
        LB.upsert_trade(cur, dict(base, fill_confirmed=False, status="new"))            # provisional, price NULL
        LB.upsert_trade(cur, dict(base, fill_confirmed=True, price=D("48.53"), notional=D("48.53"),
                                  status="filled"))
        LB.upsert_trade(cur, dict(base, fill_confirmed=False, status="new"))            # stale: ignored
        LB.upsert_trade(cur, dict(base, fill_confirmed=True, price=D("48.53"), notional=D("48.53"),
                                  status="filled"))                                     # replay: no-op
        cur.execute("SELECT count(*), max(price), bool_and(fill_confirmed), max(ledger_key) FROM trades")
        assert cur.fetchone() == (1, D("48.53"), True, "sell:25e24e3d")
        with pytest.raises(ValueError):
            LB.upsert_trade(cur, dict(base, order_id="z", fill_confirmed=True))         # confirmed w/o fill


def test_allocation_cumulative_no_reduction_finalised_immutable(pg_url):
    url = db(pg_url, "b1a")
    with psycopg2.connect(url) as c, c.cursor() as cur:
        cur.execute(new_schema())
        mk = lambda q, p, fin: L.Allocation("B", "X", "AAA", D(q), D(p), "bot_sell", finalised=fin)  # noqa: E731
        LB.upsert_allocation(cur, mk("30", "50.10", False))
        LB.upsert_allocation(cur, mk("70", "50.05", False))
        LB.upsert_allocation(cur, mk("30", "50.10", False))     # stale: ignored
        LB.upsert_allocation(cur, mk("100", "50.02", True))
        assert LB.upsert_allocation(cur, mk("100", "50.02", True)) == "same"
        with pytest.raises(LB.Contradiction):                  # AM §3: never silently ignored
            LB.upsert_allocation(cur, mk("100", "51.00", True))
        cur.execute("SELECT qty, avg_price, finalised FROM lot_exit_allocations")
        assert cur.fetchall() == [(D(100), D("50.02"), True)]


def test_closed_trade_once_per_lot_and_decimal_round_trip(pg_url):
    url = db(pg_url, "b1c")
    lt = L.Lot("44684d13", "VZ", D(1), D("49.16"), "2026-12-04T15:30:20Z", True)
    al = [L.Allocation("44684d13", "25e24e3d", "VZ", D(1), D("48.53"), "exit_manager", finalised=True)]
    ct = L.closure(lt, al)
    with psycopg2.connect(url) as c, c.cursor() as cur:
        cur.execute(new_schema())
        assert LB.insert_closed(cur, ct) is not None
        assert LB.insert_closed(cur, ct) is None                 # second writer / replay: nothing
        cur.execute("SELECT count(*), max(pnl), max(exit_price), max(entry_order_id), "
                    "max(exit_order_ids::text) FROM closed_trades")
        n, pnl, px, eid, xids = cur.fetchone()
        assert (n, pnl, px, eid) == (1, D("-0.63"), D("48.53"), "44684d13") and isinstance(pnl, D)
        assert xids == "{25e24e3d}"
        for a in al:
            LB.upsert_allocation(cur, a)
        back = LB.load_allocations(cur, ["44684d13"])
        assert back[0].avg_price == D("48.53") and isinstance(back[0].qty, D)
        cur.execute("SELECT count(*) FROM lot_exit_allocations WHERE qty <= 0")
        assert cur.fetchone()[0] == 0
        with pytest.raises(psycopg2.errors.CheckViolation):
            LB.upsert_allocation(cur, L.Allocation("Z", "Y", "VZ", D(0), D(1), "x"))
