"""Read-only Postgres adapter for the STAGING database.

Every session is opened with default_transaction_read_only=on and every query
runs inside an explicit READ ONLY transaction. A dedicated SELECT-only role
(orchestrator_ro, sql/proposed_roles.sql) is PROPOSED to make this a database
permission rather than a code convention; it is not created in Phase 2.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Callable, Dict, List, Optional, Sequence

# Accepted history fingerprint (Query B) - identical in T1, T2 and T3.
FINGERPRINT_BASELINE = {
    "trades": (18, "eb6cd8b48c26b62602772539c9117c87"),
    "closed_trades": (9, "463ef6490c895a01faa528b91d568605"),
    "portfolio_snapshots": (303, "145efe00f3e03450d8db2d324361b2ee"),
    "account_activities": (0, "d41d8cd98f00b204e9800998ecf8427e"),
    "T5_closed_trade_id9": (1, "88ba57e9c1664a6428cce7f96e572158"),
    "T5_buy_trade_id18": (1, "7af45354a736f69134a84f803587524b"),
    "journal_before_21dec": (218, "0f819b6c13cae6f5be1c9466300cbcde"),
}

SCHEMA_OBJECTS = 11

Q_STATE = """
SELECT (SELECT is_paused FROM bot_control LIMIT 1) AS paused,
       (SELECT holder FROM bot_lease LIMIT 1) AS lease_holder,
       (SELECT epoch FROM bot_lease LIMIT 1) AS lease_epoch,
       (SELECT renewed_at FROM bot_lease LIMIT 1) AS lease_renewed_at,
       (SELECT count(*) FROM journal_events) AS journal_total,
       (SELECT count(*) FROM journal_events WHERE kind='db_write' AND applied_at IS NULL
            AND resolved_at IS NULL) AS unapplied_db_write,
       (SELECT count(*) FROM journal_events WHERE kind='test_entry_submit') AS test_entry_submit_total,
       (SELECT count(*) FROM ledger_outstanding WHERE resolved_at IS NULL) AS outstanding_unresolved,
       now() AS db_now
"""

Q_SCHEMA = """
SELECT (SELECT count(*) FROM information_schema.columns WHERE table_schema='public' AND (table_name, column_name) IN
         (('trades','ledger_key'),('closed_trades','entry_order_id'),('closed_trades','exit_order_ids'),
          ('closed_trades','ledger_version'),('journal_events','applied_at'),('journal_events','resolved_at')))
     + (SELECT count(*) FROM information_schema.tables WHERE table_schema='public'
          AND table_name IN ('lot_exit_allocations','ledger_outstanding'))
     + (SELECT count(*) FROM pg_indexes WHERE schemaname='public' AND indexname IN
          ('ux_trades_ledger_key','ux_closed_trades_entry_order_id','idx_lot_exit_allocations_exit')) AS n
"""

Q_REQUEST_EVENTS = "SELECT count(*) AS n FROM journal_events WHERE payload->>'request' = %(rid)s"

# Phase 3 must confirm the exact decision label(s) of a buy on d3befa1 (pattern kept deliberately broad).
Q_BUY_DECISIONS = "SELECT count(*) AS n FROM decisions WHERE ts >= %(since)s AND decision ILIKE 'buy%%'"

Q_JOURNAL = ("SELECT id, kind, payload, journaled_at FROM journal_events WHERE journaled_at >= %(since)s "
             "AND journaled_at < %(until)s ORDER BY journaled_at, id")

Q_LEASE_EVENTS = ("SELECT event, ts, coalesce(detail,'') AS detail FROM bot_lease_events "
                  "WHERE ts >= %(since)s AND ts < %(until)s ORDER BY ts")

Q_TRADES = "SELECT id, action, symbol, qty, price, ledger_key FROM trades WHERE ts >= %(since)s ORDER BY id"
Q_CLOSED = ("SELECT id, symbol, qty, entry_price, exit_price, pnl, entry_order_id, exit_order_ids, ledger_version "
            "FROM closed_trades WHERE ts >= %(since)s ORDER BY id")
Q_ALLOC = ("SELECT entry_order_id, exit_order_id, symbol, qty, avg_price, source FROM lot_exit_allocations "
           "WHERE created_at >= %(since)s")
Q_DUPS = """
SELECT (SELECT count(*) FROM (SELECT ledger_key FROM trades WHERE ledger_key IS NOT NULL GROUP BY ledger_key
        HAVING count(*) > 1) x) AS dup_keys,
       (SELECT count(*) FROM (SELECT entry_order_id FROM closed_trades WHERE entry_order_id IS NOT NULL
        GROUP BY entry_order_id HAVING count(*) > 1) y) AS dup_entries,
       (SELECT count(*) FROM ledger_outstanding WHERE resolved_at IS NULL) AS outstanding
