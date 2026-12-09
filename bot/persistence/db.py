"""Optional Postgres persistence for the monitoring dashboard.

This module is intentionally decoupled from the trading logic: it only
records what already happened (decisions, trades, snapshots, notifications)
so the dashboard has a database to read from. It never influences a buy,
sell, or risk decision.

Design goals:
  * Zero impact if DATABASE_URL isn't set (e.g. local dev) - every record_*
    call becomes a no-op.
  * Never raise into the caller. A DB hiccup should slow nothing down and
    crash nothing - it just logs a warning and drops that one row, exactly
    like every other best-effort integration in this codebase.
  * One short-lived connection per write. At this bot's write volume (well
    under a hundred rows per 30-minute cycle) that's simpler and safer than
    managing a long-lived pool that Postgres or Railway might silently drop.
"""
from __future__ import annotations

import decimal
import json
import time
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)
_sleep = time.sleep   # patched in tests


def _row_to_dict(cols, row) -> Dict[str, Any]:
    """psycopg2 returns every NUMERIC column as decimal.Decimal, not float.
    Decimal refuses to mix with a plain float in ANY arithmetic - not
    "loses precision", raises TypeError immediately - and the trading
    logic's own price math is all done in float (see e.g.
    SentimentStrategy._maybe_trailing_stop_exit, alpaca_client.latest_price).
    A row handed back as decimal.Decimal is a bug waiting to crash the very
    first cycle that does arithmetic with it - see the trailing-stop
    incident this was found from (RISK_TRAILING_STOP_ENABLED crashed on
    every held position from the day it was turned on, because
    get_last_buy_trade's price came back as Decimal). Every raw DB row this
    module turns into a dict for the trading logic to consume goes through
    this, so callers get ordinary floats like every other price value in
    this codebase, and a future caller doesn't have to remember to cast."""
    return {c: (float(v) if isinstance(v, decimal.Decimal) else v) for c, v in zip(cols, row)}


# Tables the bot must be able to write for its risk state and audit trail.
# Checked by Recorder.health_check() every cycle.
REQUIRED_TABLES = ("trades", "closed_trades", "decisions", "heartbeats", "notifications",
                   "position_peaks", "journal_events")


