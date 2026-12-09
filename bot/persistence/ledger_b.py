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

from decimal import Decimal
from typing import Any, Dict, Optional

from ..trading.lots import LEDGER_VERSION, Allocation, ClosedTrade

TRADE_COLS = ("ts", "action", "symbol", "qty", "price", "notional", "stop_price", "take_profit",
              "sentiment_score", "sentiment_label", "headline_count", "positive_headlines",
              "negative_headlines", "reason", "rationale", "dry_run", "order_id", "status", "sector",
              "market_regime", "entry_path", "strategy_version", "requested_price", "fill_confirmed",
              "ledger_key")


class Contradiction(RuntimeError):
    """Decision AM §3: two confirmed financial facts disagree. Never resolved
    by ON CONFLICT - the transaction rolls back and the event becomes
    UNRESOLVED financial recovery (entries blocked, operator alerted)."""


class Retryable(RuntimeError):
    """Not applicable yet (e.g. the row to confirm hasn't been written - it may
    be awaiting journal replay). Never counted as success; retried later."""


def _same(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return Decimal(str(a)) == Decimal(str(b))


def _insert_trade_sql(cols) -> str:
    return (f"INSERT INTO trades ({', '.join(cols)}) VALUES ({', '.join('%(' + c + ')s' for c in cols)}) "
            "ON CONFLICT (ledger_key) WHERE ledger_key IS NOT NULL DO NOTHING RETURNING id")


def trade_key(action: str, order_id: str) -> str:
    return f"{action}:{order_id}"


def upsert_trade(cur, row: Dict[str, Any]) -> Optional[int]:
    """`row` needs action, symbol, order_id; price is the broker fill (or None
    while provisional - never a decision or market price). Provisional ->
    confirmed upgrades; confirmed rows are never rewritten; a confirmed row
    that DISAGREES with a new confirmed observation raises Contradiction."""
    r = {"qty": None, "price": None, "notional": None, "fill_confirmed": False, "dry_run": False, **row}
    if r["fill_confirmed"] and r["price"] is None and r["qty"] not in (0, None):
        raise ValueError("a confirmed trade row with executed quantity needs the broker fill price")
    r["ledger_key"] = trade_key(r["action"], r["order_id"])
    unknown = set(r) - set(TRADE_COLS)
    if unknown:
        raise ValueError(f"unknown trade columns {sorted(unknown)}")
    cols = [c for c in TRADE_COLS if c in r]
    cur.execute(_insert_trade_sql(cols), r)
    got = cur.fetchone()
    if got:
        return got[0]
    cur.execute("SELECT id, price, qty, fill_confirmed FROM trades WHERE ledger_key = %s FOR UPDATE",
                (r["ledger_key"],))
    tid, price, qty, confirmed = cur.fetchone()
    if not r["fill_confirmed"]:
        return tid                                   # provisional observation: never downgrades
    if confirmed:
        if not (_same(price, r["price"]) and _same(qty, r["qty"])):
            raise Contradiction(f"trade {r['ledger_key']}: confirmed {qty} @ {price} vs new {r['qty']} @ "
                                f"{r['price']}")
        return tid
    cur.execute("UPDATE trades SET qty = %(qty)s, price = %(price)s, notional = %(notional)s, "
                "status = %(status)s, fill_confirmed = TRUE WHERE id = %(id)s",
                dict(r, id=tid, status=r.get("status")))
    return tid


def confirm_trade(cur, action: str, order_id: str, price, qty, status: str) -> int:
    """In-place confirmation of a provisional row. 0 rows updated is NOT
    success (Decision AM added check 2): an absent row -> Retryable; an
    already-confirmed row must match exactly, else Contradiction."""
    key = trade_key(action, order_id)
    cur.execute("UPDATE trades SET price = %(price)s, qty = %(qty)s, notional = %(price)s * %(qty)s, "
                "status = %(status)s, fill_confirmed = TRUE "
                "WHERE ledger_key = %(k)s AND fill_confirmed IS NOT TRUE",
                dict(k=key, price=price, qty=qty, status=status))
    if cur.rowcount == 1:
        return 1
    cur.execute("SELECT price, qty, fill_confirmed FROM trades WHERE ledger_key = %s FOR UPDATE", (key,))
    row = cur.fetchone()
    if row is None:
        raise Retryable(f"{key}: no row to confirm yet (not written, or awaiting journal replay)")
    if not (_same(row[0], price) and _same(row[1], qty)):
        raise Contradiction(f"{key}: confirmed {row[1]} @ {row[0]} vs new {qty} @ {price}")
    return 0


def upsert_allocation(cur, a: Allocation) -> str:
    """inserted | updated | stale | same. A finalised allocation that differs
    from a new observation raises Contradiction."""
    cur.execute("SELECT qty, avg_price, finalised FROM lot_exit_allocations "
                "WHERE entry_order_id = %s AND exit_order_id = %s FOR UPDATE",
                (a.entry_order_id, a.exit_order_id))
    row = cur.fetchone()
    if row is None:
        cur.execute("INSERT INTO lot_exit_allocations (entry_order_id, exit_order_id, symbol, qty, avg_price, "
                    "filled_at, leg_role, source, finalised, ledger_version) VALUES (%(entry_order_id)s, "
                    "%(exit_order_id)s, %(symbol)s, %(qty)s, %(avg_price)s, %(filled_at)s, %(leg_role)s, "
                    "%(source)s, %(finalised)s, %(ledger_version)s)", dict(a.__dict__))
        return "inserted"
    qty, avg, fin = row
    if fin:
        if _same(qty, a.qty) and _same(avg, a.avg_price):
            return "same"
        raise Contradiction(f"allocation {a.entry_order_id}/{a.exit_order_id}: finalised {qty} @ {avg} vs "
                            f"new {a.qty} @ {a.avg_price}")
    if a.qty < qty:
        return "stale"                               # older observation: never reduces
    cur.execute("UPDATE lot_exit_allocations SET qty = %s, avg_price = %s, finalised = %s, "
                "filled_at = COALESCE(%s, filled_at), updated_at = now() "
                "WHERE entry_order_id = %s AND exit_order_id = %s",
                (a.qty, a.avg_price, a.finalised, a.filled_at, a.entry_order_id, a.exit_order_id))
    return "updated"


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


def insert_closed(cur, ct: ClosedTrade, extra: Optional[Dict[str, Any]] = None) -> Optional[int]:
    """One closed trade per lot. An existing one that disagrees with the
    recomputed closure raises Contradiction (never silently kept)."""
    e = {"buy_reason": None, "sector": None, "strategy_version": None, **(extra or {})}
    cur.execute(INSERT_CLOSED, {**ct.__dict__, **e, "ledger_version": LEDGER_VERSION})
    got = cur.fetchone()
    if got:
        return got[0]
    cur.execute("SELECT qty, entry_price, exit_price, pnl, exit_order_ids FROM closed_trades "
                "WHERE entry_order_id = %s", (ct.entry_order_id,))
    q, ep, xp, pnl, xids = cur.fetchone()
    if not (_same(q, ct.qty) and _same(ep, ct.entry_price) and _same(xp, ct.exit_price)
            and _same(pnl, ct.pnl) and sorted(xids or []) == sorted(ct.exit_order_ids)):
        raise Contradiction(f"closed trade for lot {ct.entry_order_id} differs from the recomputed closure")
    return None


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
        elif o["op"] == "allocate":
            out = _allocate_in_txn(cur, o)
            done["allocs"] += out["allocs"]
            done["closed"] += out["closed"]
            done.setdefault("outstanding", {}).update(out["outstanding"])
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


def fill_to_json(f) -> dict:
    return {"order_id": f.order_id, "state": f.state, "raw_status": f.raw_status,
            "client_order_id": f.client_order_id, "symbol": f.symbol, "side": f.side,
            "qty": _enc(f.qty), "filled_qty": _enc(f.filled_qty), "filled_avg_price": _enc(f.filled_avg_price),
            "filled_at": f.filled_at, "leg_role": f.leg_role, "terminal": f.terminal}


def lot_to_json(lot) -> dict:
    return {k: _enc(v) for k, v in lot.__dict__.items()}


def _fill_from_json(d: dict):
    from ..trading.order_resolver import OrderFill
    return OrderFill(order_id=d["order_id"], state=d["state"], raw_status=d.get("raw_status", ""),
                     client_order_id=d.get("client_order_id", ""), symbol=d["symbol"], side=d.get("side", ""),
                     qty=_D(d["qty"]) if d.get("qty") is not None else None,
                     filled_qty=_D(d["filled_qty"]), filled_avg_price=_D(d["filled_avg_price"])
                     if d.get("filled_avg_price") is not None else None, filled_at=d.get("filled_at"),
                     leg_role=d.get("leg_role", "other"), terminal=bool(d.get("terminal")))


def _allocate_in_txn(cur, o) -> dict:
    """Decision AM §3: read, allocate, write and check in ONE transaction,
    serialised per symbol (advisory lock) so competing writers (sync, exit
    manager, detect_exits, replay) can't interleave. Exits are applied in
    execution-time order. Quantity and proceeds invariants are enforced here;
    a breach raises and rolls everything back."""
    sym = o["symbol"]
    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"ledger:{sym}",))
    lots = [_lots.Lot(**_dec_lot(d)) for d in o["lots"]]
    exits = sorted((_fill_from_json(d) for d in o["exits"]),
                   key=lambda f: (_lots.when(f.filled_at) is None, _lots.when(f.filled_at) or 0, f.order_id))
    lot_ids = [l.entry_order_id for l in lots]
    exit_ids = [f.order_id for f in exits]
    cur.execute("SELECT entry_order_id, exit_order_id, symbol, qty, avg_price, leg_role, filled_at::text, "
                "finalised, source, ledger_version FROM lot_exit_allocations "
                "WHERE symbol = %s OR entry_order_id = ANY(%s) OR exit_order_id = ANY(%s) FOR UPDATE",
                (sym, lot_ids, exit_ids))
    existing = [_lots.Allocation(entry_order_id=r[0], exit_order_id=r[1], symbol=r[2], qty=r[3],
                                 avg_price=r[4], leg_role=r[5], filled_at=r[6], finalised=r[7], source=r[8],
                                 ledger_version=r[9]) for r in cur.fetchall()]
    out = {"allocs": 0, "closed": 0, "outstanding": {}}
    touched = set()
    for f in exits:
        res = _lots.allocate_exit(lots, existing, f)
        if res.unallocated > 0:
            out["outstanding"][f.order_id] = str(res.unallocated)
            # Decision AN: durable, in this same transaction; never reduced here
            cur.execute("INSERT INTO ledger_outstanding (exit_order_id, symbol, qty, executed_qty) "
                        "VALUES (%s, %s, %s, %s) ON CONFLICT (exit_order_id) DO UPDATE SET "
                        "qty = GREATEST(ledger_outstanding.qty, EXCLUDED.qty), "
                        "executed_qty = GREATEST(ledger_outstanding.executed_qty, EXCLUDED.executed_qty), "
                        "last_seen = now(), "
                        # Decision AO §2: newer broker evidence that materially INCREASES the
                        # unresolved quantity (or the executed quantity) reopens a reviewed
                        # resolution; an identical observation leaves it closed.
                        "resolved_at = CASE WHEN EXCLUDED.qty > ledger_outstanding.qty "
                        "  OR EXCLUDED.executed_qty > ledger_outstanding.executed_qty THEN NULL "
                        "  ELSE ledger_outstanding.resolved_at END, "
                        "resolution = CASE WHEN ledger_outstanding.resolved_at IS NOT NULL AND "
                        "  (EXCLUDED.qty > ledger_outstanding.qty OR EXCLUDED.executed_qty > "
                        "   ledger_outstanding.executed_qty) THEN coalesce(ledger_outstanding.resolution, '') || "
                        "  ' | REOPENED ' || now()::text || ': outstanding ' || ledger_outstanding.qty::text || "
                        "  ' -> ' || EXCLUDED.qty::text ELSE ledger_outstanding.resolution END",
                        (f.order_id, sym, res.unallocated, f.filled_qty))
        for a in res.changes:
            if upsert_allocation(cur, a) in ("inserted", "updated"):
                out["allocs"] += 1
            existing = [x for x in existing if x.key != a.key] + [a]
            touched.add(a.entry_order_id)
    # invariants, inside the transaction
    for lot in lots:
        tot = sum((a.qty for a in existing if a.entry_order_id == lot.entry_order_id), _D(0))
        if lot.qty is not None and tot > lot.qty:
            raise Contradiction(f"lot {lot.entry_order_id}: allocated {tot} > lot qty {lot.qty}")
    for f in exits:
        mine = [a for a in existing if a.exit_order_id == f.order_id]
        q = sum((a.qty for a in mine), _D(0))
        if q > f.filled_qty:
            raise Contradiction(f"exit {f.order_id}: allocated {q} > executed {f.filled_qty}")
        prices = {a.avg_price for a in mine}
        if len(prices) > 1:
            raise Contradiction(f"exit {f.order_id}: its allocations carry different prices {sorted(prices)}")
        if mine and q == f.filled_qty and f.executed and next(iter(prices)) != f.filled_avg_price:
            raise Contradiction(f"exit {f.order_id}: allocated at {next(iter(prices))}, broker VWAP "
                                f"{f.filled_avg_price}")
        # proceeds conservation (order-level VWAP): sum(qty x price) == allocated qty x VWAP
        if mine and sum((a.qty * a.avg_price for a in mine), _D(0)) != q * next(iter(prices)):
            raise Contradiction(f"exit {f.order_id}: proceeds not conserved")
    # every lot these exits touch is re-checked (an unchanged allocation still
    # has to agree with any closed trade already recorded)
    touched |= {a.entry_order_id for a in existing if a.exit_order_id in exit_ids}
    for lot in lots:
        if lot.entry_order_id in touched or o.get("close_all"):
            ct = _lots.closure(lot, existing, o.get("hint"))
            if ct is not None and insert_closed(cur, ct, o.get("extra")) is not None:
                out["closed"] += 1
    return out


