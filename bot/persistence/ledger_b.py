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

TRADE_COLS = ("ts", "action", "symbol", "qty", "price", "notional", "stop_price", "take_profit",
              "sentiment_score", "sentiment_label", "headline_count", "positive_headlines",
              "negative_headlines", "reason", "rationale", "dry_run", "order_id", "status", "sector",
              "market_regime", "entry_path", "strategy_version", "requested_price", "fill_confirmed",
              "ledger_key")


def _upsert_trade_sql(cols) -> str:
    return (f"INSERT INTO trades ({', '.join(cols)}) VALUES ({', '.join('%(' + c + ')s' for c in cols)}) "
            "ON CONFLICT (ledger_key) WHERE ledger_key IS NOT NULL DO UPDATE "
            "SET qty = EXCLUDED.qty, price = EXCLUDED.price, notional = EXCLUDED.notional, "
            "status = EXCLUDED.status, fill_confirmed = EXCLUDED.fill_confirmed "
            "WHERE trades.fill_confirmed IS NOT TRUE AND EXCLUDED.fill_confirmed IS TRUE RETURNING id")


# Decision AL §3: confirm a provisional row in place (never inserts, so a
# journaled full row that is replayed later is not pre-empted by a thin one).
CONFIRM_TRADE = """
UPDATE trades SET price = %(price)s, qty = %(qty)s, notional = %(price)s * %(qty)s,
       status = %(status)s, fill_confirmed = TRUE
 WHERE ledger_key = %(ledger_key)s AND fill_confirmed IS NOT TRUE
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
    r = {"qty": None, "price": None, "notional": None, "fill_confirmed": False, "dry_run": False, **row}
    if r["fill_confirmed"] and r["price"] is None and r["qty"] not in (0, None):
        raise ValueError("a confirmed trade row with executed quantity needs the broker fill price")
    r["ledger_key"] = trade_key(r["action"], r["order_id"])
    cols = [c for c in TRADE_COLS if c in r]
    unknown = set(r) - set(TRADE_COLS)
    if unknown:
        raise ValueError(f"unknown trade columns {sorted(unknown)}")
    cur.execute(_upsert_trade_sql(cols), r)
    got = cur.fetchone()
    return got[0] if got else None


def confirm_trade(cur, action: str, order_id: str, price, qty, status: str) -> int:
    cur.execute(CONFIRM_TRADE, dict(ledger_key=trade_key(action, order_id), price=price, qty=qty,
                                    status=status))
    return cur.rowcount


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


# ---- B5: keyed financial ops, journaled when the DB is down, applied once ----
# An op list is plain JSON (Decimals as strings) so it survives the local
# journal exactly. Ops:
#   {"op": "trade", "row": {...}}                       -> upsert_trade
#   {"op": "alloc", "a": {...}}                         -> upsert_allocation
#   {"op": "close_check", "lot": {...}, "hint": str, "extra": {...}}
#        -> recompute the closure from the allocations NOW in the DB (same
#           transaction), insert it if complete; so a sell row, its
#           allocation and the closed trade can never be half-applied.
import json as _json  # noqa: E402
from decimal import Decimal as _D  # noqa: E402

from ..trading import lots as _lots  # noqa: E402

_DEC_FIELDS = {"qty", "price", "notional", "requested_price", "stop_price", "take_profit", "avg_price"}


def _enc(v):
    return str(v) if isinstance(v, _D) else v


def ops_to_json(ops) -> list:
    out = []
    for o in ops:
        o = dict(o)
        for k in ("row", "a", "lot", "extra"):
            if k in o and o[k] is not None:
                o[k] = {kk: _enc(vv) for kk, vv in o[k].items()}
        out.append(o)
    return _json.loads(_json.dumps(out))


def _dec(d: dict) -> dict:
    return {k: (_D(v) if k in _DEC_FIELDS and v is not None else v) for k, v in d.items()}


def apply_ops(cur, ops) -> dict:
    """Apply one op list inside the caller's transaction. Raises on an
    invariant breach (the caller's transaction then rolls back)."""
    done = {"trades": 0, "allocs": 0, "closed": 0}
    for o in ops:
        if o["op"] == "trade":
            upsert_trade(cur, _dec(o["row"]))
            done["trades"] += 1
        elif o["op"] == "confirm":
            r = _dec(o["row"])
            confirm_trade(cur, r["action"], r["order_id"], r["price"], r["qty"], r["status"])
            done["trades"] += 1
        elif o["op"] == "alloc":
            upsert_allocation(cur, _lots.Allocation(**_dec(o["a"])))
            done["allocs"] += 1
        elif o["op"] == "close_check":
            lot = _lots.Lot(**_dec({**o["lot"], "avg_price": o["lot"].get("avg_price")}))
            allocs = load_allocations(cur, [lot.entry_order_id])
            total = sum((a.qty for a in allocs), _D(0))
            if lot.qty is not None and total > lot.qty:
                raise RuntimeError(f"allocations {total} exceed lot {lot.entry_order_id} qty {lot.qty}")
            ct = _lots.closure(lot, allocs, o.get("hint"))
            if ct is not None and insert_closed(cur, ct, o.get("extra")) is not None:
                done["closed"] += 1
        else:
            raise ValueError(f"unknown ledger op {o['op']!r}")
    return done


ACK_APPLIED = """
INSERT INTO journal_events (id, journaled_at, kind, payload, applied_at)
VALUES (%(id)s, %(ts)s, %(kind)s, %(payload)s::jsonb, now())
ON CONFLICT (id) DO UPDATE SET applied_at = now() WHERE journal_events.applied_at IS NULL
"""


def apply_journal_entry(cur, entry) -> dict:
    """One journaled 'ledger_op' entry: business writes + applied ack in the
    caller's single transaction. Re-running it is a no-op by key."""
    done = apply_ops(cur, entry["payload"]["ops"])
    cur.execute(ACK_APPLIED, dict(id=entry["id"], ts=entry["ts"], kind=entry["kind"],
                                  payload=_json.dumps(entry["payload"], default=str)))
    return done


# ---- Decision AL §7: the writer refuses to run on an incomplete schema --------
REQUIRED_COLUMNS = {
    "trades": ("ledger_key",),
    "closed_trades": ("entry_order_id", "exit_order_ids", "ledger_version"),
    "lot_exit_allocations": ("entry_order_id", "exit_order_id", "symbol", "qty", "avg_price", "filled_at",
                             "leg_role", "source", "finalised", "ledger_version"),
    "journal_events": ("applied_at", "resolved_at"),
}
REQUIRED_UNIQUE_INDEXES = ("ux_trades_ledger_key", "ux_closed_trades_entry_order_id",
                           "lot_exit_allocations_pkey")


def schema_missing(cur) -> list:
    """Everything the new-version writer depends on that is absent or not
    usable (an index left INVALID or not unique counts as missing). Empty
    list = complete. Read-only."""
    missing = []
    for table, cols in REQUIRED_COLUMNS.items():
        cur.execute("SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = current_schema() AND table_name = %s", (table,))
        have = {r[0] for r in cur.fetchall()}
        if not have:
            missing.append(f"table {table}")
            continue
        missing += [f"{table}.{c}" for c in cols if c not in have]
    cur.execute("SELECT c.relname, i.indisunique, i.indisvalid FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = ANY(%s)",
                (list(REQUIRED_UNIQUE_INDEXES),))
    idx = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
    for name in REQUIRED_UNIQUE_INDEXES:
        u, v = idx.get(name, (False, False))
        if not (u and v):
            missing.append(f"index {name}" + ("" if name not in idx else " (not unique/valid)"))
    return missing