class Recorder:
    def __init__(self, database_url: Optional[str] = None):
        self.database_url = database_url or os.environ.get("DATABASE_URL", "")
        self.enabled = bool(self.database_url)
        self._psycopg2 = None
        # Tracks whether the most recent write succeeded, so callers (see
        # bot/notifications/service.py) can detect a DB outage and raise a
        # Telegram-only alert without this module needing to know Telegram
        # exists. Starts True (optimistic) so a never-written Recorder isn't
        # reported as failing.
        self.healthy = True
        self.last_error: Optional[str] = None
        # Optional bot/reliability/journal.Journal: failed writes are appended
        # there instead of being dropped (set by main.build).
        self.journal = None
        # 2G: set when a CRITICAL write fails; cleared only after the DB gate
        # reconciles. Non-critical failures don't set it.
        self.critical_failed = False
        self.noncritical_failing = False
        self.on_noncritical_failure = None
        self.on_noncritical_recovered = None
        self._retry_budget = self.RETRY_BUDGET_PER_CYCLE_S
        if self.enabled:
            try:
                import psycopg2  # noqa: F401

                self._psycopg2 = psycopg2
            except ImportError:
                logger.warning(
                    "DATABASE_URL is set but psycopg2-binary isn't installed; "
                    "dashboard persistence disabled. Add psycopg2-binary to "
                    "requirements.txt and redeploy."
                )
                self.enabled = False
        else:
            logger.info("DATABASE_URL not set; dashboard persistence disabled "
                        "(bot still runs normally on CSV/JSON logs only).")

    # ---- internals ---------------------------------------------------
    def _journal_failed_write(self, sql: str, params: Dict[str, Any], critical: bool = False) -> None:
        if self.journal is None:
            return
        first = " ".join(sql.split())[:80]
        self.journal.append("db_write", {"statement": first, "sql": sql, "params": params,
                                         "error": self.last_error, "critical": critical})

    def health_check(self) -> bool:
        """Cheap connectivity check (connect + SELECT 1), run once per cycle
        by bot/reliability/db_gate.py. Updates `healthy`/`last_error`.
        Returns True when no DATABASE_URL is configured (nothing to check)."""
        if not self.enabled:
            return True
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
        except Exception as exc:  # noqa: BLE001
            self.healthy, self.last_error = False, str(exc)
            return False
        try:
            with conn:
                with conn.cursor() as cur:
                    # Not just "can we connect": the tables the bot writes to
                    # must exist. A reachable but empty database (schema never
                    # applied) is as unusable as an unreachable one.
                    cur.execute(
                        "SELECT " + ", ".join(f"to_regclass('public.{t}')" for t in REQUIRED_TABLES)
                    )
                    row = cur.fetchone() or ()
            missing = [t for t, found in zip(REQUIRED_TABLES, row) if found is None]
            if len(row) != len(REQUIRED_TABLES):
                missing = list(REQUIRED_TABLES)
            if missing:
                self.healthy = False
                self.last_error = ("database reachable but schema not applied - missing tables: "
                                   + ", ".join(missing) + " (run scripts/apply_schema.py)")
                return False
            self.healthy, self.last_error = True, None
            return True
        except Exception as exc:  # noqa: BLE001
            self.healthy, self.last_error = False, str(exc)
            return False
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def replay_journal(self, entries) -> Optional[int]:
        """Recover journal entries into the DB with their original timestamps.

        * Old-format entries (every kind except 'ledger_op') are ARCHIVED only:
          copied into journal_events with applied_at NULL - never re-executed
          (Decision AK §8: archived/unapplied).
        * Workstream B5: a 'ledger_op' entry carries keyed financial writes.
          Each is APPLIED in ONE transaction together with its journal_events
          row (applied_at set). A crash after that commit but before the local
          journal marks it replayed just re-runs it: every write is idempotent
          by its logical key, and the ack is idempotent by the entry id.
          An op that breaks a ledger invariant is archived unapplied, with the
          error, for review - never forced.
        Returns how many entries are now stored, or None if the DB couldn't be
        written (nothing is acknowledged; the journal keeps them pending)."""
        if not self.enabled:
            return 0
        from . import ledger_b

        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
        except Exception as exc:  # noqa: BLE001
            self.healthy, self.last_error = False, str(exc)
            return None
        archive = """
            INSERT INTO journal_events (id, journaled_at, kind, payload)
            VALUES (%(id)s, %(ts)s, %(kind)s, %(payload)s::jsonb)
            ON CONFLICT (id) DO NOTHING
        """
        try:
            for e in entries:
                if e.get("kind") == "ledger_op":
                    try:
                        with conn:
                            with conn.cursor() as cur:
                                ledger_b.apply_journal_entry(cur, e)
                        continue
                    except ledger_b.Retryable as exc:
                        logger.info("Journaled ledger op %s not applicable yet; kept pending: %s", e.get("id"), exc)
                        return None
                    except (ValueError, RuntimeError, KeyError, TypeError,
                            self._psycopg2.IntegrityError, self._psycopg2.DataError) as exc:
                        # Invariant breach / malformed op: archive, don't apply.
                        logger.error("LEDGER OP NOT APPLIED (archived for review) %s: %s", e.get("id"), exc)
                        payload = dict(e.get("payload") or {}, apply_error=str(exc))
                        with conn:
                            with conn.cursor() as cur:
                                cur.execute(archive + " RETURNING id",
                                            dict(id=e["id"], ts=e["ts"], kind=e["kind"],
                                                 payload=json.dumps(payload, default=str)))
                                if cur.fetchone() is None:
                                    # The id already exists. Already archived unapplied: nothing
                                    # new. Exists as APPLIED with a different payload: keep THIS
                                    # failure as its own unresolved record (once per payload) -
                                    # never lost behind ON CONFLICT.
                                    import uuid as _uuid
                                    rp = json.dumps(dict(payload, original_journal_id=e["id"]), default=str)
                                    cur.execute("SELECT applied_at IS NOT NULL FROM journal_events WHERE id = %s",
                                                (e["id"],))
                                    applied_row = cur.fetchone()[0]
                                    cur.execute("SELECT 1 FROM journal_events WHERE kind = 'ledger_op_refused' "
                                                "AND payload = %s::jsonb", (rp,))
                                    if not applied_row or cur.fetchone():
                                        continue
                                    cur.execute(archive, dict(
                                        id=str(_uuid.uuid4()), ts=e["ts"], kind="ledger_op_refused",
                                        payload=json.dumps(dict(payload, original_journal_id=e["id"]),
                                                           default=str)))
                        continue
                with conn:
                    with conn.cursor() as cur:
                        cur.execute(archive, dict(id=e["id"], ts=e["ts"], kind=e["kind"],
                                                  payload=json.dumps(e.get("payload"), default=str)))
            return len(entries)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Journal replay failed: %s", exc)
            self.healthy, self.last_error = False, str(exc)
            return None
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def _archive_refused(self, payload) -> bool:
        import uuid as _uuid

        rid = str(_uuid.uuid4())
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
            try:
                with conn:
                    with conn.cursor() as cur:
                        cur.execute("INSERT INTO journal_events (id, journaled_at, kind, payload) "
                                    "VALUES (%s, now(), 'ledger_op_refused', %s::jsonb)",
                                    (rid, json.dumps(payload, default=str)))
                if isinstance(self.last_ledger_result, dict):
                    self.last_ledger_result["archive_id"] = rid
                return True
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001
            logger.error("Could not archive refused ledger op in the DB (journaled locally): %s", exc)
            return False

    def ledger_schema_missing(self):
        """Decision AL §7: what the new-version writer needs but the DB lacks
        ([] = complete), or None if it can't be read."""
        from . import ledger_b

        if not self.enabled:
            return None
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
            try:
                with conn:
                    with conn.cursor() as cur:
                        return ledger_b.schema_missing(cur)
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Ledger schema check failed: %s", exc)
            return None

    def journal_ledger_ops(self, ops) -> str:
        """Keep keyed financial ops durably without touching the DB (used
        while the required schema is incomplete); applied by replay later."""
        from . import ledger_b

        if not ops:
            return "applied"
        try:
            if self.journal is None:
                raise RuntimeError("no journal configured")
            self.journal.append("ledger_op", {"ops": ledger_b.ops_to_json(ops), "critical": True})
            return "journaled"
        except Exception as exc:  # noqa: BLE001
            logger.critical("Ledger ops could not be journaled (%s); kept pending", exc)
            return "failed"

    def resolutions(self, journal_ids, exit_ids):
        """Decision AN §3: which UNRESOLVED items an operator has resolved in the
        DB (the single resolution point). {'journal': {id: bool}, 'outstanding':
        {exit_id: bool}}, or None if unreadable (callers keep blocking)."""
        if not self.enabled:
            return None
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
            try:
                with conn:
                    with conn.cursor() as cur:
                        cur.execute("SELECT id::text, resolved_at IS NOT NULL FROM journal_events WHERE id::text = ANY(%s)",
                                    (list(journal_ids),))
                        j = dict(cur.fetchall())
                        cur.execute("SELECT exit_order_id, resolved_at IS NOT NULL FROM ledger_outstanding "
                                    "WHERE exit_order_id = ANY(%s)", (list(exit_ids),))
                        o = dict(cur.fetchall())
                return {"journal": j, "outstanding": o}
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Resolution lookup failed: %s", exc)
            return None

    def unresolved_ledger_ops(self):
        """Decision AL §5: new-version financial events that were NOT applied
        and have no recorded resolution. None if unreadable (callers fail
        closed). Old-format archive-only kinds are not counted."""
        if not self.enabled:
            return 0
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
            try:
                with conn:
                    with conn.cursor() as cur:
                        cur.execute("SELECT (SELECT count(*) FROM journal_events "
                                    "        WHERE kind IN ('ledger_op', 'ledger_op_refused') "
                                    "        AND applied_at IS NULL AND resolved_at IS NULL) + "
                                    "       (SELECT count(*) FROM ledger_outstanding WHERE resolved_at IS NULL)")
                        return int(cur.fetchone()[0])
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Unresolved ledger-op check failed: %s", exc)
            return None

    def load_ledger_allocations(self, entry_order_ids):
        """Workstream B read: recorded allocations for these lots (Decimals), or
        None if the DB can't be read (the caller then defers - never guesses)."""
        from . import ledger_b

        if not self.enabled:
            return None
        ids = list(entry_order_ids)
        if not ids:
            return []
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
            try:
                with conn:
                    with conn.cursor() as cur:
                        return ledger_b.load_allocations(cur, ids)
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Ledger allocation read failed: %s", exc)
            return None

    # Decision AM §3: explicit outcomes (never a bare bool).
    APPLIED, JOURNALED, REFUSED, RETRYABLE, FAILED = "applied", "journaled", "refused", "retryable", "failed"

    def apply_ledger_ops(self, ops) -> str:
        """Workstream B: apply keyed financial ops in ONE transaction.
          applied   - committed now (details in self.last_ledger_result)
          journaled - DB unavailable; durably handed to the local journal as one
                      critical 'ledger_op' (applied by replay_journal later)
          refused   - invariant breach / contradiction: archived as UNRESOLVED
                      (DB, else local journal); entries blocked; never applied
          retryable - not applicable yet (e.g. row awaiting replay); nothing
                      written, caller keeps the work and retries
          failed    - could neither apply nor durably journal: caller keeps it."""
        from . import ledger_b

        self.last_ledger_result = None
        if not self.enabled or not ops:
            return self.FAILED
        payload = {"ops": ledger_b.ops_to_json(ops), "critical": True}
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
        except Exception as exc:  # noqa: BLE001
            return self._journal_ledger(payload, exc)
        try:
            with conn:
                with conn.cursor() as cur:
                    self.last_ledger_result = ledger_b.apply_ops(cur, payload["ops"])
            return self.APPLIED
        except ledger_b.Retryable as exc:
            self.last_ledger_result = {"retryable": str(exc)}
            logger.info("Ledger ops not applicable yet (will retry): %s", exc)
            return self.RETRYABLE
        except (ValueError, RuntimeError, self._psycopg2.IntegrityError, self._psycopg2.DataError) as exc:
            # Decision AL §5 / AM §3: preserve durably (DB first, local journal
            # as the fallback), UNRESOLVED; the ledger entry-blocker and its
            # critical alert take it from there.
            self.last_ledger_result = {"error": str(exc)}
            logger.critical("LEDGER OP REFUSED - UNRESOLVED financial recovery: %s", exc)
            if not self._archive_refused(dict(payload, apply_error=str(exc))):
                try:
                    if self.journal is None:
                        raise RuntimeError("no journal")
                    self.journal.append("ledger_op_refused", dict(payload, apply_error=str(exc)))
                except Exception as jexc:  # noqa: BLE001
                    logger.critical("Refused ledger op could not be preserved anywhere: %s", jexc)
            return self.REFUSED
        except Exception as exc:  # noqa: BLE001
            return self._journal_ledger(payload, exc)
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def _journal_ledger(self, payload, exc) -> str:
        self._note_critical_failure(exc)
        try:
            if self.journal is None:
                raise RuntimeError("no journal configured")
            self.journal.append("ledger_op", payload)
        except Exception as jexc:  # noqa: BLE001
            logger.critical("Ledger ops could not be applied (%s) NOR journaled (%s); kept pending", exc, jexc)
            return self.FAILED
        logger.warning("Ledger ops journaled for replay (DB unavailable): %s", exc)
        return self.JOURNALED

    # ---- Reliability v3 (2G): critical vs non-critical writes -------------
    # Critical = trading state the bot relies on (trades, closed_trades,
    # trailing peaks, stagnation checkpoints). A critical failure blocks NEW
    # entries until the DB health check AND a reconciliation succeed (see
    # bot/reliability/db_gate.py). Non-critical = analytics and status
    # (decisions, heartbeats, notifications, snapshots): retried briefly,
    # then journalled; never blocks trading, alerted once an hour.
    # Neither class ever blocks an exit. Missing analytics rows are never
    # treated as broker state: positions/orders always come from Alpaca.
    RETRY_DELAYS_S = (0.5, 1.0, 2.0)
    RETRY_BUDGET_PER_CYCLE_S = 5.0

    def begin_cycle(self) -> None:
        """Reset the per-cycle retry budget (called by the DB gate)."""
        self._retry_budget = self.RETRY_BUDGET_PER_CYCLE_S

    def _note_critical_failure(self, exc) -> None:
        self.critical_failed = True
        self.healthy = False
        self.last_error = str(exc)

    def _execute(self, sql: str, params: Dict[str, Any], critical: bool = False) -> None:
        if not self.enabled:
            return
        budget = getattr(self, "_retry_budget", self.RETRY_BUDGET_PER_CYCLE_S)
        delays = list(self.RETRY_DELAYS_S)
        while True:
            err = self._execute_once(sql, params)
            if err is None:
                if not critical and getattr(self, "noncritical_failing", False):
                    self.noncritical_failing = False
                    cb = getattr(self, "on_noncritical_recovered", None)
                    if cb:
                        cb()
                if critical or not getattr(self, "critical_failed", False):
                    self.healthy, self.last_error = True, None
                return
            if delays and budget >= delays[0]:
                d = delays.pop(0)
                budget -= d
                self._retry_budget = budget
                _sleep(d)
                continue
            break
        self.last_error = str(err)
        if critical:
            logger.warning("CRITICAL DB write failed (journaled; new entries blocked): %s", err)
            self._note_critical_failure(err)
        else:
            logger.warning("Non-critical DB write failed (journaled; trading continues): %s", err)
            self.healthy = False          # reported as a DB problem, but does not block entries
            self.noncritical_failing = True
            cb = getattr(self, "on_noncritical_failure", None)
            if cb:
                try:
                    cb(str(err))
                except Exception:  # noqa: BLE001
                    pass
        self._journal_failed_write(sql, params, critical=critical)

    def _execute_once(self, sql: str, params: Dict[str, Any]):
        """One attempt. Returns None on success, the exception otherwise."""
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
        except Exception as exc:  # noqa: BLE001
            return exc
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute(sql, params)
            return None
        except Exception as exc:  # noqa: BLE001
            return exc
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _json(value: Optional[Dict]) -> Optional[str]:
        return json.dumps(value, default=str) if value is not None else None

    # ---- public API ----------------------------------------------------
    def record_heartbeat(self, *, status: str, scheduler_status: str,
                          market_open: Optional[bool] = None, dry_run: Optional[bool] = None,
                          portfolio_value: Optional[float] = None, cash: Optional[float] = None,
                          equity: Optional[float] = None, buying_power: Optional[float] = None,
                          open_positions: Optional[int] = None, message: Optional[str] = None,
                          api_latency_ms: Optional[float] = None,
                          trading_mode: Optional[str] = None,
                          daytrade_count: Optional[int] = None,
                          pattern_day_trader: Optional[bool] = None,
                          market_regime: Optional[str] = None) -> None:
        self._execute(
            """
            INSERT INTO heartbeats
                (status, scheduler_status, market_open, dry_run, portfolio_value,
                 cash, equity, buying_power, open_positions, message, api_latency_ms,
                 trading_mode, daytrade_count, pattern_day_trader, market_regime)
            VALUES
                (%(status)s, %(scheduler_status)s, %(market_open)s, %(dry_run)s, %(portfolio_value)s,
                 %(cash)s, %(equity)s, %(buying_power)s, %(open_positions)s, %(message)s,
                 %(api_latency_ms)s, %(trading_mode)s, %(daytrade_count)s, %(pattern_day_trader)s,
                 %(market_regime)s)
            """,
            dict(status=status, scheduler_status=scheduler_status, market_open=market_open,
                 dry_run=dry_run, portfolio_value=portfolio_value, cash=cash, equity=equity,
                 buying_power=buying_power, open_positions=open_positions, message=message,
                 api_latency_ms=api_latency_ms, trading_mode=trading_mode,
                 daytrade_count=daytrade_count, pattern_day_trader=pattern_day_trader,
                 market_regime=market_regime),
        )

    def record_config_status(self, *, trading_mode: str, live_confirmed: bool,
                              risk_dry_run: bool, allow_submit: bool,
                              has_paper_keys: bool, has_live_keys: bool,
                              has_telegram: bool, commit_short: Optional[str] = None,
                              environment: Optional[str] = None) -> None:
        """One row per startup - the dashboard's Live Readiness page reads the
        latest row, since presence/absence of env vars can only be observed
        from inside the bot's own process (never the raw secret values)."""
        self._execute(
            """
            INSERT INTO config_status
                (trading_mode, live_confirmed, risk_dry_run, allow_submit,
                 has_paper_keys, has_live_keys, has_telegram, has_database,
                 commit_short, environment)
            VALUES
                (%(trading_mode)s, %(live_confirmed)s, %(risk_dry_run)s, %(allow_submit)s,
                 %(has_paper_keys)s, %(has_live_keys)s, %(has_telegram)s, true,
                 %(commit_short)s, %(environment)s)
            """,
            dict(trading_mode=trading_mode, live_confirmed=live_confirmed,
                 risk_dry_run=risk_dry_run, allow_submit=allow_submit,
                 has_paper_keys=has_paper_keys, has_live_keys=has_live_keys,
                 has_telegram=has_telegram, commit_short=commit_short, environment=environment),
        )

    def record_account_activities(self, rows) -> None:
        """Upsert a batch of Alpaca account activities (dividends, regulatory
        fees, non-resident withholding). Safe to call with an overlapping
        date window every day - ON CONFLICT keeps this idempotent on Alpaca's
        own activity id. `rows` is a list of dicts with the keys used below."""
        if not self.enabled or not rows:
            return
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB connect failed (activities sync dropped): %s", exc)
            self.healthy = False
            self.last_error = str(exc)
            return
        try:
            with conn:
                with conn.cursor() as cur:
                    for r in rows:
                        cur.execute(
                            """
                            INSERT INTO account_activities
                                (activity_id, activity_type, activity_date, symbol, net_amount,
                                 qty, per_share_amount, description, raw)
                            VALUES
                                (%(activity_id)s, %(activity_type)s, %(activity_date)s, %(symbol)s,
                                 %(net_amount)s, %(qty)s, %(per_share_amount)s, %(description)s, %(raw)s)
                            ON CONFLICT (activity_id) DO NOTHING
                            """,
                            dict(
                                activity_id=r["activity_id"], activity_type=r["activity_type"],
                                activity_date=r["activity_date"], symbol=r.get("symbol"),
                                net_amount=r.get("net_amount"), qty=r.get("qty"),
                                per_share_amount=r.get("per_share_amount"),
                                description=r.get("description"), raw=self._json(r.get("raw")),
                            ),
                        )
            self.healthy = True
            self.last_error = None
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB activities sync failed: %s", exc)
            self.healthy = False
            self.last_error = str(exc)
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def record_decision(self, *, symbol: str, decision: str, reason: Optional[str] = None,
                         sentiment_score: Optional[float] = None, sentiment_label: Optional[str] = None,
                         headline_count: Optional[int] = None, positive_headlines: Optional[int] = None,
                         negative_headlines: Optional[int] = None, rationale: Optional[str] = None,
                         price: Optional[float] = None, sma: Optional[float] = None,
                         change_pct: Optional[float] = None, volume_ratio: Optional[float] = None,
                         extra: Optional[Dict] = None, entry_path: Optional[str] = None) -> None:
        self._execute(
            """
            INSERT INTO decisions
                (symbol, decision, reason, sentiment_score, sentiment_label, headline_count,
                 positive_headlines, negative_headlines, rationale, price, sma, change_pct,
                 volume_ratio, extra, entry_path)
            VALUES
                (%(symbol)s, %(decision)s, %(reason)s, %(sentiment_score)s, %(sentiment_label)s,
                 %(headline_count)s, %(positive_headlines)s, %(negative_headlines)s, %(rationale)s,
                 %(price)s, %(sma)s, %(change_pct)s, %(volume_ratio)s, %(extra)s, %(entry_path)s)
            """,
            dict(symbol=symbol, decision=decision, reason=reason, sentiment_score=sentiment_score,
                 sentiment_label=sentiment_label, headline_count=headline_count,
                 positive_headlines=positive_headlines, negative_headlines=negative_headlines,
                 rationale=rationale, price=price, sma=sma, change_pct=change_pct,
                 volume_ratio=volume_ratio, extra=self._json(extra), entry_path=entry_path),
        )

    def record_trade(self, *, action: str, symbol: str, qty: float, price: float, notional: float,
                      sentiment, stop_price: float, take_profit: float, reason: str, rationale: str,
                      dry_run: bool, order_id: str, status: str,
                      sector: Optional[str] = None, market_regime: Optional[str] = None,
                      entry_path: Optional[str] = None,
                      strategy_version: Optional[str] = None,
                      requested_price: Optional[float] = None,
                      fill_confirmed: Optional[bool] = None) -> None:
        """One row per order. For a live buy (DQ3, 19 Nov): `price`/`qty` are
        Alpaca's filled_avg_price/filled_qty when `fill_confirmed` is True;
        when it is False the row is provisional (requested figures) and is
        completed once by confirm_entry_fill. `requested_price` keeps the
        decision-time price. Both None for every other kind of row."""
        self._execute(
            """
            INSERT INTO trades
                (action, symbol, qty, price, notional, stop_price, take_profit,
                 sentiment_score, sentiment_label, headline_count, positive_headlines,
                 negative_headlines, reason, rationale, dry_run, order_id, status,
                 sector, market_regime, entry_path, strategy_version,
                 requested_price, fill_confirmed)
            VALUES
                (%(action)s, %(symbol)s, %(qty)s, %(price)s, %(notional)s, %(stop_price)s,
                 %(take_profit)s, %(sentiment_score)s, %(sentiment_label)s, %(headline_count)s,
                 %(positive_headlines)s, %(negative_headlines)s, %(reason)s, %(rationale)s,
                 %(dry_run)s, %(order_id)s, %(status)s, %(sector)s, %(market_regime)s, %(entry_path)s,
                 %(strategy_version)s, %(requested_price)s, %(fill_confirmed)s)
            """,
            dict(action=action, symbol=symbol, qty=qty, price=price, notional=notional,
                 stop_price=stop_price, take_profit=take_profit,
                 sentiment_score=getattr(sentiment, "score", None),
                 sentiment_label=getattr(sentiment, "label", None),
                 headline_count=getattr(sentiment, "article_count", None),
                 positive_headlines=getattr(sentiment, "positive_count", None),
                 negative_headlines=getattr(sentiment, "negative_count", None),
                 reason=reason, rationale=rationale, dry_run=dry_run, order_id=order_id,
                 status=status, sector=sector, market_regime=market_regime, entry_path=entry_path,
                 strategy_version=strategy_version, requested_price=requested_price,
                 fill_confirmed=fill_confirmed),
            critical=True,
        )

    def confirm_entry_fill(self, *, order_id: str, price: float, qty: float, status: str) -> None:
        """Complete a PROVISIONAL buy row with the broker's final fill (DQ3).
        Touches only the row for this order that is still fill_confirmed =
        FALSE: a confirmed row, a legacy row (NULL) and every other trade are
        left exactly as they are, so it can run any number of times."""
        self._execute(
            """
            UPDATE trades
               SET price = %(price)s, qty = %(qty)s, notional = %(price)s * %(qty)s,
                   status = %(status)s, fill_confirmed = TRUE
             WHERE order_id = %(order_id)s AND action = 'buy' AND fill_confirmed IS FALSE
            """,
            dict(order_id=order_id, price=price, qty=qty, status=status),
            critical=True,
        )

    def pending_entry_fills(self) -> Optional[list]:
        """Provisional live buy rows still waiting for the broker's final fill:
        [{order_id, symbol, requested_price, qty, ts}], or None if unreadable."""
        if not self.enabled:
            return []
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Pending-fill lookup skipped (DB connect failed): %s", exc)
            return None
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT order_id, symbol, requested_price, qty, ts FROM trades
                         WHERE action = 'buy' AND fill_confirmed IS FALSE
                           AND dry_run IS NOT TRUE AND order_id IS NOT NULL AND order_id <> ''
                         ORDER BY ts
                        """
                    )
                    cols = [d[0] for d in cur.description]
                    return [_row_to_dict(cols, r) for r in cur.fetchall()]
        except Exception as exc:  # noqa: BLE001
            logger.warning("Pending-fill lookup failed: %s", exc)
            return None
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def record_closed_trade(self, *, symbol: str, qty: float, entry_price: float, exit_price: float,
                             pnl: float, pnl_pct: float, exit_reason: str,
                             entry_time: Optional[float] = None, buy_reason: Optional[str] = None,
                             news_summary: Optional[str] = None,
                             sector: Optional[str] = None, confidence_score: Optional[float] = None,
                             confidence_label: Optional[str] = None, market_regime: Optional[str] = None,
                             strategy_version: Optional[str] = None) -> None:
        entry_dt = (
            datetime.fromtimestamp(entry_time, tz=timezone.utc) if entry_time else None
        )
        self._execute(
            """
            INSERT INTO closed_trades
                (symbol, qty, entry_price, exit_price, pnl, pnl_pct, exit_reason,
                 entry_time, buy_reason, news_summary,
                 sector, confidence_score, confidence_label, market_regime, strategy_version)
            VALUES
                (%(symbol)s, %(qty)s, %(entry_price)s, %(exit_price)s, %(pnl)s, %(pnl_pct)s,
                 %(exit_reason)s, %(entry_time)s, %(buy_reason)s, %(news_summary)s,
                 %(sector)s, %(confidence_score)s, %(confidence_label)s, %(market_regime)s,
                 %(strategy_version)s)
            """,
            dict(symbol=symbol, qty=qty, entry_price=entry_price, exit_price=exit_price,
                 pnl=pnl, pnl_pct=pnl_pct, exit_reason=exit_reason, entry_time=entry_dt,
                 buy_reason=buy_reason, news_summary=news_summary,
                 sector=sector, confidence_score=confidence_score, confidence_label=confidence_label,
                 market_regime=market_regime, strategy_version=strategy_version),
            critical=True,
        )

    # ---- reads (for the bot's OWN daily/weekly performance report) ----
    # Everything above this point is write-only, by design (see module
    # docstring: this class exists to feed the dashboard, not to be read
    # back by the bot). These two methods are the one deliberate exception:
    # bot/reporting/performance.py needs *some* durable source for realized
    # P/L and trade counts, and the local CSVs it used to read
    # (logs/trades.csv, logs/closed_trades.csv) live on Railway's ephemeral
    # disk - wiped on every redeploy unless a Volume is attached. Postgres
    # survives redeploys and is the same data the dashboard already shows,
    # so reading it back here keeps the bot's own Telegram/log report
    # consistent with the dashboard instead of silently resetting to zero
    # every time we ship a fix.
    #
    # Both return None (not an empty list) on any failure - disabled
    # recorder, connect error, query error - so callers can tell "genuinely
    # no rows" apart from "couldn't read the table" and fall back to CSV
    # instead of reporting a false zero.
    def fetch_closed_trades(self, since: Optional[datetime] = None) -> Optional[list]:
        """Rows from closed_trades, newest first. Each row is a dict with at
        least 'ts' (exit time, UTC) and 'pnl'."""
        if not self.enabled:
            return None
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB connect failed (closed_trades read): %s", exc)
            self.healthy = False
            self.last_error = str(exc)
            return None
        try:
            from psycopg2.extras import RealDictCursor

            with conn:
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    if since is not None:
                        cur.execute(
                            "SELECT ts, symbol, pnl, pnl_pct, exit_reason FROM closed_trades "
                            "WHERE ts >= %(since)s ORDER BY ts DESC",
                            {"since": since},
                        )
                    else:
                        cur.execute(
                            "SELECT ts, symbol, pnl, pnl_pct, exit_reason FROM closed_trades "
                            "ORDER BY ts DESC"
                        )
                    rows = cur.fetchall()
            self.healthy = True
            self.last_error = None
            return list(rows)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB read failed (closed_trades): %s", exc)
            self.healthy = False
            self.last_error = str(exc)
            return None
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def fetch_trades(self, since: Optional[datetime] = None) -> Optional[list]:
        """Rows from trades, newest first. Each row is a dict with at least
        'ts' and 'action' ('buy' | 'sell')."""
        if not self.enabled:
            return None
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB connect failed (trades read): %s", exc)
            self.healthy = False
            self.last_error = str(exc)
            return None
        try:
            from psycopg2.extras import RealDictCursor

            with conn:
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    if since is not None:
                        cur.execute(
                            "SELECT ts, symbol, action FROM trades "
                            "WHERE ts >= %(since)s ORDER BY ts DESC",
                            {"since": since},
                        )
                    else:
                        cur.execute("SELECT ts, symbol, action FROM trades ORDER BY ts DESC")
                    rows = cur.fetchall()
            self.healthy = True
            self.last_error = None
            return list(rows)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB read failed (trades): %s", exc)
            self.healthy = False
            self.last_error = str(exc)
            return None
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def record_portfolio_snapshot(self, *, portfolio_value: Optional[float], cash: Optional[float],
                                   equity: Optional[float], buying_power: Optional[float],
                                   unrealized_pl: Optional[float], open_positions: Optional[int],
                                   exposure: Optional[float]) -> None:
        self._execute(
            """
            INSERT INTO portfolio_snapshots
                (portfolio_value, cash, equity, buying_power, unrealized_pl, open_positions, exposure)
            VALUES
                (%(portfolio_value)s, %(cash)s, %(equity)s, %(buying_power)s, %(unrealized_pl)s,
                 %(open_positions)s, %(exposure)s)
            """,
            dict(portfolio_value=portfolio_value, cash=cash, equity=equity,
                 buying_power=buying_power, unrealized_pl=unrealized_pl,
                 open_positions=open_positions, exposure=exposure),
        )

    def sync_open_positions(self, rows) -> None:
        """Replace the entire open_positions table with the current book in
        one transaction: delete what's no longer held, upsert what is. `rows`
        is a list of dicts with the columns listed below (entry_time may be
        a unix timestamp or None)."""
        if not self.enabled:
            return
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB connect failed (positions sync dropped): %s", exc)
            self.healthy = False
            self.last_error = str(exc)
            return
        try:
            with conn:
                with conn.cursor() as cur:
                    symbols = [r["symbol"] for r in rows]
                    if symbols:
                        cur.execute(
                            "DELETE FROM open_positions WHERE symbol <> ALL(%s)", (symbols,)
                        )
                    else:
                        cur.execute("DELETE FROM open_positions")
                    for r in rows:
                        entry_time = r.get("entry_time")
                        entry_dt = (
                            datetime.fromtimestamp(entry_time, tz=timezone.utc)
                            if entry_time else None
                        )
                        cur.execute(
                            """
                            INSERT INTO open_positions
                                (symbol, qty, avg_entry_price, current_price, market_value,
                                 unrealized_pl, unrealized_plpc, allocation_pct, ai_confidence,
                                 entry_reason, entry_time, updated_at)
                            VALUES
                                (%(symbol)s, %(qty)s, %(avg_entry_price)s, %(current_price)s,
                                 %(market_value)s, %(unrealized_pl)s, %(unrealized_plpc)s,
                                 %(allocation_pct)s, %(ai_confidence)s, %(entry_reason)s,
                                 %(entry_time)s, now())
                            ON CONFLICT (symbol) DO UPDATE SET
                                qty = EXCLUDED.qty, avg_entry_price = EXCLUDED.avg_entry_price,
                                current_price = EXCLUDED.current_price,
                                market_value = EXCLUDED.market_value,
                                unrealized_pl = EXCLUDED.unrealized_pl,
                                unrealized_plpc = EXCLUDED.unrealized_plpc,
                                allocation_pct = EXCLUDED.allocation_pct,
                                ai_confidence = EXCLUDED.ai_confidence,
                                entry_reason = EXCLUDED.entry_reason,
                                entry_time = EXCLUDED.entry_time,
                                updated_at = now()
                            """,
                            dict(
                                symbol=r["symbol"], qty=r.get("qty"),
                                avg_entry_price=r.get("avg_entry_price"),
                                current_price=r.get("current_price"),
                                market_value=r.get("market_value"),
                                unrealized_pl=r.get("unrealized_pl"),
                                unrealized_plpc=r.get("unrealized_plpc"),
                                allocation_pct=r.get("allocation_pct"),
                                ai_confidence=r.get("ai_confidence"),
                                entry_reason=r.get("entry_reason"),
                                entry_time=entry_dt,
                            ),
                        )
            self.healthy = True
            self.last_error = None
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB positions sync failed: %s", exc)
            self.healthy = False
            self.last_error = str(exc)
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def get_last_buy_trade(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Read-only escape hatch - the only read path in this otherwise
        write-only module, kept narrowly scoped on purpose.

        Used as a fallback in two places in bot/trading/strategy.py when
        the bot's own open-lot state (bot/state.py's local JSON file) has
        been lost - most commonly because Railway's ephemeral filesystem
        wiped it on a redeploy: _log_auto_exit() (without this, that exit
        would be silently dropped from closed_trades entirely - see that
        method's docstring), and _process_symbol()'s holding branch, which
        uses entry_path from this row so a live mean-reversion position
        doesn't silently fall back to the sentiment-exit rule after a
        redeploy, and ts as a durable entry_time for the momentum
        time-based exit. Returns the most recent 'buy' row for `symbol`
        from the trades table - the same table the dashboard's Portfolio
        page Stop Loss column reads from - or None if the DB is
        unavailable or has no matching row (e.g. a manually-opened
        position, or trade history predating this table)."""
        if not self.enabled:
            return None
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB connect failed (last-buy lookup skipped for %s): %s",
                            symbol, exc)
            return None
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT ts, qty, price, stop_price, take_profit, reason, rationale,
                               sector, market_regime, sentiment_score, sentiment_label,
                               entry_path, strategy_version
                        FROM trades
                        WHERE symbol = %(symbol)s AND action = 'buy'
                        ORDER BY ts DESC LIMIT 1
                        """,
                        dict(symbol=symbol),
                    )
                    row = cur.fetchone()
                    if row is None:
                        return None
                    cols = [d[0] for d in cur.description]
                    return _row_to_dict(cols, row)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB last-buy lookup failed for %s: %s", symbol, exc)
            return None
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def get_open_shadow_position(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Read-only, same narrowly-scoped exception as get_last_buy_trade()
        above: the bot needs to know, every cycle, whether a Strategy v2
        Path B (mean-reversion) SHADOW signal for `symbol` is still "open"
        so it can re-check the RSI-recovery/max-hold exit rule against it -
        see SentimentStrategy._process_symbol / _reversion_exit_reason in
        bot/trading/strategy.py.

        Deliberately NOT tracked in bot/state.py's local JSON file: that
        file lives on Railway's ephemeral disk and is wiped on every
        redeploy (see that module's docstring), which would silently
        orphan any shadow position open at deploy time - exactly the
        failure mode this bot already works around for real open-lot
        tracking via _log_closed_trade_from_history. Reading Postgres
        instead (the same durable store the dashboard's Shadow vs Live
        page reads) means a redeploy mid-signal just costs one missed
        cycle of exit-checking, never a lost or duplicated shadow round-trip.

        A shadow position is "open" when the most recent
        'reversion_shadow_buy' decision for `symbol` has no later
        'reversion_shadow_exit' decision after it. Returns that buy row
        (ts/price/reason/sentiment/...) or None if there isn't one, or if
        the DB is unreachable (fails toward "nothing open" - shadow
        tracking is purely observational and must never affect anything
        the bot actually trades)."""
        if not self.enabled:
            return None
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB connect failed (shadow-position lookup skipped for %s): %s",
                            symbol, exc)
            return None
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT id, ts, price, reason, sentiment_score, sentiment_label, rationale
                        FROM decisions
                        WHERE symbol = %(symbol)s AND decision = 'reversion_shadow_buy'
                        ORDER BY ts DESC LIMIT 1
                        """,
                        dict(symbol=symbol),
                    )
                    buy_row = cur.fetchone()
                    if buy_row is None:
                        return None
                    buy_cols = [d[0] for d in cur.description]
                    buy = _row_to_dict(buy_cols, buy_row)

                    cur.execute(
                        """
                        SELECT 1 FROM decisions
                        WHERE symbol = %(symbol)s AND decision = 'reversion_shadow_exit'
                          AND ts > %(buy_ts)s
                        LIMIT 1
                        """,
                        dict(symbol=symbol, buy_ts=buy["ts"]),
                    )
                    if cur.fetchone() is not None:
                        return None  # already resolved - not open
                    return buy
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB shadow-position lookup failed for %s: %s", symbol, exc)
            return None
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def get_shadow_verdict_progress(self) -> Optional[Dict[str, Any]]:
        """{"closed_count": int, "since_ts": datetime | None} for Path B's
        shadow round-trips - the exact figures the dashboard's Shadow vs
        Live page shows (see dashboard/app/api/shadow-comparison/route.ts:
        `since_ts` is the earliest reversion_shadow_buy/reversion_shadow_exit
        row, `closed_count` the count of reversion_shadow_exit rows). Used
        by NotificationService's one-time 'shadow_verdict_ready' alert so it
        fires off the same numbers a person checking the page would see, not
        a separately-computed approximation.

        Note this counts raw reversion_shadow_exit rows, not collapsed
        episodes - that's fine going forward (get_open_shadow_position's
        duplicate-open guard means one exit row per resolved episode from
        here on), but historical pre-fix data with an unresolved signal
        re-firing every cycle never produced exit rows at all, so it can't
        inflate this count either.

        Returns None (not a dict with zeros) on any DB problem, so the
        caller fails toward "can't tell yet" rather than treating an
        outage as "definitely not ready"."""
        if not self.enabled:
            return None
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB connect failed (shadow-verdict-progress lookup skipped): %s", exc)
            return None
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT
                            COUNT(*) FILTER (WHERE decision = 'reversion_shadow_exit') AS closed_count,
                            MIN(ts) FILTER (WHERE decision IN ('reversion_shadow_buy', 'reversion_shadow_exit')) AS since_ts
                        FROM decisions
                        """
                    )
                    row = cur.fetchone()
                    if row is None:
                        return None
                    closed_count, since_ts = row
                    return {"closed_count": closed_count or 0, "since_ts": since_ts}
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB shadow-verdict-progress lookup failed: %s", exc)
            return None
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def has_ever_notified(self, type_: str) -> bool:
        """True if a notification of this type has ever been recorded -
        a durable, redeploy-safe "fire once, ever" guard (unlike the
        in-memory _daily_loss_notified_date-style guards elsewhere in
        strategy.py, which reset on restart and are only meant to dedupe
        within a single day). Used by the one-time 'shadow_verdict_ready'
        alert: an in-memory guard would re-announce readiness on every
        Railway redeploy after the threshold is first crossed, which is
        exactly the kind of alert fatigue this is meant to avoid.

        Fails toward False (not yet notified) on any DB problem - worst
        case a rare duplicate alert if the DB was down at exactly the wrong
        moment, never a permanently-suppressed one."""
        if not self.enabled:
            return False
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB connect failed (has_ever_notified check skipped for %s): %s",
                            type_, exc)
            return False
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT 1 FROM notifications WHERE type = %(type)s LIMIT 1",
                        dict(type=type_),
                    )
                    return cur.fetchone() is not None
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB has_ever_notified check failed for %s: %s", type_, exc)
            return False
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def get_position_peak(self, symbol: str) -> Optional[float]:
        """Durable high-water mark for the software trailing-stop layer
        (risk.trailing_stop_enabled - see SentimentStrategy
        ._maybe_trailing_stop_exit). None if never recorded (a brand-new
        position, or a DB problem) - the caller treats that as "peak is
        just the entry price so far", never as an error."""
        if not self.enabled:
            return None
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB connect failed (peak lookup skipped for %s): %s", symbol, exc)
            return None
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT peak_price FROM position_peaks WHERE symbol = %(symbol)s",
                        dict(symbol=symbol),
                    )
                    row = cur.fetchone()
                    return float(row[0]) if row else None
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB peak lookup failed for %s: %s", symbol, exc)
            return None
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def update_position_peak(self, symbol: str, price: float) -> None:
        """Ratchet the stored peak up to `price` if it's higher - never
        down. Called every cycle from the trailing-stop check with
        whatever the live price is; GREATEST in the upsert makes this
        safe to call with a lower price too (a no-op) rather than
        requiring the caller to compare first. Best-effort: a failure
        here just means next cycle re-derives the same peak from
        entry_price/current_price again (see the caller's fallback),
        never something that should interrupt a trading decision."""
        if not self.enabled:
            return
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB connect failed (peak update dropped for %s): %s", symbol, exc)
            self._note_critical_failure(exc)
            return
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO position_peaks (symbol, peak_price, updated_at)
                        VALUES (%(symbol)s, %(price)s, now())
                        ON CONFLICT (symbol) DO UPDATE SET
                            peak_price = GREATEST(position_peaks.peak_price, EXCLUDED.peak_price),
                            updated_at = now()
                        """,
                        dict(symbol=symbol, price=price),
                    )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB peak update failed for %s: %s", symbol, exc)
            self._note_critical_failure(exc)
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def reset_position_peak(self, symbol: str, price: float) -> None:
        """Hard-overwrite (not ratchet) the stored peak to `price` - unlike
        update_position_peak, this is used exactly once, at buy time
        (_do_buy), specifically so a stale peak left over from this
        symbol's PRIOR holding period (if any) can never falsely trigger
        an immediate trailing-stop sell moments after a fresh re-entry.
        Best-effort, same posture as every other write here: a failure
        just means the first cycle or two rebuilds the peak from
        entry_price/current_price via the caller's fallback instead."""
        if not self.enabled:
            return
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB connect failed (peak reset dropped for %s): %s", symbol, exc)
            self._note_critical_failure(exc)
            return
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO position_peaks (symbol, peak_price, updated_at)
                        VALUES (%(symbol)s, %(price)s, now())
                        ON CONFLICT (symbol) DO UPDATE SET
                            peak_price = EXCLUDED.peak_price, updated_at = now()
                        """,
                        dict(symbol=symbol, price=price),
                    )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB peak reset failed for %s: %s", symbol, exc)
            self._note_critical_failure(exc)
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def clear_position_peak(self, symbol: str) -> None:
        """Remove the stored peak once a position closes - tidy-up, not
        strictly required for correctness (reset_position_peak at the next
        buy would fix a stale row anyway), but keeps this table free of
        rows for positions that no longer exist, same housekeeping as
        open_positions' own delete-on-close behavior."""
        if not self.enabled:
            return
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB connect failed (peak clear dropped for %s): %s", symbol, exc)
            return
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM position_peaks WHERE symbol = %(symbol)s", dict(symbol=symbol))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB peak clear failed for %s: %s", symbol, exc)
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    # ---- Stage 5: trailing stop v2 state (critical) -------------------------
    def get_trailing_state(self, symbol: str):
        """(ok, row). ok=False means the DB couldn't be read (UNKNOWN), which
        is different from ok=True, row=None (no stored state)."""
        if not self.enabled:
            return True, None
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Trailing-state read failed for %s: %s", symbol, exc)
            return False, None
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT entry_ref, entry_price, armed, extract(epoch from armed_at), peak_price, "
                        "peak_source FROM trailing_state WHERE symbol = %(symbol)s", dict(symbol=symbol))
                    row = cur.fetchone()
            if not row:
                return True, None
            return True, {"entry_ref": row[0], "entry_price": float(row[1]), "armed": bool(row[2]),
                          "armed_at": float(row[3]) if row[3] is not None else None,
                          "peak": float(row[4]), "peak_source": row[5] or "observed"}
        except Exception as exc:  # noqa: BLE001
            logger.warning("Trailing-state read failed for %s: %s", symbol, exc)
            return False, None
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def upsert_trailing_state(self, symbol: str, entry_ref: str, entry_price: float, armed: bool,
                              armed_at: Optional[float], peak: float, peak_source: str = "observed") -> None:
        """Critical write. Within the same position (entry_ref) the stored
        state only ratchets: armed stays armed, the peak only rises. A new
        entry_ref (new position) replaces the row."""
        self._execute(
            """
            INSERT INTO trailing_state (symbol, entry_ref, entry_price, armed, armed_at, peak_price,
                                        peak_source, updated_at)
            VALUES (%(symbol)s, %(ref)s, %(entry)s, %(armed)s,
                    CASE WHEN %(armed_at)s IS NULL THEN NULL ELSE to_timestamp(%(armed_at)s) END,
                    %(peak)s, %(src)s, now())
            ON CONFLICT (symbol) DO UPDATE SET
                armed = CASE WHEN trailing_state.entry_ref = EXCLUDED.entry_ref
                             THEN trailing_state.armed OR EXCLUDED.armed ELSE EXCLUDED.armed END,
                armed_at = CASE WHEN trailing_state.entry_ref = EXCLUDED.entry_ref
                                THEN coalesce(trailing_state.armed_at, EXCLUDED.armed_at)
                                ELSE EXCLUDED.armed_at END,
                peak_source = CASE WHEN trailing_state.entry_ref = EXCLUDED.entry_ref
                                        AND trailing_state.peak_price >= EXCLUDED.peak_price
                                   THEN trailing_state.peak_source ELSE EXCLUDED.peak_source END,
                peak_price = CASE WHEN trailing_state.entry_ref = EXCLUDED.entry_ref
                                  THEN GREATEST(trailing_state.peak_price, EXCLUDED.peak_price)
                                  ELSE EXCLUDED.peak_price END,
                entry_ref = EXCLUDED.entry_ref, entry_price = EXCLUDED.entry_price, updated_at = now()
            """,
            dict(symbol=symbol, ref=entry_ref, entry=entry_price, armed=armed, armed_at=armed_at, peak=peak,
                 src=peak_source),
            critical=True,
        )

    def clear_trailing_state(self, symbol: str) -> None:
        self._execute("DELETE FROM trailing_state WHERE symbol = %(symbol)s", dict(symbol=symbol))

    def get_stagnation_checkpoint(self, symbol: str) -> Optional[dict]:
        """Durable state for the momentum-exit stagnation gate (see
        SentimentStrategy._momentum_time_exit_reason). The checkpoint
        price/time mark the last point from which "has this genuinely
        moved" is measured; high/low_since_checkpoint are a running
        range ratcheted every cycle so the gate can tell, at window
        close, whether price ever strayed far enough to count as
        movement. None if never recorded (brand-new position, or a DB
        problem) - the caller falls back to the old entry_time-based
        behavior in that case, never treating it as an error."""
        if not self.enabled:
            return None
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB connect failed (stagnation lookup skipped for %s): %s", symbol, exc)
            return None
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT checkpoint_price, checkpoint_time, high_since_checkpoint, low_since_checkpoint
                        FROM position_stagnation_checkpoints WHERE symbol = %(symbol)s
                        """,
                        dict(symbol=symbol),
                    )
                    row = cur.fetchone()
                    if not row:
                        return None
                    return {
                        "checkpoint_price": float(row[0]),
                        "checkpoint_time": row[1],
                        "high_since_checkpoint": float(row[2]),
                        "low_since_checkpoint": float(row[3]),
                    }
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB stagnation lookup failed for %s: %s", symbol, exc)
            return None
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def update_stagnation_range(self, symbol: str, price: float) -> None:
        """Ratchet the running high/low since the current checkpoint -
        never touches checkpoint_price/checkpoint_time. Called every
        cycle with the live price so the window-close check can see
        the full range reached, not just the price at that instant. If
        no row exists yet (checkpoint never explicitly reset for this
        symbol), lazy-inits one anchored at this price/now rather than
        failing - a harmless fallback, since the normal path always
        reset_stagnation_checkpoint's at buy time anyway. Best-effort:
        a failure here just means the next cycle retries the same
        ratchet, never something that should interrupt a trading
        decision."""
        if not self.enabled:
            return
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB connect failed (stagnation range update dropped for %s): %s", symbol, exc)
            self._note_critical_failure(exc)
            return
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO position_stagnation_checkpoints
                            (symbol, checkpoint_price, checkpoint_time, high_since_checkpoint, low_since_checkpoint, updated_at)
                        VALUES (%(symbol)s, %(price)s, now(), %(price)s, %(price)s, now())
                        ON CONFLICT (symbol) DO UPDATE SET
                            high_since_checkpoint = GREATEST(position_stagnation_checkpoints.high_since_checkpoint, EXCLUDED.high_since_checkpoint),
                            low_since_checkpoint = LEAST(position_stagnation_checkpoints.low_since_checkpoint, EXCLUDED.low_since_checkpoint),
                            updated_at = now()
                        """,
                        dict(symbol=symbol, price=price),
                    )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB stagnation range update failed for %s: %s", symbol, exc)
            self._note_critical_failure(exc)
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def reset_stagnation_checkpoint(self, symbol: str, price: float) -> None:
        """Hard-overwrite the checkpoint price/time and both high/low to
        `price`/now - used at buy time (so a fresh position starts its
        own clean checkpoint, never inheriting a stale one from this
        symbol's prior holding period) and again whenever the stagnation
        gate itself decides price has genuinely moved since the last
        checkpoint (the window resets and extends from here). Best-effort,
        same posture as every other write here: a failure just means the
        next cycle's update_stagnation_range lazy-inits a row instead."""
        if not self.enabled:
            return
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB connect failed (stagnation reset dropped for %s): %s", symbol, exc)
            self._note_critical_failure(exc)
            return
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO position_stagnation_checkpoints
                            (symbol, checkpoint_price, checkpoint_time, high_since_checkpoint, low_since_checkpoint, updated_at)
                        VALUES (%(symbol)s, %(price)s, now(), %(price)s, %(price)s, now())
                        ON CONFLICT (symbol) DO UPDATE SET
                            checkpoint_price = EXCLUDED.checkpoint_price,
                            checkpoint_time = EXCLUDED.checkpoint_time,
                            high_since_checkpoint = EXCLUDED.high_since_checkpoint,
                            low_since_checkpoint = EXCLUDED.low_since_checkpoint,
                            updated_at = now()
                        """,
                        dict(symbol=symbol, price=price),
                    )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB stagnation reset failed for %s: %s", symbol, exc)
            self._note_critical_failure(exc)
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def clear_stagnation_checkpoint(self, symbol: str) -> None:
        """Remove the stored checkpoint once a position closes - tidy-up,
        not strictly required for correctness (reset_stagnation_checkpoint
        at the next buy would fix a stale row anyway), but keeps this
        table free of rows for positions that no longer exist, same
        housekeeping as clear_position_peak."""
        if not self.enabled:
            return
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB connect failed (stagnation clear dropped for %s): %s", symbol, exc)
            return
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "DELETE FROM position_stagnation_checkpoints WHERE symbol = %(symbol)s", dict(symbol=symbol)
                    )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB stagnation clear failed for %s: %s", symbol, exc)
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def has_logged_closed_trade_since(self, symbol: str, since_ts) -> bool:
        """True if a closed_trades row already exists for `symbol` with an
        exit time at or after `since_ts`. Paired with get_last_buy_trade()
        as a duplicate guard for the state-loss fallback in
        bot/trading/strategy.py's _log_closed_trade_from_history: if the
        normal sell path already logged this round-trip's exit (the common,
        harmless reason an open-lot lookup can come back empty - see that
        method's docstring), this returns True and the fallback skips
        rather than writing a second row for the same trade. Fails toward
        "not logged" (False) on any DB problem or missing timestamp, since
        the caller's fallback behavior on False is itself safe to repeat -
        worst case a rare harmless duplicate, never a silently dropped
        trade."""
        if not self.enabled or since_ts is None:
            return False
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB connect failed (dup-check skipped for %s): %s",
                            symbol, exc)
            return False
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT 1 FROM closed_trades
                        WHERE symbol = %(symbol)s AND ts >= %(since_ts)s
                        LIMIT 1
                        """,
                        dict(symbol=symbol, since_ts=since_ts),
                    )
                    return cur.fetchone() is not None
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB dup-check failed for %s: %s", symbol, exc)
            return False
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def record_notification(self, *, type_: str, title: str, message: Optional[str] = None,
                             severity: str = "info", metadata: Optional[Dict] = None) -> None:
        self._execute(
            """
            INSERT INTO notifications (type, severity, title, message, metadata)
            VALUES (%(type)s, %(severity)s, %(title)s, %(message)s, %(metadata)s)
            """,
            dict(type=type_, severity=severity, title=title, message=message,
                 metadata=self._json(metadata)),
        )

    def prune_old_decisions(self, retention_days: int = 120, batch_size: int = 5000) -> Optional[int]:
        """Deletes decisions rows older than retention_days, in batches, so
        the table doesn't grow forever (~90-100 rows/cycle, ~14 cycles/
        weekday - unbounded, this heads toward hundreds of thousands of
        rows/year against Postgres's 500MB volume). Run daily from
        main.py's run_prune_old_decisions via bot/scheduler.py's prune_fn.

        This is the ONLY table this (or any) pruning touches. trades,
        closed_trades, and notifications are never pruned - full buy/sell/
        P&L history has to survive indefinitely for tax records, which is
        exactly the constraint that ruled out pruning those tables at all.

        Explicitly excludes reversion_shadow_buy/reversion_shadow_exit rows
        from deletion at ANY age: get_shadow_verdict_progress() (above) and
        the dashboard's Shadow vs Live page both depend on the all-time
        earliest shadow row to compute "weeks observed" for Path B's
        readiness bar (SHADOW_VERDICT_MIN_CLOSED/MIN_WEEKS in
        bot/trading/strategy.py). Pruning those rows would silently corrupt
        that sample the same way the Decimal/float bug silently corrupted
        the trailing-stop sell path - quietly, with no error anywhere.

        Deletes in batches (batch_size rows per statement, each its own
        committed transaction) rather than one unbounded DELETE, so working
        through a large first-run backlog doesn't hold one long-running lock
        against a table several dashboard API routes read from concurrently
        (decisions, system-health, risk, home, shadow-comparison). Each
        batch uses the existing idx_decisions_ts index for its range scan.

        Returns the total number of rows deleted, or None if the DB isn't
        configured, or a connection error meant nothing could be attempted
        at all. Fails toward "did nothing further" rather than raising into
        the caller - this runs from a best-effort daily scheduler job, the
        same posture as every other Recorder integration point in this
        module; the next day's run just picks up where this one left off."""
        if not self.enabled:
            return None
        try:
            conn = self._psycopg2.connect(self.database_url, connect_timeout=5)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard DB connect failed (decisions prune skipped): %s", exc)
            return None
        total_deleted = 0
        try:
            with conn.cursor() as cur:
                while True:
                    cur.execute(
                        """
                        DELETE FROM decisions
                        WHERE id IN (
                            SELECT id FROM decisions
                            WHERE ts < now() - make_interval(days => %(retention_days)s)
                              AND decision NOT IN ('reversion_shadow_buy', 'reversion_shadow_exit',
                                                   'sentiment_exit_shadow')
                            ORDER BY ts
                            LIMIT %(batch_size)s
                        )
                        """,
                        dict(retention_days=retention_days, batch_size=batch_size),
                    )
                    deleted = cur.rowcount
                    conn.commit()
                    total_deleted += deleted
                    if deleted < batch_size:
                        break
            self.healthy = True
            self.last_error = None
            return total_deleted
        except Exception as exc:  # noqa: BLE001
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            logger.warning(
                "Dashboard DB decisions prune failed after deleting %d row(s): %s",
                total_deleted, exc,
            )
            self.healthy = False
            self.last_error = str(exc)
            return total_deleted if total_deleted else None
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
