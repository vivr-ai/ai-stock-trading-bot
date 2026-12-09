"""Workstream B (Decisions AI/AK): the SQL for new-version financial records.

Every statement is idempotent by a LOGICAL key, so any writer (the bot's
own sell, the exit manager, broker-side detection, journal replay) can run
it any number of times, in any order, and the ledger converges on the same
rows:
  * trades: ON CONFLICT (ledger_key) - a confirmed row is never downgraded;
  * lot_exit_allocations: cumulative, never reduced, immutable once finalised;
  * closed_trades: one per entry_order_id, written only from a confirmed,
    complete closure, never updated.
Money and quantities are passed as Decimal (NUMERIC columns): no float
anywhere on this path.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from ..trading.lots import LEDGER_VERSION, Allocation, ClosedTrade

UPSERT_TRADE = """
INSERT INTO trades (action, symbol, qty, price, notional, stop_price, take_profit, reason, rationale,
                    dry_run, order_id, status, sector, entry_path, requested_price, fill_confirmed,
                    ledger_key)
VALUES (%(action)s, %(symbol)s, %(qty)s, %(price)s, %(notional)s, %(stop_price)s, %(take_profit)s,
        %(reason)s, %(rationale)s, false, %(order_id)s, %(status)s, %(sector)s, %(entry_path)s,
        %(requested_price)s, %(fill_confirmed)s, %(ledger_key)s)
ON CONFLICT (ledger_key) WHERE ledger_key IS NOT NULL DO UPDATE
   SET qty = EXCLUDED.qty, price = EXCLUDED.price, notional = EXCLUDED.notional,
       status = EXCLUDED.status, fill_confirmed = EXCLUDED.fill_confirmed
 WHERE trades.fill_confirmed IS NOT TRUE AND EXCLUDED.fill_confirmed IS TRUE
RETURNING id
"""

UPSERT_ALLOCATION = """
INSERT INTO lot_exit_allocations (entry_order_id, exit_order_id, symbol, qty, avg_price, filled_at,
                                  leg_role, source, finalised, ledger_version)
VALUES (%(entry_order_id)s, %(exit_order_id)s, %(symbol)s, %(qty)s, %(avg_price)s, %(filled_at)s,
        %(leg_role)s, %(source)s, %(finalised)s, %(ledger_version)s)
ON CONFLICT (entry_order_id, exit_order_id) DO UPDATE
   SET qty = EXCLUDED.qty, avg_price = EXCLUDED.avg_price,
       filled_at = COALESCE(EXCLUDED.filled_at, lot_exit_allocations.filled_at),
       finalised = EXCLUDED.finalised, updated_at = now()
 WHERE NOT lot_exit_allocations.finalised
   AND EXCLUDED.qty >= lot_exit_allocations.qty
"""

INSERT_CLOSED = """
INSERT INTO closed_trades (symbol, qty, entry_price, exit_price, pnl, pnl_pct, exit_reason, entry_time,
                           buy_reason, sector, strategy_version, source, entry_order_id, exit_order_ids,
                           ledger_version)
VALUES (%(symbol)s, %(qty)s, %(entry_price)s, %(exit_price)s, %(pnl)s, %(pnl_pct)s, %(exit_reason)s,
        %(entry_time)s, %(buy_reason)s, %(sector)s, %(strategy_version)s, 'bot_b1', %(entry_order_id)s,
        %(exit_order_ids)s, %(ledger_version)s)
ON CONFLICT (entry_order_id) WHERE entry_order_id IS NOT NULL DO NOTHING
RETURNING id
"""


def trade_key(action: str, order_id: str) -> str:
    return f"{action}:{order_id}"


def upsert_trade(cur, row: Dict[str, Any]) -> Optional[int]:
    """`row` needs action, symbol, order_id; price is the broker fill (or None
    while provisional - never a decision or market price)."""
    r = {"qty": None, "price": None, "notional": None, "stop_price": None, "take_profit": None,
         "reason": None, "rationale": None, "status": None, "sector": None, "entry_path": None,
         "requested_price": None, "fill_confirmed": False, **row}
    if r["fill_confirmed"] and r["price"] is None:
        raise ValueError("a confirmed trade row needs the broker fill price")
    r["ledger_key"] = trade_key(r["action"], r["order_id"])
    cur.execute(UPSERT_TRADE, r)
    got = cur.fetchone()
    return got[0] if got else None


def upsert_allocation(cur, a: Allocation) -> None:
    cur.execute(UPSERT_ALLOCATION, {**a.__dict__})


def insert_closed(cur, ct: ClosedTrade, extra: Optional[Dict[str, Any]] = None) -> Optional[int]:
    e = {"buy_reason": None, "sector": None, "strategy_version": None, **(extra or {})}
    cur.execute(INSERT_CLOSED, {**ct.__dict__, **e, "ledger_version": LEDGER_VERSION})
    got = cur.fetchone()
    return got[0] if got else None


def load_allocations(cur, entry_order_ids) -> list:
    ids = list(entry_order_ids)
    if not ids:
        return []
    cur.execute("SELECT entry_order_id, exit_order_id, symbol, qty, avg_price, leg_role, "
                "filled_at::text, finalised, source, ledger_version FROM lot_exit_allocations "
                "WHERE entry_order_id = ANY(%s) FOR UPDATE", (ids,))
    return [Allocation(entry_order_id=r[0], exit_order_id=r[1], symbol=r[2], qty=r[3], avg_price=r[4],
                       leg_role=r[5], filled_at=r[6], finalised=r[7], source=r[8], ledger_version=r[9])
            for r in cur.fetchall()]
