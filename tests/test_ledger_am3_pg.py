"""Decision AM §3: financial recovery and idempotency - contradictions are
detected (never swallowed by ON CONFLICT), invariants are enforced inside the
transaction, pending work only leaves after applied/journaled, refused work
stays UNRESOLVED and blocks entries in the same cycle, concurrent writers are
serialised. Throwaway Postgres only."""
import threading
import uuid
from decimal import Decimal as D

import psycopg2
import pytest

from bot.persistence import ledger_b as LB
from bot.persistence.db import Recorder
from bot.trading.fills import fill_from_order
from bot.trading.ledger_writer import LedgerWriter
from tests.pg_fixture import pg_url  # noqa: F401
from tests.test_ledger_b5_pg import J, t5_ops
from tests.test_ledger_b_pg import db, new_schema
from tests.test_ledger_writer_pg import AFTER, BOUNDARY_T, Broker, rows


@pytest.fixture
def env(pg_url, tmp_path):
    url = db(pg_url, "am3_" + uuid.uuid4().hex[:8])
    with psycopg2.connect(url) as c, c.cursor() as cur:
        cur.execute(new_schema())
    b, r = Broker(), Recorder(url)
    r.journal = J()
    w = LedgerWriter(b, r, "s", str(tmp_path / "l.json"), clock=lambda: BOUNDARY_T)
    b.add("E1", "buy", "filled", "1", "1", "49.16", AFTER)
    return b, r, w, url, tmp_path


def sql(url, q, *a):
    with psycopg2.connect(url) as c, c.cursor() as cur:
        cur.execute(q, a)
        return cur.fetchall() if cur.description else None


def test_conflicting_confirmed_trade_is_refused_unresolved_and_blocks_same_cycle(env):
    b, r, w, url, _ = env
    b.add("S1", "sell", "filled", "1", "1", "48.53", "2026-12-04T16:30:21Z")
    w.on_exit("VZ", ["S1"], hint="x")
    assert w.entry_blocker() == (False, "")
    sql(url, "UPDATE trades SET price = 48.40 WHERE ledger_key = 'sell:S1'")      # contradictory evidence
    b.add("S1", "sell", "filled", "1", "1", "48.53", "2026-12-04T16:30:21Z")
    res = w.on_exit("VZ", ["S1"], hint="x")
    assert res["status"] == "refused" and w.state["pending"]["S1"]["unresolved"]   # kept, not dropped
    blocked, why = w.entry_blocker()                                                # same cycle, no DB scan
    assert blocked and "refused" in why
    assert sql(url, "SELECT count(*) FROM journal_events WHERE kind = 'ledger_op_refused' "
                    "AND payload ? 'apply_error'")[0][0] == 1                       # durably preserved
    w.sync()
    assert w.state["pending"]["S1"]["unresolved"]                                   # never silently retried away


def test_conflicting_closed_trade_and_finalised_allocation_are_contradictions(env):
    b, r, w, url, _ = env
    b.add("S1", "sell", "filled", "1", "1", "48.53", "2026-12-04T16:30:21Z")
    w.on_exit("VZ", ["S1"], hint="x")
    sql(url, "UPDATE closed_trades SET exit_price = 48.45, pnl = -0.71 WHERE entry_order_id = 'E1'")
    assert r.apply_ledger_ops(t5_like(b)) == "refused"
    sql(url, "UPDATE closed_trades SET exit_price = 48.53, pnl = -0.63 WHERE entry_order_id = 'E1'")
    sql(url, "UPDATE lot_exit_allocations SET avg_price = 48.50")
    assert r.apply_ledger_ops(t5_like(b)) == "refused"


def t5_like(b):
    from bot.trading.order_resolver import resolve_order
    from bot.trading import lots as L
    f = resolve_order(b, "S1", "s")
    lot = L.lot_from_entry(resolve_order(b, "E1", "s"))
    return [{"op": "allocate", "symbol": "VZ", "lots": [LB.lot_to_json(lot)], "exits": [LB.fill_to_json(f)],
             "hint": "x", "extra": {}}]


def test_exit_allocated_beyond_its_execution_is_refused_inside_the_transaction(env):
    b, r, w, url, _ = env
    b.add("E2", "buy", "filled", "5", "5", "10", "2026-12-04T15:31:00Z")
    sql(url, "INSERT INTO lot_exit_allocations (entry_order_id, exit_order_id, symbol, qty, avg_price, source, "
             "finalised, ledger_version) VALUES ('E2','S9','VZ',5,11,'resolver',false,'b1')")
    b.add("S9", "sell", "partially_filled", "5", "3", "11", "2026-12-04T16:00:00Z")
    assert r.apply_ledger_ops([{"op": "allocate", "symbol": "VZ", "lots": [], "exits": [
        LB.fill_to_json(__import__("bot.trading.order_resolver", fromlist=["x"]).resolve_order(b, "S9", "s"))],
        "hint": None, "extra": {}}]) == "refused"


