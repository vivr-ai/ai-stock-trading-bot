"""Workstream B5: keyed financial ops - journaled when the DB is down,
applied with their ack in one transaction, crash-safe, archived vs applied
(Decision AK §7/§8/§11; the T5 regression E5). Throwaway Postgres only."""
import uuid
from decimal import Decimal as D

import psycopg2
import pytest

from bot.persistence import ledger_b as LB
from bot.persistence.db import Recorder
from bot.trading import lots as L
from tests.pg_fixture import pg_url  # noqa: F401 - fixture
from tests.test_ledger_b_pg import db, new_schema


class J:
    def __init__(self):
        self.entries = []

    def append(self, kind, payload):
        e = {"id": str(uuid.uuid4()), "ts": "2026-12-04T16:30:26.618+00:00", "kind": kind, "payload": payload}
        self.entries.append(e)
        return e["id"]


def t5_ops():
    """What the exit manager would write for T5: the sell row, its allocation,
    and the closure check - exact broker values."""
    lot = {"entry_order_id": "44684d13", "symbol": "VZ", "qty": D(1), "avg_price": D("49.16"),
           "opened_at": "2026-12-04T15:30:20Z", "entry_terminal": True, "adopted": False}
    a = L.Allocation("44684d13", "25e24e3d", "VZ", D(1), D("48.53"), "exit_manager",
                     filled_at="2026-12-04T16:30:21Z", finalised=True)
    return [
        {"op": "trade", "row": {"action": "sell", "symbol": "VZ", "order_id": "25e24e3d", "qty": D(1),
                                "price": D("48.53"), "notional": D("48.53"), "status": "filled",
                                "fill_confirmed": True, "entry_path": "exit_manager", "reason": "TEST exit t09"}},
        {"op": "alloc", "a": dict(a.__dict__)},
        {"op": "close_check", "lot": lot, "hint": "TEST exit t09", "extra": {"buy_reason": "TEST entry t09"}},
    ]


def rec(url, journal):
    r = Recorder(url)
    r.journal = journal
    return r


def counts(url):
    with psycopg2.connect(url) as c, c.cursor() as cur:
        cur.execute("SELECT (SELECT count(*) FROM trades WHERE action='sell'), "
                    "(SELECT count(*) FROM lot_exit_allocations), (SELECT count(*) FROM closed_trades), "
                    "(SELECT max(exit_price) FROM closed_trades), (SELECT max(pnl) FROM closed_trades)")
        return cur.fetchone()


@pytest.fixture
def url(pg_url):
    u = db(pg_url, "b5_" + uuid.uuid4().hex[:8])
    with psycopg2.connect(u) as c, c.cursor() as cur:
        cur.execute(new_schema())
    return u


def test_db_down_ops_are_journaled_then_applied_once_with_exact_values(url):
    j = J()
    down = rec("postgresql://nobody@127.0.0.1:1/none", j)
    assert down.apply_ledger_ops(t5_ops()) == "journaled" and down.critical_failed
    assert [e["kind"] for e in j.entries] == ["ledger_op"]
    up = rec(url, j)
    assert up.replay_journal(j.entries) == 1
    assert counts(url) == (1, 1, 1, D("48.53"), D("-0.63"))               # T5: 48.53 / -0.63, not 48.45
    with psycopg2.connect(url) as c, c.cursor() as cur:
        cur.execute("SELECT kind, applied_at IS NOT NULL FROM journal_events")
        assert cur.fetchall() == [("ledger_op", True)]


def test_crash_after_commit_before_local_ack_reapplies_as_noop(url):
    j = J()
    rec("postgresql://nobody@127.0.0.1:1/none", j).apply_ledger_ops(t5_ops())
    up = rec(url, j)
    up.replay_journal(j.entries)
    up.replay_journal(j.entries)          # the local journal never recorded the replay: run again
    assert counts(url) == (1, 1, 1, D("48.53"), D("-0.63"))


def test_crash_before_commit_applies_nothing_then_retry_succeeds(url):
    entry = {"id": str(uuid.uuid4()), "ts": "2026-12-04T16:30:26Z", "kind": "ledger_op",
             "payload": {"ops": LB.ops_to_json(t5_ops()), "critical": True}}
    c = psycopg2.connect(url)
    with pytest.raises(RuntimeError):
        with c:
            with c.cursor() as cur:
                LB.apply_journal_entry(cur, entry)       # sell row + allocation + closure ...
                raise RuntimeError("crash between apply and commit")
    c.close()
    assert counts(url) == (0, 0, 0, None, None)          # all-or-nothing
    rec(url, None).replay_journal([entry])
    assert counts(url) == (1, 1, 1, D("48.53"), D("-0.63"))


def test_sell_row_and_allocation_split_across_crash_still_closes_once(url):
    ops = t5_ops()
    r = rec(url, None)
    assert r.apply_ledger_ops(ops[:1]) == "applied"      # sell row committed, then crash
    assert counts(url)[:3] == (1, 0, 0)
    assert r.apply_ledger_ops(ops) == "applied"          # whole set re-applied on recovery
    assert r.apply_ledger_ops(ops) == "applied"          # and by a competing writer
    assert counts(url) == (1, 1, 1, D("48.53"), D("-0.63"))


