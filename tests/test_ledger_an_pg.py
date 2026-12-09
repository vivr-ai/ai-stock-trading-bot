"""Decision AN §1/§2: outstanding quantity is durable and never cleared by
repeats, restarts or replay; held work is acknowledged one op at a time;
applied journal entries are true no-ops; the blocker survives restarts and
clears only through a reviewed DB resolution. Throwaway Postgres only."""
import json
import uuid
from decimal import Decimal as D

import psycopg2
import pytest

from bot.persistence import ledger_b as LB
from bot.persistence.db import Recorder
from bot.trading.ledger_writer import LedgerWriter
from tests.pg_fixture import pg_url  # noqa: F401
from tests.test_ledger_b5_pg import J, t5_ops
from tests.test_ledger_b_pg import db, new_schema
from tests.test_ledger_writer_pg import BOUNDARY_T, Broker


@pytest.fixture
def env(pg_url, tmp_path):
    url = db(pg_url, "an_" + uuid.uuid4().hex[:8])
    with psycopg2.connect(url) as c, c.cursor() as cur:
        cur.execute(new_schema())
    b, r = Broker(), Recorder(url)
    r.journal = J()
    w = LedgerWriter(b, r, "s", str(tmp_path / "l.json"), clock=lambda: BOUNDARY_T)
    b.add("E1", "buy", "filled", "1", "1", "10", "2026-12-04T15:30:20Z")
    b.add("S2", "sell", "filled", "2", "2", "11", "2026-12-04T16:30:00Z")       # sells 2 of a 1-share lot
    return b, r, w, url, tmp_path


def sql(url, q, *a):
    with psycopg2.connect(url) as c, c.cursor() as cur:
        cur.execute(q, a)
        return cur.fetchall() if cur.description else None


def test_an1_outstanding_is_durable_and_not_cleared_by_repeats_or_restart(env):
    b, r, w, url, tmp = env
    w.on_exit("VZ", ["S2"], hint="x")
    assert sql(url, "SELECT qty, resolved_at FROM ledger_outstanding") == [(D(1), None)]
    assert w.entry_blocker()[0]
    for _ in range(3):
        w.sync()                                                 # repeated observations
    w2 = LedgerWriter(b, r, "s", str(tmp / "l.json"), clock=lambda: BOUNDARY_T)   # restart
    w2.sync()
    assert w2.entry_blocker()[0] and sql(url, "SELECT qty FROM ledger_outstanding") == [(D(1),)]
    w3 = LedgerWriter(b, r, "s", str(tmp / "other.json"), clock=lambda: BOUNDARY_T)  # even with NO local state
    assert w3.entry_blocker()[0]                                   # the DB record alone blocks
    # explicit reviewed resolution (operator, with broker evidence) is the only way out
    sql(url, "UPDATE ledger_outstanding SET resolved_at = now(), resolution = 'reviewed: broker evidence ...'")
    assert w2.entry_blocker() == (False, "") and "S2" not in w2.state["pending"]


def test_an1_outstanding_recorded_during_journal_replay(env):
    b, r, w, url, tmp = env
    good = r.database_url
    r.database_url = "postgresql://nobody@127.0.0.1:1/none"
    w._schema_ok = True
    r.load_ledger_allocations = lambda ids: []
    w.on_exit("VZ", ["S2"], hint="x")                              # journaled (DB down)
    assert [e["kind"] for e in r.journal.entries] == ["ledger_op"]
    r.database_url = good
    r.replay_journal(r.journal.entries)
    assert sql(url, "SELECT qty FROM ledger_outstanding") == [(D(1),)]          # durable before the ack
    assert sql(url, "SELECT applied_at IS NOT NULL FROM journal_events") == [(True,)]
    r.replay_journal(r.journal.entries)                            # replay again
    assert sql(url, "SELECT qty FROM ledger_outstanding") == [(D(1),)] and r.unresolved_ledger_ops() == 1