def test_pending_work_kept_when_neither_applied_nor_journaled(env, tmp_path):
    b, r, w, url, _ = env
    b.add("S1", "sell", "filled", "1", "1", "48.53", "2026-12-04T16:30:21Z")
    w._schema_ok = True
    good = r.database_url
    r.journal = None                                  # no durable handover possible
    r.load_ledger_allocations = lambda ids: []
    r.database_url = "postgresql://nobody@127.0.0.1:1/none"
    res = w.on_exit("VZ", ["S1"], hint="x")
    assert res["status"] == "failed" and "S1" in w.state["pending"]                 # not removed
    r.database_url, r.journal = good, J()
    w.sync()
    assert "S1" not in w.state["pending"] and rows(url)[1][0][3] == D("48.53")


def test_buy_confirm_of_a_missing_row_is_retryable_not_success(env):
    b, r, w, url, _ = env
    f = fill_from_order({"id": "B9", "status": "filled", "qty": "1", "filled_qty": "1",
                         "filled_avg_price": "10.01"}, 10.0, 1)
    assert r.apply_ledger_ops([{"op": "confirm", "row": {"action": "buy", "order_id": "B9",
                                                         "price": f.price_exact, "qty": f.qty_exact,
                                                         "status": "filled"}}]) == "retryable"
    assert sql(url, "SELECT count(*) FROM trades")[0][0] == 0
    w.buy_recorded(dict(symbol="VZ", order_id="B9", requested_price=10.0, reason="r", dry_run=False),
                   fill_from_order({"id": "B9", "status": "new", "qty": "1", "filled_qty": "0"}, 10.0, 1))
    w.buy_confirmed("B9", f)
    assert sql(url, "SELECT price, fill_confirmed FROM trades WHERE ledger_key = 'buy:B9'") == [(D("10.01"), True)]
    w.buy_confirmed("B9", f)                                                        # idempotent
    bad = fill_from_order({"id": "B9", "status": "filled", "qty": "1", "filled_qty": "1",
                           "filled_avg_price": "10.50"}, 10.0, 1)
    w.buy_confirmed("B9", bad)
    assert w.state["unresolved"] and w.entry_blocker()[0]                           # contradiction surfaced


def test_journal_id_reused_with_a_different_payload_is_a_contradiction(env):
    b, r, w, url, _ = env
    e = {"id": str(uuid.uuid4()), "ts": "2026-12-04T16:30:26Z", "kind": "ledger_op",
         "payload": {"ops": LB.ops_to_json(t5_ops()), "critical": True}}
    r.replay_journal([e])
    e2 = dict(e, payload={"ops": LB.ops_to_json(t5_ops()[:1]), "critical": True})
    r.replay_journal([e2])
    got = sql(url, "SELECT applied_at IS NOT NULL, payload ? 'apply_error' FROM journal_events WHERE id = %s", e["id"])
    assert got == [(True, False)]                                    # original untouched ...
    assert r.unresolved_ledger_ops() == 1                            # ... and the conflict is UNRESOLVED
    assert sql(url, "SELECT payload->>'original_journal_id' FROM journal_events "
                    "WHERE kind = 'ledger_op_refused'") == [(e["id"],)]


def test_unresolved_records_survive_repeated_recovery(env):
    b, r, w, url, _ = env
    bad = {"id": str(uuid.uuid4()), "ts": "2026-12-04T16:30:26Z", "kind": "ledger_op",
           "payload": {"ops": LB.ops_to_json([{"op": "alloc", "a": dict(t5_ops()[1]["a"], qty=D(2))},
                                              t5_ops()[2]]), "critical": True}}
    for _ in range(3):
        r.replay_journal([bad])
    assert r.unresolved_ledger_ops() == 1
    assert sql(url, "SELECT count(*) FROM journal_events WHERE id = %s AND applied_at IS NULL", bad["id"])[0][0] == 1


def test_concurrent_writers_are_serialised_one_allocation_one_closed_trade(env):
    b, r, w, url, _ = env
    b.add("S1", "sell", "filled", "1", "1", "48.53", "2026-12-04T16:30:21Z")
    ops = t5_like(b)
    results, errs = [], []

    def go():
        try:
            results.append(Recorder(url).apply_ledger_ops(ops))
        except Exception as exc:  # noqa: BLE001
            errs.append(exc)
    ts = [threading.Thread(target=go) for _ in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errs and set(results) == {"applied"}
    assert sql(url, "SELECT count(*), sum(qty) FROM lot_exit_allocations") == [(1, D(1))]
    assert sql(url, "SELECT count(*), max(pnl) FROM closed_trades") == [(1, D("-0.63"))]