def test_reconstruction_first_then_replay_gives_one_identical_row(url):
    """Order independence: a detect_exits writer resolves the same broker order
    before the journaled ops are replayed -> same keys, same price, one row."""
    j = J()
    rec("postgresql://nobody@127.0.0.1:1/none", j).apply_ledger_ops(t5_ops())
    up = rec(url, j)
    assert up.apply_ledger_ops(t5_ops()) == "applied"    # the competing (resolver) writer, first
    up.replay_journal(j.entries)
    assert counts(url) == (1, 1, 1, D("48.53"), D("-0.63"))


def test_old_format_entries_are_archived_unapplied(url):
    old = {"id": str(uuid.uuid4()), "ts": "2026-12-04T16:30:27.358+00:00", "kind": "db_write",
           "payload": {"statement": "INSERT INTO closed_trades (symbol, qty, entry...",
                       "sql": "INSERT INTO closed_trades ...", "params": {"exit_price": 48.53}, "critical": True}}
    rec(url, None).replay_journal([old])
    assert counts(url)[:3] == (0, 0, 0)                  # never re-executed
    with psycopg2.connect(url) as c, c.cursor() as cur:
        cur.execute("SELECT kind, applied_at FROM journal_events")
        assert cur.fetchall() == [("db_write", None)]   # archived, explicitly unapplied


def test_invariant_breach_is_archived_with_error_not_forced(url):
    ops = t5_ops()
    big = dict(ops[1]["a"], qty=D(2))                    # 2 allocated to a 1-share lot
    bad = {"id": str(uuid.uuid4()), "ts": "2026-12-04T16:30:26Z", "kind": "ledger_op",
           "payload": {"ops": LB.ops_to_json([{"op": "alloc", "a": big}, ops[2]]), "critical": True}}
    assert rec(url, None).replay_journal([bad]) == 1
    assert counts(url)[:3] == (0, 0, 0)
    with psycopg2.connect(url) as c, c.cursor() as cur:
        cur.execute("SELECT applied_at, payload ? 'apply_error' FROM journal_events")
        assert cur.fetchall() == [(None, True)]


def test_decimals_survive_the_local_journal_exactly():
    js = LB.ops_to_json(t5_ops())
    assert js[0]["row"]["price"] == "48.53" and js[1]["a"]["avg_price"] == "48.53"


# ---- Decision AL §5: apply errors are UNRESOLVED, block new entries, alert ----
def test_apply_error_is_unresolved_and_blocks_new_entries_until_resolved(url, tmp_path):
    from bot.trading.ledger_writer import LedgerWriter

    ops = t5_ops()
    bad = {"id": str(uuid.uuid4()), "ts": "2026-12-04T16:30:26Z", "kind": "ledger_op",
           "payload": {"ops": LB.ops_to_json([{"op": "alloc", "a": dict(ops[1]["a"], qty=D(2))}, ops[2]]),
                       "critical": True}}
    old = {"id": str(uuid.uuid4()), "ts": "2026-12-04T16:30:27Z", "kind": "db_write",
           "payload": {"sql": "INSERT ...", "params": {}, "critical": True}}
    r = rec(url, None)
    r.replay_journal([old])
    w = LedgerWriter(object(), r, "s", str(tmp_path / "l.json"))
    assert w.entry_blocker() == (False, "")                  # historical archive-only: not counted
    r.replay_journal([bad])
    blocked, why = w.entry_blocker()
    assert blocked and "UNRESOLVED financial recovery" in why  # never a false HEALTHY
    with psycopg2.connect(url) as c, c.cursor() as cur:     # durable: the failed event and its error
        cur.execute("SELECT payload->>'apply_error' IS NOT NULL, payload->'ops' IS NOT NULL "
                    "FROM journal_events WHERE id = %s", (bad["id"],))
        assert cur.fetchone() == (True, True)
        cur.execute("UPDATE journal_events SET resolved_at = now() WHERE id = %s", (bad["id"],))
    assert w.entry_blocker() == (False, "")                  # only an explicit, reviewed resolution clears it


def test_refused_at_apply_time_is_archived_in_the_db_and_blocks(url, tmp_path):
    from bot.trading.ledger_writer import LedgerWriter

    ops = t5_ops()
    r = rec(url, J())
    assert r.apply_ledger_ops([{"op": "alloc", "a": dict(ops[1]["a"], qty=D(2))}, ops[2]]) == "refused"
    assert r.journal.entries == []                           # preserved in the DB, not just locally
    w = LedgerWriter(object(), r, "s", str(tmp_path / "l.json"))
    assert w.entry_blocker()[0] is True


def test_status_unreadable_fails_closed(tmp_path):
    from types import SimpleNamespace

    from bot.trading.ledger_writer import LedgerWriter
    w = LedgerWriter(object(), SimpleNamespace(unresolved_ledger_ops=lambda: None, ledger_schema_missing=lambda: []), "s", str(tmp_path / "l.json"))
    assert w.entry_blocker() == (True, "financial recovery status unreadable")
