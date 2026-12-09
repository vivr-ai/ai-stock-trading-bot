"""Decision AL §7: interrupted/partial migration handling, explicit schema
completeness detection, and the writer refusing an incomplete schema.
Throwaway Postgres only."""
import uuid
from decimal import Decimal as D

import psycopg2
import pytest

from bot.persistence import ledger_b as LB
from bot.persistence.db import Recorder
from bot.trading.ledger_writer import LedgerWriter
from tests.pg_fixture import pg_url  # noqa: F401
from tests.test_ledger_b5_pg import J, t5_ops
from tests.test_ledger_b_pg import LEGACY_CLOSED, LEGACY_TRADE, db, legacy_schema, new_schema
from tests.test_ledger_writer_pg import BOUNDARY_T, Broker


def fresh(pg_url, legacy=True):
    url = db(pg_url, "sc_" + uuid.uuid4().hex[:8])
    with psycopg2.connect(url) as c, c.cursor() as cur:
        cur.execute(legacy_schema() if legacy else new_schema())
        if legacy:
            cur.execute(LEGACY_TRADE); cur.execute(LEGACY_CLOSED)
    return url


def missing(url):
    with psycopg2.connect(url) as c, c.cursor() as cur:
        return LB.schema_missing(cur)


def legacy_fp(url):
    with psycopg2.connect(url) as c, c.cursor() as cur:
        cur.execute("SELECT md5(string_agg(x::text,'|' ORDER BY id)) FROM "
                    "(SELECT id, action, symbol, qty, price, order_id FROM trades) x")
        a = cur.fetchone()
        cur.execute("SELECT md5(string_agg(x::text,'|' ORDER BY id)) FROM "
                    "(SELECT id, symbol, entry_price, exit_price, pnl FROM closed_trades) x")
        return a, cur.fetchone()


def test_interrupted_migration_rolls_back_entirely_and_is_detected(pg_url):
    url = fresh(pg_url)
    before = legacy_fp(url)
    c = psycopg2.connect(url)
    with pytest.raises(psycopg2.Error):
        with c:
            with c.cursor() as cur:          # apply_schema.py runs the whole file in ONE transaction
                cur.execute(new_schema() + "\nSELECT 1/0;  -- simulated interruption at the end\n")
    c.close()
    assert "trades.ledger_key" in missing(url) and "table lot_exit_allocations" in missing(url)
    assert legacy_fp(url) == before                                   # legacy rows untouched


def test_partially_applied_schema_is_detected_column_by_column(pg_url):
    url = fresh(pg_url)
    with psycopg2.connect(url) as c, c.cursor() as cur:               # e.g. an older candidate's schema
        cur.execute("ALTER TABLE trades ADD COLUMN ledger_key TEXT")   # column but NO unique index
    m = missing(url)
    assert "trades.ledger_key" not in m and "unique index on trades(ledger_key) WHERE ledger_key IS NOT NULL" in m


def test_invalid_or_non_unique_index_counts_as_missing(pg_url):
    url = fresh(pg_url, legacy=False)
    assert missing(url) == []
    with psycopg2.connect(url) as c, c.cursor() as cur:
        cur.execute("DROP INDEX ux_closed_trades_entry_order_id")
        cur.execute("CREATE INDEX ux_closed_trades_entry_order_id ON closed_trades (entry_order_id)")
    assert missing(url) == ["unique index on closed_trades(entry_order_id) WHERE entry_order_id IS NOT NULL"]


@pytest.mark.parametrize("bad_ddl", [
    # right name, wrong table
    "CREATE UNIQUE INDEX ux_trades_ledger_key ON closed_trades (ledger_version) WHERE ledger_version IS NOT NULL",
    # right table, wrong column
    "CREATE UNIQUE INDEX ux_trades_ledger_key ON trades (order_id) WHERE ledger_key IS NOT NULL",
    # right column, wrong predicate
    "CREATE UNIQUE INDEX ux_trades_ledger_key ON trades (ledger_key) WHERE action = 'sell'",
    # expression index
    "CREATE UNIQUE INDEX ux_trades_ledger_key ON trades (lower(ledger_key)) WHERE ledger_key IS NOT NULL",
    # extra column
    "CREATE UNIQUE INDEX ux_trades_ledger_key ON trades (ledger_key, action) WHERE ledger_key IS NOT NULL",
])
def test_index_validated_by_table_columns_and_predicate_not_name(pg_url, bad_ddl):
    url = fresh(pg_url, legacy=False)
    with psycopg2.connect(url) as c, c.cursor() as cur:
        cur.execute("DROP INDEX ux_trades_ledger_key")
        cur.execute(bad_ddl)
    assert missing(url) == ["unique index on trades(ledger_key) WHERE ledger_key IS NOT NULL"]


def test_equivalent_index_under_another_name_is_accepted(pg_url):
    url = fresh(pg_url, legacy=False)
    with psycopg2.connect(url) as c, c.cursor() as cur:
        cur.execute("DROP INDEX ux_trades_ledger_key")
        cur.execute("CREATE UNIQUE INDEX some_other_name ON trades (ledger_key) WHERE (ledger_key IS NOT NULL)")
    assert missing(url) == []


def test_writer_refuses_incomplete_schema_journals_and_blocks_entries(pg_url, tmp_path):
    url = fresh(pg_url)
    before = legacy_fp(url)
    r = Recorder(url)
    r.journal = J()
    w = LedgerWriter(Broker(), r, "s", str(tmp_path / "l.json"), clock=lambda: BOUNDARY_T)
    blocked, why = w.entry_blocker()
    assert blocked and why.startswith("ledger schema incomplete")
    assert w._apply(t5_ops()) == "journaled"                          # nothing written to the DB ...
    assert [e["kind"] for e in r.journal.entries] == ["ledger_op"]    # ... kept durably instead
    assert legacy_fp(url) == before
    with psycopg2.connect(url) as c, c.cursor() as cur:               # the migration completes later
        cur.execute(new_schema())
    assert legacy_fp(url) == before and missing(url) == []
    assert r.replay_journal(r.journal.entries) == 1                   # held op applied exactly once
    assert w.schema_ready() and w.entry_blocker() == (False, "")
    with psycopg2.connect(url) as c, c.cursor() as cur:
        cur.execute("SELECT count(*), max(pnl) FROM closed_trades WHERE entry_order_id IS NOT NULL")
        assert cur.fetchone() == (1, D("-0.63"))
        cur.execute("SELECT count(*) FROM trades WHERE ledger_key IS NOT NULL AND order_id = '44684d13'")
        assert cur.fetchone()[0] == 0                                 # no inferred key on the legacy buy


def test_replay_against_missing_schema_keeps_the_entry_pending(pg_url):
    url = fresh(pg_url)
    entry = {"id": str(uuid.uuid4()), "ts": "2026-12-04T16:30:26Z", "kind": "ledger_op",
             "payload": {"ops": LB.ops_to_json(t5_ops()), "critical": True}}
    assert Recorder(url).replay_journal([entry]) is None              # not archived, not acknowledged
    with psycopg2.connect(url) as c, c.cursor() as cur:
        cur.execute("SELECT count(*) FROM journal_events")
        assert cur.fetchone()[0] == 0