def _dec_lot(d: dict) -> dict:
    r = dict(d)
    for k in ("qty", "avg_price"):
        if r.get(k) is not None:
            r[k] = _D(str(r[k]))
    return r


def ack_applied(cur, entry) -> None:
    """The journal acknowledgement, in the same transaction as the business
    writes. A different payload under the same journal id is a
    Contradiction, never silently accepted."""
    payload = _json.dumps(entry["payload"], default=str)
    cur.execute("INSERT INTO journal_events (id, journaled_at, kind, payload, applied_at) "
                "VALUES (%s, %s, %s, %s::jsonb, now()) ON CONFLICT (id) DO NOTHING RETURNING id",
                (entry["id"], entry["ts"], entry["kind"], payload))
    if cur.fetchone():
        return
    cur.execute("SELECT payload = %s::jsonb, kind FROM journal_events WHERE id = %s FOR UPDATE",
                (payload, entry["id"]))
    same, kind = cur.fetchone()
    if not same or kind != entry["kind"]:
        raise Contradiction(f"journal entry {entry['id']}: stored payload differs from the replayed one")
    cur.execute("UPDATE journal_events SET applied_at = now() WHERE id = %s AND applied_at IS NULL",
                (entry["id"],))


def apply_journal_entry(cur, entry) -> dict:
    """One journaled 'ledger_op' entry: business writes + applied ack in the
    caller's single transaction. Decision AN §2: an entry already APPLIED with
    the identical payload is a true no-op - checked first, so its business ops
    are never re-executed against a ledger that later fills have advanced."""
    cur.execute("SELECT applied_at IS NOT NULL, payload = %s::jsonb FROM journal_events WHERE id = %s FOR UPDATE",
                (_json.dumps(entry["payload"], default=str), entry["id"]))
    row = cur.fetchone()
    if row is not None and row[0]:
        if row[1]:
            return {"noop": True}
        raise Contradiction(f"journal entry {entry['id']}: stored payload differs from the replayed one")
    done = apply_ops(cur, entry["payload"]["ops"])
    ack_applied(cur, entry)
    return done


