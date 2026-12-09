"""Workstream B1 (Decisions AI/AK): one broker order/fill resolver.

Every financial record the bot writes about an execution comes from here:
the broker's own order (GET /orders/{id}), read as exact Decimals from the
JSON strings Alpaca returns - never a float, never rounded, never a market
or decision price standing in for an execution price.

Status vocabulary (`OrderFill.state`):
  unfilled   working, nothing executed yet
  partial    working, some quantity executed (more may follow)
  filled     terminal, fully executed
  cancelled  terminal, cancelled/expired; `filled_qty` may be > 0 (a cancelled partial)
  rejected   terminal, nothing executed
  replaced   terminal for THIS id; executions (if any) continue on `replaced_by`
  unknown    unreadable or contradictory - no financial write may be based on it

`done_for_day` is deliberately NOT terminal (a GTC order can resume next
session), matching bot/trading/fills.py.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import List, Optional

# Decision AM §1/§4 status audit (Alpaca order lifecycle):
#   terminal: filled, canceled, expired, rejected, replaced
#   NOT terminal: done_for_day (a GTC order can resume next session),
#   stopped (a trade is guaranteed but has NOT occurred yet), suspended,
#   calculated (filled for the day, not settled), pending_* (in flight).
TERMINAL_RAW = {"filled", "canceled", "cancelled", "expired", "rejected", "replaced"}
WORKING_RAW = {"new", "accepted", "pending_new", "accepted_for_bidding", "held", "partially_filled",
               "pending_cancel", "pending_replace", "done_for_day", "calculated", "suspended", "stopped"}
STOP_TYPES = {"stop", "stop_limit", "trailing_stop"}


def norm(x) -> str:
    """'OrderSide.SELL' / OrderSide.SELL / 'sell' -> 'sell'. The L23 fix:
    `str()` of an alpaca-py (str, Enum) is 'OrderSide.SELL' on Python 3.11+,
    so a plain str() comparison never matched."""
    v = getattr(x, "value", x)
    s = str(v or "").strip().lower()
    return s.split(".")[-1]


norm_side = norm
norm_status = norm


class Malformed(ValueError):
    """A broker value that is present but not a finite number."""


def dec(x) -> Optional[Decimal]:
    """Exact Decimal from a broker value (str preferred). Floats go through
    repr so 48.53 stays 48.53. None/'' -> None. Anything present but not a
    finite number (garbage, NaN, Infinity) -> None as well; use `dec_strict`
    where the caller must tell "missing" from "malformed"."""
    try:
        return dec_strict(x)
    except Malformed:
        return None


def dec_strict(x) -> Optional[Decimal]:
    """None/'' -> None (missing). Present but malformed or non-finite -> raises
    Malformed (Decision AM §4: unknown must stay unknown, never become 0)."""
    if x is None or x == "":
        return None
    if isinstance(x, bool):
        raise Malformed(f"boolean {x!r}")
    try:
        d = x if isinstance(x, Decimal) else (Decimal(repr(x)) if isinstance(x, float) else Decimal(str(x).strip()))
    except (InvalidOperation, ValueError, TypeError):
        raise Malformed(f"not a number: {x!r}") from None
    if not d.is_finite():
        raise Malformed(f"non-finite: {x!r}")
    return d


@dataclass
class OrderFill:
    order_id: str
    state: str                              # see module docstring
    raw_status: str = ""
    client_order_id: str = ""
    symbol: str = ""
    side: str = ""
    qty: Optional[Decimal] = None
    filled_qty: Decimal = Decimal(0)
    filled_avg_price: Optional[Decimal] = None
    filled_at: Optional[str] = None
    leg_role: str = "other"                 # entry | stop | take_profit | exit_manager | protection | bot_sell | other
    replaced_by: Optional[str] = None
    parent_id: Optional[str] = None
    terminal: bool = False
    problem: str = ""
    legs: List["OrderFill"] = field(default_factory=list)

    @property
    def executed(self) -> bool:
        return (self.state != "unknown" and self.filled_qty > 0 and self.filled_avg_price is not None
                and self.filled_avg_price > 0)

    @property
    def complete(self) -> bool:
        """No more executions can arrive for this id, and the numbers are usable."""
        return self.terminal and self.state != "unknown"


def leg_role(o: dict, env_tag: Optional[str] = None, parent_id: Optional[str] = None) -> str:
    side = norm(o.get("side"))
    if side == "buy":
        return "entry"
    cid = o.get("client_order_id") or ""
    typ = norm(o.get("type") or o.get("order_type"))
    if env_tag and cid.startswith((f"{env_tag}R-", f"{env_tag}X-")):
        return "exit_manager"
    if env_tag and cid.startswith(f"{env_tag}P-"):
        return "stop" if typ in STOP_TYPES else ("take_profit" if typ == "limit" else "protection")
    role = norm(o.get("group_role"))
    if role == "stop_loss" or typ in STOP_TYPES:
        return "stop"
    if role == "take_profit" or (typ == "limit" and (o.get("group_id") or o.get("parent_id") or parent_id
                                                       or norm(o.get("order_class")) in ("bracket", "oco"))):
        return "take_profit"
    if typ == "market":
        return "bot_sell"
    return "other"


def from_order(o: Optional[dict], env_tag: Optional[str] = None, parent_id: Optional[str] = None) -> OrderFill:
    """Interpret ONE broker order dict (raw JSON). Never raises."""
    if not o:
        return OrderFill(order_id="", state="unknown", problem="order not readable")
    oid = str(o.get("id") or "")
    raw = norm_status(o.get("status"))
    problem = ""
    try:
        qty = dec_strict(o.get("qty"))
        fq = dec_strict(o.get("filled_qty"))
        fap = dec_strict(o.get("filled_avg_price"))
    except Malformed as exc:
        qty = fq = fap = None
        problem = f"malformed broker value ({exc})"
    if not problem and fq is None:
        problem = "filled_qty missing"
    f = OrderFill(order_id=oid, state="unknown", raw_status=raw,
                  client_order_id=o.get("client_order_id") or "", symbol=o.get("symbol") or "",
                  side=norm_side(o.get("side")), qty=qty, filled_qty=fq if fq is not None else Decimal(0),
                  filled_avg_price=fap, filled_at=o.get("filled_at"), leg_role=leg_role(o, env_tag, parent_id),
                  replaced_by=o.get("replaced_by"), parent_id=parent_id or o.get("parent_id"))
    if problem:
        f.problem = problem
        f.legs = [from_order(l, env_tag, parent_id=oid) for l in (o.get("legs") or [])]
        return f
    f.legs = [from_order(l, env_tag, parent_id=oid) for l in (o.get("legs") or [])]
    # Contradictions -> unknown (no financial write may rest on them).
    if not oid:
        f.problem = "order id missing"
        return f
    if fq < 0 or (qty is not None and fq > qty):
        f.problem = f"filled_qty {fq} outside 0..{qty}"
        return f
    if qty is not None and qty <= 0:
        f.problem = f"qty {qty} not positive"
        return f
    if fap is not None and fap <= 0:
        f.problem = f"filled_avg_price {fap} not positive"
        return f
    if fq > 0 and fap is None:
        f.problem = f"filled_qty {fq} but no filled_avg_price"
        return f
    if raw == "filled" and fq <= 0:
        f.problem = "status filled but filled_qty 0"
        return f
    if raw in TERMINAL_RAW:
        f.terminal = True
        f.state = {"filled": "filled", "rejected": "rejected", "replaced": "replaced"}.get(raw, "cancelled")
        if raw == "rejected" and fq > 0:
            f.state, f.terminal, f.problem = "unknown", False, "rejected with executions"
        return f
    if raw in WORKING_RAW:
        f.state = "partial" if fq > 0 else "unfilled"
        return f
    f.problem = f"unrecognised status {raw!r}"
    return f


def resolve_order(broker, order_id: str, env_tag: Optional[str] = None) -> OrderFill:
    """GET one order by Alpaca id. ok=False / missing -> state 'unknown'."""
    if not order_id:
        return OrderFill(order_id="", state="unknown", problem="no order id")
    get = getattr(broker, "order_snapshot", None)
    if get is None:
        return OrderFill(order_id=order_id, state="unknown", problem="broker has no order_snapshot")
    try:
        snap = get(order_id)
    except Exception as exc:  # noqa: BLE001
        return OrderFill(order_id=order_id, state="unknown", problem=str(exc))
    if not snap.ok or not snap.data:
        return OrderFill(order_id=order_id, state="unknown", problem=snap.error or "not found")
    f = from_order(snap.data, env_tag)
    if f.order_id and f.order_id != order_id:
        f.state, f.problem = "unknown", f"asked for {order_id}, broker returned {f.order_id}"
    return f


def vwap(parts) -> Optional[Decimal]:
    """Quantity-weighted average of (qty, price) Decimal pairs; None if no quantity."""
    q = sum((p[0] for p in parts), Decimal(0))
    if q <= 0:
        return None
    return sum((p[0] * p[1] for p in parts), Decimal(0)) / q
