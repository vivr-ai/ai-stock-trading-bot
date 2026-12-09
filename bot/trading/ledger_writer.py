"""Workstream B (Decisions AI/AK): the ONE writer of new-version financial
records. Every exit path calls `on_exit` with the broker order id(s) that
executed; nothing here ever uses a market, decision or `last_fill` price.

  bot sell (_do_sell, L24)        provisional sell row (price NULL) + on_exit
  exit manager (_record_managed_exit)                                on_exit
  broker bracket fill (_log_auto_exit, L23)  on_exit(every filled sell since boundary)

on_exit resolves each exit order and the symbol's lots from the broker
(exact Decimals), allocates cumulatively, and hands ONE keyed op list to
Recorder.apply_ledger_ops (one transaction; journaled if the DB is down).
Exit orders that are not terminal yet stay in a small persisted pending list
and are re-resolved every cycle (`sync`) until finalised - confirmation
within one successful cycle after complete broker evidence (AK §8).

Lots are the filled BUY orders since the ledger boundary (the first start of
this version, persisted; AK §9 evidence boundary). A position held before
the boundary is an adopted lot with an unresolved cost basis: it gets no
invented closed trade.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Callable, Dict, Iterable, List, Optional

from . import lots as L
from .order_resolver import OrderFill, resolve_order

logger = logging.getLogger(__name__)


class LedgerWriter:
    def __init__(self, broker, recorder, env_tag: str, store_path: str,
                 clock: Callable[[], float] = time.time):
        self.broker, self.recorder, self.env_tag = broker, recorder, env_tag
        self.store_path, self.clock = store_path, clock
        self.state = self._load()
        if not self.state.get("boundary"):
            self.state["boundary"] = datetime.fromtimestamp(clock(), tz=timezone.utc).isoformat()
            self._save()
            logger.warning("LEDGER_B boundary set: %s (ledger_version %s)", self.state["boundary"],
                           L.LEDGER_VERSION)
        self.boundary = self.state["boundary"]
        self._schema_ok = False
        self.schema_problem = "not yet checked"

    # ---- Decision AL §7: never write against an incomplete schema ------------
    def schema_ready(self) -> bool:
        if self._schema_ok:
            return True
        missing = self.recorder.ledger_schema_missing()
        if missing is None:
            self.schema_problem = "ledger schema unreadable"
            return False
        if missing:
            self.schema_problem = "ledger schema incomplete: " + ", ".join(missing)
            logger.critical("LEDGER_B %s - financial writes held in the journal, new entries blocked",
                            self.schema_problem)
            return False
        self._schema_ok, self.schema_problem = True, ""
        logger.warning("LEDGER_B schema check: OK (ledger_version %s)", L.LEDGER_VERSION)
        return True

    def _apply(self, ops) -> bool:
        if not ops:
            return True
        if not self.schema_ready():
            self.recorder.journal_ledger_ops(ops)       # durable; applied on recovery
            return False
        return self.recorder.apply_ledger_ops(ops)

    # ---- durable pending list ------------------------------------------------
    def _load(self) -> dict:
        try:
            with open(self.store_path, encoding="utf-8") as f:
                d = json.load(f)
        except FileNotFoundError:
            d = {}
        d.setdefault("pending", {})
        return d

    def _save(self) -> None:
        os.makedirs(os.path.dirname(self.store_path) or ".", exist_ok=True)
        tmp = self.store_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.store_path)

    # ---- entry points ------------------------------------------------------------
    def sell_submitted(self, symbol: str, order_id: str, qty, requested_price, reason: str,
                       entry_path: str, sector: Optional[str] = None) -> None:
        """L24: an accepted sell is not a trade. Record it provisional - price
        NULL, the decision price kept apart - then resolve it."""
        op = {"op": "trade", "row": {
            "action": "sell", "symbol": symbol, "order_id": order_id,
            "qty": Decimal(str(qty)) if qty is not None else None, "price": None, "notional": None,
            "requested_price": Decimal(str(requested_price)) if requested_price is not None else None,
            "fill_confirmed": False, "status": "submitted", "reason": reason, "entry_path": entry_path,
            "sector": sector}}
        self._apply([op])
        self.on_exit(symbol, [order_id], hint=reason, entry_path=entry_path)

    # ---- Decision AL §5: unresolved financial recovery blocks NEW entries ----
    def entry_blocker(self):
        """(blocked, why) for Strategy.entry_blockers. Exits, protection, the
        lease and the account guard are never affected. Fails closed if the
        status can't be read. Raised as a critical alert by the strategy."""
        if not self.schema_ready():
            return True, self.schema_problem
        n = self.recorder.unresolved_ledger_ops()
        if n is None:
            return True, "financial recovery status unreadable"
        if n > 0:
            return True, (f"{n} financial ledger event(s) failed to apply - UNRESOLVED financial recovery, "
                          "operator review required (journal_events apply_error / ledger_op_refused)")
        return False, ""

    # ---- buys (Decision AL §3: exact precision, durable like every financial write) ----
    def buy_recorded(self, row: dict, fill) -> None:
        """The buy's trades row. Confirmed -> the broker's exact Decimal fill;
        provisional -> price/notional NULL (the decision price stays only in
        requested_price). Journaled as a ledger_op if the DB is down."""
        r = dict(row)
        r["action"] = "buy"
        r.setdefault("ts", datetime.now(timezone.utc).isoformat())   # survives journaling
        r["requested_price"] = Decimal(str(r["requested_price"])) if r.get("requested_price") is not None \
            else None
        for k in ("stop_price", "take_profit"):
            if r.get(k) is not None:
                r[k] = Decimal(str(r[k]))
        if fill.confirmed:
            r.update(price=fill.price_exact, qty=fill.qty_exact, notional=fill.notional_exact,
                     fill_confirmed=True, status=fill.status)
        else:
            r.update(price=None, notional=None, qty=Decimal(str(fill.requested_qty)), fill_confirmed=False,
                     status=fill.status)
        self._apply([{"op": "trade", "row": r}])

    def buy_confirmed(self, order_id: str, fill) -> None:
        self._apply([{"op": "confirm", "row": {
            "action": "buy", "order_id": order_id, "price": fill.price_exact, "qty": fill.qty_exact,
            "status": fill.status}}])

    def on_exit(self, symbol: str, exit_order_ids: Iterable[str], hint: Optional[str] = None,
                entry_path: Optional[str] = None) -> dict:
        ids = [i for i in dict.fromkeys(exit_order_ids) if i]
        for i in ids:
            self.state["pending"].setdefault(i, {"symbol": symbol, "hint": hint, "entry_path": entry_path})
        self._save()
        return self._process(symbol)

    def broker_side_exit(self, symbol: str) -> dict:
        """L23 path: the position vanished. Every filled sell for the symbol
        since the boundary is a candidate; already-finalised ones are no-ops."""
        snap = self.broker.symbol_orders_snapshot(symbol, after_iso=self.boundary)
        if not snap.ok:
            logger.warning("Broker-side exit %s: order history unreadable; will retry", symbol)
            self.state["pending"].setdefault(f"scan:{symbol}", {"symbol": symbol, "hint": None})
            self._save()
            return {"status": "deferred"}
        ids = [o.get("id") for o in snap.data or [] if o.get("side") == "sell"
               and (o.get("filled_qty") or 0) > 0]
        self.state["pending"].pop(f"scan:{symbol}", None)
        return self.on_exit(symbol, ids)

    def sync(self) -> None:
        """Every cycle: finish whatever is pending (delayed fills, DB outage)."""
        for sym in sorted({p["symbol"] for p in self.state["pending"].values()}):
            if f"scan:{sym}" in self.state["pending"]:
                self.broker_side_exit(sym)
            else:
                self._process(sym)

    # ---- the work ------------------------------------------------------------------
    def _lots(self, symbol: str) -> Optional[List[L.Lot]]:
        snap = self.broker.symbol_orders_snapshot(symbol, after_iso=self.boundary)
        if not snap.ok:
            return None
        out = []
        for o in snap.data or []:
            if o.get("side") != "buy" or not (o.get("filled_qty") or 0) > 0:
                continue
            f = resolve_order(self.broker, o.get("id"), self.env_tag)
            if f.state == "unknown":
                return None              # can't be sure of the lots: don't write
            out.append(L.lot_from_entry(f))
        return out

    def _process(self, symbol: str) -> dict:
        pend = {i: p for i, p in self.state["pending"].items()
                if p["symbol"] == symbol and not i.startswith("scan:")}
        if not pend:
            return {"status": "nothing"}
        if not self.schema_ready():
            return {"status": "deferred", "why": self.schema_problem}
        lots = self._lots(symbol)
        if lots is None:
            return {"status": "deferred", "why": "lots unreadable"}
        existing = self.recorder.load_ledger_allocations([l.entry_order_id for l in lots])
        if existing is None:
            return {"status": "deferred", "why": "allocations unreadable"}
        ops, done, touched, problems = [], [], set(), []
        for oid, meta in sorted(pend.items()):
            f = resolve_order(self.broker, oid, self.env_tag)
            if f.state == "unknown":
                problems.append(f"{oid}: {f.problem}")
                continue
            if f.executed:
                ops.append(self._trade_op(f, meta))
            res = L.allocate_exit(lots, existing, f)
            if res.problem and not res.stale:
                problems.append(res.problem)
            for a in res.changes:
                ops.append({"op": "alloc", "a": dict(a.__dict__)})
                touched.add(a.entry_order_id)
                existing = [x for x in existing if x.key != a.key] + [a]
            if f.complete:
                done.append(oid)
        hints = {meta.get("hint") for meta in pend.values() if meta.get("hint")}
        hint = next(iter(hints)) if len(hints) == 1 else None
        for lot in lots:
            if lot.entry_order_id in touched:
                ops.append({"op": "close_check", "lot": dict(lot.__dict__), "hint": hint, "extra": {}})
        applied = self._apply(ops)
        for oid in done:
            self.state["pending"].pop(oid, None)   # journaled ops are applied on recovery
        self._save()
        if problems:
            logger.error("LEDGER %s: %s", symbol, "; ".join(problems))
        return {"status": "applied" if applied else "journaled", "ops": len(ops), "done": done,
                "problems": problems}

    @staticmethod
    def _trade_op(f: OrderFill, meta: dict) -> dict:
        confirmed = f.complete and f.executed
        return {"op": "trade", "row": {
            "action": "sell", "symbol": f.symbol, "order_id": f.order_id,
            "qty": f.filled_qty if f.executed else f.qty,
            "price": f.filled_avg_price if confirmed else None,
            "notional": (f.filled_qty * f.filled_avg_price) if confirmed else None,
            "fill_confirmed": confirmed, "status": f.raw_status,
            "reason": meta.get("hint") or f"broker exit ({f.leg_role})",
            "entry_path": meta.get("entry_path") or f.leg_role}}