# ---- Decision AL §7: the writer refuses to run on an incomplete schema --------
REQUIRED_COLUMNS = {
    "trades": ("ledger_key",),
    "closed_trades": ("entry_order_id", "exit_order_ids", "ledger_version"),
    "lot_exit_allocations": ("entry_order_id", "exit_order_id", "symbol", "qty", "avg_price", "filled_at",
                             "leg_role", "source", "finalised", "ledger_version"),
    "journal_events": ("applied_at", "resolved_at"),
    "ledger_outstanding": ("exit_order_id", "symbol", "qty", "executed_qty", "resolved_at", "resolution"),
}
# Decision AM added check 4: indexes are validated by WHAT they enforce
# (table, exact column list, uniqueness, validity, partial predicate), never
# by name alone.
REQUIRED_UNIQUE = (
    ("trades", ("ledger_key",), "ledger_key IS NOT NULL"),
    ("closed_trades", ("entry_order_id",), "entry_order_id IS NOT NULL"),
    ("lot_exit_allocations", ("entry_order_id", "exit_order_id"), None),
    ("ledger_outstanding", ("exit_order_id",), None),
)


def _norm_pred(p):
    return " ".join((p or "").replace("(", " ").replace(")", " ").split()).lower() or None


def schema_missing(cur) -> list:
    """Everything the new-version writer depends on that is absent or not
    usable. Empty list = complete. Read-only."""
    missing = []
    for table, cols in REQUIRED_COLUMNS.items():
        cur.execute("SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = current_schema() AND table_name = %s", (table,))
        have = {r[0] for r in cur.fetchall()}
        if not have:
            missing.append(f"table {table}")
            continue
        missing += [f"{table}.{c}" for c in cols if c not in have]
    for table, cols, pred in REQUIRED_UNIQUE:
        cur.execute(
            """SELECT ARRAY(SELECT a.attname FROM unnest(i.indkey) WITH ORDINALITY k(attnum, n)
                            JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
                            ORDER BY k.n)::text[],
                      i.indisunique, i.indisvalid, i.indisready, pg_get_expr(i.indpred, i.indrelid),
                      i.indexprs IS NOT NULL
                 FROM pg_index i JOIN pg_class t ON t.oid = i.indrelid
                 JOIN pg_namespace ns ON ns.oid = t.relnamespace
                WHERE t.relname = %s AND ns.nspname = current_schema()""", (table,))
        ok = any(list(c) == list(cols) and u and v and rdy and not exprs and _norm_pred(p) == _norm_pred(pred)
                 for c, u, v, rdy, p, exprs in cur.fetchall())
        if not ok:
            where = f" WHERE {pred}" if pred else ""
            missing.append(f"unique index on {table}({', '.join(cols)}){where}")
    return missing