"""
Q_FINGERPRINT = """
SELECT 'trades' AS tbl, count(*) AS n, md5(coalesce(string_agg((to_jsonb(t) - 'ledger_key')::text, '|' ORDER BY t.id), '')) AS h FROM trades t WHERE t.ts < '2026-12-12 00:00:00+00'
UNION ALL SELECT 'closed_trades', count(*), md5(coalesce(string_agg((to_jsonb(c) - 'entry_order_id' - 'exit_order_ids' - 'ledger_version')::text, '|' ORDER BY c.id), '')) FROM closed_trades c WHERE c.ts < '2026-12-12 00:00:00+00'
UNION ALL SELECT 'portfolio_snapshots', count(*), md5(coalesce(string_agg(p::text, '|' ORDER BY p.id), '')) FROM portfolio_snapshots p WHERE p.ts < '2026-12-12 00:00:00+00'
UNION ALL SELECT 'account_activities', count(*), md5(coalesce(string_agg(a::text, '|' ORDER BY a.activity_id), '')) FROM account_activities a
UNION ALL SELECT 'T5_closed_trade_id9', count(*), md5(coalesce(string_agg((to_jsonb(c) - 'entry_order_id' - 'exit_order_ids' - 'ledger_version')::text, '|'), '')) FROM closed_trades c WHERE c.id = 9
UNION ALL SELECT 'T5_buy_trade_id18', count(*), md5(coalesce(string_agg((to_jsonb(t) - 'ledger_key')::text, '|'), '')) FROM trades t WHERE t.id = 18
UNION ALL SELECT 'journal_before_21dec', count(*), md5(coalesce(string_agg(j.id::text || ':' || j.kind || ':' || coalesce(j.payload::text, ''), '|' ORDER BY j.id), '')) FROM journal_events j WHERE j.journaled_at < '2026-12-21 15:00:00+00'
"""

ALLOWED_SQL = re.compile(r"^\s*(SELECT|WITH)\b", re.I)
FORBIDDEN_SQL = re.compile(r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|GRANT|REVOKE|COPY|CALL|DO)\b", re.I)


class DbReadError(RuntimeError):
    pass


class StagingDbReader:
    """query(sql, params) -> list[dict]. The default opener uses psycopg2 with a
    read-only session; tests inject a fake."""

    def __init__(self, dsn: str = "", query: Optional[Callable[[str, dict], List[dict]]] = None):
        self._dsn = dsn
        self._query = query or self._pg_query

    def _pg_query(self, sql: str, params: dict) -> List[dict]:
        import psycopg2
        import psycopg2.extras

        conn = psycopg2.connect(self._dsn, connect_timeout=10, options="-c default_transaction_read_only=on")
        try:
            conn.set_session(readonly=True, autocommit=False)
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("SET TRANSACTION READ ONLY")
                cur.execute(sql, params)
                rows = [dict(r) for r in cur.fetchall()]
            conn.rollback()
            return rows
        finally:
            conn.close()

    def q(self, sql: str, **params) -> List[dict]:
        if not ALLOWED_SQL.match(sql) or FORBIDDEN_SQL.search(sql):
            raise DbReadError("refusing a non-SELECT statement")
        try:
            return self._query(sql, params)
        except DbReadError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise DbReadError(f"{type(exc).__name__}: {str(exc)[:200]}") from exc

    # ---- composite reads ------------------------------------------------------------
    def state(self) -> dict:
        return self.q(Q_STATE)[0]

    def schema_objects(self) -> int:
        return int(self.q(Q_SCHEMA)[0]["n"])

    def request_events(self, rid: str) -> int:
        return int(self.q(Q_REQUEST_EVENTS, rid=rid)[0]["n"])

    def buy_decisions_since(self, since: datetime) -> int:
        return int(self.q(Q_BUY_DECISIONS, since=since)[0]["n"])

    def journal(self, since: datetime, until: datetime) -> List[dict]:
        return self.q(Q_JOURNAL, since=since, until=until)

    def lease_events(self, since: datetime, until: datetime) -> List[dict]:
        return self.q(Q_LEASE_EVENTS, since=since, until=until)

    def ledger(self, since: datetime) -> dict:
        dups = self.q(Q_DUPS)[0]
        return {"trades": self.q(Q_TRADES, since=since), "closed": self.q(Q_CLOSED, since=since),
                "allocations": self.q(Q_ALLOC, since=since), "dup_keys": int(dups["dup_keys"]),
                "dup_entries": int(dups["dup_entries"]), "outstanding": int(dups["outstanding"])}

    def fingerprint_ok(self) -> Optional[bool]:
        rows = self.q(Q_FINGERPRINT)
        got = {r["tbl"]: (int(r["n"]), r["h"]) for r in rows}
        return got == FINGERPRINT_BASELINE


def copied_count(lease_events: Sequence[dict]) -> Optional[int]:
    """The lease's 'reconciled' event detail reads '<n> journal entries copied; ...'."""
    for e in reversed(list(lease_events)):
        if e.get("event") == "reconciled":
            m = re.search(r"(\d+) journal entries copied", e.get("detail") or "")
            return int(m.group(1)) if m else 0
    return None
