"""Workstream B2-B4 (Decisions AI/AK): lot identity, exit allocation and
confirmed-only closure - pure logic, no I/O (the DB side is
bot/persistence/ledger_b.py).

Identity: a lot IS its entry order (`entry_order_id`). A position the bot
did not open (or whose entry order is unknown) gets a deterministic id
`adopt:<symbol>:<first buy order id>` derived from the broker's own order
history, so a restart derives the SAME id instead of creating a second lot
(AK §5). Its cost basis is only ever the broker's executions; if they can't
be attributed it is marked unresolved, never invented.

Allocation (AK §5, the chosen approach - "controlled cumulative updates"):
  * one allocation per (lot, exit order) holding the CUMULATIVE quantity of
    that exit order assigned to that lot, priced at the exit order's own
    cumulative broker VWAP (executions within one order are not attributable
    to individual lots, so the order's VWAP is the only honest price);
  * a newer observation of an exit order (higher cumulative filled_qty) adds
    only the increase, FIFO across lots with remaining capacity; a stale
    observation (lower cumulative qty) changes nothing;
  * an allocation is finalised when its exit order is terminal, and is then
    immutable (corrections only via the governed C mechanism);
  * never more than a lot's quantity, never more than the exit order's
    executed quantity - an excess is reported as unallocated, not forced.

PRICE CONVENTION (Decision AL §4) - order-level average, NOT execution-level
FIFO. When one exit order executes at several prices and its quantity is
split across lots, every lot's share of that order carries the order's
cumulative broker VWAP; the bot does not claim which individual execution
closed which lot (Alpaca does not attribute executions to lots). Quantities
are FIFO by lot; prices are per exit ORDER. Consequences, all tested:
  * quantity conservation: sum of allocations of an order = its executed qty
    (unless reported unallocated);
  * proceeds conservation: sum(qty x price) over an order's allocations =
    executed qty x VWAP = the broker's proceeds for that order, exactly;
  * while the order is working, a new observation re-prices ALL of that
    order's (non-final) allocations at the new cumulative VWAP, so earlier
    allocations never keep a stale average;
  * a lot can only close when every allocation is final (exit order
    terminal), so a closed trade never uses an average that can still move.
An execution-level FIFO split could give lot A the earlier executions' prices
and lot B the later ones; the per-lot P/L would differ from ours, the total
would not.
Closure: a closed trade exists only when the entry order is terminal, the
lot's confirmed allocations sum to its quantity and every one is finalised.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Dict, List, Optional, Tuple

from .order_resolver import OrderFill, vwap

LEDGER_VERSION = "b1"
ZERO = Decimal(0)


@dataclass
class Lot:
    entry_order_id: str
    symbol: str
    qty: Optional[Decimal]          # broker filled_qty of the entry (None = unresolved)
    avg_price: Optional[Decimal]    # broker filled_avg_price (None = unresolved)
    opened_at: Optional[str] = None
    entry_terminal: bool = False
    adopted: bool = False

    @property
    def resolved(self) -> bool:
        return self.qty is not None and self.qty > 0 and self.avg_price is not None


@dataclass
class Allocation:
    entry_order_id: str
    exit_order_id: str
    symbol: str
    qty: Decimal
    avg_price: Decimal
    leg_role: str
    filled_at: Optional[str] = None
    finalised: bool = False
    source: str = "resolver"
    ledger_version: str = LEDGER_VERSION

    @property
    def key(self) -> Tuple[str, str]:
        return (self.entry_order_id, self.exit_order_id)


def lot_from_entry(f: OrderFill) -> Lot:
    """A bot entry order -> its lot. Partial / cancelled-partial entries use the
    broker's executed quantity; a working entry is not terminal (no closure)."""
    return Lot(entry_order_id=f.order_id, symbol=f.symbol,
               qty=f.filled_qty if f.executed else None,
               avg_price=f.filled_avg_price if f.executed else None,
               opened_at=f.filled_at, entry_terminal=f.terminal and f.state != "unknown")


def adopted_lot_id(symbol: str, buy_orders: List[dict]) -> Optional[str]:
    """Deterministic id for an adopted position: the earliest filled buy order
    for the symbol in the broker's history. None if there is none."""
    filled = [o for o in buy_orders if (o.get("filled_qty") not in (None, "", "0", 0))]
    if not filled:
        return None
    first = min(filled, key=lambda o: (o.get("filled_at") or o.get("created_at") or "", o.get("id") or ""))
    return f"adopt:{symbol}:{first.get('id')}"


def when(x) -> Optional[datetime]:
    """Broker timestamp -> aware datetime (None if missing/unparsable).
    Chronology comes ONLY from execution timestamps, never from order ids."""
    if not x:
        return None
    if isinstance(x, datetime):
        return x if x.tzinfo else x.replace(tzinfo=timezone.utc)
    s = str(x).strip().replace("Z", "+00:00")
    if "." in s:
        head, rest = s.split(".", 1)
        tz = ""
        for sep in ("+", "-"):
            if sep in rest:
                i = rest.index(sep)
                rest, tz = rest[:i], rest[i:]
                break
        s = f"{head}.{(rest + '000000')[:6]}{tz or '+00:00'}"
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def eligible(lot: "Lot", exit_fill: OrderFill) -> bool:
    """Decision AM §2: a sell can only close shares bought BEFORE it executed.
    The lot's entry execution time must be known and not later than the exit
    order's execution time; unknown timing is ineligible (stays outstanding)."""
    lo, xo = when(lot.opened_at), when(exit_fill.filled_at)
    return lo is not None and xo is not None and lo <= xo


