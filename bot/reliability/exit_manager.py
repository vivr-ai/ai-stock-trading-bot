"""Stage 6b: exit state machine (Reliability plan v3), behind EXIT_MANAGER_ENABLED.

One exit per position, closed by REPRICING the bracket's take-profit leg to a
marketable limit while the stop leg stays held. Only when that path can't be
used does it fall back to cancel -> confirm -> sell, and a failed sell hands
the position straight back to the protection manager.

Facts this relies on (Stage 6a, real staging account, 9-10 Nov):
  * PATCH /orders/{id} on a working take-profit: 200 'new'; old order becomes
    'replaced' with replaced_by; the stop stays 'held' until the new TP fills,
    then OCO cancels it.
  * qty can't be changed on advanced orders (422) -> partial fills and
    quantity mismatches go to the fallback, never to a PATCH.
  * a second replace on an already-replaced ID is 422 -> we always act on the
    LIVE order (re-read every step; never a cached ID).
  * after a replace the open-orders list no longer shows the held stop; it is
    in the symbol's full history -> every step reads that history.
  * a cancel sent outside market hours is processed later and takes the
    linked stop with it -> the manager only acts in market hours.

The live state is REBUILT FROM ALPACA on every step; local fields only hold
timers and counters. Every transition is journalled. Nothing here changes
entry rules, sizing, stops or limits: it only changes HOW a decided exit is
executed.
"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Dict, List, Optional

from ..trading.alpaca_client import OrderOutcomeUnknown, OrderRejected, WORKING_STATUSES
from ..trading.order_ids import attempts_at_broker, order_id, position_ref, prefix_for

logger = logging.getLogger(__name__)

EXIT_REQUESTED, REPRICING, EXIT_WORKING = "EXIT_REQUESTED", "REPRICING", "EXIT_WORKING"
FALLBACK_CANCEL, SELLING, RESTORE_PROTECTION = "FALLBACK_CANCEL", "SELLING", "RESTORE_PROTECTION"
UNCERTAIN, ESCALATED, CLOSED, RECONCILED = "UNCERTAIN", "ESCALATED", "CLOSED", "RECONCILED"

PENDING = {"pending_replace", "pending_cancel", "pending_new", "accepted"}
STOP_TYPES = {"stop", "stop_limit", "trailing_stop"}

REPRICE_CONFIRM_S = 10.0
PRICE_WAIT_S = 120.0
MAX_PRICES = 3
PARTIAL_WAIT_S = 300.0
CANCEL_CONFIRM_S = 20.0
SELL_WAIT_S = 60.0
MAX_FAILED_EXITS = 3
BID_DISCOUNT = 0.001          # marketable sell limit: 0.1% under the bid
QUOTE_MAX_AGE_S = 30.0        # a price is only computed from a fresh quote (IEX feed: quotes can lag)
QUOTE_MAX_SPREAD = 0.01       # wider than 1% of mid = illiquid: don't price into it
MAX_DRIFT_FROM_FIRST = 0.03   # bid >3% below the first exit quote: stop chasing, escalate
QUOTE_DEFER_ESCALATE_S = 300.0
RESTORE_WAIT_S = 60.0         # between extra protection-sweep requests while waiting
CANCEL_REISSUE_AFTER_S = 5.0  # a leg GET still shows open this long after the cancel: re-send ONCE
# Decision AM §1 audit: only statuses after which the order can never execute
# again. done_for_day (GTC resumes next session) and stopped (a fill is
# guaranteed but has not happened) are NOT final; replaced is followed to its
# replacement separately.
CANCEL_TERMINAL = {"canceled", "cancelled", "expired", "filled", "rejected"}
RECOVERY_KEY = "__recovery_required__"
PERSISTED_FIELDS = ("state", "reason", "requested_at", "prices", "priced_at", "last_cid", "rejects",
                    "partial_since", "cancel_at", "sell_at", "failed_exits", "uncertain", "first_bid",
                    "restore_at", "cancel_ids", "cancel_reissued", "no_reprice", "ref")


@dataclass
class Exit:
    symbol: str
    reason: str
    requested_at: float
    state: str = EXIT_REQUESTED
    prices: int = 0                       # marketable prices tried
    priced_at: Optional[float] = None
    last_cid: Optional[str] = None        # newest R/X client ID we sent
    rejects: int = 0
    partial_since: Optional[float] = None
    cancel_at: Optional[float] = None
    sell_at: Optional[float] = None
    failed_exits: int = 0
    deferred: int = 0
    uncertain: Optional[dict] = None      # {cid, kind, at, sweeps}
    first_bid: Optional[float] = None     # bid at the first price; the anti-chase reference
    quote_bad_since: Optional[float] = None
    restore_at: Optional[float] = None
    history: List[dict] = field(default_factory=list)
    # Workstream A (L20): the fallback's own bookkeeping. cancel_at is set
    # ONCE per fallback attempt and never reset by re-entry; cancel_ids are
    # the orders we asked Alpaca to cancel, each confirmed by its own GET.
    cancel_ids: List[str] = field(default_factory=list)
    cancel_reissued: List[str] = field(default_factory=list)
    no_reprice: bool = False              # adopted a replacement during fallback: never price again
    restored_ref: Optional[str] = None    # set when rebuilt from the exit store after a restart
    ref: Optional[str] = None             # position reference (entry order) this exit belongs to


class ExitManager:
    def __init__(self, broker, alerts, env_tag: str, *, lock=None, protection=None,
                 lease_ok: Callable[[], bool] = lambda: True,
                 journal: Optional[Callable[[str, dict], None]] = None,
                 on_closed: Optional[Callable[[str, str, Optional[dict]], None]] = None,
                 clock: Callable[[], float] = time.time,
                 market_open: Optional[Callable[[], bool]] = None,
                 market_tz: str = "America/New_York",
                 store: Optional["ExitStore"] = None):
        from zoneinfo import ZoneInfo

        self.broker, self.alerts, self.env_tag = broker, alerts, env_tag
        self.lock = lock or threading.RLock()
        self.protection = protection
        self.lease_ok = lease_ok
        self.journal = journal or (lambda kind, payload: None)
        self.on_closed = on_closed or (lambda sym, reason, fill: None)
        self.clock = clock
        tz = ZoneInfo(market_tz)
        self.market_open = market_open or (lambda: _regular_hours(datetime.now(tz)))
        self.exits: Dict[str, Exit] = {}
        self._stop = threading.Event()
        self.store = store
        self._restore_from_store()

    # ---- public ------------------------------------------------------------------
    def request(self, symbol: str, reason: str) -> str:
        """Start (or continue) the exit for `symbol` and take one step now.
        Returns the state after that step. The reason is journalled only; it
        is never part of an order ID."""
        with self.lock:
            e = self.exits.get(symbol)
            if e is None:
                e = Exit(symbol, reason, self.clock())
                self.exits[symbol] = e
                self._note(e, EXIT_REQUESTED, f"exit requested: {reason}")
            self.step(symbol)
            return self.exits[symbol].state if symbol in self.exits else RECONCILED

    HOLD_OFF_STATES = (FALLBACK_CANCEL, SELLING, UNCERTAIN)
    HOLD_OFF_MAX_S = 300.0

    def holds_protection(self, symbol: str, position: Optional[dict] = None,
                         orders: Optional[List[dict]] = None) -> bool:
        """Should the protection manager hold off placing a protective order?

        Review 11 Nov: decided from broker QUANTITIES, not elapsed time:
          * a working exit sell (our X, or our R take-profit replacement)
            whose unfilled quantity covers the whole remaining position ->
            hold off (a protective order would hold the shares the sell needs);
          * the exit is between "legs cancelled" and "sell sent" (FALLBACK_CANCEL)
            -> hold off, for at most the cancel-confirm window plus 60 s;
          * anything else - including a working exit for FEWER shares than
            are held (e.g. after a partial fill) - is not held off: the
            uncovered remainder is protected as normal.
        The 5-minute cap stays as a final backstop. Without broker data the
        answer is no (never leave a position unprotected on a guess)."""
        e = self.exits.get(symbol)
        if e is None or not e.history:
            return False
        since = self.clock() - e.history[-1]["at"]
        if since >= self.HOLD_OFF_MAX_S:
            return False
        if position is None or orders is None:
            return False
        held = float(position.get("qty") or 0.0)
        if held <= 0:
            return False
        if e.state == FALLBACK_CANCEL:
            return since < CANCEL_CONFIRM_S + 60.0
        ours = (f"{self.env_tag}X-{symbol}-", f"{self.env_tag}R-{symbol}-")
        exit_qty = sum(max(0.0, (o.get("qty") or 0.0) - (o.get("filled_qty") or 0.0)) for o in orders
                       if o.get("symbol") == symbol and o.get("side") == "sell"
                       and o.get("status") in WORKING_STATUSES
                       and (o.get("client_order_id") or "").startswith(ours))
        return exit_qty + 1e-6 >= held

    OWN_STATES = (REPRICING, EXIT_WORKING, FALLBACK_CANCEL, SELLING, UNCERTAIN)
    OWN_MAX_S = 600.0

    def owns_recovery(self, symbol: str) -> bool:
        """Review 13 Nov: one owner per recovery. True while this exit is
        actively closing the position (it owns the remaining exit, including a
        partly filled take-profit). False in RESTORE_PROTECTION, EXIT_REQUESTED
        and ESCALATED - there the protection manager must be free to restore
        protection - and never longer than 10 min after the exit's last
        transition, so a stuck exit can't block protection."""
        e = self.exits.get(symbol)
        if e is None or e.state not in self.OWN_STATES or not e.history:
            return False
        # Bounded ownership per state: the protection gap while legs are
        # cancelled or a fallback sell works is short by design.
        cap = {FALLBACK_CANCEL: CANCEL_CONFIRM_S + 60.0, SELLING: SELL_WAIT_S + 60.0}.get(e.state,
                                                                                         self.OWN_MAX_S)
        if e.state == UNCERTAIN and (e.uncertain or {}).get("kind") == "cancel":
            # Workstream A review: an unconfirmed cancel may have left the
            # position without its legs. Don't hold the protection manager
            # off for 10 min; it re-checks live orders before placing anything.
            cap = CANCEL_CONFIRM_S + 60.0
        return self.clock() - e.history[-1]["at"] < cap

    def active(self) -> Dict[str, str]:
        return {s: e.state for s, e in self.exits.items()}

    def tick(self) -> None:
        if not self.exits or not self.lock.acquire(timeout=1.0):
            return
        try:
            for sym in list(self.exits):
                try:
                    self.step(sym)
                except Exception as exc:  # noqa: BLE001
                    logger.error("Exit manager step failed for %s: %s", sym, exc)
        finally:
            self.lock.release()

    def start(self, tick_s: float = 5.0) -> None:
        def _loop():
            while not self._stop.wait(tick_s):
                self.tick()
        threading.Thread(target=_loop, daemon=True, name="exit-manager").start()

    def stop(self) -> None:
        self._stop.set()

    # ---- one step ----------------------------------------------------------------
    def step(self, sym: str) -> None:
        e = self.exits.get(sym)
        if e is None or e.state in (RECONCILED,):
            return
        now = self.clock()
        if not self.lease_ok():
            return self._defer(e, "trading lease not verified (D8: no submissions)")
        if getattr(self, "_needs_reconcile", False) and not self._reconcile_after_unreadable_store():
            return self._defer(e, "exit state was unreadable; waiting for broker reconciliation")
        if not self.market_open():
            return self._defer(e, "market closed", count=False)
        v = self._read(sym)
        if v is None:
            return self._defer(e, "broker positions/orders unreadable (UNKNOWN)")
        e.deferred = 0

        if v["qty"] <= 0:
            return self._closed(e, v)
        if v["foreign"]:
            return self._escalate(e, f"foreign working order(s) on {sym}: "
                                     f"{[o.get('client_order_id') or o.get('id') for o in v['foreign']]} "
                                     "- hands off")
        if e.uncertain is not None:
            if not self._resolve_uncertain(e, v):
                return
            v = self._read(sym)
            if v is None:
                return self._defer(e, "broker unreadable after resolving")
        if e.restored_ref is not None:
            if e.restored_ref != self._ref(v):
                # The stored fallback belonged to an earlier position: forget it.
                self._note(e, EXIT_REQUESTED, "stored exit state was for an earlier position; starting afresh")
                self._reset_fallback(e)
            e.restored_ref = None
        # Workstream A (L20) state guard: once the fallback has started, the
        # take-profit/reprice path is never entered again from a (possibly
        # stale) order-history snapshot. The fallback has its own branch with
        # per-order confirmation and a one-shot deadline.
        if e.state == FALLBACK_CANCEL:
            return self._in_fallback(e, v, now)
        if e.state == SELLING and not v["x"]:
            return self._selling_unseen(e, v, now)
        if v["pending"]:
            return   # replace/cancel in flight at Alpaca: wait, never stack a request
        stop_cov = sum(max(0.0, (o.get("qty") or 0.0) - (o.get("filled_qty") or 0.0)) for o in v["working"]
                       if o.get("group_role") == "stop_loss" or o.get("type") in STOP_TYPES)
        if stop_cov > v["qty"] + 1e-6:
            # Review 12 Nov item 2: OVER_PROTECTED (stops for more shares than
            # held, e.g. after a partial take-profit fill). No blind sell and no
            # untested cancel-and-recreate: operator intervention.
            return self._escalate(e, f"{e.symbol}: OVER_PROTECTED - stops cover {stop_cov:g} shares but "
                                     f"{v['qty']:g} are held; no order sent, operator intervention needed")

        if v["x"]:
            return self._selling(e, v, now)
        tp = v["tp"]
        if tp is not None:
            return self._with_tp(e, v, tp, now)
        if v["working"]:
            return self._fallback_cancel(e, v, now)
        # Nothing working on the symbol and shares still held.
        if e.state == FALLBACK_CANCEL:
            if v["avail"] + 1e-6 < v["qty"]:
                if now - (e.cancel_at or now) > CANCEL_CONFIRM_S:
                    return self._uncertain_cancel(e, "shares still held for orders after cancels")
                return
            return self._sell(e, v, now)
        if e.state == SELLING:
            return self._restore(e, "fallback sell did not complete")
        # No working orders and shares held: protect first; the exit is retried
        # once protection is back (design: reconciliation table). 6c live drill,
        # 11 Nov: while the protection manager was between its own restore
        # attempts (0/60/120 s) this re-ran every step and counted each one as
        # a failed exit. Now: one hand-back, then wait for protection, at most
        # one extra sweep request a minute, and no failure counted for waiting.
        if e.state == RESTORE_PROTECTION and e.restore_at is not None:
            if now - e.restore_at < RESTORE_WAIT_S:
                return
            e.restore_at = now
            if self.protection is not None:
                try:
                    self.protection.sweep()
                except Exception as exc:  # noqa: BLE001
                    logger.error("Protection sweep (%s) failed: %s", e.symbol, exc)
            return
        return self._restore(e, "position had no working orders; protecting before exiting", count=False)

    # ---- the take-profit path ------------------------------------------------------
    def _with_tp(self, e: Exit, v: dict, tp: dict, now: float) -> None:
        filled = tp.get("filled_qty") or 0.0
        if filled > 0:
            if e.state != EXIT_WORKING or e.partial_since is None:
                e.partial_since = e.partial_since or now
                self._note(e, EXIT_WORKING, f"take-profit partially filled ({filled:g} of {tp.get('qty'):g}); "
                                            "never replacing a partially filled order")
            if now - e.partial_since >= PARTIAL_WAIT_S:
                return self._fallback_cancel(e, v, now, why="partial fill stalled 5 min")
            return
        if (tp.get("qty") or 0.0) - (tp.get("filled_qty") or 0.0) > v["qty"] + 1e-6:
            return self._escalate(e, f"{e.symbol}: take-profit for {tp.get('qty'):g} but only {v['qty']:g} "
                                     "held; no order sent, operator intervention needed")
        if abs((tp.get("qty") or 0.0) - v["qty"]) > 1e-6:
            return self._fallback_cancel(e, v, now, why=f"take-profit qty {tp.get('qty'):g} != position "
                                                        f"{v['qty']:g} (qty can't be changed by replace)")
        cid_live = tp.get("client_order_id") or ""
        if e.last_cid is None and cid_live.startswith(f"{self.env_tag}R-{e.symbol}-"):
            # Rebuilt after a restart (or by a new instance): the live
            # take-profit is already one of our replacements. Adopt it rather
            # than sending another price straight away (6c test 12/13).
            e.last_cid, e.priced_at = cid_live, now
            # Count only THIS position's R series (6c live drill, 11 Nov: counting
            # every sR-<symbol>- order in the history picked up earlier
            # positions' replacements and reported 3 prices instead of 1).
            series = cid_live.rsplit("-", 1)[0] + "-"
            e.prices = sum(1 for o in v["orders"] if (o.get("client_order_id") or "").startswith(series))
            self._note(e, EXIT_WORKING, f"adopted live replacement {cid_live} after restart "
                                        f"({e.prices} price(s) already tried)")
            return
        mine = e.last_cid is not None and cid_live == e.last_cid
        if e.state == REPRICING and not mine:
            if e.priced_at is None:
                return self._reprice(e, v, tp, now)          # after one rejection
            if now - e.priced_at > REPRICE_CONFIRM_S:
                # Response said OK but the live order isn't ours: don't trust it.
                e.rejects += 1
                if e.rejects >= 2:
                    return self._fallback_cancel(e, v, now, why="replacement not confirmed twice")
                return self._reprice(e, v, tp, now)
            return
        if mine and e.state == REPRICING:
            self._note(e, EXIT_WORKING, f"replacement {e.last_cid} working at {tp.get('limit_price')}")
        if e.state == EXIT_WORKING and mine:
            if now - (e.priced_at or now) < PRICE_WAIT_S:
                return
            if e.no_reprice:
                # Adopted during the fallback (a replacement Alpaca had already
                # accepted): never price again; the limit stays live, stop held.
                return self._escalate(e, f"{e.symbol}: adopted replacement {e.last_cid} unfilled after "
                                         f"{PRICE_WAIT_S:.0f} s; no new price is sent after a fallback")
            if e.prices >= MAX_PRICES:
                if e.state != ESCALATED:
                    self._escalate(e, f"{e.symbol}: marketable limit unfilled after {e.prices} prices; "
                                      "limit stays live, stop stays held (position still protected)")
                return
        if e.state == ESCALATED:
            return
        return self._reprice(e, v, tp, now)

    def _reprice(self, e: Exit, v: dict, tp: dict, now: float) -> None:
        # Review 11 Nov: every price comes from a FRESH, valid quote; halts,
        # stale quotes, illiquidity and fast markets are handled explicitly,
        # and the exit never blindly chases the price down. A bad quote is
        # not a price attempt; the take-profit and stop stay as they are.
        q = self.broker.latest_quote(e.symbol) if hasattr(self.broker, "latest_quote") else None
        why = _quote_problem(q)
        if why:
            e.quote_bad_since = e.quote_bad_since or now
            if now - e.quote_bad_since >= QUOTE_DEFER_ESCALATE_S:
                return self._escalate(e, f"{e.symbol}: no usable quote for 5 min ({why}) - possible halt "
                                         "or illiquid market; take-profit and stop left as they are")
            return self._defer(e, f"quote not usable: {why}", count=False)
        e.quote_bad_since = None
        bid = q["bid"]
        if e.first_bid is None:
            e.first_bid = bid
        elif bid < e.first_bid * (1 - MAX_DRIFT_FROM_FIRST):
            return self._escalate(e, f"{e.symbol}: bid {bid:.2f} is more than 3% below the first exit "
                                     f"quote {e.first_bid:.2f}; not chasing it down (stop stays held)")
        price = max(0.01, math.floor(bid * (1 - BID_DISCOUNT) * 100) / 100)
        cid = self._next_cid(e, v, "R")
        if cid is None:
            return
        self._note(e, REPRICING, f"replace take-profit {tp.get('id')} -> {price:.2f} as {cid}")
        e.last_cid, e.priced_at = cid, now
        if not self._submissions_allowed(e):
            e.priced_at = None
            return
        try:
            self.broker.replace_order_once(tp["id"], price, cid, f"reprice {e.symbol}")
            e.prices += 1
        except OrderRejected as exc:
            e.rejects += 1
            self.journal("exit_reprice_rejected", {"symbol": e.symbol, "cid": cid, "error": str(exc)})
            if e.rejects >= 2:
                return self._fallback_cancel(e, self._read(e.symbol) or v, now,
                                             why=f"replace rejected twice: {exc}")
            e.priced_at = None   # one more try at the next step, fresh read and price
        except OrderOutcomeUnknown as exc:
            e.uncertain = {"cid": cid, "kind": "R", "at": now, "sweeps": 0}
            self._note(e, UNCERTAIN, f"replace outcome unknown: {exc}")

    # ---- fallback: cancel -> confirm -> sell ------------------------------------------
    def _fallback_cancel(self, e: Exit, v: dict, now: float, why: str = "no usable take-profit leg") -> None:
        if e.state == FALLBACK_CANCEL:
            return self._in_fallback(e, v, now)
        if e.cancel_at is None:
            e.cancel_at = now          # one-shot: never reset by re-entry (L20)
        e.cancel_ids = [o["id"] for o in v["working"] if o.get("id")]
        e.cancel_reissued = []
        e.ref = self._ref(v)
        self._note(e, FALLBACK_CANCEL, why)
        if not self._submissions_allowed(e):
            return               # deadline is running; cancels go once the state is saved
        for o in v["working"]:
            try:
                self.broker.cancel_order_once(o["id"], f"fallback cancel {e.symbol}")
            except Exception as exc:  # noqa: BLE001
                logger.error("Fallback cancel of %s failed: %s", o.get("id"), exc)

    def _in_fallback(self, e: Exit, v: dict, now: float) -> None:
        """FALLBACK_CANCEL, every later step. Sell only when EVERY cancelled
        order is confirmed final by its own GET and Alpaca has released the
        shares (qty_available covers the position) - two independent sources.
        Unknown or contradictory answers are waited on; when the one-shot
        deadline passes, the exit becomes UNCERTAIN (alert, no sell). A
        replacement Alpaca accepted just before the cancel is adopted, with no
        new price."""
        if e.cancel_at is None:
            e.cancel_at = now
        verdict, detail = self._confirm_cancels(e, v, now)
        if verdict == "adopt":
            return self._adopt_from_fallback(e, detail)
        if verdict == "confirmed":
            if v["avail"] + 1e-6 >= v["qty"]:
                return self._sell(e, v, now)
            detail = (f"orders confirmed final but only {v['avail']:g} of {v['qty']:g} shares released "
                      "(contradictory broker state)")
        if now - e.cancel_at > CANCEL_CONFIRM_S:
            return self._uncertain_cancel(e, f"{detail}; {CANCEL_CONFIRM_S:.0f} s after the cancel")

    def _confirm_cancels(self, e: Exit, v: dict, now: float):
        """-> ("confirmed" | "waiting", why) or ("adopt", order)."""
        ids = list(e.cancel_ids)
        # Anything working that we did NOT ask to cancel (a new leg) blocks the sell.
        others = [o for o in v["working"] if o.get("id") not in ids and o.get("status") not in PENDING]
        get = getattr(self.broker, "order_snapshot", None)
        if get is None:
            # Decision AM §1: no history-only fallback - without per-order
            # confirmation the cancel is NOT confirmed (fail closed).
            return "waiting", "per-order confirmation unavailable"
        waiting = []
        for oid in ids:
            snap = get(oid)
            if not snap.ok or not snap.data:
                waiting.append(f"{oid}: unreadable")
                continue
            o = snap.data
            st = (o.get("status") or "").lower()
            if st in CANCEL_TERMINAL:
                continue
            if st == "replaced":
                new_id = o.get("replaced_by")
                nsnap = get(new_id) if new_id else None
                if nsnap is None or not nsnap.ok or not nsnap.data:
                    waiting.append(f"{oid}: replaced by {new_id}, replacement unreadable")
                    continue
                n = nsnap.data
                nst = (n.get("status") or "").lower()
                if nst in CANCEL_TERMINAL:
                    continue
                if nst in WORKING_STATUSES and (n.get("client_order_id") or "").startswith(
                        f"{self.env_tag}R-{e.symbol}-"):
                    return "adopt", n
                waiting.append(f"{oid}: replaced by {new_id} ({nst})")
                continue
            waiting.append(f"{oid}: {st or 'unknown status'}")
            if (st in WORKING_STATUSES and st not in PENDING and oid not in e.cancel_reissued
                    and now - (e.cancel_at or now) >= CANCEL_REISSUE_AFTER_S
                    and getattr(self, "_persist_ok", True)):
                e.cancel_reissued.append(oid)       # re-sent at most once, only for a confirmed-open leg
                if not self._persist():             # the "already re-sent" record must survive a restart
                    e.cancel_reissued.remove(oid)
                    continue
                try:
                    self.broker.cancel_order_once(oid, f"fallback cancel (re-sent once) {e.symbol}")
                except Exception as exc:  # noqa: BLE001
                    logger.error("Re-sent cancel of %s failed: %s", oid, exc)
        if others:
            waiting.append(f"new working order(s) {[o.get('id') for o in others]}")
        if waiting:
            return "waiting", "; ".join(waiting)
        return "confirmed", ""

    def _adopt_from_fallback(self, e: Exit, n: dict) -> None:
        cid = n.get("client_order_id")
        e.last_cid, e.priced_at, e.no_reprice = cid, self.clock(), True
        self._reset_fallback(e)
        self._note(e, EXIT_WORKING, f"replacement {cid} was accepted before the cancel; adopted, "
                                    "no new price will be sent")

    @staticmethod
    def _reset_fallback(e: Exit) -> None:
        e.cancel_at, e.cancel_ids, e.cancel_reissued = None, [], []

    def _uncertain_cancel(self, e: Exit, why: str) -> None:
        # Never sell while a leg may still be live: that is how an oversell happens.
        if e.state != UNCERTAIN:
            self._note(e, UNCERTAIN, f"cancel not confirmed: {why}; NOT selling")
            e.uncertain = {"cid": None, "kind": "cancel", "at": self.clock(), "sweeps": 0}
        self.alerts.raise_(f"exit_uncertain:{e.symbol}",
                           f"{e.symbol}: exit paused - cancel not confirmed ({why}). No sell is sent "
                           "while a protective leg may still be live.", "critical", 3600)

    def _sell(self, e: Exit, v: dict, now: float) -> None:
        cid = self._next_cid(e, v, "X")
        if cid is None:
            return
        body = {"symbol": e.symbol, "qty": f"{v['avail']:g}", "side": "sell", "type": "market",
                "time_in_force": "day", "client_order_id": cid}
        if not self._persist() or not self._submissions_allowed(e):
            return               # never sell without the sell's identity saved first
        self._note(e, SELLING, f"fallback market sell {v['avail']:g} sh as {cid}")
        e.last_cid, e.sell_at = cid, now
        if not self._persist() or not self._submissions_allowed(e):
            return
        try:
            self.broker.submit_order_once(body, "exit", f"fallback sell {e.symbol}")
        except OrderRejected as exc:
            return self._restore(e, f"fallback sell rejected: {exc}")
        except OrderOutcomeUnknown as exc:
            e.uncertain = {"cid": cid, "kind": "X", "at": now, "sweeps": 0}
            self._note(e, UNCERTAIN, f"sell outcome unknown: {exc}")

    def _selling(self, e: Exit, v: dict, now: float) -> None:
        x = v["x"][0]
        if e.state != SELLING:
            self._note(e, SELLING, f"exit sell {x.get('client_order_id')} working")
            e.sell_at = e.sell_at or now
        if (x.get("filled_qty") or 0) == 0 and now - (e.sell_at or now) > SELL_WAIT_S:
            self._note(e, RESTORE_PROTECTION, "fallback sell unfilled after 60 s; cancelling it")
            try:
                self.broker.cancel_order_once(x["id"], f"cancel unfilled exit {e.symbol}")
            except Exception as exc:  # noqa: BLE001
                logger.error("Cancel of unfilled exit %s failed: %s", x.get("id"), exc)

    def _selling_unseen(self, e: Exit, v: dict, now: float) -> None:
        """SELLING, but the history snapshot shows no working exit sell. Never
        reprice from here: ask Alpaca about OUR sell by its client ID."""
        if not e.last_cid:
            return self._restore(e, "fallback sell has no client ID on record")
        snap = self.broker.order_by_client_id(e.last_cid)
        if not snap.ok:
            return self._defer(e, f"exit sell {e.last_cid} unreadable")
        o = snap.data
        if o is None:
            return self._restore(e, f"fallback sell {e.last_cid} not found at Alpaca")
        st = (o.get("status") or "").lower()
        if st in WORKING_STATUSES:
            return self._selling(e, dict(v, x=[o]), now)
        if st == "filled":
            return            # position read lags the fill: the next step closes it
        return self._restore(e, f"fallback sell {e.last_cid} ended {st} without completing")

    # ---- protection hand-back, uncertainty, closing --------------------------------------
    def _restore(self, e: Exit, why: str, count: bool = True) -> None:
        if count:
            e.failed_exits += 1
        self._note(e, RESTORE_PROTECTION, why)
        e.restore_at = self.clock()
        if self.protection is not None:
            try:
                self.protection.sweep()     # same sweep: restores if confirmed missing
            except Exception as exc:  # noqa: BLE001
                logger.error("Protection sweep after failed exit (%s) failed: %s", e.symbol, exc)
        if count and e.failed_exits >= MAX_FAILED_EXITS:
            self.alerts.raise_(f"exit_failed:{e.symbol}",
                               f"{e.symbol}: exit failed {e.failed_exits} times ({why}). Position kept "
                               "under protection; check it in the Alpaca dashboard.", "critical", 3600)
        # The exit is retried (next attempt number) as soon as working
        # protection is seen again: RESTORE_PROTECTION + a take-profit leg
        # goes straight back to repricing.
        e.prices, e.rejects, e.priced_at, e.cancel_at, e.sell_at, e.partial_since = 0, 0, None, None, None, None
        e.first_bid = None
        e.cancel_ids, e.cancel_reissued, e.no_reprice = [], [], False
        self._persist()

    def _resolve_uncertain(self, e: Exit, v: dict) -> bool:
        u = e.uncertain
        u["sweeps"] += 1
        if u["kind"] == "cancel":
            verdict, _ = self._confirm_cancels(e, v, self.clock())
            if verdict == "confirmed" and v["avail"] + 1e-6 >= v["qty"]:
                e.uncertain = None
                self.alerts.resolve(f"exit_uncertain:{e.symbol}", f"{e.symbol}: cancels confirmed; exit resumes.")
                e.state = FALLBACK_CANCEL
                return True
            return False
        snap = self.broker.order_by_client_id(u["cid"])
        if not snap.ok:
            if u["sweeps"] >= 2:
                self.alerts.raise_(f"exit_uncertain:{e.symbol}",
                                   f"{e.symbol}: order {u['cid']} outcome still unknown after 2 checks. "
                                   "Nothing new is sent until it is settled.", "critical", 3600)
            return False
        e.uncertain = None
        self.alerts.resolve(f"exit_uncertain:{e.symbol}", f"{e.symbol}: order {u['cid']} settled.")
        if snap.data:
            self._note(e, EXIT_WORKING if u["kind"] == "R" else SELLING,
                       f"uncertain {u['cid']} found at Alpaca (status {snap.data.get('status')})")
            if u["kind"] == "R":
                e.prices += 1
        else:
            # Confirmed not found: the next attempt reuses the same number
            # (attempts are counted from Alpaca, where it doesn't exist).
            self._note(e, EXIT_REQUESTED if u["kind"] == "R" else FALLBACK_CANCEL,
                       f"uncertain {u['cid']} confirmed not at Alpaca")
        return True

    def _closed(self, e: Exit, v: dict) -> None:
        fill = next((o for o in v["orders"] if o.get("side") == "sell" and o.get("status") == "filled"),
                    None)
        self._note(e, CLOSED, f"position 0 confirmed (sell fill {fill.get('client_order_id') if fill else 'n/a'} "
                              f"@ {fill.get('filled_avg_price') if fill else 'n/a'})")
        try:
            self.on_closed(e.symbol, e.reason, fill)
        except Exception as exc:  # noqa: BLE001
            logger.error("Ledger write after exit of %s failed: %s", e.symbol, exc)
        for key in (f"exit_uncertain:{e.symbol}", f"exit_failed:{e.symbol}", f"exit_escalated:{e.symbol}"):
            self.alerts.resolve(key, f"{e.symbol}: position closed.")
        self._note(e, RECONCILED, "ledger written from the fill")
        self.exits.pop(e.symbol, None)
        self._persist()

    def _escalate(self, e: Exit, why: str) -> None:
        if e.state != ESCALATED:
            self._note(e, ESCALATED, why)
        self.alerts.raise_(f"exit_escalated:{e.symbol}", f"EXIT NEEDS ATTENTION: {why}", "critical", 3600)

    def _defer(self, e: Exit, why: str, count: bool = True) -> None:
        if count:
            e.deferred += 1
            if e.deferred == 2:
                self.alerts.raise_(f"exit_deferred:{e.symbol}",
                                   f"{e.symbol}: exit ({e.reason}) deferred twice: {why}.", "critical", 3600)
        logger.info("Exit %s deferred: %s", e.symbol, why)

    # ---- broker view (rebuilt every step) ----------------------------------------------
    def _read(self, sym: str) -> Optional[dict]:
        pos = self.broker.positions_snapshot()
        hist = self.broker.symbol_orders_snapshot(sym)
        if not pos.ok or not hist.ok:
            return None
        p = (pos.data or {}).get(sym) or {}
        orders = [o for o in (hist.data or []) if o.get("symbol") == sym]
        working = [o for o in orders if o.get("side") == "sell" and o.get("status") in WORKING_STATUSES]
        x_prefix = f"{self.env_tag}X-{sym}-"
        x = [o for o in working if (o.get("client_order_id") or "").startswith(x_prefix)]
        legs = [o for o in working if o.get("group_role") in ("take_profit", "stop_loss")
                or o.get("order_class") in ("bracket", "oco")]
        tp = next((o for o in legs if o.get("group_role") == "take_profit"
                   or (o.get("type") == "limit" and o.get("group_id"))), None)
        ours = (f"{self.env_tag}P-", f"{self.env_tag}R-", f"{self.env_tag}X-")
        foreign = [o for o in working if o not in legs and o not in x
                   and not (o.get("client_order_id") or "").startswith(ours)]
        return {"qty": float(p.get("qty") or 0.0), "avail": float(p.get("qty_available") or 0.0),
                "position": p, "orders": orders, "working": working, "x": x, "tp": tp,
                "foreign": foreign, "pending": [o for o in working if o.get("status") in PENDING]}

    @staticmethod
    def _ref(v: dict) -> str:
        entry = next((o for o in v["orders"] if o.get("side") == "buy" and o.get("status") == "filled"),
                     None)
        return position_ref(entry.get("id") if entry else None, v["position"])

    def _next_cid(self, e: Exit, v: dict, kind: str) -> Optional[str]:
        ref = self._ref(v)
        e.ref = ref
        prefix = prefix_for(self.env_tag, kind, e.symbol, ref)
        used, _ = attempts_at_broker(v["orders"], prefix)
        return order_id(self.env_tag, kind, e.symbol, ref, used + 1)

    # ---- restart safety: the fallback's deadline survives a restart ----------------------
    def _persist(self) -> bool:
        """Decision AM §1: every active exit's safety-critical state (deadline,
        cancelled ids, re-cancel record, no-reprice adoption, counters, sell
        client id, restore timing, AND the time of the last transition, so a
        restart can never extend a hold-off or ownership window). Returns
        False - and blocks further broker submissions - if it can't be saved."""
        if self.store is None:
            self._persist_ok = True
            return True
        recs = {}
        if getattr(self, "_needs_reconcile", False):
            # never drop the recovery marker before reconciliation has passed
            recs[RECOVERY_KEY] = getattr(self, "_recovery_marker", None) or {"since": self.clock()}
        for sym, x in self.exits.items():
            r = {k: getattr(x, k) for k in PERSISTED_FIELDS}
            r["transition_at"] = x.history[-1]["at"] if x.history else None
            recs[sym] = r
        try:
            self.store.save(recs)
            self._persist_ok = True
        except Exception as exc:  # noqa: BLE001
            self._persist_ok = False
            logger.critical("Exit state store write FAILED (%s): no exit orders are sent until it works", exc)
            try:
                self.alerts.raise_("exit_state_store", f"Exit state could not be saved ({exc}). Exit "
                                   "submissions are paused; protection is unaffected.", "critical", 3600)
            except Exception:  # noqa: BLE001
                pass
        return self._persist_ok

    def _reconcile_after_unreadable_store(self) -> bool:
        """Resume only when (1) the broker's open orders are readable, (2) none
        of them is one of our exit orders (R/X) - an in-flight exit we no
        longer remember must be reviewed, not raced - and (3) a fresh store can
        be written."""
        get = getattr(self.broker, "open_orders_snapshot", None)
        snap = get() if get is not None else None
        if snap is None or not snap.ok:
            return False
        ours = [o.get("client_order_id") for o in snap.data or []
                if (o.get("client_order_id") or "").startswith((f"{self.env_tag}R-", f"{self.env_tag}X-"))]
        if ours:
            try:
                self.alerts.raise_("exit_state_store", f"Exit state was lost while exit orders {ours} are "
                                   "working - operator review required; no exit orders sent.", "critical", 3600)
            except Exception:  # noqa: BLE001
                pass
            return False
        self._needs_reconcile = False
        if not self._persist():
            self._needs_reconcile = True          # marker stays; still blocked
            return False
        self._recovery_marker = None
        logger.warning("Exit state store reconciled with the broker (no exit orders of ours working); resuming")
        try:
            self.alerts.resolve("exit_state_store", "Exit state store reconciled; exit handling resumed.")
        except Exception:  # noqa: BLE001
            pass
        return True

    def _submissions_allowed(self, e: Exit) -> bool:
        if getattr(self, "_persist_ok", True):
            return True
        self._defer(e, "exit state not saved; no order sent until the store works")
        return False

    def _restore_from_store(self) -> None:
        self._persist_ok = True
        if self.store is None:
            return
        try:
            recs = self.store.load() or {}
        except Exception as exc:  # noqa: BLE001
            # Decision AN §3: fail closed. Keep the unreadable file for review;
            # no exit order is sent until a broker reconciliation shows none of
            # our exit orders is working and a fresh store can be written.
            aside = f"{self.store.path}.unreadable-{int(self.clock())}"
            try:
                import shutil
                shutil.copy2(self.store.path, aside)       # preserved for review
            except OSError:
                aside = self.store.path
            self._needs_reconcile = True
            self._persist_ok = False
            # Decision AO §1: replace the unreadable file by an explicit
            # RECOVERY-REQUIRED marker, so a further restart before reconciliation
            # can never read "no file" as a clean state. If even that write fails
            # the unreadable original stays in place (same outcome next start).
            try:
                self.store.save({RECOVERY_KEY: {"since": self.clock(), "preserved_as": aside,
                                                "reason": str(exc)}})
            except Exception as wexc:  # noqa: BLE001
                logger.critical("Could not write the recovery marker (%s); unreadable file left in place", wexc)
            logger.critical("Exit state store unreadable (%s); preserved as %s. Exit submissions blocked "
                            "until broker reconciliation.", exc, aside)
            try:
                self.alerts.raise_("exit_state_store", f"Exit state file unreadable ({exc}); kept as {aside}. "
                                   "No exit orders are sent until the broker shows no exit order of ours "
                                   "is working. Protection is unaffected.", "critical", 3600)
            except Exception:  # noqa: BLE001
                pass
            return
        if RECOVERY_KEY in recs:
            # A previous start found the store unreadable and reconciliation has
            # not completed yet: stay fail-closed.
            self._needs_reconcile, self._persist_ok = True, False
            self._recovery_marker = recs[RECOVERY_KEY]
            logger.critical("Exit state recovery still required (since %s); exit submissions blocked until "
                            "broker reconciliation", recs[RECOVERY_KEY].get("since"))
            try:
                self.alerts.raise_("exit_state_store", "Exit state recovery still required after restart; no "
                                   "exit orders until broker reconciliation.", "critical", 3600)
            except Exception:  # noqa: BLE001
                pass
            recs = {k: v for k, v in recs.items() if k != RECOVERY_KEY}
        for sym, r in recs.items():
            e = Exit(sym, r.get("reason") or "restored", r.get("requested_at") or self.clock())
            for k in PERSISTED_FIELDS:
                if k in r and r[k] is not None:
                    setattr(e, k, list(r[k]) if k in ("cancel_ids", "cancel_reissued") else r[k])
            e.restored_ref = r.get("ref")
            # the ORIGINAL transition time: hold-off and ownership windows keep
            # counting from it; a restart never extends them
            at = r.get("transition_at") or r.get("cancel_at") or self.clock()
            e.history.append({"at": at, "from": None, "to": e.state,
                              "why": "restored after restart (deadlines and windows kept)"})
            self.exits[sym] = e
            logger.warning("Exit %s restored after restart in %s (last transition %s, cancel deadline %s)",
                           sym, e.state, at, e.cancel_at)

    def _note(self, e: Exit, state: str, why: str) -> None:
        old, e.state = e.state, state
        row = {"at": self.clock(), "from": old, "to": state, "why": why}
        e.history.append(row)
        logger.warning("Exit %s: %s -> %s (%s)", e.symbol, old, state, why)
        self._persist()
        try:
            self.journal("exit_transition", {"symbol": e.symbol, "reason": e.reason, **row})
        except Exception as exc:  # noqa: BLE001
            logger.error("Exit journal write failed: %s", exc)
        faults = getattr(self, "faults", None)
        if faults is not None:
            faults.on_transition(state)     # 6c kill points (staging only)


def _quote_problem(q: Optional[dict]) -> Optional[str]:
    if not q:
        return "no quote"
    bid, ask, age = q.get("bid") or 0.0, q.get("ask") or 0.0, q.get("age_s")
    if bid <= 0 or ask <= 0:
        return "no bid/ask (halted or no market)"
    if ask < bid:
        return "crossed quote"
    if age is None or age > QUOTE_MAX_AGE_S:
        return f"stale quote ({age if age is None else round(age)} s old)"
    mid = (bid + ask) / 2
    if (ask - bid) / mid > QUOTE_MAX_SPREAD:
        return f"spread {100 * (ask - bid) / mid:.1f}% (illiquid)"
    return None


def _regular_hours(t: datetime) -> bool:
    if t.weekday() >= 5:
        return False
    m = t.hour * 60 + t.minute
    return 9 * 60 + 30 <= m < 16 * 60


class ExitStore:
    """Tiny JSON file holding in-flight fallback exits (state, the one-shot
    cancel deadline, cancelled order IDs, the sell's client ID). Written
    atomically on every transition; read once at start-up."""

    def __init__(self, path: str):
        self.path = path

    def load(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return {}

    def save(self, recs: dict) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(recs, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
