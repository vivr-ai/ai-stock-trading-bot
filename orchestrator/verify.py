"""Independent verification: broker (Alpaca GET data), journal (journal_events
rows) and ledger (trade / closed_trade / allocation rows) -> criterion results.

Statuses: PASS, FAIL, INCONCLUSIVE. A scenario is PASS only if every manifest
criterion is PASS; any FAIL -> FAIL; otherwise (missing/ambiguous evidence,
unaccepted INVARIANT, unconfirmed LOG) -> INCONCLUSIVE.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from .alpaca_ro import d
from .specs import BROKER, INVARIANT, JOURNAL, LOG, SPECS, Spec

PASS, FAIL, INCONCLUSIVE = "PASS", "FAIL", "INCONCLUSIVE"
UUIDISH = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})?$")


@dataclass
class Result:
    cid: str
    status: str
    detail: object = ""
    evidence: str = ""


def ts(x) -> Optional[datetime]:
    if not x:
        return None
    if isinstance(x, datetime):
        return x
    m = TS_RE.match(str(x).replace(" ", "T"))
    if not m:
        return None
    base, frac, tz = m.group(1), (m.group(2) or "0"), m.group(3) or "Z"
    tz = "+00:00" if tz == "Z" else tz
    return datetime.fromisoformat(f"{base}.{(frac + '000000')[:6]}{tz}")


# ---- broker -------------------------------------------------------------------------
@dataclass
class BrokerData:
    account_masked: str
    orders: List[dict]                 # status=all for the symbol over the test window, asc
    fills: List[dict]                  # account activities FILL for the date (all symbols)
    position: Optional[dict]           # None = flat (404)
    open_orders: List[dict]
    symbol: str
    request_id: str


def protection_gaps(orders: Sequence[dict], entry_fill_at: datetime, exit_fill_at: datetime
                    ) -> Tuple[float, List[Tuple[datetime, datetime]]]:
    """Longest interval inside [entry fill, exit fill] with NO working stop at
    Alpaca, from order timestamps only. A stop works from submitted_at (or
    created_at) until canceled_at / filled_at / replaced_at / expired_at."""
    cover = []
    for o in orders:
        if o.get("side") != "sell" or o.get("type") not in ("stop", "stop_limit"):
            continue
        start = ts(o.get("submitted_at")) or ts(o.get("created_at"))
        end = (ts(o.get("canceled_at")) or ts(o.get("filled_at")) or ts(o.get("replaced_at"))
               or ts(o.get("expired_at")) or exit_fill_at)
        if start is None:
            continue
        cover.append((max(start, entry_fill_at), min(end, exit_fill_at)))
    cover = sorted(c for c in cover if c[1] > c[0])
    gaps, cursor = [], entry_fill_at
    for a, b in cover:
        if a > cursor:
            gaps.append((cursor, a))
        cursor = max(cursor, b)
    if cursor < exit_fill_at:
        gaps.append((cursor, exit_fill_at))
    longest = max(((b - a).total_seconds() for a, b in gaps), default=0.0)
    return longest, gaps


def broker_results(spec: Spec, bd: BrokerData) -> Tuple[List[Result], Dict]:
    out: List[Result] = []
    facts: Dict = {}
    orders = bd.orders
    cids = [o.get("client_order_id") for o in orders]
    named = [c for c in cids if c and not UUIDISH.match(c)]
    entry_cid = f"sTEST-{bd.symbol}-{bd.request_id}"
    buys = [o for o in orders if o.get("side") == "buy"]
    entry = next((o for o in buys if o.get("client_order_id") == entry_cid), None)
    sells = [o for o in orders if o.get("side") == "sell"]
    filled_sells = [o for o in sells if o.get("status") == "filled"]
    open_n = sum(1 + len(o.get("legs") or []) for o in bd.open_orders)

    out.append(Result("C-ACCT", PASS if bd.account_masked.endswith("N70Z") else FAIL,
                      bd.account_masked, BROKER))
    ok_entry = (len(buys) == 1 and entry is not None and entry.get("status") == "filled"
                and d(entry.get("filled_qty")) == Decimal("1"))
    out.append(Result("C-ENTRY", PASS if ok_entry else FAIL,
                      {"buys": [o.get("client_order_id") for o in buys]}, BROKER))
    out.append(Result("C-FLAT", PASS if bd.position is None and open_n == 0 else FAIL,
                      {"position": bd.position, "open_orders": open_n}, BROKER))
    unique = len(set(c for c in cids if c)) == len([c for c in cids if c])
    one_sell = len(filled_sells) == 1 and unique
    if one_sell and spec.exactly_one_sell_prefix:
        one_sell = (filled_sells[0].get("client_order_id") or "").startswith(spec.exactly_one_sell_prefix)
    out.append(Result("C-ONESELL", PASS if one_sell else FAIL,
                      {"filled_sells": [o.get("client_order_id") for o in filled_sells], "unique": unique},
                      BROKER))
    bad = [c for c in named if c.startswith(spec.forbidden_prefixes)]
    unexpected = [c for c in named if not c.startswith(spec.allowed_prefixes) and not c.startswith(
        spec.forbidden_prefixes)]
    facts["forbidden_orders"] = bad
    facts["unexpected_orders"] = unexpected

    # protection gap
    e_fill = ts(entry.get("filled_at")) if entry else None
    x_fill = ts(filled_sells[0].get("filled_at")) if len(filled_sells) == 1 else None
    if e_fill and x_fill:
        gap, gaps = protection_gaps(orders, e_fill, x_fill)
        facts["gap_s"], facts["gaps"] = gap, [(a.isoformat(), b.isoformat()) for a, b in gaps]
        out.append(Result("C-GAP", PASS if gap <= spec.max_protection_gap_s else FAIL,
                          {"longest_gap_s": round(gap, 6), "limit_s": spec.max_protection_gap_s}, BROKER))
    else:
        out.append(Result("C-GAP", INCONCLUSIVE, "entry or exit fill time missing", BROKER))

    facts["entry"] = entry
    facts["filled_sell"] = filled_sells[0] if len(filled_sells) == 1 else None
    facts["entry_px"] = d(entry.get("filled_avg_price")) if entry else None
    facts["exit_px"] = d(filled_sells[0].get("filled_avg_price")) if len(filled_sells) == 1 else None
    if facts["entry_px"] is not None and facts["exit_px"] is not None:
        facts["broker_pnl"] = facts["exit_px"] - facts["entry_px"]

    if spec.scenario_id == "T6":
        out += _t6_broker(orders, bd, facts)
    if spec.scenario_id == "T4":
        srs = [o for o in orders if (o.get("client_order_id") or "").startswith("sR-")]
        working_sr = [o for o in srs if o.get("status") not in ("filled", "canceled", "replaced", "expired")]
        out.append(Result("T4-3", PASS if not bad and not working_sr and one_sell else FAIL,
                          {"sR": [o.get("client_order_id") for o in srs], "forbidden": bad}, BROKER))
    if spec.scenario_id == "T5":
        out += _t5_broker(orders, bd, facts)
    if bad or unexpected:
        # any forbidden/unexpected order fails the order-integrity criterion
        out = [r if r.cid != "C-ONESELL" else Result("C-ONESELL", FAIL, {**r.detail, "forbidden": bad,
                                                                          "unexpected": unexpected}, BROKER)
               for r in out]
    return out, facts


def _t6_broker(orders, bd, facts) -> List[Result]:
    res = []
    legs = [o for o in orders if o.get("side") == "sell" and o.get("order_class") == "bracket"]
    sx = [o for o in orders if (o.get("client_order_id") or "").startswith("sX-")]
    sx_sub = ts(sx[0].get("submitted_at")) if len(sx) == 1 else None
    leg_cancel = [ts(o.get("canceled_at")) for o in legs]
    ok3 = (len(legs) == 2 and all(o.get("status") in ("canceled", "cancelled") for o in legs)
           and sx_sub is not None and all(c is not None and c <= sx_sub for c in leg_cancel))
    res.append(Result("T6-3", PASS if ok3 else FAIL,
                      {"legs": [(o.get("id"), o.get("status"), o.get("canceled_at")) for o in legs],
                       "sx_submitted_at": sx[0].get("submitted_at") if sx else None}, BROKER))
    res.append(Result("T6-4", PASS if len(sx) == 1 else FAIL, {"sx": [o.get("client_order_id") for o in sx]},
                      BROKER))
    ok10 = len(sx) == 1 and sx[0].get("status") == "filled" and (sx[0].get("client_order_id") or "").endswith("-1")
    res.append(Result("T6-10", PASS if ok10 else FAIL,
                      {"sx": [(o.get("client_order_id"), o.get("status")) for o in sx]}, BROKER))
    facts["sx_cid"] = sx[0].get("client_order_id") if len(sx) == 1 else None
    return res


def _t5_broker(orders, bd, facts) -> List[Result]:
    # The outage window is passed in facts by the engine (from the activation time + fault offsets).
    w = facts.get("outage_window")
    res = []
    if not w:
        return [Result("T5-1", INCONCLUSIVE, "outage window unknown", BROKER),
                Result("T5-2", INCONCLUSIVE, "outage window unknown", BROKER)]
    start, end = w
    stops = [o for o in orders if o.get("side") == "sell" and o.get("type") in ("stop", "stop_limit")]
    prot_before = any((ts(o.get("submitted_at")) or ts(o.get("created_at"))) and
                      (ts(o.get("submitted_at")) or ts(o.get("created_at"))) < start for o in stops)
    res.append(Result("T5-1", PASS if prot_before else FAIL, {"window_start": start.isoformat()}, BROKER))
    xs = facts.get("filled_sell")
    x_at = ts(xs.get("filled_at")) if xs else None
    res.append(Result("T5-2", PASS if x_at and start <= x_at <= end else FAIL,
                      {"exit_fill": xs.get("filled_at") if xs else None,
                       "window": [start.isoformat(), end.isoformat()]}, BROKER))
    return res


# ---- journal ------------------------------------------------------------------------
def journal_results(spec: Spec, rows: Sequence[dict], request_id: str, report: Optional[dict],
                    lease_events: Sequence[dict] = ()) -> List[Result]:
    """rows: journal_events for the test window ordered by journaled_at:
    {kind, payload(dict), journaled_at}. report: the post-cleanup JOURNAL_REPORT
    style counters {pending_not_replayed, db_duplicate_ids} or None."""
    out: List[Result] = []
    if not rows:
        return [Result(c.cid, INCONCLUSIVE, "no journal rows (cleanup copy missing?)", JOURNAL)
                for c in spec.criteria if c.evidence == JOURNAL and c.cid not in
                ("C-PNL", "C-LEDGER", "C-HISTORY")]
    tests = [r for r in rows if r["kind"].startswith("test_") and (r["payload"] or {}).get("request") == request_id]
    kinds = [r["kind"] for r in tests]
    once = all(kinds.count(k) == 1 for k in ("test_entry_submit", "test_entry_fill", "test_entry_protected",
                                              "test_exit_request", "test_closed"))
    rep_ok = bool(report) and report.get("pending_not_replayed") == 0 and report.get("db_duplicate_ids") == 0
    out.append(Result("C-JOURNAL", PASS if once and rep_ok else (INCONCLUSIVE if not report else FAIL),
                      {"test_kinds": kinds, "report": report}, JOURNAL))
    trans = [(r["payload"].get("from"), r["payload"].get("to"), r["payload"].get("why", ""), r["journaled_at"])
             for r in rows if r["kind"] == "exit_transition"]
    rejects = [r for r in rows if r["kind"].startswith("exit_reprice")]
    if spec.scenario_id == "T6":
        out += _t6_journal(trans, rejects)
    if spec.scenario_id in ("L24", "T4", "T5", "T6"):
        closed = [t for t in trans if t[1] == "CLOSED"]
        recon = [t for t in trans if t[1] == "RECONCILED"]
        if spec.scenario_id == "T6":
            out.append(Result("T6-11", PASS if len(closed) == 1 and len(recon) == 1 else FAIL,
                              {"closed": len(closed), "reconciled": len(recon)}, JOURNAL))
    acquired = [e for e in lease_events if e.get("event") == "acquired"]
    # Normal run: two lease acquisitions in the window (activation restart + cleanup restart).
    if spec.scenario_id == "T4":
        out.append(Result("T4-1", PASS if len(acquired) == 3 else (FAIL if len(acquired) > 3 else INCONCLUSIVE),
                          {"lease_acquired_in_window": len(acquired), "expected": 3}, JOURNAL))
        restored = [t for t in trans if t[0] is None]
        out.append(Result("T4-2", PASS if restored else INCONCLUSIVE,
                          "restored transition rows are not journaled by d3befa1; see logs" if not restored else
                          {"restored": len(restored)}, JOURNAL))
    if spec.scenario_id == "T5":
        lost = [e for e in lease_events if e.get("event") not in ("acquired", "released", "reconciled")]
        out.append(Result("T5-5", PASS if len(acquired) == 2 and not lost else FAIL,
                          {"acquired": len(acquired), "other_lease_events": [e.get("event") for e in lost]},
                          JOURNAL))
    return out


def _t6_journal(trans, rejects) -> List[Result]:
    res = []
    to_states = [t[1] for t in trans]
    try:
        i_fb = to_states.index("FALLBACK_CANCEL")
    except ValueError:
        return [Result(c, FAIL, "no FALLBACK_CANCEL transition", JOURNAL)
                for c in ("T6-1", "T6-2", "T6-5", "T6-6", "T6-7")]
    fb_at = trans[i_fb][3]
    rej_before = [r for r in rejects if r["journaled_at"] <= fb_at]
    rej_after = [r for r in rejects if r["journaled_at"] > fb_at]
    res.append(Result("T6-1", PASS if len(rej_before) == 2 else FAIL, {"rejects_before_fallback": len(rej_before)},
                      JOURNAL))
    res.append(Result("T6-2", PASS, {"first_fallback_at": str(fb_at), "why": trans[i_fb][2]}, JOURNAL))
    after = trans[i_fb + 1:]
    seq = [t[1] for t in after]
    unc = [k for k, t in enumerate(after) if t[0] == "SELLING" and t[1] == "UNCERTAIN"]
    res.append(Result("T6-5", PASS if unc else FAIL, {"after_first_fallback": seq}, JOURNAL))
    reentry = [t for t in after if t[0] == "UNCERTAIN" and t[1] == "FALLBACK_CANCEL"
               and "confirmed not at Alpaca" in (t[2] or "")]
    res.append(Result("T6-6", PASS if len(reentry) == 1 else FAIL, {"reentries": len(reentry)}, JOURNAL))
    ok7 = "REPRICING" not in seq and not rej_after
    res.append(Result("T6-7", PASS if ok7 else FAIL, {"repricing_after": seq.count("REPRICING"),
                                                      "reprice_events_after": len(rej_after)}, JOURNAL))
    # INVARIANT-derived (pinned d3befa1):
    #  - cancel_at is only reset by _reset_fallback (adopt -> EXIT_WORKING) and _restore (-> RESTORE_PROTECTION);
    #  - cancels are only sent on a first entry into FALLBACK_CANCEL from another state via _fallback_cancel
    #    (its 'why' is never 'confirmed not at Alpaca'), the at-most-once re-send for a leg whose own GET shows
    #    it WORKING, and the unfilled-sell cancel (journals -> RESTORE_PROTECTION 'unfilled after 60 s').
    no_reset = not any(t[1] in ("EXIT_WORKING", "RESTORE_PROTECTION") for t in after)
    cancel_entries = [t for t in trans if t[1] == "FALLBACK_CANCEL" and "confirmed not at Alpaca" not in (t[2] or "")]
    res.append(Result("T6-8", PASS if no_reset and len(cancel_entries) == 1 else FAIL,
                      {"cancel_sending_fallback_entries": len(cancel_entries),
                       "derivation": "journal + broker legs terminal before re-entry + d3befa1 code invariant"},
                      INVARIANT))
    res.append(Result("T6-9", PASS if no_reset else FAIL,
                      {"reset_transitions_after_first_fallback": [t[1] for t in after if t[1] in
                                                                 ("EXIT_WORKING", "RESTORE_PROTECTION")],
                       "derivation": "only EXIT_WORKING/RESTORE_PROTECTION paths reset cancel_at in d3befa1"},
                      INVARIANT))
    return res


# ---- ledger -------------------------------------------------------------------------
def ledger_results(spec: Spec, ledger: Optional[dict], facts: Dict, fingerprint_ok: Optional[bool]) -> List[Result]:
    """ledger: {trades:[{action, qty, price, ledger_key}], closed:[{entry_order_id, exit_order_ids:[...],
    pnl, ledger_version}], allocations:[{entry_order_id, exit_order_id}], dup_keys, dup_entries,
    outstanding}."""
    if ledger is None:
        return [Result(c, INCONCLUSIVE, "ledger query failed or missing", JOURNAL)
                for c in ("C-PNL", "C-LEDGER", "C-HISTORY")]
    entry, sell = facts.get("entry"), facts.get("filled_sell")
    res = []
    if not entry or not sell:
        return [Result(c, INCONCLUSIVE, "broker entry/sell missing", JOURNAL) for c in ("C-PNL", "C-LEDGER")] + [
            Result("C-HISTORY", PASS if fingerprint_ok else (FAIL if fingerprint_ok is False else INCONCLUSIVE),
                   "", JOURNAL)]
    eid, xid = entry.get("id"), sell.get("id")
    t = ledger.get("trades", [])
    c = ledger.get("closed", [])
    a = ledger.get("allocations", [])
    keys_ok = (sorted(r.get("ledger_key") for r in t) == sorted([f"buy:{eid}", f"sell:{xid}"]))
    closed_ok = len(c) == 1 and c[0].get("entry_order_id") == eid and xid in (c[0].get("exit_order_ids") or [])
    alloc_ok = len(a) == 1 and a[0].get("entry_order_id") == eid and a[0].get("exit_order_id") == xid
    ints_ok = ledger.get("dup_keys") == 0 and ledger.get("dup_entries") == 0 and ledger.get("outstanding") == 0
    res.append(Result("C-LEDGER", PASS if keys_ok and closed_ok and alloc_ok and ints_ok else FAIL,
                      {"keys_ok": keys_ok, "closed_ok": closed_ok, "alloc_ok": alloc_ok, "integrity_ok": ints_ok},
                      JOURNAL))
    bp = facts.get("broker_pnl")
    lp = d(c[0].get("pnl")) if len(c) == 1 else None
    res.append(Result("C-PNL", PASS if bp is not None and lp is not None and bp == lp else FAIL,
                      {"broker": str(bp), "ledger": str(lp)}, JOURNAL))
    res.append(Result("C-HISTORY", PASS if fingerprint_ok else (FAIL if fingerprint_ok is False else INCONCLUSIVE),
                      "", JOURNAL))
    if spec.scenario_id == "T6":
        res.append(Result("T6-12", PASS if keys_ok and closed_ok and alloc_ok and ints_ok else FAIL, "", JOURNAL))
    if spec.scenario_id == "L24":
        sell_row = next((r for r in t if r.get("action") == "sell"), None)
        px_ok = sell_row is not None and d(sell_row.get("price")) == facts.get("exit_px") and d(
            sell_row.get("qty")) == Decimal("1")
        res.append(Result("L24-1", PASS if px_ok else FAIL, {"ledger_sell": sell_row}, JOURNAL))
        res.append(Result("L24-2", PASS if px_ok and bp == lp else FAIL, "", JOURNAL))
    if spec.scenario_id == "T5":
        res.append(Result("T5-3", PASS if keys_ok and closed_ok and alloc_ok and ints_ok else FAIL, "", JOURNAL))
        res.append(Result("T5-4", PASS if bp == lp and keys_ok else FAIL, "", JOURNAL))
    return res


# ---- outcome ------------------------------------------------------------------------
def outcome(spec: Spec, criteria: Sequence[str], accepted_invariant: Sequence[str],
            results: Iterable[Result], log_confirmed: Sequence[str] = ()) -> Tuple[str, Dict[str, Result]]:
    by = {}
    for r in results:
        prev = by.get(r.cid)
        # the worst status wins if a criterion is evaluated twice
        rank = {PASS: 0, INCONCLUSIVE: 1, FAIL: 2}
        if prev is None or rank[r.status] > rank[prev.status]:
            by[r.cid] = r
    kinds = {c.cid: c.evidence for c in spec.criteria}
    final = {}
    for cid in criteria:
        r = by.get(cid)
        if kinds.get(cid) == LOG:
            r = Result(cid, PASS if cid in log_confirmed else INCONCLUSIVE,
                       "confirmed by reporter from logs" if cid in log_confirmed else "awaiting log evidence", LOG)
        elif r is None:
            r = Result(cid, INCONCLUSIVE, "not evaluated", kinds.get(cid, ""))
        elif kinds.get(cid) == INVARIANT and r.status == PASS and cid not in accepted_invariant:
            r = Result(cid, INCONCLUSIVE, {"derived": r.detail, "note": "INVARIANT evidence not accepted by reviewer"},
                       INVARIANT)
        final[cid] = r
    statuses = {r.status for r in final.values()}
    if FAIL in statuses:
        return FAIL, final
    if INCONCLUSIVE in statuses:
        return INCONCLUSIVE, final
    return PASS, final