def test_an2_applied_journal_entry_is_a_true_noop_even_after_later_fills(env):
    b, r, w, url, tmp = env
    e = {"id": str(uuid.uuid4()), "ts": "2026-12-04T16:30:26Z", "kind": "ledger_op",
         "payload": {"ops": LB.ops_to_json(t5_ops()), "critical": True}}
    r.replay_journal([e])
    before = sql(url, "SELECT count(*) FROM trades"), sql(url, "SELECT count(*) FROM closed_trades")
    sql(url, "UPDATE lot_exit_allocations SET updated_at = now() - interval '1 day'")
    stamp = sql(url, "SELECT updated_at FROM lot_exit_allocations")
    with psycopg2.connect(url) as c, c.cursor() as cur:
        assert LB.apply_journal_entry(cur, e) == {"noop": True}   # ops NOT re-executed
    assert sql(url, "SELECT updated_at FROM lot_exit_allocations") == stamp
    assert (sql(url, "SELECT count(*) FROM trades"), sql(url, "SELECT count(*) FROM closed_trades")) == before


def test_an2_held_ops_acknowledged_one_at_a_time_and_survive_a_crash(env, monkeypatch):
    b, r, w, url, tmp = env
    ops1 = [{"op": "trade", "row": {"action": "buy", "symbol": "VZ", "order_id": "H1", "qty": D(1),
                                     "price": None, "fill_confirmed": False}}]
    ops2 = [{"op": "trade", "row": {"action": "buy", "symbol": "VZ", "order_id": "H2", "qty": D(1),
                                     "price": None, "fill_confirmed": False}}]
    w.state["held_ops"] = [LB.ops_to_json(ops1), LB.ops_to_json(ops2)]
    w._save()
    calls = []
    real = w._apply

    def crash_after_first(ops, hold=True):
        st = real(ops, hold=hold)
        calls.append(st)
        if len(calls) == 1:
            raise SystemExit("crash")                               # before the ack is persisted
        return st
    monkeypatch.setattr(w, "_apply", crash_after_first)
    with pytest.raises(SystemExit):
        w.retry_held()
    w2 = LedgerWriter(b, r, "s", str(tmp / "l.json"), clock=lambda: BOUNDARY_T)   # restart
    assert len(w2.state["held_ops"]) == 2                          # nothing lost
    w2.retry_held()
    assert w2.state["held_ops"] == []
    assert sql(url, "SELECT count(*) FROM trades WHERE ledger_key IN ('buy:H1','buy:H2')") == [(2,)]  # once each


def test_an2_unreadable_state_and_failed_saves_block_entries(env, tmp_path):
    b, r, w, url, tmp = env
    p = tmp / "bad.json"
    p.write_text("{not json")
    w2 = LedgerWriter(b, r, "s", str(p), clock=lambda: BOUNDARY_T)
    blocked, why = w2.entry_blocker()
    assert blocked and "unreadable" in why and list(tmp.glob("bad.json.unreadable-*"))   # preserved
    w3 = LedgerWriter(b, r, "s", str(tmp / "ok.json"), clock=lambda: BOUNDARY_T)
    w3.store_path = str(tmp / "no" / "\0bad")                       # saving now fails
    w3._save()
    assert w3.entry_blocker()[0]


def test_an3_refused_local_record_clears_only_with_the_db_resolution(env):
    b, r, w, url, tmp = env
    w.on_exit("VZ", ["S2"], hint="x")
    sql(url, "UPDATE ledger_outstanding SET resolved_at = now()")   # clear the outstanding part first
    sql(url, "UPDATE trades SET price = 9 WHERE ledger_key = 'sell:S2'")
    w.state["pending"]["S2"] = {"symbol": "VZ", "hint": "x"}
    w.on_exit("VZ", ["S2"], hint="x")                                # contradiction -> refused
    assert w.state["pending"]["S2"].get("unresolved") and w.entry_blocker()[0]
    aid = w.state["pending"]["S2"]["archive_id"]
    assert aid and sql(url, "SELECT kind FROM journal_events WHERE id = %s", aid) == [("ledger_op_refused",)]
    sql(url, "UPDATE journal_events SET resolved_at = now() WHERE id = %s", aid)
    assert w.entry_blocker() == (False, "")