@dataclass
class AllocationResult:
    changes: List[Allocation] = field(default_factory=list)   # rows to upsert (cumulative values)
    unallocated: Decimal = ZERO                                # executed qty no lot could take
    stale: bool = False                                        # observation older than what is recorded
    problem: str = ""


def allocate_exit(lots: List[Lot], existing: List[Allocation], exit_fill: OrderFill) -> AllocationResult:
    """Assign an exit order's executions to lots (FIFO by opened_at, then id).
    `existing` = every recorded allocation for these lots (any exit order)."""
    res = AllocationResult()
    if exit_fill.state == "unknown" or not exit_fill.order_id:
        res.problem = f"exit order unknown: {exit_fill.problem}"
        return res
    if not exit_fill.executed:
        return res                                     # accepted-but-unfilled is not a trade
    mine = [a for a in existing if a.exit_order_id == exit_fill.order_id]
    recorded = sum((a.qty for a in mine), ZERO)
    total = exit_fill.filled_qty
    if any(a.finalised for a in mine):
        res.stale = True                               # immutable once finalised ...
        res.unallocated = max(ZERO, total - recorded)  # ... but what never found a lot stays OUTSTANDING
        if res.unallocated > 0:
            res.problem = (f"{res.unallocated} executed by {exit_fill.order_id} has no lot - OUTSTANDING "
                           "(finalised allocations do not clear it)")
        return res
    if total < recorded:
        res.stale = True
        res.problem = f"stale observation {total} < recorded {recorded}"
        return res
    extra = total - recorded
    by_lot: Dict[str, Decimal] = {}
    for a in existing:
        by_lot[a.entry_order_id] = by_lot.get(a.entry_order_id, ZERO) + a.qty
    order = sorted((l for l in lots if l.symbol == exit_fill.symbol and l.resolved and eligible(l, exit_fill)),
                   key=lambda l: (when(l.opened_at), l.entry_order_id))
    shares: Dict[str, Decimal] = {a.entry_order_id: a.qty for a in mine}
    for lot in order:
        if extra <= 0:
            break
        room = lot.qty - by_lot.get(lot.entry_order_id, ZERO)
        if room <= 0:
            continue
        take = min(room, extra)
        shares[lot.entry_order_id] = shares.get(lot.entry_order_id, ZERO) + take
        extra -= take
    res.unallocated = extra
    if extra > 0:
        res.problem = (f"{extra} executed by {exit_fill.order_id} has no eligible open lot "
                       "(bought before the sell executed, with room) - OUTSTANDING, not forced")
    for eid, q in shares.items():
        res.changes.append(Allocation(entry_order_id=eid, exit_order_id=exit_fill.order_id,
                                      symbol=exit_fill.symbol, qty=q, avg_price=exit_fill.filled_avg_price,
                                      leg_role=exit_fill.leg_role, filled_at=exit_fill.filled_at,
                                      finalised=exit_fill.terminal))
    return res


@dataclass
class ClosedTrade:
    entry_order_id: str
    symbol: str
    qty: Decimal
    entry_price: Decimal
    exit_price: Decimal
    pnl: Decimal
    pnl_pct: Decimal
    exit_reason: str
    exit_order_ids: List[str]
    entry_time: Optional[str]


REASON = {"stop": "stop_loss", "take_profit": "take_profit", "exit_manager": "exit_manager",
          "bot_sell": "bot_sell", "protection": "protection", "other": "other"}


def closure(lot: Lot, allocations: List[Allocation], reason_hint: Optional[str] = None) -> Optional[ClosedTrade]:
    """The lot's closed trade, or None while it isn't confirmed and complete."""
    if not lot.resolved or not lot.entry_terminal:
        return None
    mine = [a for a in allocations if a.entry_order_id == lot.entry_order_id]
    if not mine or not all(a.finalised for a in mine):
        return None
    q = sum((a.qty for a in mine), ZERO)
    if q != lot.qty:
        return None
    exit_px = vwap([(a.qty, a.avg_price) for a in mine])
    pnl = sum((a.qty * (a.avg_price - lot.avg_price) for a in mine), ZERO)
    basis = lot.avg_price * lot.qty
    parts: Dict[str, Decimal] = {}
    for a in sorted(mine, key=lambda a: (when(a.filled_at) is None, when(a.filled_at) or 0, a.exit_order_id)):
        r = REASON.get(a.leg_role, a.leg_role)
        parts[r] = parts.get(r, ZERO) + a.qty
    reason = _reason(parts, reason_hint)
    return ClosedTrade(entry_order_id=lot.entry_order_id, symbol=lot.symbol, qty=q, entry_price=lot.avg_price,
                       exit_price=exit_px, pnl=pnl, pnl_pct=(pnl / basis * 100) if basis else ZERO,
                       exit_reason=reason, exit_order_ids=sorted({a.exit_order_id for a in mine}),
                       entry_time=lot.opened_at)


BRACKET = ("stop_loss", "take_profit")


def _reason(parts: Dict[str, Decimal], hint: Optional[str]) -> str:
    """Consumers (pattern discovery) recognise broker bracket exits by the
    'auto_exit' prefix, as legacy rows were written; keep that meaning, but
    name the leg(s) that actually executed instead of guessing from price."""
    def label(keys):
        ks = [k for k in parts if k in keys]
        if len(ks) == 1 and len(parts) == 1:
            return ks[0]
        return "+".join(f"{k}({_fmt(parts[k])})" for k in ks)
    bracket = [k for k in parts if k in BRACKET]
    other = [k for k in parts if k not in BRACKET]
    out = []
    if other:
        out.append(hint or label(other))
    if bracket:
        out.append(f"auto_exit ({label(bracket)})")
    return " + ".join(out)


def _fmt(d: Decimal) -> str:
    return format(d.normalize(), "f")
