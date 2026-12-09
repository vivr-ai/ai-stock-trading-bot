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

    def _apply(self, ops, hold: bool = True) -> str:
        """Decision AM §3: every financial op list ends in exactly one of
        applied / journaled (durable handover) / refused (UNRESOLVED, kept
        locally and blocking entries) / retryable|failed (kept and retried)."""
        if not ops:
            return "applied"
        if not self.schema_ready():
            st = self.recorder.journal_ledger_ops(ops)       # durable; applied on recovery
        else:
            st = self.recorder.apply_ledger_ops(ops)
        from ..persistence import ledger_b as _lb
        if st == "refused":
            lr = getattr(self.recorder, "last_ledger_result", None) or {}
            self.state.setdefault("unresolved", []).append({"ops": _lb.ops_to_json(ops),
                                                            "error": lr.get("error", "refused"),
                                                            "archive_id": lr.get("archive_id")})
            self._save()
        elif st in ("retryable", "failed") and hold:
            self.state.setdefault("held_ops", []).append(_lb.ops_to_json(ops))
            self._save()
        return st

    def retry_held(self) -> None:
        """Decision AN §2: each held op list leaves the durable queue ONLY after
        it was applied, durably journaled, or moved to the unresolved list -
        one at a time, persisted after each, so a crash loses nothing."""
        while self.state.get("held_ops"):
            ops = self.state["held_ops"][0]
            st = self._apply(ops, hold=False)
            if st not in ("applied", "journaled", "refused"):
                return                       # still not applicable: stays first in the queue
            self.state["held_ops"].pop(0)
            self._save()

    # ---- durable pending list ------------------------------------------------
    def _load(self) -> dict:
        self.load_problem = None
        try:
            with open(self.store_path, encoding="utf-8") as f:
                d = json.load(f)
        except FileNotFoundError:
            d = {}
        except (OSError, ValueError) as exc:
            # Decision AN §2: never silently start empty - keep the unreadable
            # file for review and block new entries until an operator resolves it.
            aside = f"{self.store_path}.unreadable-{int(self.clock())}"
            try:
                import shutil
                shutil.copy2(self.store_path, aside)
            except OSError:
                aside = self.store_path
            self.load_problem = f"ledger state unreadable ({exc}); preserved as {aside}"
            logger.critical("LEDGER_B %s - new entries blocked until resolved", self.load_problem)
            d = {"load_problem": self.load_problem}
            # Decision AO §1 (same rule): the marker replaces the unreadable file at
            # once, so a further restart can't mistake a missing file for clean state.
            try:
                tmp = self.store_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(d, f)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, self.store_path)
            except OSError as wexc:
                logger.critical("Could not write the ledger recovery marker (%s); unreadable file left", wexc)
        d.setdefault("pending", {})
        d.setdefault("held_ops", [])
        d.setdefault("unresolved", [])
        return d

    def _save(self) -> bool:
        try:
            os.makedirs(os.path.dirname(self.store_path) or ".", exist_ok=True)
            tmp = self.store_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.state, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.store_path)
            self.save_problem = None
            return True
        except Exception as exc:  # noqa: BLE001
            self.save_problem = f"ledger state could not be saved ({exc})"
            logger.critical("LEDGER_B %s - new entries blocked", self.save_problem)
            return False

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
        if getattr(self, "save_problem", None):
            return True, self.save_problem
        if self.state.get("load_problem"):
            return True, self.state["load_problem"]
        self._drop_resolved()
        held = len(self.state.get("held_ops", []))
        if held:
            return True, (f"{held} financial write(s) not yet applied or durably journaled - held for retry; "
                          "new entries blocked until they are")
        failed = [i for i, p in self.state["pending"].items() if p.get("handover_failed")]
        if failed:
            return True, (f"financial records for exit order(s) {failed} could be neither applied nor "
                          "journaled - new entries blocked until they are")
        local = len(self.state.get("unresolved", []))
        outstanding = [i for i, p in self.state["pending"].items() if p.get("outstanding")]
        if local:
            return True, (f"{local} financial ledger event(s) refused this run - UNRESOLVED financial "
                          "recovery, operator review required")
        if outstanding:
            return True, (f"exit order(s) {outstanding} have executed quantity with no eligible lot - "
                          "OUTSTANDING financial records, operator review required")
        if not self.schema_ready():
            return True, self.schema_problem
        n = self.recorder.unresolved_ledger_ops()
        if n is None:
            return True, "financial recovery status unreadable"
        if n > 0:
            return True, (f"{n} financial ledger event(s) failed to apply - UNRESOLVED financial recovery, "
                          "operator review required (journal_events apply_error / ledger_op_refused)")
        return False, ""

    def _drop_resolved(self) -> None:
        """Local UNRESOLVED / OUTSTANDING records clear ONLY when the operator's
        reviewed resolution is recorded in the DB (journal_events.resolved_at
        or ledger_outstanding.resolved_at) - one resolution point."""
        jids = [u.get("archive_id") for u in self.state.get("unresolved", []) if u.get("archive_id")]
        jids += [p["archive_id"] for p in self.state["pending"].values() if p.get("archive_id")]
        xids = [i for i, p in self.state["pending"].items() if p.get("outstanding") or p.get("unresolved")]
        if not jids and not xids:
            return
        res = self.recorder.resolutions(jids, xids) if hasattr(self.recorder, "resolutions") else None
        if not res:
            return
        before = (len(self.state.get("unresolved", [])), len(self.state["pending"]))
        self.state["unresolved"] = [u for u in self.state.get("unresolved", [])
                                    if not (u.get("archive_id") and res["journal"].get(u["archive_id"]))]
        for i in xids:
            p = self.state["pending"].get(i) or {}
            if (p.get("outstanding") and res["outstanding"].get(i)) or \
                    (p.get("unresolved") and p.get("archive_id") and res["journal"].get(p["archive_id"])):
                self.state["pending"].pop(i, None)
        if (len(self.state["unresolved"]), len(self.state["pending"])) != before:
            self._save()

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
        self._apply(hold=False, ops=[{"op": "confirm", "row": {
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
        self.retry_held()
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
                if p["symbol"] == symbol and not i.startswith("scan:") and not p.get("unresolved")}
        if not pend:
            return {"status": "nothing"}
        if not self.schema_ready():
            return {"status": "deferred", "why": self.schema_problem}
        lots = self._lots(symbol)
        if lots is None:
            return {"status": "deferred", "why": "lots unreadable"}
        from ..persistence import ledger_b as _lb
        fills, problems = [], []
        for oid, meta in pend.items():
            f = resolve_order(self.broker, oid, self.env_tag)
            if f.state == "unknown":
                problems.append(f"{oid}: {f.problem}")       # stays pending, unknown stays unknown
                continue
            fills.append((f, meta))
        # execution-time order (Decision AM §2), never id order
        fills.sort(key=lambda fm: (L.when(fm[0].filled_at) is None, L.when(fm[0].filled_at) or 0,
                                   fm[0].order_id))
        ops = [self._trade_op(f, meta) for f, meta in fills if f.executed]
        hints = {meta.get("hint") for _, meta in fills if meta.get("hint")}
        executed = [f for f, _ in fills if f.executed]
        if executed:
            ops.append({"op": "allocate", "symbol": symbol, "lots": [_lb.lot_to_json(l) for l in lots],
                        "exits": [_lb.fill_to_json(f) for f in executed],
                        "hint": next(iter(hints)) if len(hints) == 1 else None, "extra": {}})
        status = self._apply(ops, hold=False) if ops else "applied"
        outstanding = (getattr(self.recorder, "last_ledger_result", None) or {}).get("outstanding", {}) \
            if status == "applied" else {}
        done = []
        for f, meta in fills:
            p = self.state["pending"][f.order_id]
            if status == "refused":
                p["unresolved"] = True                       # kept visible; never silently dropped
                p["archive_id"] = (getattr(self.recorder, "last_ledger_result", None) or {}).get("archive_id")
            elif f.order_id in outstanding:
                p["outstanding"] = outstanding[f.order_id]   # explicitly outstanding, not forced
            elif status in ("applied", "journaled") and f.complete:
                done.append(f.order_id)                      # applied, or durably handed over
            if status in ("failed", "retryable"):
                p["handover_failed"] = True                  # blocks entries until it succeeds
            elif status in ("applied", "journaled"):
                p.pop("handover_failed", None)
        for oid in done:
            self.state["pending"].pop(oid, None)
        self._save()
        if problems or outstanding:
            logger.error("LEDGER %s: %s", symbol, "; ".join(problems + [f"{k} outstanding {v}"
                                                                         for k, v in outstanding.items()]))
        return {"status": status, "ops": len(ops), "done": done, "problems": problems,
                "outstanding": outstanding}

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