# ---- Decision AO §2: a reviewed outstanding resolution reopens only on materially newer evidence ----
def test_ao2_resolution_reopens_on_increase_not_on_identical_observation(env):
    b, r, w, url, tmp = env
    b.orders["S2"].update(status="partially_filled", qty="5", filled_qty="2")   # still executing
    w.on_exit("VZ", ["S2"], hint="x")                                    # 1 outstanding
    sql(url, "UPDATE ledger_outstanding SET resolved_at = now(), resolution = 'reviewed AO-test'")
    w.state["pending"]["S2"] = {"symbol": "VZ", "hint": "x"}
    w.on_exit("VZ", ["S2"], hint="x")                                    # identical observation
    assert sql(url, "SELECT resolved_at IS NOT NULL, qty FROM ledger_outstanding") == [(True, D(1))]
    b.orders["S2"].update(filled_qty="3")                               # newer evidence: 3 executed
    w.state["pending"]["S2"] = {"symbol": "VZ", "hint": "x"}
    w.on_exit("VZ", ["S2"], hint="x")
    got = sql(url, "SELECT resolved_at IS NULL, qty, resolution FROM ledger_outstanding")
    assert got[0][0] and got[0][1] == D(2) and "REOPENED" in got[0][2]
    assert w.entry_blocker()[0]


# ---- Decision AO §3: unapplied held work / failed handovers block entries across cycles and restarts ----
def test_ao3_held_ops_block_entries_until_applied_across_restarts(env):
    b, r, w, url, tmp = env
    good, r.database_url = r.database_url, "postgresql://nobody@127.0.0.1:1/none"
    r.journal = None                                                     # no durable handover possible
    w._schema_ok = True
    from bot.trading.fills import fill_from_order
    w.buy_recorded(dict(symbol="VZ", order_id="H9", requested_price=10.0, reason="r", dry_run=False),
                   fill_from_order({"id": "H9", "status": "filled", "qty": "1", "filled_qty": "1",
                                    "filled_avg_price": "10.01"}, 10.0, 1))
    assert w.state["held_ops"] and w.entry_blocker()[0]
    w.sync()                                                             # next cycle, still failing
    assert w.entry_blocker()[0]
    w2 = LedgerWriter(b, r, "s", str(tmp / "l.json"), clock=lambda: BOUNDARY_T)   # restart
    assert w2.state["held_ops"] and w2.entry_blocker()[0]
    r.database_url, r.journal = good, J()
    w2.sync()                                                            # applied now
    assert w2.state["held_ops"] == [] and w2.entry_blocker() == (False, "")
    assert sql(url, "SELECT price FROM trades WHERE ledger_key = 'buy:H9'") == [(D("10.01"),)]


def test_ao3_failed_exit_handover_blocks_until_it_succeeds(env):
    b, r, w, url, tmp = env
    good, r.database_url = r.database_url, "postgresql://nobody@127.0.0.1:1/none"
    r.journal = None
    w._schema_ok = True
    r.load_ledger_allocations = lambda ids: []
    b.add("S3", "sell", "filled", "1", "1", "11", "2026-12-04T16:00:00Z")
    b.orders.pop("S2")
    assert w.on_exit("VZ", ["S3"], hint="x")["status"] == "failed"
    assert w.state["pending"]["S3"]["handover_failed"] and w.entry_blocker()[0]
    w2 = LedgerWriter(b, r, "s", str(tmp / "l.json"), clock=lambda: BOUNDARY_T)   # restart
    assert w2.entry_blocker()[0]
    r.database_url, r.journal = good, J()
    w2.sync()
    assert "S3" not in w2.state["pending"] and w2.entry_blocker() == (False, "")


def test_ao1_ledger_state_marker_survives_a_second_restart(env):
    b, r, w, url, tmp = env
    p = tmp / "bad.json"
    p.write_text("{not json")
    LedgerWriter(b, r, "s", str(p), clock=lambda: BOUNDARY_T)           # restart 1
    w2 = LedgerWriter(b, r, "s", str(p), clock=lambda: BOUNDARY_T)      # restart 2, no further writes
    blocked, why = w2.entry_blocker()
    assert blocked and "unreadable" in why



def test_ao2_contradicting_evidence_after_a_resolution_is_a_new_unresolved_item(env):
    b, r, w, url, tmp = env
    w.on_exit("VZ", ["S2"], hint="x")                                    # terminal 2 executed, 1 outstanding
    sql(url, "UPDATE ledger_outstanding SET resolved_at = now(), resolution = 'reviewed'")
    w.state["pending"]["S2"] = {"symbol": "VZ", "hint": "x"}
    b.orders["S2"].update(qty="3", filled_qty="3")                       # a FINAL order now reads differently
    assert w.on_exit("VZ", ["S2"], hint="x")["status"] == "refused"      # contradiction, never absorbed
    assert w.entry_blocker()[0] and r.unresolved_ledger_ops() >= 1
