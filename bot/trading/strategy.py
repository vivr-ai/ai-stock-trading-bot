"""One strategy cycle.

Per cycle:
  1. Build the candidate universe (static, or top-N most mentioned).
  2. Snapshot the account once (with retries). If that fails, skip the cycle.
  3. Detect names that exited since last cycle (bracket fills) -> cooldown +
     realized P/L logged to the closed-trade ledger.
  4. Check the market filters (don't buy into a falling market / below its
     long-term trend).
  5. For each symbol: headlines -> sentiment -> confirmation filters -> risk
     -> order/log.
  6. Append a cycle line to the daily summary log.

Buy rule (ALL must hold):
  * market not down more than market_filter_max_drop_pct today, AND SPY (or
    the configured proxy) is above its own market_regime_ma_period-day SMA
  * not already held, no live order pending, not in re-entry cooldown
  * sentiment score >= buy_threshold (+8) with >= min_headlines (5) headlines
  * price above its sma_period-day SMA (require_price_above_sma)
  * today's volume-so-far >= min_volume_ratio x the volume normally expected
    by THIS POINT in the trading session - its volume_lookback_days-day
    average scaled down by the fraction of the session elapsed (a 10am
    check is compared to ~10% of a full day's average, not the full
    average - see AlpacaBroker.market_snapshot / _session_elapsed_fraction).
    Comparing to the raw full-day average made this gate nearly impossible
    to clear before mid-afternoon regardless of how strong a stock's volume
    genuinely was; fixed August 2026 after multiple days of score 9-10
    candidates (AMZN, MSFT) still under 0.6x with 30 minutes left to trade.
  * NOT already up more than max_intraday_runup_pct since yesterday's close
  * under the per-cycle new-position cap AND the per-sector cap
  * passes the risk manager (size, position count, exposure cap)

Sell rule:
  * held AND score < sell_threshold (-5) AND >= sell_min_headlines headlines,
    OR held AND score <= sell_severe_threshold (-8) regardless of headline
    count (Strategy v3: a severe reading is trusted with less news behind it
    than the ordinary threshold requires - see
    SentimentStrategy._sentiment_exit_reason, and docs/sell-strategy.md for why this stayed a two-tier
    threshold rather than becoming a weighted composite like the buy score)
  * OR held (sentiment-momentum) AND momentum_max_hold_days have passed with
    no stop/target/sentiment exit having fired - a time-based backstop so a
    position that's going nowhere doesn't sit indefinitely (mirrors
    reversion_max_hold_days below). 0 disables it. See
    SentimentStrategy._momentum_time_exit_reason.
  * the -10% / +20% price exits are GTC bracket legs that fire at Alpaca;
    when they fire, the position simply "disappears" between cycles — caught
    by BotState.detect_exits() and logged to the closed-trade ledger from
    there, since we didn't place that closing order ourselves.
  * optional software trailing-stop layer (risk.trailing_stop_enabled, off
    by default) - checked ahead of either entry path's own sell rule, every
    cycle a position is held. When on, the broker bracket's take-profit leg
    widens to a distant backstop (trailing_stop_backstop_take_profit_pct)
    and this check becomes the real profit-taking mechanism instead: once
    price is up trailing_stop_activation_pct from entry, a durable
    per-symbol peak price is tracked (db/schema.sql's position_peaks
    table), and the position is sold once price pulls back
    trailing_stop_pct from that peak - letting winners run past the old
    hard +20% cap while still locking in gains on a real reversal. See
    SentimentStrategy._maybe_trailing_stop_exit.
"""
from __future__ import annotations

import logging
import math
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional, Set

from ..sentiment.base import SentimentResult
from ..universe.static_universe import sector_of
from .fills import fill_from_order, resolve_entry_fill


def _valid_number(x) -> bool:
    """True for a usable market-data value: a real, finite number. 0 and 0.0
    are valid (a flat day, no volume yet); None, NaN, +/-inf and non-numbers
    are not. Limitation 14: missing or invalid inputs must block an entry,
    never silently skip the check that needs them."""
    return (isinstance(x, (int, float)) and not isinstance(x, bool)
            and math.isfinite(x))


def _short_history(snap, needed: int) -> bool:
    """True when the snapshot says it was built from fewer completed daily
    bars than `needed`. A snapshot without a count (history_n None, e.g. a
    test fake) is not judged here; its missing values are caught elsewhere."""
    n = getattr(snap, "history_n", None)
    return n is not None and needed > 0 and n < needed

logger = logging.getLogger(__name__)

# Rule-of-thumb bar for "enough shadow data to form a view on Path B" - kept
# in sync BY HAND with the dashboard's own copy of these same two numbers
# (dashboard/app/shadow-comparison/page.tsx's MIN_CLOSED_FOR_A_READ /
# MIN_WEEKS_FOR_A_READ). There's no shared config surface between the Python
# bot and the TypeScript dashboard, so if one changes, change the other too.
SHADOW_VERDICT_MIN_CLOSED = 20
SHADOW_VERDICT_MIN_WEEKS = 4.0


@dataclass
class CycleStats:
    evaluated: int = 0
    buys: int = 0
    sells: int = 0
    blocked: int = 0


class _NullRecorder:
    """Stand-in used when no dashboard Recorder is configured, so call
    sites never need to check for None."""

    def __getattr__(self, _name):
        return lambda *a, **k: None


class SentimentStrategy:
    # DQ3: how long a live buy waits for Alpaca to report its final fill before
    # the row is written as provisional (completed by a later cycle).
    ENTRY_FILL_WAIT_S = 10.0

    def __init__(self, cfg, broker, universe, news, analyzer, risk,
                 trade_logger, summary_logger, state, closed_trade_logger=None,
                 recorder=None, version_provider=None, bot_control_provider=None,
                 db_gate=None):
        self.cfg = cfg
        self.broker = broker
        self.universe = universe
        self.news = news
        self.analyzer = analyzer
        self.risk = risk
        self.trade_logger = trade_logger
        self.summary_logger = summary_logger
        self.state = state
        self.closed_trade_logger = closed_trade_logger
        # Optional dashboard recorder. A no-op stand-in keeps every call site
        # below simple (no "if self.recorder" checks needed) when no DB is
        # configured - see bot/persistence/db.py.
        self.recorder = recorder if recorder is not None else _NullRecorder()
        # Read-only mirror of the dashboard's active strategy_versions row
        # (see bot/strategy_version.py) - falls back to "v1" if unset/
        # unreachable. The bot never creates or activates a version itself;
        # this only tags trades with whichever version a human already made
        # active on the dashboard.
        from ..strategy_version import StrategyVersionProvider
        self.version_provider = version_provider or StrategyVersionProvider(
            getattr(recorder, "database_url", None)
        )
        # Read-only mirror of the dashboard's bot_control row (see
        # bot/bot_control.py). Fails open (not paused) if unset/unreachable -
        # a DB hiccup should never silently halt trading. Pausing/resuming
        # is exclusively a dashboard action; the bot never sets this itself.
        from ..bot_control import BotControlProvider
        self.bot_control_provider = bot_control_provider or BotControlProvider(
            getattr(recorder, "database_url", None)
        )
        # Guards the daily-loss-limit notification so it fires once per
        # breach-day, not every 30-min cycle for the rest of the day.
        self._daily_loss_notified_date: Optional[str] = None
        # Same one-per-day guard for the PDT warning (see _maybe_notify_pdt).
        self._pdt_notified_date: Optional[str] = None
        # Tracks the last-seen pause state so the bot_paused/bot_resumed
        # notification fires once per state CHANGE, not every cycle while
        # paused (or every cycle once resumed).
        self._last_known_paused: bool = False
        # Same one-per-CHANGE pattern for AlpacaBroker.last_clock_degraded
        # (see alpaca_client.py's is_market_open): fires a "broker_issue"
        # alert once when Alpaca's clock endpoint starts failing over to the
        # local fallback, and a recovery note once it stops, instead of
        # spamming Telegram every 30 min while degraded.
        self._last_clock_degraded: bool = False
        # Symbols _adopt_legacy_positions submitted a NEW protective
        # stop/take-profit order for during the current cycle. _do_sell skips
        # only these (see the guard there) - NOT every symbol with any open
        # order, which is every held position, since each one always carries
        # its standing protective order. Reset at the top of each adoption pass.
        self._protected_this_cycle: Set[str] = set()
        # Stage 2 DB health gate (bot/reliability/db_gate.py). None = no gate
        # (tests / tools), which keeps the previous behaviour exactly.
        self.db_gate = db_gate
        # Broker position detail (avg entry price etc.), read at most once per
        # cycle and only when the DB can't supply what an exit rule needs.
        self._position_details_cache = None
        # In-memory trailing-stop peaks, so a DB outage can't reset a peak:
        # the effective peak is max(DB peak, this, current price).
        self._mem_peaks = {}

    def run_cycle(self, force: bool = False, scheduler_status: str = "scheduled") -> None:
        # Reliability v3 (2E): what this cycle achieved, read by main.py to
        # decide whether the external heartbeat gets a success ping. Only
        # "ok" and "market_closed" count as success.
        self.last_cycle_outcome = "started"
        # Reliability v3 (2I): an instance that doesn't hold the trading
        # lease (or hasn't reconciled since acquiring it) places no orders
        # and evaluates nothing - it is on standby.
        lease = getattr(self, "lease", None)
        if lease is not None:
            ready, why = lease.ensure_ready()
            if not ready:
                logger.warning("Cycle skipped: %s", why,
                               extra={"decision": "standby", "reason": "lease"})
                self.last_cycle_outcome = "standby"
                return
        market_open = self.broker.is_market_open()
        self._maybe_notify_clock_degraded()
        if not force and not market_open:
            logger.info("Market closed; skipping cycle.")
            if self.db_gate is not None:
                # Still check the DB outside market hours, so an overnight or
                # weekend outage is alerted (and reconciled) before the open.
                self.db_gate.check()
            self.recorder.record_heartbeat(
                status="running", scheduler_status=scheduler_status, market_open=False,
                dry_run=self.cfg.risk.dry_run, message="market closed; cycle skipped",
            )
            self.last_cycle_outcome = "market_closed"
            return
        if force:
            logger.info("FORCE: running one cycle ignoring market hours (test mode).")

        api_call_started = time.monotonic()
        try:
            acct = self.broker.account_snapshot()
            api_latency_ms = (time.monotonic() - api_call_started) * 1000.0
            open_positions = self.broker.open_positions()
            pending = self.broker.pending_order_symbols()
            exposure = self.broker.total_exposure()
        except Exception as exc:  # noqa: BLE001
            api_latency_ms = (time.monotonic() - api_call_started) * 1000.0
            logger.error("Account snapshot failed; skipping this cycle: %s", exc)
            self.recorder.record_heartbeat(
                status="error", scheduler_status=scheduler_status,
                dry_run=self.cfg.risk.dry_run, message=f"account snapshot failed: {exc}",
                api_latency_ms=api_latency_ms,
            )
            self.recorder.record_notification(
                type_="broker_issue", severity="warning", title="Account snapshot failed",
                message=str(exc),
            )
            self.last_cycle_outcome = f"account snapshot failed: {exc}"
            return

        market_regime, cached_spy_snap = self._compute_market_regime()

        self.recorder.record_heartbeat(
            status="running", scheduler_status=scheduler_status, market_open=True,
            dry_run=self.cfg.risk.dry_run, portfolio_value=acct.get("portfolio_value"),
            cash=acct.get("cash"), equity=acct.get("equity"),
            buying_power=acct.get("buying_power"), open_positions=len(open_positions),
            api_latency_ms=api_latency_ms, trading_mode=self.cfg.trading.mode,
            daytrade_count=acct.get("daytrade_count"),
            pattern_day_trader=acct.get("pattern_day_trader"),
            market_regime=market_regime,
        )
        self._maybe_notify_pdt(acct)
        self.recorder.record_portfolio_snapshot(
            portfolio_value=acct.get("portfolio_value"), cash=acct.get("cash"),
            equity=acct.get("equity"), buying_power=acct.get("buying_power"),
            unrealized_pl=None, open_positions=len(open_positions), exposure=exposure,
        )
        self._sync_open_positions_snapshot(acct.get("portfolio_value"))
        # Reliability v3 (2H): fresh protection sweep before any exit or entry
        # decision (restores confirmed-missing protection; never acts on
        # UNKNOWN). Its entry blocker is consulted below.
        protection = getattr(self, "protection", None)
        if protection is not None:
            try:
                protection.sweep()
            except Exception as exc:  # noqa: BLE001 - blocker below fails closed
                logger.error("Protection sweep failed: %s", exc)
        self._sync_pending_entry_fills()
        self._adopt_legacy_positions()

        exited = self.state.detect_exits(list(open_positions.keys()))
        if exited:
            logger.info("Detected exits since last cycle (cooldown started): %s",
                        ", ".join(exited))
            for sym in exited:
                self._log_auto_exit(sym)

        # Manual pause / Emergency Stop, set from the dashboard (see
        # bot/bot_control.py). Same "block new entries only" semantics as
        # every other gate here - sentiment sells and price brackets keep
        # managing existing positions. Checked first since it's the cheapest
        # (no API call) and most likely to be the actual reason on a given
        # cycle when it's set.
        is_paused, pause_reason = self.bot_control_provider.is_paused()
        if is_paused != self._last_known_paused:
            self._last_known_paused = is_paused
            if is_paused:
                logger.warning("Trading paused from dashboard%s; sentiment exits only this cycle.",
                               f" ({pause_reason})" if pause_reason else "",
                               extra={"decision": "block_new_entries", "reason": "manual_pause"})
                self.recorder.record_notification(
                    type_="bot_paused", severity="warning", title="Trading paused",
                    message=(pause_reason or "Paused from the dashboard.")
                    + " New entries are blocked; existing positions keep being managed.",
                )
            else:
                logger.info("Trading resumed from dashboard.")
                self.recorder.record_notification(
                    type_="bot_resumed", severity="info", title="Trading resumed",
                    message="New entries are allowed again.",
                )
        if is_paused:
            self.recorder.record_decision(symbol="*", decision="block_new_entries",
                                          reason="manual_pause")

        new_entries_allowed = not is_paused and not self.risk.daily_loss_breached(
            acct["equity"], acct["last_equity"]
        )
        # Why entries are blocked this cycle (first reason wins), recorded
        # against every would-be entry the block prevents (review 7 Nov).
        self._entry_block_reason = ("manual_pause" if is_paused
                                    else None if new_entries_allowed else "daily_loss_limit")
        if not new_entries_allowed and not is_paused:
            logger.warning("Daily loss limit breached; sentiment exits only this cycle.",
                           extra={"decision": "block_new_entries", "reason": "daily_loss_limit"})
            self.recorder.record_decision(symbol="*", decision="block_new_entries",
                                          reason="daily_loss_limit")
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            if self._daily_loss_notified_date != today:
                self._daily_loss_notified_date = today
                loss_pct = None
                if acct.get("last_equity"):
                    loss_pct = (acct["equity"] - acct["last_equity"]) / acct["last_equity"] * 100.0
                self.recorder.record_notification(
                    type_="daily_loss_limit", severity="warning",
                    title="Daily loss limit reached",
                    message=(
                        f"Kill switch engaged (limit {self.cfg.risk.daily_loss_limit_pct}%). "
                        f"Sentiment-driven exits still run; no new entries today."
                        + (f" Today's change: {loss_pct:.2f}%." if loss_pct is not None else "")
                    ),
                )

        # Stage 2: DB health gate. Runs every cycle (even if entries are
        # already blocked for another reason) so outages are detected,
        # alerted and reconciled promptly. Blocks NEW entries only; exits and
        # broker protective orders are unaffected.
        self._position_details_cache = None
        if self.db_gate is not None:
            db_ok = self.db_gate.check()
            ledger = getattr(self, "ledger", None)
            if ledger is not None and db_ok:
                try:
                    ledger.sync()          # Workstream B: finish pending financial work
                except Exception as exc:  # noqa: BLE001
                    logger.error("Ledger sync failed: %s", exc)
            if not db_ok and new_entries_allowed:
                new_entries_allowed = False
                self._entry_block_reason = f"db_unavailable: {self.db_gate.last_reason}"
                logger.warning("DB health gate: new entries blocked this cycle (%s).",
                               self.db_gate.last_reason,
                               extra={"decision": "block_new_entries", "reason": "db_unavailable"})
                self.recorder.record_decision(symbol="*", decision="block_new_entries",
                                              reason="db_unavailable")

        # Reliability v3 (2H/2I): other components that can block NEW entries
        # (protection status unknown or unresolved, lease not fresh). Exits
        # are never blocked here.
        active_blocks = {}
        for blocker in getattr(self, "entry_blockers", ()):
            key = "entry_block:" + type(getattr(blocker, "__self__", blocker)).__name__
            try:
                blocked, why = blocker()
            except Exception as exc:  # noqa: BLE001 - an erroring blocker fails closed
                blocked, why = True, f"entry check failed: {exc}"
            if blocked:
                active_blocks[key] = why
            if blocked and new_entries_allowed:
                new_entries_allowed = False
                self._entry_block_reason = str(why)
                logger.warning("New entries blocked this cycle: %s", why,
                               extra={"decision": "block_new_entries", "reason": why})
                self.recorder.record_decision(symbol="*", decision="block_new_entries",
                                              reason=str(why)[:120])
        self._alert_entry_blocks(active_blocks)

        new_entries_allowed = self._apply_market_filters(new_entries_allowed, cached_spy_snap)

        # Current sector concentration, so we don't pile into one correlated group.
        sector_counts = Counter(sector_of(s) for s in open_positions)

        symbols = self.universe.get_universe(self.cfg.universe.top_n)
        stats = CycleStats()

        for symbol in symbols:
            try:
                exposure = self._process_symbol(
                    symbol, acct, exposure, open_positions, pending,
                    sector_counts, new_entries_allowed, stats, market_regime,
                )
            except Exception as exc:  # noqa: BLE001 - isolate per-symbol failures
                logger.exception("Error processing %s: %s", symbol, exc,
                                 extra={"symbol": symbol, "decision": "error"})

        self._maybe_notify_shadow_verdict_ready()

        self.summary_logger.log_cycle(
            portfolio_value=acct["portfolio_value"],
            open_positions=len(open_positions),
            exposure=exposure,
            stats=stats,
        )
        self.last_cycle_outcome = "ok"

    def _apply_market_filters(self, new_entries_allowed: bool, cached_spy_snap) -> bool:
        """SPY daily-drop and regime filters for NEW entries only (exits and
        broker protection are never gated here). Returns whether new entries
        stay allowed. Missing, invalid or short-history inputs block
        (Limitation 14, fail-closed). Moved out of run_cycle unchanged apart
        from those checks, so it can be tested directly."""
        # Market filter 1: if the broad market is down hard today, don't open longs.
        if new_entries_allowed and self.cfg.strategy.market_filter_max_drop_pct > 0:
            mkt = self.broker.market_change_pct(self.cfg.strategy.market_filter_symbol)
            if not _valid_number(mkt):
                # Limitation 14: no usable daily change for the market proxy
                # means the daily-drop check cannot be evaluated - block all
                # new entries instead of skipping it. Exits are unaffected.
                logger.warning(
                    "Market filter: %s daily change unavailable or invalid (%r); "
                    "pausing new entries (fail-closed).",
                    self.cfg.strategy.market_filter_symbol, mkt,
                    extra={"decision": "block_new_entries", "reason": "market_change_unavailable",
                           "symbol": self.cfg.strategy.market_filter_symbol},
                )
                self.recorder.record_decision(
                    symbol=self.cfg.strategy.market_filter_symbol, decision="block_new_entries",
                    reason="market_change_unavailable",
                )
                new_entries_allowed = False
                self._entry_block_reason = self._entry_block_reason or "market_change_unavailable"
            elif mkt <= -self.cfg.strategy.market_filter_max_drop_pct:
                logger.warning(
                    "Market filter: %s down %.2f%% today; pausing new entries.",
                    self.cfg.strategy.market_filter_symbol, mkt,
                    extra={"decision": "block_new_entries", "reason": "intraday_drop",
                           "symbol": self.cfg.strategy.market_filter_symbol, "change_pct": mkt},
                )
                self.recorder.record_decision(
                    symbol=self.cfg.strategy.market_filter_symbol, decision="block_new_entries",
                    reason="intraday_drop", change_pct=mkt,
                )
                new_entries_allowed = False
                self._entry_block_reason = self._entry_block_reason or "intraday_drop"

        # Market filter 2 (regime): skip all new entries if the market proxy
        # (SPY by default) is below its own long-term (50-day) SMA — i.e. the
        # broad market is in a downtrend, not just a single bad day.
        if new_entries_allowed and self.cfg.strategy.market_regime_filter_enabled:
            # Reuse the snapshot _compute_market_regime() already fetched
            # this cycle (same symbol/sma_period/volume_lookback_days) rather
            # than hitting the API again for the same data.
            spy_snap = cached_spy_snap
            if spy_snap is not None and _short_history(spy_snap, self.cfg.strategy.market_regime_ma_period):
                # Limitation 14: an SMA over fewer completed sessions than the
                # regime period is not the regime SMA - block, don't trust it.
                logger.warning(
                    "Market regime filter: %s has only %s completed daily bar(s) for its "
                    "%d-day SMA; pausing new entries (fail-closed).",
                    self.cfg.strategy.market_filter_symbol, spy_snap.history_n,
                    self.cfg.strategy.market_regime_ma_period,
                    extra={"decision": "block_new_entries", "reason": "regime_history_insufficient",
                           "symbol": self.cfg.strategy.market_filter_symbol,
                           "history_n": spy_snap.history_n},
                )
                self.recorder.record_decision(
                    symbol=self.cfg.strategy.market_filter_symbol, decision="block_new_entries",
                    reason="regime_history_insufficient",
                )
                new_entries_allowed = False
                self._entry_block_reason = self._entry_block_reason or "regime_history_insufficient"
            elif (spy_snap is None or not _valid_number(spy_snap.sma) or spy_snap.sma <= 0
                    or not _valid_number(spy_snap.last) or spy_snap.last <= 0):
                logger.warning(
                    "Market regime filter: could not read %s's %d-day SMA; "
                    "pausing new entries (fail-closed).",
                    self.cfg.strategy.market_filter_symbol, self.cfg.strategy.market_regime_ma_period,
                    extra={"decision": "block_new_entries", "reason": "regime_data_unavailable"},
                )
                self.recorder.record_decision(
                    symbol=self.cfg.strategy.market_filter_symbol, decision="block_new_entries",
                    reason="regime_data_unavailable",
                )
                new_entries_allowed = False
                self._entry_block_reason = self._entry_block_reason or "regime_data_unavailable"
            elif spy_snap.last < spy_snap.sma:
                logger.warning(
                    "Market regime filter: %s (%.2f) below its %d-day SMA (%.2f); "
                    "pausing new entries.",
                    self.cfg.strategy.market_filter_symbol, spy_snap.last,
                    self.cfg.strategy.market_regime_ma_period, spy_snap.sma,
                    extra={"decision": "block_new_entries", "reason": "below_market_regime_sma",
                           "symbol": self.cfg.strategy.market_filter_symbol,
                           "price": spy_snap.last, "sma": spy_snap.sma},
                )
                self.recorder.record_decision(
                    symbol=self.cfg.strategy.market_filter_symbol, decision="block_new_entries",
                    reason="below_market_regime_sma", price=spy_snap.last, sma=spy_snap.sma,
                )
                new_entries_allowed = False
                self._entry_block_reason = self._entry_block_reason or "below_market_regime_sma"
        return new_entries_allowed

    def _alert_entry_blocks(self, active: dict) -> None:
        """Safety-gate entry blocks (lease, protection status): alert at once
        on the first occurrence, de-duplicate while it persists (reminder
        hourly), and announce recovery. Normal strategy blocks (pause,
        market filters, daily loss) are not alerted here."""
        alerts = getattr(self, "alerts", None)
        previous = self.__dict__.setdefault("_active_entry_blocks", {})
        if alerts is not None:
            for key, why in active.items():
                alerts.raise_(key, f"NEW ENTRIES BLOCKED: {why}. Existing positions and exits are "
                                   "still managed.", "critical", 3600)
            for key in set(previous) - set(active):
                alerts.resolve(key, f"Entries no longer blocked ({previous[key]} resolved).")
        self._active_entry_blocks = dict(active)

    def _compute_market_regime(self):
        """Classify the current market backdrop for Strategy Intelligence's
        win-rate-by-regime breakdown (and tags every trade entered this
        cycle). Volatility extremes take priority over trend - a 2%+ day
        matters more for risk context than which side of the SMA the market
        happens to be on. This is a lightweight heuristic (SPY's own daily
        change_pct as a volatility proxy, price vs its N-day SMA for trend),
        not a dedicated realized-volatility or VIX-based classifier - good
        enough for pattern discovery, not a claim of precision.

        Returns (regime_label_or_None, market_snapshot_or_None) - the
        snapshot is returned too so the market-regime FILTER below can reuse
        it instead of making a second identical API call this cycle.
        """
        try:
            snap = self.broker.market_snapshot(
                self.cfg.strategy.market_filter_symbol,
                sma_period=self.cfg.strategy.market_regime_ma_period,
                volume_lookback_days=self.cfg.strategy.market_regime_ma_period,
                session_tz=self.cfg.schedule.market_timezone,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not compute market regime: %s", exc)
            return None, None
        if snap is None or snap.change_pct is None:
            return None, snap
        change_pct = snap.change_pct
        if abs(change_pct) >= 2.0:
            return "high_volatility", snap
        if snap.sma is None:
            return None, snap
        near_sma = snap.sma > 0 and abs(snap.last - snap.sma) / snap.sma <= 0.005
        if abs(change_pct) <= 0.3 and near_sma:
            return "low_volatility", snap
        if snap.last > snap.sma * 1.005:
            return "bull", snap
        if snap.last < snap.sma * 0.995:
            return "bear", snap
        return "sideways", snap

    def _maybe_notify_pdt(self, acct) -> None:
        """Pattern Day Trader warning: FINRA restricts accounts under $25,000
        equity to 3 day trades per rolling 5-business-day window before
        they're flagged and blocked from opening new positions. Alpaca's
        `daytrade_count` / `pattern_day_trader` fields (surfaced by
        account_snapshot()) are the authoritative source - it enforces the
        rule, this just warns before it bites. Paper accounts don't
        meaningfully enforce PDT, but the count is still shown for
        awareness; the warning fires regardless of mode since it's useful
        practice for anyone planning to go live. Fires at most once per
        calendar day, same guard pattern as the daily-loss-limit notice."""
        daytrade_count = acct.get("daytrade_count")
        pattern_day_trader = acct.get("pattern_day_trader")
        equity = acct.get("equity")
        if daytrade_count is None:
            return
        approaching = daytrade_count >= 3  # the 4th day trade triggers the flag
        under_25k = equity is not None and equity < 25000
        if not (approaching or pattern_day_trader):
            return
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self._pdt_notified_date == today:
            return
        self._pdt_notified_date = today
        if pattern_day_trader:
            title = "Pattern Day Trader flag is ACTIVE on this account"
            severity = "critical"
            detail = ("Alpaca has flagged this account as a Pattern Day Trader. "
                      "New positions may be restricted until equity is at or above "
                      "$25,000." if under_25k else
                      "Alpaca has flagged this account as a Pattern Day Trader.")
        else:
            title = f"Approaching Pattern Day Trader limit ({daytrade_count}/4 day trades)"
            severity = "warning"
            detail = (
                f"{daytrade_count} day trades in the current rolling 5-business-day window. "
                "One more day trade will flag this account as a Pattern Day Trader"
                + (", which restricts trading below $25,000 equity." if under_25k else ".")
            )
        self.recorder.record_notification(
            type_="pdt_warning", severity=severity, title=title,
            message=f"{detail} mode={self.cfg.trading.mode} equity={equity}",
        )

    def _maybe_notify_clock_degraded(self) -> None:
        """Alert once when AlpacaBroker.is_market_open() has to fall back to
        the local weekday/hours check because Alpaca's own /v2/clock
        endpoint is unreachable (see alpaca_client.py), and once more when it
        recovers - same one-per-state-CHANGE pattern as
        bot_paused/bot_resumed below, so this doesn't spam Telegram every
        30-min cycle for as long as the outage lasts. Uses the existing
        "broker_issue" notification type (see bot/notifications/settings.py)
        so it's grouped with other broker-connectivity alerts and honors
        whatever channel the dashboard has configured for that type."""
        degraded = getattr(self.broker, "last_clock_degraded", False)
        if degraded and not self._last_clock_degraded:
            self._last_clock_degraded = True
            self.recorder.record_notification(
                type_="broker_issue", severity="warning",
                title="Alpaca market-clock check failing",
                message=(
                    "Could not fetch the market clock from Alpaca after retries; "
                    "falling back to a local weekday/hours check instead of "
                    "assuming the market is closed, so scan cycles continue "
                    "during real trading hours. See deploy logs for the "
                    "underlying Alpaca error."
                ),
            )
        elif not degraded and self._last_clock_degraded:
            self._last_clock_degraded = False
            self.recorder.record_notification(
                type_="broker_issue", severity="info",
                title="Alpaca market-clock check recovered",
            )

    def _sync_open_positions_snapshot(self, portfolio_value) -> None:
        """Push the full current book (with unrealized P/L straight from
        Alpaca, plus the entry reason/confidence recorded at buy time) to
        the dashboard's open_positions table. Best-effort: any failure here
        never affects trading, only what the dashboard shows.

        ai_confidence/entry_reason/entry_time are read from the durable
        `trades` table (Recorder.get_last_buy_trade) - NOT
        bot/state.py's ephemeral open-lot JSON, which is wiped on every
        Railway redeploy. That was the previous source, and it's exactly
        why the Portfolio page could show these for a symbol bought after
        the last redeploy but blank for anything held across one. Falls
        back to the ephemeral lot only if there's no durable buy row at
        all (e.g. a manually-adopted position with no trades-table
        history, or the DB briefly unreachable)."""
        try:
            detailed = self.broker.open_positions_detailed()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not fetch detailed positions for dashboard sync: %s", exc)
            return
        rows = []
        for symbol, pos in detailed.items():
            lot = self.state.peek_open(symbol) or {}
            try:
                buy = self.recorder.get_last_buy_trade(symbol) or {}
            except Exception as exc:  # noqa: BLE001
                logger.warning("Durable buy-row lookup failed for %s (falling back to "
                               "ephemeral state): %s", symbol, exc)
                buy = {}
            # Explicit None-checks, not `or`/`.get(k, default)` - a real
            # sentiment_score of 0.0 is falsy but valid, and a present key
            # with a None value (an adopted/backfilled buy row with no
            # sentiment data) must still fall through to the ephemeral lot.
            ai_confidence = buy.get("sentiment_score")
            if ai_confidence is None:
                ai_confidence = lot.get("sentiment_score")
            entry_reason = buy.get("reason")
            if entry_reason is None:
                entry_reason = lot.get("reason")
            entry_time = buy["ts"].timestamp() if buy.get("ts") else lot.get("entry_time")
            allocation_pct = (
                (pos.market_value / portfolio_value * 100.0)
                if portfolio_value else None
            )
            rows.append({
                "symbol": symbol, "qty": pos.qty, "avg_entry_price": pos.avg_entry_price,
                "current_price": pos.current_price, "market_value": pos.market_value,
                "unrealized_pl": pos.unrealized_pl, "unrealized_plpc": pos.unrealized_plpc,
                "allocation_pct": allocation_pct, "ai_confidence": ai_confidence,
                "entry_reason": entry_reason, "entry_time": entry_time,
            })
        self.recorder.sync_open_positions(rows)

    def _adopt_legacy_positions(self) -> None:
        """Positions that exist at the broker but weren't bought through this
        bot - manually opened, or predating this codebase's trade tracking
        (the Aug 2026 NVDA/TSLA/AAPL incident: real positions sitting with no
        stop-loss and no trades-table row, because submit_bracket_buy only
        attaches a bracket at the moment THIS bot buys something) - get two
        things backfilled here: a protective stop/take-profit order if one
        isn't already live, and a 'buy' row in the trades table if one is
        missing (needed for P/L reporting on exit - see
        _log_closed_trade_from_history - and for the Portfolio page's Stop
        Loss column, which reads the latest buy row's stop_price/take_profit).

        Runs every cycle but is cheap and a no-op once both are in place for
        every held symbol - not gated behind new_entries_allowed/pause since
        this manages risk on EXISTING positions, not new entries (same
        philosophy as the sentiment-driven sell path elsewhere in this file)."""
        self._protected_this_cycle = set()
        try:
            detailed = self.broker.open_positions_detailed()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Legacy-position adoption: could not fetch open positions: %s", exc)
            return
        if not detailed:
            return

        protected = self.broker.get_protected_symbols()
        if protected is None:
            # Couldn't read open orders: we don't know which positions are
            # protected, so do nothing this cycle rather than risk
            # submitting duplicate protective orders. Existing broker orders
            # are untouched; the next cycle retries.
            logger.warning("Legacy-position adoption skipped this cycle: protective-order "
                           "status unavailable (fail closed).")
            return

        for symbol, pos in detailed.items():
            has_buy_row = self.recorder.get_last_buy_trade(symbol) is not None
            needs_protection = symbol not in protected
            if has_buy_row and not needs_protection:
                continue  # fully tracked and protected already

            entry_price = pos.avg_entry_price
            qty = pos.qty
            if not entry_price or entry_price <= 0 or not qty or qty <= 0:
                continue
            stop_price = round(entry_price * (1.0 - self.cfg.risk.stop_loss_pct / 100.0), 2)
            effective_take_profit_pct = (
                self.cfg.risk.trailing_stop_backstop_take_profit_pct
                if self.cfg.risk.trailing_stop_enabled
                else self.cfg.risk.take_profit_pct
            )
            take_profit_price = round(entry_price * (1.0 + effective_take_profit_pct / 100.0), 2)

            protected_now = not needs_protection  # already had a bracket/OCO before this cycle
            protect_order_id = ""
            if needs_protection and getattr(self, "protection", None) is not None:
                # v3 2H: the protection manager owns restoring protection
                # (deterministic IDs, uncertainty handling, escalation);
                # adoption only backfills the trades row below.
                needs_protection = False
            if needs_protection:
                if self.cfg.risk.dry_run:
                    logger.info(
                        "[DRY RUN] would protect adopted position %s: %.4g shares @ %.2f "
                        "(stop %.2f / tp %.2f)", symbol, qty, entry_price, stop_price, take_profit_price,
                    )
                else:
                    try:
                        order = self.broker.submit_protective_exit(
                            symbol, qty, stop_price, take_profit_price,
                            client_order_id=f"adopt-{symbol}-{int(time.time())}",
                        )
                        protected_now = True
                        protect_order_id = order.order_id
                        self._protected_this_cycle.add(symbol)
                        logger.info(
                            "Adopted %s: submitted protective stop/take-profit order %s "
                            "(stop %.2f / tp %.2f) for a position this bot didn't buy itself.",
                            symbol, order.order_id, stop_price, take_profit_price,
                            extra={"symbol": symbol, "decision": "adopt_protect",
                                   "order_id": order.order_id, "stop_price": stop_price,
                                   "take_profit_price": take_profit_price},
                        )
                        self.recorder.record_notification(
                            type_="position_adopted", severity="info",
                            title=f"Protected adopted position: {symbol}",
                            message=(
                                f"{symbol} was already held but had no stop-loss (bought outside "
                                f"this bot, or predates its trade tracking). Submitted a protective "
                                f"stop @ {stop_price:.2f} / take-profit @ {take_profit_price:.2f}, "
                                f"based on its entry price of {entry_price:.2f}."
                            ),
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.error("Legacy-position protection failed for %s: %s", symbol, exc)
                        self.recorder.record_notification(
                            type_="error", severity="warning",
                            title=f"Could not protect adopted position: {symbol}",
                            message=str(exc),
                        )

            if not has_buy_row:
                fill = self.broker.last_fill(symbol, side="buy")
                reason = "adopted_legacy_position"
                rationale = (
                    "Already held when this bot's trade tracking started (or bought outside "
                    "the bot). Entry price is Alpaca's recorded average entry price for the "
                    "position; backfilled automatically so P/L reporting works normally on exit."
                )
                placeholder = SentimentResult(
                    symbol=symbol, score=0.0, label="unknown", rationale=rationale, article_count=0,
                )
                notional = entry_price * qty
                backfill_stop = stop_price if protected_now else 0.0
                backfill_tp = take_profit_price if protected_now else 0.0
                order_id_for_row = protect_order_id or (fill.order_id if fill else "")
                status = "adopted" if protected_now else "adopted_unprotected"
                # Deliberately NOT logged to self.trade_logger (the local CSV):
                # bot/reporting/performance.py's daily "Trades today" count
                # (and the EOD Telegram summary) sums that CSV's action=='buy'
                # rows for today's date - a backfill isn't a trading decision
                # made today, just bookkeeping catching up on one made outside
                # the bot, and counting it there would overstate the day's
                # real buy activity. record_trade below (the Postgres `trades`
                # table) still gets it, since that's what the Portfolio/Trade
                # History pages and get_last_buy_trade() need.
                self.recorder.record_trade(
                    action="buy", symbol=symbol, qty=qty, price=entry_price, notional=notional,
                    sentiment=placeholder, stop_price=backfill_stop, take_profit=backfill_tp,
                    reason=reason, rationale=rationale, dry_run=False,
                    order_id=order_id_for_row, status=status,
                    sector=sector_of(symbol), market_regime=None,
                )
                self.state.record_open(
                    symbol, entry_price, qty, reason=reason, sentiment_score=0.0,
                    sentiment_label="unknown", rationale=rationale, sector=sector_of(symbol),
                    market_regime=None, strategy_version=self.version_provider.current_version(),
                )
                logger.info(
                    "Adopted %s: backfilled trades-table entry (%.4g shares @ %.2f) so P/L "
                    "reporting and the dashboard work normally for this position going forward.",
                    symbol, qty, entry_price,
                    extra={"symbol": symbol, "decision": "adopt_backfill"},
                )

    def _log_closed_trade_from_history(self, symbol: str, exit_price: Optional[float],
                                        exit_reason: str) -> None:
        """Fallback exit-logging path, called whenever BotState has no
        open-lot record for `symbol` at exit time - almost always because
        bot/state.py's local JSON file was wiped by a Railway redeploy
        (ephemeral filesystem, no Volume attached) since this position was
        opened, NOT because the exit was already logged through the normal
        path. That second case is real too though (see _log_auto_exit's
        docstring), so before writing anything here we check whether a
        closed_trades row already exists for this symbol dated after its
        last buy - if so, the normal path already handled it and we skip,
        rather than double-counting one round-trip's P/L.

        Reconstructs entry price/qty/context from the trades table - the
        same table the dashboard's Portfolio page Stop Loss column reads
        from - instead of silently dropping this trade's P/L from every
        performance report forever."""
        if self.closed_trade_logger is None or self.recorder is None:
            return
        if exit_price is None:
            logger.warning("Exit for %s: no open-lot state and no exit price "
                           "available; trade not logged.", symbol)
            return
        last_buy = self.recorder.get_last_buy_trade(symbol)
        if last_buy is None:
            logger.warning(
                "Exit for %s: no open-lot state AND no prior buy row in "
                "trades table; entry price is unrecoverable, so this trade's "
                "P/L cannot be added to closed_trades. Exit price was %.2f.",
                symbol, exit_price,
            )
            return
        buy_ts = last_buy.get("ts")
        if self.recorder.has_logged_closed_trade_since(symbol, buy_ts):
            logger.info(
                "Exit for %s: already logged via the normal sell path for "
                "this round-trip; skipping to avoid a duplicate closed_trades row.",
                symbol,
            )
            return
        # Same defensive cast as _maybe_trailing_stop_exit above, and for the
        # same reason: get_last_buy_trade() already normalizes NUMERIC
        # columns to float, but exit_price here is a plain float too (see
        # this method's signature), and float arithmetic with a
        # decimal.Decimal raises TypeError rather than losing precision -
        # this fallback path exists specifically to recover a trade after a
        # Railway redeploy wiped local state, so it's exactly the wrong
        # place to have a second, unrelated failure mode.
        entry_price = float(last_buy["price"])
        qty = float(last_buy["qty"])
        # buy_ts is already sitting right here (needed above for the
        # duplicate-logging check) - converting it the same way
        # _resolve_lot does, instead of hardcoding entry_time=None, is what
        # actually fixes the blank "Entry" column/missing hold-duration data
        # for every reconstructed trade (see Strategy Intelligence's
        # avgHoldingPeriodDays, which silently drops any trade with no
        # entry_time).
        entry_time = buy_ts.timestamp() if isinstance(buy_ts, datetime) else None
        full_reason = f"{exit_reason} (reconstructed - open-lot state was lost)"
        pnl = self.closed_trade_logger.log(
            symbol, qty, entry_price, exit_price,
            exit_reason=full_reason, entry_time=entry_time,
        )
        logger.info(
            "Closed trade (reconstructed from trades table - open-lot state "
            "was missing) %s: entry=%.2f exit=%.2f pnl=%.2f",
            symbol, entry_price, exit_price, pnl,
            extra={"symbol": symbol, "decision": "closed_trade", "entry_price": entry_price,
                   "exit_price": exit_price, "pnl": pnl, "exit_reason": exit_reason},
        )
        pnl_pct = ((exit_price - entry_price) / entry_price * 100.0) if entry_price else 0.0
        self.recorder.record_closed_trade(
            symbol=symbol, qty=qty, entry_price=entry_price, exit_price=exit_price,
            pnl=pnl, pnl_pct=pnl_pct, exit_reason=full_reason,
            entry_time=entry_time, buy_reason=last_buy.get("reason"),
            news_summary=last_buy.get("rationale"), sector=last_buy.get("sector"),
            confidence_score=last_buy.get("sentiment_score"),
            confidence_label=last_buy.get("sentiment_label"),
            market_regime=last_buy.get("market_regime"),
            strategy_version=last_buy.get("strategy_version"),
        )
        self.recorder.record_notification(
            type_="trade_executed", title=f"{symbol} position closed (reconstructed)",
            message=(f"entry={entry_price:.2f} exit={exit_price:.2f} pnl={pnl:.2f} - "
                     f"reconstructed from trade history because open-lot state was lost"),
            severity="info" if pnl >= 0 else "warning",
        )
        # Open-lot state was lost, so the normal clear_* calls in _do_sell
        # never ran for this round-trip - clean up both durable per-position
        # tables here too, same as _do_sell does on the normal path.
        if self.recorder is not None:
            self.recorder.clear_position_peak(symbol)
            self.__dict__.setdefault("_mem_peaks", {}).pop(symbol, None)
            self.__dict__.setdefault("_trail_mem", {}).pop(symbol, None)
            if hasattr(self.recorder, "clear_trailing_state"):
                self.recorder.clear_trailing_state(symbol)
            self.recorder.clear_stagnation_checkpoint(symbol)

    @staticmethod
    def _classify_bracket_exit(
        stop_price: Optional[float], take_profit_price: Optional[float],
        exit_price: Optional[float],
    ) -> str:
        """Best-effort split of a broker-side bracket fill into the leg that
        actually fired, requested so the "Exits by sell rule" dashboard panel
        can show stop-loss and take-profit separately instead of one combined
        bucket. We don't get an explicit signal from Alpaca about which OCO
        leg filled by the time this runs (the position has simply vanished
        from the account by the next cycle) - so this infers it from where
        the exit price landed relative to the two bracket legs recorded at
        buy time (submit_bracket_buy's stop_price / take_profit_price,
        persisted on the trades row - see bot/trading/risk.py's
        RiskManager.evaluate()). stop_price is always below entry and
        take_profit_price always above it, so the midpoint between them
        cleanly separates the two: a stop fill lands at-or-near stop_price
        (possibly a little below it on a fast-moving/gapping market), and a
        take-profit fill lands at-or-near take_profit_price - neither should
        ever land near the midpoint in practice. Falls back to the old
        combined label when either bracket price is missing (e.g. a
        manually-opened position with no recorded trades row, or a position
        opened before this column existed) rather than guessing."""
        if stop_price is None or take_profit_price is None or exit_price is None:
            return "auto_exit (stop_loss_or_take_profit)"
        try:
            stop_price = float(stop_price)
            take_profit_price = float(take_profit_price)
            exit_price = float(exit_price)
        except (TypeError, ValueError):
            return "auto_exit (stop_loss_or_take_profit)"
        if stop_price <= 0 or take_profit_price <= 0:
            return "auto_exit (stop_loss_or_take_profit)"
        midpoint = (stop_price + take_profit_price) / 2.0
        return "auto_exit (stop_loss)" if exit_price <= midpoint else "auto_exit (take_profit)"

    def _log_auto_exit(self, symbol: str) -> None:
        """A position vanished since last cycle without us closing it here —
        almost always a bracket stop-loss/take-profit fill. Look up the fill
        and log realized P/L against the open-lot entry we recorded at buy
        time. If we already logged this exit ourselves (see _do_sell), the
        open lot is already gone - `_log_closed_trade_from_history` below
        detects that case (via has_logged_closed_trade_since) and no-ops
        rather than double-logging it. If the open lot is gone because
        bot/state.py's local file was wiped by a redeploy instead, that same
        fallback reconstructs the trade from the trades table so it isn't
        silently lost from closed_trades.

        Either way, we also look up the bracket legs recorded at buy time
        (trades.stop_price / trades.take_profit) and use
        _classify_bracket_exit to log the specific leg that fired, instead of
        the old always-ambiguous "stop_loss_or_take_profit" label."""
        ledger = getattr(self, "ledger", None)
        if ledger is not None:
            # Workstream B / L23: attribute the exit to the orders that actually
            # executed (bracket legs, our own sells) - never last_fill or a
            # market price. Reason comes from the executed leg.
            ledger.broker_side_exit(symbol)
            self.__dict__.get("_direct_sells", {}).pop(symbol, None)
            self.state.pop_open(symbol)
            if self.recorder is not None:
                self.recorder.clear_position_peak(symbol)
                self.__dict__.setdefault("_mem_peaks", {}).pop(symbol, None)
                self.__dict__.setdefault("_trail_mem", {}).pop(symbol, None)
                if hasattr(self.recorder, "clear_trailing_state"):
                    self.recorder.clear_trailing_state(symbol)
                self.recorder.clear_stagnation_checkpoint(symbol)
            return
        if self.closed_trade_logger is None:
            return
        lot = self.state.peek_open(symbol)
        if lot is None:
            fill = self.broker.last_fill(symbol, side="sell")
            exit_price = fill.filled_avg_price if fill else self.broker.latest_price(symbol)
            last_buy = self.recorder.get_last_buy_trade(symbol) if self.recorder else None
            reason = self._classify_bracket_exit(
                last_buy.get("stop_price") if last_buy else None,
                last_buy.get("take_profit") if last_buy else None,
                exit_price,
            )
            self._log_closed_trade_from_history(symbol, exit_price, reason)
            return
        fill = self.broker.last_fill(symbol, side="sell")
        exit_price = fill.filled_avg_price if fill else self.broker.latest_price(symbol)
        if exit_price is None:
            logger.warning("Could not resolve exit price for auto-exited %s; "
                           "leaving open-lot record for a later cycle.", symbol)
            return
        self.state.pop_open(symbol)
        # bot/state.py's open-lot record doesn't carry the bracket legs (see
        # BotState.record_open) - only entry_price/qty/entry_time - so we
        # look them up the same way the reconstruction path above does.
        last_buy = self.recorder.get_last_buy_trade(symbol) if self.recorder else None
        reason = self._classify_bracket_exit(
            last_buy.get("stop_price") if last_buy else None,
            last_buy.get("take_profit") if last_buy else None,
            exit_price,
        )
        pnl = self.closed_trade_logger.log(
            symbol, lot["qty"], lot["entry_price"], exit_price,
            exit_reason=reason, entry_time=lot.get("entry_time"),
        )
        logger.info("Closed trade (auto-exit) %s: entry=%.2f exit=%.2f pnl=%.2f reason=%s",
                    symbol, lot["entry_price"], exit_price, pnl, reason,
                    extra={"symbol": symbol, "decision": "closed_trade",
                           "entry_price": lot["entry_price"], "exit_price": exit_price,
                           "pnl": pnl, "exit_reason": reason})
        pnl_pct = ((exit_price - lot["entry_price"]) / lot["entry_price"] * 100.0
                   if lot["entry_price"] else 0.0)
        self.recorder.record_closed_trade(
            symbol=symbol, qty=lot["qty"], entry_price=lot["entry_price"], exit_price=exit_price,
            pnl=pnl, pnl_pct=pnl_pct, exit_reason=reason,
            entry_time=lot.get("entry_time"), buy_reason=lot.get("reason"),
            news_summary=lot.get("rationale"), sector=lot.get("sector"),
            confidence_score=lot.get("sentiment_score"), confidence_label=lot.get("sentiment_label"),
            market_regime=lot.get("market_regime"), strategy_version=lot.get("strategy_version"),
        )
        self.recorder.record_notification(
            type_="trade_executed", title=f"{symbol} position closed (auto-exit)",
            message=f"entry={lot['entry_price']:.2f} exit={exit_price:.2f} pnl={pnl:.2f}",
            severity="info" if pnl >= 0 else "warning",
        )
        # Bracket (stop-loss/take-profit) fill closed this position without
        # going through _do_sell, so its own clear_* calls never ran for this
        # round-trip - same tidy-up, so a future re-entry's reset_* calls
        # aren't just overwriting a now-stale row.
        if self.recorder is not None:
            self.recorder.clear_position_peak(symbol)
            self.__dict__.setdefault("_mem_peaks", {}).pop(symbol, None)
            self.__dict__.setdefault("_trail_mem", {}).pop(symbol, None)
            if hasattr(self.recorder, "clear_trailing_state"):
                self.recorder.clear_trailing_state(symbol)
            self.recorder.clear_stagnation_checkpoint(symbol)

    def _resolve_lot(self, symbol: str) -> Optional[dict]:
        """The open-lot record for a held symbol, with a durable fallback -
        Strategy v3 (see docs/sell-strategy.md). bot/state.py's open-lot
        state is a plain local file that a Railway redeploy wipes; without
        this, a position would silently lose its entry_path (a live
        mean-reversion position falling back to the sentiment-exit rule
        instead of its own RSI/max-hold rule) and its entry_time (the
        momentum time-based exit could then never fire for it). Recovers
        both from the most recent 'buy' row in the durable trades table
        instead. Best-effort: returns None, the same as before this existed,
        if the DB is unavailable or has no matching row (e.g. a
        manually-opened position, or history predating the entry_path
        column)."""
        lot = self.state.peek_open(symbol)
        if lot is not None:
            return lot
        last_buy = self.recorder.get_last_buy_trade(symbol)
        if last_buy is None:
            # Stage 2: DB unavailable (or no row) - fall back to the broker's
            # own fill history so the time-based exit can still measure the
            # holding period. Entry path defaults to sentiment_momentum
            # (Path B is retired).
            return self._lot_from_broker(symbol)
        buy_ts = last_buy.get("ts")
        return {
            "entry_path": last_buy.get("entry_path"),
            "entry_time": buy_ts.timestamp() if isinstance(buy_ts, datetime) else None,
            "strategy_version": last_buy.get("strategy_version"),
        }

    def _lot_from_broker(self, symbol: str) -> Optional[dict]:
        """Entry time from Alpaca's most recent filled BUY order for `symbol`
        (broker is the source of truth). None if that can't be read either -
        the time exit then fails open exactly as before."""
        try:
            fill = self.broker.last_fill(symbol, side="buy")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Broker fill lookup failed for %s: %s", symbol, exc)
            return None
        if fill is None or not fill.filled_at:
            return None
        try:
            ts = datetime.fromisoformat(str(fill.filled_at).replace("Z", "+00:00"))
        except ValueError:
            return None
        logger.info("Using broker fill time for %s entry (DB row unavailable): %s", symbol, ts.isoformat())
        return {"entry_path": "sentiment_momentum", "entry_time": ts.timestamp(),
                "entry_source": "broker_fill"}

    def _broker_entry_price(self, symbol: str) -> Optional[float]:
        """Alpaca's average entry price for a held position, read once per
        cycle (cached) and only when the DB can't supply the entry price."""
        if getattr(self, "_position_details_cache", None) is None:
            try:
                self._position_details_cache = self.broker.open_positions_detailed() or {}
            except Exception as exc:  # noqa: BLE001
                logger.warning("Broker position detail unavailable: %s", exc)
                self._position_details_cache = {}
        pos = self._position_details_cache.get(symbol)
        price = getattr(pos, "avg_entry_price", None) if pos is not None else None
        return float(price) if price else None

    def _process_symbol(self, symbol, acct, exposure, open_positions, pending,
                        sector_counts, new_entries_allowed, stats, market_regime=None) -> float:
        articles = self.news.fetch(
            symbol, self.cfg.news.lookback_hours, self.cfg.news.max_articles_per_symbol
        )
        sentiment = self.analyzer.analyze(symbol, articles)
        stats.evaluated += 1
        logger.info(
            "%s score=%.1f (%s) headlines=%d (+%d/-%d): %s",
            symbol, sentiment.score, sentiment.label, sentiment.article_count,
            sentiment.positive_count, sentiment.negative_count, sentiment.rationale,
            extra={"symbol": symbol, "decision": "scan", "sentiment_score": sentiment.score,
                   "sentiment_label": sentiment.label, "headline_count": sentiment.article_count,
                   "positive_headlines": sentiment.positive_count,
                   "negative_headlines": sentiment.negative_count},
        )
        self.recorder.record_decision(
            symbol=symbol, decision="scan", sentiment_score=sentiment.score,
            sentiment_label=sentiment.label, headline_count=sentiment.article_count,
            positive_headlines=sentiment.positive_count, negative_headlines=sentiment.negative_count,
            rationale=sentiment.rationale,
        )

        # Strategy v2, Path B shadow-position lifecycle: resolve an open
        # shadow signal (if any) BEFORE the holding/not-holding branch below,
        # and regardless of new_entries_allowed/pause - a hypothetical
        # position that's already "open" needs its exit checked every cycle
        # the same way a real mean-reversion holding does, whether or not
        # this cycle would otherwise allow a new entry. Runs whether or not
        # this bot also holds `symbol` for real via Path A; the two are
        # tracked independently. Cheap no-op (one has_open check, no market
        # data call) for the overwhelming majority of symbols that have no
        # open shadow position.
        if self.cfg.strategy.reversion_enabled and not self.cfg.strategy.reversion_live:
            self._maybe_resolve_shadow_position(symbol)

        holding = symbol in open_positions and open_positions[symbol] != 0

        # ---- SELL / holding management ----
        # Strategy v2: a position's exit rule depends on which leg opened it
        # (see bot/state.py's record_open). Mean-reversion entries exit on
        # their own RSI/max-hold rule, not the sentiment-sell rule below -
        # they were never entered on sentiment in the first place. Missing
        # open-lot data (state file lost, or a position predating v2) falls
        # back to 'sentiment_momentum', i.e. today's existing behavior.
        if holding:
            lot = self._resolve_lot(symbol)
            entry_path = (lot or {}).get("entry_path") or "sentiment_momentum"

            # Software trailing-stop layer (risk.trailing_stop_enabled) -
            # checked ahead of either entry path's own sell rule; see
            # _maybe_trailing_stop_exit's docstring. No-op (returns False
            # immediately) when the feature is off, which is the default.
            if self._maybe_trailing_stop_exit(symbol, sentiment, entry_path, sector_counts, stats):
                return exposure

            if entry_path == "mean_reversion":
                snap = self.broker.market_snapshot(
                    symbol, sma_period=self.cfg.strategy.sma_period,
                    volume_lookback_days=self.cfg.strategy.volume_lookback_days,
                    session_tz=self.cfg.schedule.market_timezone,
                    rsi_period=self.cfg.strategy.rsi_period,
                )
                exit_reason = self._reversion_exit_reason(snap, lot)
                if exit_reason and self._do_sell(symbol, sentiment, reason=exit_reason,
                                                 entry_path="mean_reversion"):
                    self.state.mark_exit(symbol)
                    sector_counts[sector_of(symbol)] -= 1
                    stats.sells += 1
                return exposure

            # ---- SELL (sentiment leg) - sentiment-momentum positions ----
            # Stage 4: STRATEGY_SENTIMENT_EXIT_MODE = live (default, today's
            # behaviour) | shadow (decide and record, never sell) | off (not
            # evaluated). Scoring and the rule itself are unchanged; every
            # other exit (trailing, time, broker brackets) runs in all modes.
            exit_mode = getattr(getattr(self.cfg, "reliability", None), "sentiment_exit_mode", "live")
            sentiment_reason = (self._sentiment_exit_reason(symbol, sentiment)
                                if exit_mode in ("live", "shadow") else None)
            if sentiment_reason and exit_mode == "shadow":
                self._record_shadow_sentiment_exit(symbol, sentiment, sentiment_reason, lot)
            elif sentiment_reason:
                if self._do_sell(symbol, sentiment, reason=sentiment_reason,
                                 entry_path="sentiment_momentum"):
                    self.state.mark_exit(symbol)
                    sector_counts[sector_of(symbol)] -= 1
                    stats.sells += 1
                return exposure

            # ---- SELL (time-based backstop) - sentiment-momentum positions ----
            # Nothing else fired this cycle (stop-loss/take-profit are the
            # broker's own orders and would have already closed it if hit).
            # A position that's neither a clear winner nor a clear loser
            # shouldn't just sit forever occupying a position and sector
            # slot - see _momentum_time_exit_reason.
            time_exit_reason = self._momentum_time_exit_reason(symbol, lot)
            if time_exit_reason and self._do_sell(symbol, sentiment, reason=time_exit_reason,
                                                   entry_path="sentiment_momentum"):
                self.state.mark_exit(symbol)
                sector_counts[sector_of(symbol)] -= 1
                stats.sells += 1
            return exposure

        # ---- BUY gates (cheap checks first, API calls last) - shared by both paths ----
        if not new_entries_allowed:
            # Record the exact reason against a would-be entry (a not-held
            # symbol whose sentiment clears the buy threshold), so blocked
            # opportunities are visible, not just the cycle-level block.
            reason = getattr(self, "_entry_block_reason", None)
            if reason and sentiment.score >= self.cfg.strategy.buy_threshold:
                self.recorder.record_decision(
                    symbol=symbol, decision="buy_blocked", reason=str(reason)[:200],
                    sentiment_score=sentiment.score, sentiment_label=sentiment.label,
                    headline_count=sentiment.article_count,
                )
            return exposure
        if symbol in pending:
            logger.info("BUY %s skipped: an order is already pending", symbol,
                       extra={"symbol": symbol, "decision": "buy_skipped", "reason": "order_pending"})
            self.recorder.record_decision(symbol=symbol, decision="buy_skipped", reason="order_pending",
                                          sentiment_score=sentiment.score, sentiment_label=sentiment.label)
            return exposure
        if self.state.in_cooldown(symbol, self.cfg.risk.reentry_cooldown_hours):
            logger.info("BUY %s skipped: in re-entry cooldown", symbol,
                       extra={"symbol": symbol, "decision": "buy_skipped", "reason": "cooldown"})
            self.recorder.record_decision(symbol=symbol, decision="buy_skipped", reason="cooldown",
                                          sentiment_score=sentiment.score, sentiment_label=sentiment.label)
            return exposure
        if stats.buys >= self.cfg.risk.max_new_positions_per_cycle:
            logger.info("BUY %s skipped: per-cycle new-position cap reached (%d)",
                        symbol, self.cfg.risk.max_new_positions_per_cycle,
                        extra={"symbol": symbol, "decision": "buy_skipped",
                               "reason": "per_cycle_cap"})
            self.recorder.record_decision(symbol=symbol, decision="buy_skipped", reason="per_cycle_cap",
                                          sentiment_score=sentiment.score, sentiment_label=sentiment.label)
            return exposure
        # Sector cap (skip the 'unknown' bucket so a custom universe isn't blocked).
        sector = sector_of(symbol)
        if (self.cfg.risk.max_positions_per_sector > 0 and sector != "unknown"
                and sector_counts[sector] >= self.cfg.risk.max_positions_per_sector):
            logger.info("BUY %s skipped: sector '%s' already at cap (%d)",
                        symbol, sector, self.cfg.risk.max_positions_per_sector,
                        extra={"symbol": symbol, "decision": "buy_skipped",
                               "reason": "sector_cap", "sector": sector})
            self.recorder.record_decision(symbol=symbol, decision="buy_skipped", reason="sector_cap",
                                          sentiment_score=sentiment.score, sentiment_label=sentiment.label,
                                          extra={"sector": sector})
            return exposure

        # One data call gives price, gap-aware run-up, SMA, volume ratio, and
        # (when the reversion leg is enabled) the long-horizon trend SMA and RSI.
        snap = self.broker.market_snapshot(
            symbol, sma_period=self.cfg.strategy.sma_period,
            volume_lookback_days=self.cfg.strategy.volume_lookback_days,
            session_tz=self.cfg.schedule.market_timezone,
            trend_sma_period=(self.cfg.strategy.reversion_trend_sma_period
                               if self.cfg.strategy.reversion_enabled else None),
            rsi_period=self.cfg.strategy.rsi_period if self.cfg.strategy.reversion_enabled else None,
        )
        if snap is None:
            return exposure

        # ---- Path A: sentiment-momentum, weighted composite score ----
        momentum_reason = self._evaluate_momentum_path(symbol, sentiment, snap)
        if momentum_reason is not None:
            return self._do_buy(symbol, sentiment, snap.last, acct, exposure, open_positions,
                                sector_counts, stats, market_regime,
                                entry_path="sentiment_momentum", reason=momentum_reason)

        # ---- Path B: technical mean-reversion (RSI-2 style), volume-confirmed ----
        if self.cfg.strategy.reversion_enabled:
            reversion_reason = self._evaluate_reversion_path(symbol, sentiment, snap)
            if reversion_reason is not None:
                if self.cfg.strategy.reversion_live:
                    return self._do_buy(symbol, sentiment, snap.last, acct, exposure, open_positions,
                                        sector_counts, stats, market_regime,
                                        entry_path="mean_reversion", reason=reversion_reason)
                # Shadow mode (default): log what Path B WOULD have bought,
                # place no order. See StrategyConfig.reversion_live. Don't
                # log a second shadow "open" while one is already tracked
                # for this symbol (_maybe_resolve_shadow_position, called
                # earlier this cycle, already re-checked the existing one's
                # exit condition) - otherwise the Shadow vs Live view would
                # see two overlapping open positions for the same symbol.
                if self.recorder.get_open_shadow_position(symbol) is not None:
                    return exposure
                logger.info(
                    "[SHADOW] BUY %s (reversion) would fire: %s - reversion_live=False, "
                    "no order placed", symbol, reversion_reason,
                    extra={"symbol": symbol, "decision": "reversion_shadow_buy",
                           "reason": reversion_reason},
                )
                self.recorder.record_decision(
                    symbol=symbol, decision="reversion_shadow_buy", reason=reversion_reason,
                    sentiment_score=sentiment.score, sentiment_label=sentiment.label,
                    headline_count=sentiment.article_count, price=snap.last,
                    entry_path="mean_reversion",
                )

        return exposure

    def _evaluate_momentum_path(self, symbol, sentiment, snap) -> Optional[str]:
        """Strategy v2, Path A: sentiment-momentum as a weighted composite
        score instead of the old all-or-nothing chain (sentiment>=8 AND
        >=5 headlines AND price>SMA AND volume>=1.5x). A strong signal on
        two legs can now compensate a merely-adequate third leg, instead of
        one weak leg silently killing an otherwise good setup.

        Runup and the short-term SMA trend check stay hard gates - those are
        genuine risk conditions ("already priced in" / "not even in a
        short-term uptrend"), not degrees of quality that should earn
        partial credit.

        Returns a human-readable reason if the composite score clears
        STRATEGY_MOMENTUM_BUY_SCORE, else None."""
        cfg = self.cfg.strategy

        runup = snap.change_pct
        if not _valid_number(runup) or not _valid_number(snap.last) or snap.last <= 0:
            # Limitation 14: the run-up guard cannot be evaluated without a
            # usable daily change - block this symbol instead of skipping it.
            logger.info("BUY %s (momentum) skipped: daily change unavailable or invalid "
                        "(change %r, price %r; fail-closed)", symbol, runup, snap.last,
                        extra={"symbol": symbol, "decision": "buy_skipped",
                               "reason": "change_unavailable"})
            self.recorder.record_decision(symbol=symbol, decision="buy_skipped",
                                          reason="change_unavailable",
                                          sentiment_score=sentiment.score,
                                          sentiment_label=sentiment.label,
                                          entry_path="sentiment_momentum")
            return None
        if runup > cfg.max_intraday_runup_pct:
            logger.info("BUY %s (momentum) skipped: already up %.1f%% since prev close (> %.1f%%); "
                        "news likely priced in", symbol, runup, cfg.max_intraday_runup_pct,
                        extra={"symbol": symbol, "decision": "buy_skipped",
                               "reason": "runup", "change_pct": runup})
            self.recorder.record_decision(symbol=symbol, decision="buy_skipped", reason="runup",
                                          sentiment_score=sentiment.score, sentiment_label=sentiment.label,
                                          change_pct=runup, entry_path="sentiment_momentum")
            return None

        if cfg.require_price_above_sma:
            if _short_history(snap, cfg.sma_period):
                logger.info("BUY %s (momentum) skipped: only %s completed daily bar(s) for the "
                            "%d-day SMA (fail-closed)", symbol, snap.history_n, cfg.sma_period,
                            extra={"symbol": symbol, "decision": "buy_skipped",
                                   "reason": "sma_history_insufficient",
                                   "history_n": snap.history_n})
                self.recorder.record_decision(symbol=symbol, decision="buy_skipped",
                                              reason="sma_history_insufficient",
                                              sentiment_score=sentiment.score,
                                              sentiment_label=sentiment.label,
                                              entry_path="sentiment_momentum")
                return None
            if not _valid_number(snap.sma) or snap.sma <= 0:
                logger.info("BUY %s (momentum) skipped: %d-day SMA unavailable (fail-closed)",
                            symbol, cfg.sma_period,
                            extra={"symbol": symbol, "decision": "buy_skipped",
                                   "reason": "sma_unavailable"})
                self.recorder.record_decision(symbol=symbol, decision="buy_skipped",
                                              reason="sma_unavailable", sentiment_score=sentiment.score,
                                              sentiment_label=sentiment.label,
                                              entry_path="sentiment_momentum")
                return None
            if snap.last <= snap.sma:
                logger.info("BUY %s (momentum) skipped: price %.2f not above %d-day SMA %.2f",
                            symbol, snap.last, cfg.sma_period, snap.sma,
                            extra={"symbol": symbol, "decision": "buy_skipped",
                                   "reason": "below_sma", "price": snap.last, "sma": snap.sma})
                self.recorder.record_decision(symbol=symbol, decision="buy_skipped", reason="below_sma",
                                              sentiment_score=sentiment.score, sentiment_label=sentiment.label,
                                              price=snap.last, sma=snap.sma,
                                              entry_path="sentiment_momentum")
                return None

        # Weighted composite - partial credit instead of a hard cutoff on
        # headline count / volume ratio. Sentiment only ever contributes
        # positively (negative/neutral sentiment scores 0 toward a buy).
        sentiment_component = max(0.0, min(sentiment.score, 10.0)) / 10.0
        headline_component = (
            min(sentiment.article_count / cfg.min_headlines, 1.0) if cfg.min_headlines > 0 else 1.0
        )
        if cfg.min_volume_ratio <= 0:
            volume_component = 1.0  # gate disabled
        elif (_short_history(snap, cfg.volume_lookback_days)
              or not _valid_number(snap.volume_ratio) or snap.volume_ratio < 0):
            # Limitation 14: "no credit" was not fail-closed - with the default
            # weights sentiment + headlines alone can reach the buy score, so a
            # missing volume input could still let an entry through. Missing,
            # invalid or short-history volume now blocks the symbol. A valid
            # ratio of 0 (no volume yet) still just earns no credit.
            reason = ("volume_history_insufficient" if _short_history(snap, cfg.volume_lookback_days)
                      else "volume_unavailable")
            logger.info("BUY %s (momentum) skipped: volume input unusable (%s; ratio %r, "
                        "history %s bar(s); fail-closed)", symbol, reason, snap.volume_ratio,
                        getattr(snap, "history_n", None),
                        extra={"symbol": symbol, "decision": "buy_skipped", "reason": reason})
            self.recorder.record_decision(symbol=symbol, decision="buy_skipped", reason=reason,
                                          sentiment_score=sentiment.score,
                                          sentiment_label=sentiment.label,
                                          entry_path="sentiment_momentum")
            return None
        else:
            volume_component = min(snap.volume_ratio / cfg.min_volume_ratio, 1.0)

        score = (cfg.sentiment_weight * sentiment_component
                 + cfg.headline_weight * headline_component
                 + cfg.volume_weight * volume_component)

        if score < cfg.momentum_buy_score:
            logger.info(
                "BUY %s (momentum) skipped: composite score %.2f < %.2f "
                "(sentiment %.2f x%.1f + headlines %.2f x%.1f + volume %.2f x%.1f)",
                symbol, score, cfg.momentum_buy_score,
                sentiment_component, cfg.sentiment_weight, headline_component, cfg.headline_weight,
                volume_component, cfg.volume_weight,
                extra={"symbol": symbol, "decision": "buy_skipped", "reason": "low_composite_score",
                       "composite_score": score},
            )
            self.recorder.record_decision(
                symbol=symbol, decision="buy_skipped", reason="low_composite_score",
                sentiment_score=sentiment.score, sentiment_label=sentiment.label,
                headline_count=sentiment.article_count, volume_ratio=snap.volume_ratio,
                extra={"composite_score": score}, entry_path="sentiment_momentum",
            )
            return None

        volume_txt = f"{snap.volume_ratio:.2f}x" if snap.volume_ratio is not None else "n/a"
        return (f"composite score {score:.2f} >= {cfg.momentum_buy_score:.2f} "
                f"(sentiment {sentiment.score:.1f}, {sentiment.article_count} headlines, "
                f"volume {volume_txt})")

    def _evaluate_reversion_path(self, symbol, sentiment, snap) -> Optional[str]:
        """Strategy v2, Path B: short-term mean-reversion (Larry Connors
        RSI(2)-style). Buys an oversold dip WITHIN an established long-term
        uptrend, confirmed by volume, vetoed if sentiment is actively
        bearish (news likely explains the drop, not a technical dip worth
        buying). All hard gates - this is a binary "does this specific dip
        qualify" signal, not a scored one, since a dip either is or isn't
        confirmed.

        Returns a human-readable reason if it fires, else None (silently -
        "not oversold" isn't worth a skip-log every cycle for every symbol,
        unlike the other gates below which only get reached once RSI *is*
        oversold and are worth recording when they block an entry)."""
        cfg = self.cfg.strategy

        needed = max(cfg.reversion_trend_sma_period or 0, (cfg.rsi_period or 0) + 1)
        if _short_history(snap, needed):
            logger.info("BUY %s (reversion) skipped: only %s completed daily bar(s); %d needed "
                        "(fail-closed)", symbol, snap.history_n, needed,
                        extra={"symbol": symbol, "decision": "reversion_skipped",
                               "reason": "history_insufficient", "history_n": snap.history_n})
            return None
        if (not _valid_number(snap.trend_sma) or snap.trend_sma <= 0
                or not _valid_number(snap.last) or snap.last <= 0):
            logger.info("BUY %s (reversion) skipped: %d-day trend SMA unavailable (fail-closed)",
                        symbol, cfg.reversion_trend_sma_period,
                        extra={"symbol": symbol, "decision": "reversion_skipped",
                               "reason": "trend_sma_unavailable"})
            return None
        if snap.last <= snap.trend_sma:
            return None  # not in a long-term uptrend - routine, not worth logging every cycle
        if not _valid_number(snap.rsi):
            logger.info("BUY %s (reversion) skipped: %d-period RSI unavailable (fail-closed)",
                        symbol, cfg.rsi_period,
                        extra={"symbol": symbol, "decision": "reversion_skipped",
                               "reason": "rsi_unavailable"})
            return None
        if snap.rsi > cfg.rsi_oversold:
            return None  # not oversold - no signal, routine

        if cfg.reversion_min_volume_ratio > 0 and (
            not _valid_number(snap.volume_ratio) or snap.volume_ratio < cfg.reversion_min_volume_ratio
        ):
            volume_txt = f"{snap.volume_ratio:.2f}x" if snap.volume_ratio is not None else "unavailable"
            logger.info(
                "BUY %s (reversion) skipped: RSI(%d)=%.1f is oversold but volume ratio %s < "
                "required %.2fx (reversion needs volume confirmation)",
                symbol, cfg.rsi_period, snap.rsi, volume_txt, cfg.reversion_min_volume_ratio,
                extra={"symbol": symbol, "decision": "reversion_skipped", "reason": "low_volume"},
            )
            self.recorder.record_decision(
                symbol=symbol, decision="reversion_skipped", reason="low_volume",
                sentiment_score=sentiment.score, sentiment_label=sentiment.label,
                volume_ratio=snap.volume_ratio, entry_path="mean_reversion",
            )
            return None

        if sentiment.score <= cfg.reversion_sentiment_veto:
            logger.info(
                "BUY %s (reversion) skipped: RSI(%d)=%.1f is oversold but sentiment %.1f <= "
                "%.1f veto threshold (news likely explains the drop)",
                symbol, cfg.rsi_period, snap.rsi, sentiment.score, cfg.reversion_sentiment_veto,
                extra={"symbol": symbol, "decision": "reversion_skipped", "reason": "sentiment_veto"},
            )
            self.recorder.record_decision(
                symbol=symbol, decision="reversion_skipped", reason="sentiment_veto",
                sentiment_score=sentiment.score, sentiment_label=sentiment.label,
                entry_path="mean_reversion",
            )
            return None

        volume_txt = f"{snap.volume_ratio:.2f}x" if snap.volume_ratio is not None else "n/a"
        return (f"RSI({cfg.rsi_period})={snap.rsi:.1f} <= {cfg.rsi_oversold:.0f} oversold, "
                f"price {snap.last:.2f} > {cfg.reversion_trend_sma_period}-day SMA {snap.trend_sma:.2f}, "
                f"volume {volume_txt}, sentiment {sentiment.score:.1f} (no veto)")

    def _reversion_exit_reason(self, snap, lot) -> Optional[str]:
        """Exit rule for a Path B (mean-reversion) position: RSI climbing
        back out of oversold (the Connors-style profit-taking exit), or a
        max hold time so a dip that never reverts doesn't just sit there
        indefinitely - the -10%/+20% bracket is still the safety net under
        both. `snap` may be None (fetch failed - fail-closed, keep holding,
        no exit signal); `lot` may be None (open-lot state lost - skip the
        hold-time check, RSI-exit still applies if snap is available)."""
        cfg = self.cfg.strategy
        if snap is not None and snap.rsi is not None and snap.rsi >= cfg.rsi_exit:
            return f"RSI({cfg.rsi_period})={snap.rsi:.1f} >= {cfg.rsi_exit:.0f} exit threshold"
        entry_time = (lot or {}).get("entry_time")
        if entry_time:
            held_days = (time.time() - entry_time) / 86400.0
            if held_days >= cfg.reversion_max_hold_days:
                return f"max hold of {cfg.reversion_max_hold_days} day(s) reached ({held_days:.1f}d)"
        return None

    def _record_shadow_sentiment_exit(self, symbol, sentiment, reason, lot) -> None:
        """Stage 4 shadow mode: record everything needed to evaluate the
        sentiment exit later (what it would have done, on what evidence, at
        what price) WITHOUT any broker order. Never raises."""
        try:
            if getattr(self, "_position_details_cache", None) is None:
                self._broker_entry_price(symbol)          # fills the per-cycle cache
            pos = (self._position_details_cache or {}).get(symbol)
            entry = getattr(pos, "avg_entry_price", None) or (lot or {}).get("entry_price")
            price = getattr(pos, "current_price", None)
            if price is None:
                price = self.broker.latest_price(symbol)
            extra = {
                "mode": "shadow", "proposed_exit_reason": reason,
                "positive_headlines": sentiment.positive_count,
                "negative_headlines": sentiment.negative_count,
                "position_qty": getattr(pos, "qty", None),
                "avg_entry_price": entry, "current_price": price,
                "unrealized_pct": ((price - entry) / entry * 100.0) if (price and entry) else None,
                "unrealized_pl": getattr(pos, "unrealized_pl", None),
                "entry_time": (lot or {}).get("entry_time"),
            }
            logger.info("SHADOW sentiment exit for %s (no order placed): %s", symbol, reason,
                        extra={"symbol": symbol, "decision": "sentiment_exit_shadow", "reason": reason})
            self.recorder.record_decision(
                symbol=symbol, decision="sentiment_exit_shadow", reason=reason,
                sentiment_score=sentiment.score, sentiment_label=sentiment.label,
                headline_count=sentiment.article_count,
                positive_headlines=sentiment.positive_count, negative_headlines=sentiment.negative_count,
                rationale=sentiment.rationale, price=price, extra=extra, entry_path="sentiment_momentum",
            )
        except Exception as exc:  # noqa: BLE001 - shadow bookkeeping must never affect trading
            logger.warning("Shadow sentiment-exit record failed for %s: %s", symbol, exc)

    def _sentiment_exit_reason(self, symbol, sentiment) -> Optional[str]:
        """Strategy v3, two-tier sentiment exit for a sentiment-momentum
        position: a moderate reading (< sell_threshold) still needs
        sell_min_headlines of coverage to trust it - one stray bearish
        headline shouldn't end a position. A SEVERE reading
        (<= sell_severe_threshold) is trusted sooner, on less confirmation,
        since waiting for more headlines on an already-unambiguous story
        just rides the loss longer (the gap a thin-coverage sell-off, e.g.
        ORCL on 2026-09-22, exposed in the plain single-threshold rule). See
        docs/sell-strategy.md for the full reasoning and why this stayed a
        two-tier threshold rather than becoming a weighted composite score
        like the buy side.

        Returns a human-readable reason if the exit fires, else None -
        logging/recording a 'sell_skipped' decision only for the case worth
        recording (a bad-enough reading blocked by thin coverage), matching
        _evaluate_reversion_path's convention above."""
        cfg = self.cfg.strategy
        if sentiment.score >= cfg.sell_threshold:
            return None
        thin_coverage = sentiment.article_count < cfg.sell_min_headlines
        severe = sentiment.score <= cfg.sell_severe_threshold
        if thin_coverage and not severe:
            logger.info(
                "SELL %s skipped: only %d headlines (< %d) and score %.1f isn't severe enough "
                "(<= %.1f) to act on thin coverage; leaving price bracket to manage it",
                symbol, sentiment.article_count, cfg.sell_min_headlines, sentiment.score,
                cfg.sell_severe_threshold,
                extra={"symbol": symbol, "decision": "sell_skipped", "reason": "too_few_headlines"},
            )
            self.recorder.record_decision(
                symbol=symbol, decision="sell_skipped", reason="too_few_headlines",
                sentiment_score=sentiment.score, sentiment_label=sentiment.label,
                headline_count=sentiment.article_count,
            )
            return None
        if thin_coverage:
            return (f"sentiment {sentiment.score:.1f} <= {cfg.sell_severe_threshold} "
                    f"(severe, only {sentiment.article_count} headline(s))")
        return f"sentiment {sentiment.score:.1f} < {cfg.sell_threshold}"

    def _momentum_time_exit_reason(self, symbol: str, lot) -> Optional[str]:
        """Strategy v3 time-based backstop for a sentiment-momentum
        position, gated by a "stagnation checkpoint" rather than firing on a
        flat day-count: mirrors _reversion_exit_reason's max-hold check
        above, for the entry path that didn't have one - but a position
        that is still genuinely moving shouldn't be force-closed just
        because a calendar window elapsed.

        The checkpoint (position_stagnation_checkpoints, via Recorder)
        marks the last point price was judged to have "moved" from; every
        cycle we ratchet the high/low seen since that checkpoint
        (update_stagnation_range), and once momentum_max_hold_days have
        elapsed since the checkpoint was set, we check whether price ever
        strayed more than momentum_stagnation_pct away from the checkpoint
        price at any point in that window. If it did, the position was
        never really stagnant - the checkpoint resets to the current
        price/time (reset_stagnation_checkpoint) and the window starts
        over. If it didn't, this is exactly the "going nowhere" case the
        old flat time-exit was meant to catch, so we exit.

        Independent of all that, momentum_hard_cap_days (measured from the
        position's original entry_time, never reset) is an unconditional
        outer bound: a stock will almost always exit via some other rule
        long before this, so it exists only to guarantee a position can't
        theoretically oscillate - genuinely moving, but always moving back
        before a window closes - forever.

        `lot` may be None (open-lot state lost, and no durable entry_time
        recoverable either - see _process_symbol) - fails open, no exit
        signal, the same fail-open convention as every other rule in this
        file. momentum_max_hold_days=0 disables the whole feature, same as
        before. If the stagnation checkpoint can't be read at all (DB
        down), falls back to the pre-stagnation behavior: a flat exit after
        momentum_max_hold_days, so a DB outage degrades to the simpler old
        safety net rather than silently holding the position ungated."""
        cfg = self.cfg.strategy
        if not cfg.momentum_max_hold_days:
            return None
        entry_time = (lot or {}).get("entry_time")
        if not entry_time:
            return None
        held_total_days = (time.time() - entry_time) / 86400.0

        # Unconditional outer bound - checked first and independent of the
        # stagnation checkpoint entirely, so it still works even if that
        # table/DB is unavailable.
        if cfg.momentum_hard_cap_days and held_total_days >= cfg.momentum_hard_cap_days:
            return (f"hard cap of {cfg.momentum_hard_cap_days} day(s) since entry reached "
                    f"({held_total_days:.1f}d) regardless of movement")

        if self.recorder is None:
            if held_total_days >= cfg.momentum_max_hold_days:
                return f"max hold of {cfg.momentum_max_hold_days} day(s) reached ({held_total_days:.1f}d)"
            return None

        price = self.broker.latest_price(symbol)
        if price is None:
            # Can't ratchet the range or judge movement without a live
            # price this cycle - fail open and retry next cycle, same as
            # every other price-dependent rule in this file.
            return None

        # Ratchet the running high/low unconditionally - this also
        # lazy-creates the checkpoint row (anchored at this price/now) the
        # first time a position reaches this point, so a position opened
        # before this feature existed still gets a checkpoint instead of
        # never being evaluated.
        self.recorder.update_stagnation_range(symbol, price)
        checkpoint = self.recorder.get_stagnation_checkpoint(symbol)
        checkpoint_ts = None
        if checkpoint is not None:
            checkpoint_time = checkpoint.get("checkpoint_time")
            checkpoint_ts = checkpoint_time.timestamp() if isinstance(checkpoint_time, datetime) else None
        if checkpoint is None or checkpoint_ts is None or not checkpoint.get("checkpoint_price"):
            # DB unreadable (or garbled) even after the lazy-init attempt
            # above - fall back to the old flat time-exit rather than
            # holding forever ungated short of the hard cap.
            if held_total_days >= cfg.momentum_max_hold_days:
                return f"max hold of {cfg.momentum_max_hold_days} day(s) reached ({held_total_days:.1f}d)"
            return None

        held_since_checkpoint_days = (time.time() - checkpoint_ts) / 86400.0
        if held_since_checkpoint_days < cfg.momentum_max_hold_days:
            # Window hasn't closed yet - range is ratcheted above, nothing
            # to decide this cycle.
            return None

        checkpoint_price = checkpoint["checkpoint_price"]
        high = checkpoint["high_since_checkpoint"]
        low = checkpoint["low_since_checkpoint"]
        move_pct = max(abs(high - checkpoint_price), abs(checkpoint_price - low)) / checkpoint_price * 100.0

        if move_pct > cfg.momentum_stagnation_pct:
            # Genuinely moved at some point in this window - not stagnant.
            # Reset-and-extend: the checkpoint restarts from here, so the
            # next evaluation is momentum_max_hold_days further out.
            self.recorder.reset_stagnation_checkpoint(symbol, price)
            return None

        return (f"stagnant for {held_since_checkpoint_days:.1f}d - moved only {move_pct:.1f}% "
                f"since checkpoint, under the {cfg.momentum_stagnation_pct}% threshold")

    def _maybe_resolve_shadow_position(self, symbol: str) -> None:
        """Strategy v2, Path B, shadow mode: if a hypothetical reversion
        position is currently "open" for `symbol` (a 'reversion_shadow_buy'
        decision with no later 'reversion_shadow_exit' - see
        Recorder.get_open_shadow_position), re-check the same RSI-recovery/
        max-hold exit rule a REAL mean-reversion holding uses, and log a
        'reversion_shadow_exit' decision with the simulated P/L if it would
        have fired.

        This is what gives the dashboard's Shadow vs Live comparison durable,
        resolved round-trips to analyze instead of an ever-growing pile of
        re-firing 'would buy' signals for positions that, in reality, would
        eventually have been closed one way or another. Entirely
        observational: never touches open_positions, exposure, risk, or any
        real order - a failure here (DB unreachable, snapshot fetch fails)
        just means this symbol's shadow exit gets re-checked next cycle,
        same fail-open posture as every other best-effort recorder path in
        this module."""
        try:
            open_shadow = self.recorder.get_open_shadow_position(symbol)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Shadow-position lookup failed for %s: %s", symbol, exc)
            return
        if open_shadow is None:
            return

        snap = self.broker.market_snapshot(
            symbol, sma_period=self.cfg.strategy.sma_period,
            volume_lookback_days=self.cfg.strategy.volume_lookback_days,
            session_tz=self.cfg.schedule.market_timezone,
            rsi_period=self.cfg.strategy.rsi_period,
        )
        entry_ts = open_shadow.get("ts")
        entry_epoch = entry_ts.timestamp() if entry_ts is not None else None
        lot = {"entry_time": entry_epoch}
        exit_reason = self._reversion_exit_reason(snap, lot)
        if not exit_reason:
            return

        entry_price = open_shadow.get("price")
        exit_price = snap.last if snap is not None else None
        if entry_price is None or exit_price is None:
            logger.warning(
                "Shadow exit for %s fired (%s) but entry or exit price is missing "
                "(entry=%s, exit=%s); leaving the position open for a later cycle "
                "rather than logging an exit with no P/L.",
                symbol, exit_reason, entry_price, exit_price,
            )
            return
        entry_price = float(entry_price)
        held_days = (time.time() - entry_epoch) / 86400.0 if entry_epoch else None
        pnl_pct = (exit_price - entry_price) / entry_price * 100.0 if entry_price else 0.0

        logger.info(
            "[SHADOW] CLOSE %s (reversion): %s - entry=%.2f exit=%.2f pnl_pct=%.2f%%",
            symbol, exit_reason, entry_price, exit_price, pnl_pct,
            extra={"symbol": symbol, "decision": "reversion_shadow_exit", "reason": exit_reason,
                   "entry_price": entry_price, "exit_price": exit_price, "pnl_pct": pnl_pct},
        )
        self.recorder.record_decision(
            symbol=symbol, decision="reversion_shadow_exit", reason=exit_reason,
            price=exit_price, entry_path="mean_reversion",
            extra={
                "entry_price": entry_price, "exit_price": exit_price, "pnl_pct": pnl_pct,
                "held_days": held_days,
            },
        )

    def _maybe_notify_shadow_verdict_ready(self) -> None:
        """One-time alert the moment Path B's shadow sample crosses the same
        rule-of-thumb readiness bar the dashboard's Shadow vs Live page shows
        (SHADOW_VERDICT_MIN_CLOSED closed round-trips and
        SHADOW_VERDICT_MIN_WEEKS weeks observed, module-level above) - so
        there's no need to remember to go check that page; the news comes to
        you (Telegram, if configured - see bot/notifications/, or the
        dashboard's Notifications Centre either way).

        Only meaningful while Path B is still shadow-only; skipped entirely
        once it's live. Fires at most once ever, via Recorder.has_ever_notified's
        durable DB-backed guard - deliberately NOT the in-memory
        one-per-day-style guards this class uses elsewhere
        (_daily_loss_notified_date etc.), since those reset on every Railway
        redeploy and would re-announce "ready" indefinitely once the
        threshold is first crossed. Fails silent on any lookup error, same
        posture as every other best-effort Recorder integration point in
        this module - the next cycle just tries again."""
        if not (self.cfg.strategy.reversion_enabled and not self.cfg.strategy.reversion_live):
            return
        try:
            if self.recorder.has_ever_notified("shadow_verdict_ready"):
                return
            progress = self.recorder.get_shadow_verdict_progress()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Shadow-verdict-readiness check failed: %s", exc)
            return
        if not progress or not progress.get("since_ts"):
            return
        closed_count = progress["closed_count"]
        weeks_observed = (
            (datetime.now(timezone.utc) - progress["since_ts"]).total_seconds() / (7 * 86400.0)
        )
        if closed_count < SHADOW_VERDICT_MIN_CLOSED or weeks_observed < SHADOW_VERDICT_MIN_WEEKS:
            return
        self.recorder.record_notification(
            type_="shadow_verdict_ready", severity="info",
            title="Path B shadow data ready for a verdict",
            message=(
                f"{closed_count} closed shadow round-trips over {weeks_observed:.1f} weeks - "
                "enough to start forming a view on Path B (mean-reversion). "
                "Check the Shadow vs Live page on the dashboard for the full breakdown."
            ),
            metadata={"closed_count": closed_count, "weeks_observed": round(weeks_observed, 1)},
        )

    def _maybe_trailing_stop_exit(self, symbol, sentiment, entry_path, sector_counts, stats) -> bool:
        """Software trailing-stop layer (risk.trailing_stop_enabled).

        Runs for BOTH entry paths, ahead of either one's own sell rule - a
        winner is a winner whether it was entered on sentiment or on
        mean-reversion, and this is a price-only backstop layered on top,
        not a replacement for either path's own logic. When enabled, the
        broker bracket's take-profit leg is widened to
        trailing_stop_backstop_take_profit_pct (see RiskManager.evaluate())
        specifically so this check - not the static bracket - is what
        normally takes the profit, letting winners run further than the
        old hard take_profit_pct cap while still selling once the price
        meaningfully pulls back from its high.

        Tracks a durable per-symbol high-water mark in the position_peaks
        table (never open_positions - that table is resynced from Alpaca
        at the START of every cycle, before this runs, so storing the peak
        there would make every cycle see 0% pullback from "the current
        price"). Sells once BOTH:
          * price is up at least trailing_stop_activation_pct from entry
            (so this can't fire on ordinary noise near breakeven), and
          * price has pulled back at least trailing_stop_pct from the
            recorded peak.

        Entry price comes from the durable trades table (get_last_buy_trade),
        not the ephemeral state-file lot - the same fix applied to
        AI Confidence/Entry Reason above, and for the same reason: a
        Railway redeploy wipes bot/state.py's JSON file, and re-introducing
        that fragility into a real sell decision (rather than just a
        dashboard display value) would be a materially worse bug.

        Fails open on any missing price/entry data or DB error: returns
        False and does nothing, leaving the existing bracket order and the
        entry path's own sell rule as the backstop. Returns True once the
        trailing stop has triggered (and a close was attempted), so the
        caller can skip the rest of this cycle's
        holding-management logic for `symbol` (mirroring how the
        mean-reversion branch below returns immediately after its own
        exit)."""
        if not self.cfg.risk.trailing_stop_enabled:
            return False
        if getattr(getattr(self.cfg, "reliability", None), "trailing_v2_enabled", False):
            return self._trailing_stop_v2(symbol, sentiment, entry_path, sector_counts, stats)

        try:
            price = self.broker.latest_price(symbol)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Trailing-stop check skipped for %s (price lookup failed): %s",
                            symbol, exc)
            return False
        if price is None or price <= 0:
            return False

        try:
            buy = self.recorder.get_last_buy_trade(symbol)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Trailing-stop check skipped for %s (last-buy lookup failed): %s",
                            symbol, exc)
            return False
        entry_price = buy.get("price") if buy else None
        if not entry_price or entry_price <= 0:
            # Stage 2: DB row unavailable - use Alpaca's average entry price
            # instead of silently skipping the trailing check.
            entry_price = self._broker_entry_price(symbol)
            if entry_price:
                logger.info("Trailing stop for %s using broker entry price %.2f (DB unavailable)",
                            symbol, entry_price)
        if not entry_price or entry_price <= 0:
            logger.warning("Trailing-stop check skipped for %s: no entry price from DB or broker", symbol)
            return False
        # Recorder.get_last_buy_trade() already normalizes NUMERIC columns
        # to float (see db.py's _row_to_dict), but this cast stays here too
        # as a second line of defense - `price` (from broker.latest_price)
        # is always a plain float, and float arithmetic with a
        # decimal.Decimal raises TypeError immediately rather than losing
        # precision, which is exactly what silently broke this check (and
        # the sentiment-exit/mean-reversion-exit checks below it, since the
        # exception aborted the rest of _process_symbol) on every cycle for
        # every held position from the moment RISK_TRAILING_STOP_ENABLED
        # was first turned on in production.
        entry_price = float(entry_price)

        # In-memory peak survives a DB outage within this process; the DB
        # peak survives restarts. The effective peak is the max of both.
        mem_peaks = self.__dict__.setdefault("_mem_peaks", {})
        mem_peaks[symbol] = max(mem_peaks.get(symbol, price), price)

        gain_pct = (price - entry_price) / entry_price * 100.0
        if gain_pct < self.cfg.risk.trailing_stop_activation_pct:
            # Not armed yet. Still ratchet the peak so it's already
            # up to date the moment activation is crossed, rather than
            # needing a cycle to "catch up" from a stale/missing value.
            self.recorder.update_position_peak(symbol, price)
            return False

        peak = self.recorder.get_position_peak(symbol)
        if peak is None or peak < price:
            peak = price
        peak = max(peak, mem_peaks.get(symbol, price))
        self.recorder.update_position_peak(symbol, peak)

        pullback_pct = (peak - price) / peak * 100.0 if peak > 0 else 0.0
        if pullback_pct < self.cfg.risk.trailing_stop_pct:
            return False

        reason = (
            f"trailing stop: peak ${peak:.2f}, now ${price:.2f} "
            f"(-{pullback_pct:.1f}% from peak, still +{gain_pct:.1f}% above entry)"
        )
        logger.info("SELL %s trailing stop triggered: %s", symbol, reason,
                    extra={"symbol": symbol, "decision": "trailing_stop", "peak": peak,
                           "price": price, "pullback_pct": pullback_pct, "gain_pct": gain_pct})
        # Returns True whether or not the close went through, so the caller
        # doesn't immediately retry the same close via the sentiment/
        # reversion rule (a failed close_position would just fail - and alert
        # - a second time). Exit bookkeeping only happens on a real close.
        if self._do_sell(symbol, sentiment, reason=reason, entry_path=entry_path):
            self.state.mark_exit(symbol)
            sector_counts[sector_of(symbol)] -= 1
            stats.sells += 1
        return True

    def _trailing_stop_v2(self, symbol, sentiment, entry_path, sector_counts, stats) -> bool:
        """Stage 5 corrected trailing stop (RISK_TRAILING_V2_ENABLED; see
        bot/trading/trailing.py for the rules). State comes from memory and
        the trailing_state table, merged (armed is sticky, peak only rises);
        if both are lost it is rebuilt from Alpaca bars since entry. Exits go
        through _do_sell today; the Stage 5/6 integration routes them to the
        exit manager instead."""
        import time as _time

        from .trailing import TrailState, entry_reference, evaluate, merge

        price = self.broker.latest_price(symbol)
        if price is None or price <= 0:
            logger.warning("Trailing v2 skipped for %s: no current price", symbol)
            return False
        entry = self._broker_entry_price(symbol)           # Alpaca's average entry price
        if not entry:
            try:
                buy = self.recorder.get_last_buy_trade(symbol) or {}
            except Exception:  # noqa: BLE001
                buy = {}
            entry = float(buy.get("price") or 0) or None
        if not entry:
            logger.warning("Trailing v2 skipped for %s: no entry price from broker or DB", symbol)
            return False
        ref = entry_reference(entry)
        mem = self.__dict__.setdefault("_trail_mem", {})
        mem_state = mem.get(symbol)
        if mem_state is not None and mem_state.entry_ref != ref:
            mem_state = None                                 # a different (older) position
        ok, row = (self.recorder.get_trailing_state(symbol)
                   if hasattr(self.recorder, "get_trailing_state") else (False, None))
        db_state = None
        if ok and row and row["entry_ref"] == ref:
            db_state = TrailState(entry_ref=ref, entry_price=entry, armed=row["armed"],
                                  armed_at=row["armed_at"], peak=row["peak"],
                                  peak_source=row.get("peak_source", "observed"))
        state = merge(mem_state, db_state)
        if state is None:
            state = self._recover_trail_state(symbol, ref, entry, price, db_readable=ok)
        decision = evaluate(state, price, _time.time(),
                            activation_pct=self.cfg.risk.trailing_stop_activation_pct,
                            trail_pct=self.cfg.risk.trailing_stop_pct)
        new = decision.state
        mem[symbol] = new
        changed = (state.armed != new.armed or abs((state.peak or 0) - new.peak) > 1e-9
                   or db_state is None)
        if changed and hasattr(self.recorder, "upsert_trailing_state"):
            self.recorder.upsert_trailing_state(symbol, ref, entry, new.armed, new.armed_at, new.peak,
                                                new.peak_source)
        if decision.newly_armed:
            logger.info("Trailing v2 ARMED for %s (peak %.2f, entry %.2f)", symbol, new.peak, entry,
                        extra={"symbol": symbol, "decision": "trailing_armed"})
        if not decision.exit:
            return False
        logger.info("SELL %s %s", symbol, decision.reason,
                    extra={"symbol": symbol, "decision": "trailing_stop", "peak": new.peak,
                           "price": price, "stop_level": decision.stop_level})
        if self._do_sell(symbol, sentiment, reason=decision.reason, entry_path=entry_path):
            self.state.mark_exit(symbol)
            sector_counts[sector_of(symbol)] -= 1
            stats.sells += 1
        return True

    def _recover_trail_state(self, symbol, ref, entry, price, db_readable: bool):
        """Both memory and DB have nothing for this position (first sight, or
        restart while the DB was down). Rebuild the peak from 15-minute bars
        since the entry fill so an armed stop isn't silently forgotten."""
        from .trailing import TrailState

        lot = self._resolve_lot(symbol) or {}
        since = lot.get("entry_time")
        peak = max(entry, price)
        recovered = False
        if since:
            try:
                from datetime import datetime as _dt, timezone as _tz

                start = since if isinstance(since, _dt) else _dt.fromtimestamp(float(since), tz=_tz.utc)
                high = self.broker.max_high_since(symbol, start)
                if high:
                    peak, recovered = max(peak, high), True
            except Exception as exc:  # noqa: BLE001
                logger.warning("Trailing v2 peak recovery failed for %s: %s", symbol, exc)
        if not db_readable:
            logger.warning("Trailing v2 for %s: DB unreadable and no in-memory state; peak rebuilt "
                           "from %s (%.2f).", symbol, "bars" if recovered else "entry/current price", peak)
        source = "reconstructed" if (recovered and peak > max(entry, price)) else "observed"
        return TrailState(entry_ref=ref, entry_price=entry, armed=False, peak=peak, recovered=recovered,
                          peak_source=source)

    def _do_buy(self, symbol, sentiment, price, acct, exposure, open_positions,
                sector_counts, stats, market_regime=None,
                entry_path: str = "sentiment_momentum", reason: Optional[str] = None) -> float:
        if price is None or price <= 0:
            return exposure
        if self.db_gate is not None and not self.db_gate.entries_allowed():
            # A DB write failed earlier in this cycle - don't open a position
            # whose records can't be stored.
            logger.warning("BUY %s blocked: database unavailable (%s)", symbol, self.db_gate.last_reason,
                           extra={"symbol": symbol, "decision": "buy_blocked", "reason": "db_unavailable"})
            stats.blocked += 1
            return exposure
        for blocker in getattr(self, "entry_blockers", ()):
            try:
                blocked, why = blocker()
            except Exception as exc:  # noqa: BLE001
                blocked, why = True, f"entry check failed: {exc}"
            if blocked:
                logger.warning("BUY %s blocked: %s", symbol, why,
                               extra={"symbol": symbol, "decision": "buy_blocked", "reason": why})
                self.recorder.record_decision(
                    symbol=symbol, decision="buy_blocked", reason=str(why)[:200],
                    sentiment_score=getattr(sentiment, "score", None),
                    sentiment_label=getattr(sentiment, "label", None),
                )
                stats.blocked += 1
                return exposure

        decision = self.risk.evaluate(
            symbol, price, acct["portfolio_value"], acct["buying_power"],
            exposure, open_positions,
        )
        if not decision.approved:
            logger.info("BUY %s blocked by risk: %s", symbol, decision.reason,
                       extra={"symbol": symbol, "decision": "buy_blocked", "reason": decision.reason})
            self.recorder.record_decision(symbol=symbol, decision="buy_blocked",
                                          reason=decision.reason, sentiment_score=sentiment.score,
                                          sentiment_label=sentiment.label, entry_path=entry_path)
            stats.blocked += 1
            return exposure

        plan = decision.plan
        if reason is None:
            # Fallback for any future caller that doesn't pass one - matches
            # the pre-v2 message shape.
            reason = (f"score {sentiment.score:.1f} >= {self.cfg.strategy.buy_threshold}, "
                      f"{sentiment.article_count} headlines")
        tagged_reason = f"[{entry_path}] {reason}"
        # Simulated (dry-run) entries keep the planned figures; a live entry
        # replaces them with the broker's fill below (DQ3).
        entry_price, entry_qty = plan.price, plan.qty

        if self.cfg.risk.dry_run:
            logger.info("[DRY RUN] would BUY %d %s @ ~%.2f (stop %.2f / tp %.2f) via %s",
                        plan.qty, symbol, plan.price, plan.stop_price, plan.take_profit_price,
                        entry_path,
                        extra={"symbol": symbol, "decision": "buy", "dry_run": True,
                               "qty": plan.qty, "price": plan.price, "notional": plan.notional,
                               "entry_path": entry_path})
            self.trade_logger.log("buy", symbol, plan.qty, plan.price, plan.notional,
                                  sentiment, plan.stop_price, plan.take_profit_price,
                                  tagged_reason, dry_run=True, order_id="", status="dry_run",
                                  entry_path=entry_path)
            self.recorder.record_trade(
                action="buy", symbol=symbol, qty=plan.qty, price=plan.price, notional=plan.notional,
                sentiment=sentiment, stop_price=plan.stop_price, take_profit=plan.take_profit_price,
                reason=tagged_reason, rationale=sentiment.rationale, dry_run=True, order_id="",
                status="dry_run", sector=sector_of(symbol), market_regime=market_regime,
                entry_path=entry_path, strategy_version=self.version_provider.current_version(),
            )
            self.recorder.record_decision(
                symbol=symbol, decision="buy", reason=tagged_reason, sentiment_score=sentiment.score,
                sentiment_label=sentiment.label, headline_count=sentiment.article_count,
                rationale=sentiment.rationale, price=plan.price, extra={"dry_run": True},
                entry_path=entry_path,
            )
        else:
            # Idempotency key stable within a 30-min slot, so a crash/restart or a
            # second instance can't open a duplicate of the same intended entry.
            slot = datetime.now(timezone.utc).strftime("%Y%m%d%H") + (
                "00" if datetime.now(timezone.utc).minute < 30 else "30")
            try:
                order = self.broker.submit_bracket_buy(
                    symbol, plan.qty, plan.stop_price, plan.take_profit_price,
                    client_order_id=f"{symbol}-{slot}",
                )
            except Exception as exc:  # noqa: BLE001 - one attempt; see submit_order_once
                if type(exc).__name__ == "OrderOutcomeUnknown":
                    # Possibly placed: never resubmitted. Next cycle's pending-
                    # order check and the broker reconciliation will show it.
                    self.recorder.record_notification(
                        type_="error", severity="critical",
                        title=f"BUY {symbol}: outcome unknown (not retried)", message=str(exc),
                    )
                logger.error("BUY %s failed: %s", symbol, exc,
                            extra={"symbol": symbol, "decision": "buy_failed", "error": str(exc)})
                self.recorder.record_decision(symbol=symbol, decision="buy_failed",
                                              reason=str(exc), sentiment_score=sentiment.score,
                                              sentiment_label=sentiment.label, entry_path=entry_path)
                self.recorder.record_notification(
                    type_="error", severity="warning", title=f"BUY {symbol} failed",
                    message=str(exc),
                )
                return exposure
            # DQ3: record what Alpaca actually executed (filled_avg_price,
            # filled_qty), never the decision-time quote. Provisional if the
            # order hasn't finished yet; _sync_pending_entry_fills completes it.
            fill = resolve_entry_fill(self.broker, order.order_id, plan.price, plan.qty,
                                      timeout_s=self.ENTRY_FILL_WAIT_S)
            logger.info("Submitted BUY %s: order %s status %s via %s; %s %g @ %.4f "
                        "(requested %g @ %.2f)",
                        symbol, order.order_id, fill.status, entry_path,
                        "filled" if fill.confirmed else "provisional", fill.qty, fill.price,
                        plan.qty, plan.price,
                        extra={"symbol": symbol, "decision": "buy", "dry_run": False,
                               "qty": fill.qty, "price": fill.price, "notional": fill.notional,
                               "requested_price": plan.price, "fill_confirmed": fill.confirmed,
                               "order_id": order.order_id, "status": fill.status,
                               "entry_path": entry_path})
            self.trade_logger.log("buy", symbol, fill.qty, fill.price, fill.notional,
                                  sentiment, plan.stop_price, plan.take_profit_price,
                                  tagged_reason, dry_run=False, order_id=order.order_id,
                                  status=fill.status, entry_path=entry_path)
            ledger = getattr(self, "ledger", None)
            if ledger is not None:
                # Decision AL §3: exact broker Decimals; provisional price NULL.
                ledger.buy_recorded(dict(
                    symbol=symbol, stop_price=plan.stop_price, take_profit=plan.take_profit_price,
                    sentiment_score=getattr(sentiment, "score", None),
                    sentiment_label=getattr(sentiment, "label", None),
                    headline_count=getattr(sentiment, "article_count", None),
                    positive_headlines=getattr(sentiment, "positive_count", None),
                    negative_headlines=getattr(sentiment, "negative_count", None),
                    reason=tagged_reason, rationale=sentiment.rationale, dry_run=False,
                    order_id=order.order_id, sector=sector_of(symbol), market_regime=market_regime,
                    entry_path=entry_path, strategy_version=self.version_provider.current_version(),
                    requested_price=plan.price), fill)
            else:
                self.recorder.record_trade(
                    action="buy", symbol=symbol, qty=fill.qty, price=fill.price, notional=fill.notional,
                    sentiment=sentiment, stop_price=plan.stop_price, take_profit=plan.take_profit_price,
                    reason=tagged_reason, rationale=sentiment.rationale, dry_run=False,
                    order_id=order.order_id, status=fill.status,
                    sector=sector_of(symbol), market_regime=market_regime, entry_path=entry_path,
                    strategy_version=self.version_provider.current_version(),
                    requested_price=plan.price, fill_confirmed=fill.confirmed,
                )
            self.recorder.record_decision(
                symbol=symbol, decision="buy", reason=tagged_reason, sentiment_score=sentiment.score,
                sentiment_label=sentiment.label, headline_count=sentiment.article_count,
                rationale=sentiment.rationale, price=plan.price,
                extra={"dry_run": False, "order_id": order.order_id, "status": fill.status,
                       "fill_price": fill.price, "fill_qty": fill.qty,
                       "fill_confirmed": fill.confirmed},
                entry_path=entry_path,
            )
            self.recorder.record_notification(
                type_="trade_executed", title=f"BUY {symbol}",
                message=(f"{fill.qty:g} shares @ {fill.price:.2f} ({tagged_reason})" if fill.confirmed
                         else f"{plan.qty} shares @ ~{plan.price:.2f}, fill pending ({tagged_reason})"),
            )
            if not fill.filled:
                # Final with nothing filled (rejected/canceled before any
                # fill): nothing is held, so no open lot or peak/checkpoint.
                logger.warning("BUY %s order %s ended %s with no shares filled.",
                               symbol, order.order_id, fill.status)
                return exposure
            entry_price, entry_qty = fill.price, fill.qty

        # Remember what we paid (real or simulated) so the performance report
        # can compute P/L whenever this position eventually closes. Also keep
        # the reason/confidence and entry_path so the dashboard can show why
        # we bought it, and so the exit logic above knows which rule to use.
        self.state.record_open(symbol, entry_price, entry_qty, reason=tagged_reason,
                               sentiment_score=sentiment.score, sentiment_label=sentiment.label,
                               rationale=sentiment.rationale, sector=sector_of(symbol),
                               market_regime=market_regime,
                               strategy_version=self.version_provider.current_version(),
                               entry_path=entry_path)
        # Hard-reset (not ratchet) the trailing-stop peak for this symbol -
        # see Recorder.reset_position_peak's docstring for why this must be
        # a hard overwrite: a stale peak from this symbol's prior holding
        # period (if any) could otherwise trigger an immediate trailing-
        # stop sell moments after this fresh entry. Harmless no-op when
        # risk.trailing_stop_enabled is off - _maybe_trailing_stop_exit
        # never reads this table in that case.
        self.recorder.reset_position_peak(symbol, entry_price)
        self.__dict__.setdefault("_mem_peaks", {})[symbol] = entry_price
        # Same hard-reset logic, for the momentum-exit stagnation gate's
        # checkpoint (see _momentum_time_exit_reason): a fresh entry must
        # start its own clean checkpoint, never inherit a stale one left
        # over from this symbol's prior holding period.
        self.recorder.reset_stagnation_checkpoint(symbol, entry_price)

        open_positions[symbol] = plan.qty
        sector_counts[sector_of(symbol)] += 1
        stats.buys += 1
        return exposure + plan.notional

    def _sync_pending_entry_fills(self) -> None:
        """DQ3: complete provisional buy rows once Alpaca reports the order's
        final fill. GET-only on the broker side; on the ledger side it only
        touches rows still marked provisional (fill_confirmed = FALSE), so a
        confirmed fill price is never replaced by a requested one."""
        if self.cfg.risk.dry_run:
            return
        lister = getattr(self.recorder, "pending_entry_fills", None)
        reader = getattr(self.broker, "order_snapshot", None)
        if lister is None or reader is None:
            return
        pending = lister()
        for row in pending or ():
            oid, sym = row.get("order_id"), row.get("symbol")
            req = float(row.get("requested_price") or 0.0)
            q = float(row.get("qty") or 0.0)
            try:
                snap = reader(oid)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Pending fill check for %s (%s) failed: %s", sym, oid, exc)
                continue
            if not getattr(snap, "ok", False) or not snap.data:
                continue
            f = fill_from_order(snap.data, req, q)
            if not f.confirmed:
                continue
            ledger = getattr(self, "ledger", None)
            if ledger is not None:
                ledger.buy_confirmed(oid, f)          # exact Decimals (Decision AL §3)
            else:
                self.recorder.confirm_entry_fill(order_id=oid, price=f.price, qty=f.qty, status=f.status)
            if f.qty > 0:
                self.state.update_open_fill(sym, f.price, f.qty)
            else:
                self.state.pop_open(sym)
            logger.warning("Entry fill confirmed for %s (order %s): %g @ %.4f, status %s "
                           "(provisional row was %g @ %.2f)", sym, oid, f.qty, f.price, f.status, q, req,
                           extra={"symbol": sym, "decision": "entry_fill_confirmed", "order_id": oid})

    def _record_managed_exit(self, symbol: str, reason: str, fill: Optional[dict]) -> None:
        """Ledger for an exit the Stage 6b manager completed, priced from the
        actual sell fill. If the fill wasn't one of our R/X orders (the stop
        or the original take-profit filled first), the normal auto-exit path
        classifies and logs it instead, so nothing is double-counted."""
        env = getattr(self.broker, "env_tag", "p")
        cid = (fill or {}).get("client_order_id") or ""
        if not (cid.startswith(f"{env}R-{symbol}-") or cid.startswith(f"{env}X-{symbol}-")):
            logger.info("Exit %s closed by %s (not ours); auto-exit logging will record it.",
                        symbol, cid or "an unknown order")
            return
        ledger = getattr(self, "ledger", None)
        if ledger is not None:
            # Workstream B: the resolver reads the executed order itself (exact
            # Decimals); sell row, allocation and closure in one keyed op set.
            ledger.on_exit(symbol, [fill.get("id")], hint=reason, entry_path="exit_manager")
            self.state.pop_open(symbol)
            self._after_exit_housekeeping(symbol, reason)
            return
        price = fill.get("filled_avg_price")
        self.recorder.record_trade(
            action="sell", symbol=symbol, qty=int(fill.get("filled_qty") or 0), price=price or 0.0,
            notional=(price or 0.0) * (fill.get("filled_qty") or 0), sentiment=None,
            stop_price=0.0, take_profit=0.0, reason=reason, rationale="",
            dry_run=False, order_id=fill.get("id") or "", status="filled", sector=sector_of(symbol),
            entry_path="exit_manager",
        )
        self.recorder.record_notification(type_="trade_executed", title=f"SELL {symbol}", message=reason)
        self.recorder.clear_position_peak(symbol)
        self.__dict__.setdefault("_mem_peaks", {}).pop(symbol, None)
        self.__dict__.setdefault("_trail_mem", {}).pop(symbol, None)
        if hasattr(self.recorder, "clear_trailing_state"):
            self.recorder.clear_trailing_state(symbol)
        self.recorder.clear_stagnation_checkpoint(symbol)
        if self.closed_trade_logger is None or price is None:
            return
        lot = self.state.pop_open(symbol)
        if lot is None:
            self._log_closed_trade_from_history(symbol, price, reason)
            return
        pnl = self.closed_trade_logger.log(symbol, lot["qty"], lot["entry_price"], price,
                                           exit_reason=reason, entry_time=lot.get("entry_time"))
        pnl_pct = (price - lot["entry_price"]) / lot["entry_price"] * 100.0 if lot["entry_price"] else 0.0
        self.recorder.record_closed_trade(
            symbol=symbol, qty=lot["qty"], entry_price=lot["entry_price"], exit_price=price, pnl=pnl,
            pnl_pct=pnl_pct, exit_reason=reason, entry_time=lot.get("entry_time"),
            buy_reason=lot.get("reason"), news_summary=lot.get("rationale"), sector=lot.get("sector"),
            confidence_score=lot.get("sentiment_score"), confidence_label=lot.get("sentiment_label"),
            market_regime=lot.get("market_regime"), strategy_version=lot.get("strategy_version"),
        )

    DIRECT_SELL_HOLD_S = 120.0     # never beyond the approved 2-minute protection-gap boundary

    def direct_sell_in_progress(self, symbol: str, position=None, orders=None) -> bool:
        """Decision AL §6 / AM added check 1: hold protection off for a direct
        test sell ONLY while the broker shows our own direct sell (sX-<symbol>)
        still working, and never longer than 2 minutes. No broker evidence (no
        order list, the sell was rejected, a restart lost the marker) -> no
        hold: protection restores as normal."""
        started = self.__dict__.get("_direct_sells", {}).get(symbol)
        if started is None:
            return False
        if time.monotonic() - started > self.DIRECT_SELL_HOLD_S:
            self._direct_sells.pop(symbol, None)
            return False
        if orders is None or position is None:
            return False
        held = float(position.get("qty") or 0.0)
        if held <= 0:
            return False
        from .alpaca_client import WORKING_STATUSES as _W
        tag = getattr(self.broker, "env_tag", "p")
        # Decision AN §3: only while our working direct sell covers the WHOLE
        # remaining position; any uncovered remainder is protected as normal.
        unfilled = sum(max(0.0, float(o.get("qty") or 0.0) - float(o.get("filled_qty") or 0.0))
                       for o in orders if o.get("symbol") == symbol and o.get("side") == "sell"
                       and o.get("status") in _W
                       and (o.get("client_order_id") or "").startswith(f"{tag}X-{symbol}-"))
        return unfilled + 1e-6 >= held

    def direct_sell_marked(self, symbol: str) -> bool:
        started = self.__dict__.get("_direct_sells", {}).get(symbol)
        return started is not None and time.monotonic() - started <= self.DIRECT_SELL_HOLD_S

    def _after_exit_housekeeping(self, symbol: str, reason: str) -> None:
        self.recorder.record_notification(type_="trade_executed", title=f"SELL {symbol}", message=reason)
        self.recorder.clear_position_peak(symbol)
        self.__dict__.setdefault("_mem_peaks", {}).pop(symbol, None)
        self.__dict__.setdefault("_trail_mem", {}).pop(symbol, None)
        if hasattr(self.recorder, "clear_trailing_state"):
            self.recorder.clear_trailing_state(symbol)
        self.recorder.clear_stagnation_checkpoint(symbol)

    def _do_sell(self, symbol, sentiment, reason, entry_path: str = "sentiment_momentum",
                 bypass_exit_manager: bool = False) -> bool:
        """Close `symbol`. Returns True if a close was submitted (or simulated
        in dry-run), False if it was skipped or failed - callers must only do
        their exit bookkeeping (mark_exit / sector_counts / stats.sells) on
        True, otherwise a skipped sell frees a sector slot and starts a
        re-entry cooldown for a position that is still held."""
        if self.cfg.risk.dry_run:
            exit_price = self.broker.latest_price(symbol)
            logger.info("[DRY RUN] would CLOSE %s (%s)", symbol, reason,
                       extra={"symbol": symbol, "decision": "sell", "dry_run": True,
                              "reason": reason})
            self.trade_logger.log("sell", symbol, 0, 0.0, 0.0, sentiment, 0.0, 0.0,
                                  reason, dry_run=True, order_id="", status="dry_run",
                                  entry_path=entry_path)
            self.recorder.record_trade(
                action="sell", symbol=symbol, qty=0, price=0.0, notional=0.0, sentiment=sentiment,
                stop_price=0.0, take_profit=0.0, reason=reason, rationale=sentiment.rationale,
                dry_run=True, order_id="", status="dry_run", sector=sector_of(symbol),
                entry_path=entry_path,
            )
            self.recorder.record_decision(
                symbol=symbol, decision="sell", reason=reason, sentiment_score=sentiment.score,
                sentiment_label=sentiment.label, headline_count=sentiment.article_count,
                rationale=sentiment.rationale, price=exit_price, extra={"dry_run": True},
            )
            if self.closed_trade_logger is not None and exit_price is not None:
                lot = self.state.pop_open(symbol)
                if lot is not None:
                    pnl = self.closed_trade_logger.log(
                        symbol, lot["qty"], lot["entry_price"], exit_price,
                        exit_reason=f"dry_run: {reason}", entry_time=lot.get("entry_time"),
                    )
                    logger.info("Closed trade (dry-run) %s: pnl=%.2f", symbol, pnl,
                               extra={"symbol": symbol, "decision": "closed_trade",
                                      "pnl": pnl, "dry_run": True})
                    pnl_pct = ((exit_price - lot["entry_price"]) / lot["entry_price"] * 100.0
                               if lot["entry_price"] else 0.0)
                    self.recorder.record_closed_trade(
                        symbol=symbol, qty=lot["qty"], entry_price=lot["entry_price"],
                        exit_price=exit_price, pnl=pnl, pnl_pct=pnl_pct,
                        exit_reason=f"dry_run: {reason}", entry_time=lot.get("entry_time"),
                        buy_reason=lot.get("reason"), news_summary=lot.get("rationale"),
                        sector=lot.get("sector"), confidence_score=lot.get("sentiment_score"),
                        confidence_label=lot.get("sentiment_label"),
                        market_regime=lot.get("market_regime"),
                        strategy_version=lot.get("strategy_version"),
                    )
                else:
                    # Same open-lot-loss scenario documented on
                    # _log_closed_trade_from_history - reconstruct from the
                    # trades table instead of dropping this exit.
                    self._log_closed_trade_from_history(symbol, exit_price, f"dry_run: {reason}")
            # Position closed (simulated) - drop its trailing-stop peak so a
            # future re-entry starts clean rather than inheriting this
            # round's high-water mark (reset_position_peak at the next buy
            # would also fix this, but clearing here matches open_positions'
            # own delete-on-close housekeeping).
            self.recorder.clear_position_peak(symbol)
            self.__dict__.setdefault("_mem_peaks", {}).pop(symbol, None)
            self.__dict__.setdefault("_trail_mem", {}).pop(symbol, None)
            if hasattr(self.recorder, "clear_trailing_state"):
                self.recorder.clear_trailing_state(symbol)
            self.recorder.clear_stagnation_checkpoint(symbol)
            return True

        # Skip ONLY a position that _adopt_legacy_positions gave a brand-new
        # protective order to earlier in THIS cycle - the one real race this
        # guard exists for (that order was submitted seconds ago and may not
        # be cancellable/settled yet). It previously checked
        # broker.pending_order_symbols(), i.e. ANY open order - but every
        # held position always has its standing protective stop/take-profit
        # open, so that blocked every software exit (sentiment, trailing
        # stop, mean-reversion) on every cycle from 2026-09-20 onward.
        # close_position() already cancels those standing legs itself, and
        # now waits for the cancels to settle before closing.
        if symbol in getattr(self, "_protected_this_cycle", ()):
            logger.info(
                "SELL %s deferred: a protective order was just submitted for this symbol "
                "this cycle - will retry next cycle.",
                symbol, extra={"symbol": symbol, "decision": "sell_skipped",
                               "reason": "protected_this_cycle"},
            )
            self.recorder.record_decision(
                symbol=symbol, decision="sell_skipped", reason="protected_this_cycle",
                sentiment_score=sentiment.score, sentiment_label=sentiment.label,
            )
            return False

        # Stage 6b (EXIT_MANAGER_ENABLED, off by default): the exit state
        # machine executes the decided exit by repricing the take-profit leg
        # while the stop stays held. While the flag is off this path is
        # skipped and close_position runs exactly as before.
        xm = getattr(self, "exit_manager", None)
        direct = self.__dict__.setdefault("_direct_sells", {})
        if bypass_exit_manager:
            # Staging test hook only (TestEntryRunner `direct` request, Decision AI §7):
            # exercise the bot's own close_position sell path (L24).
            # Decision AL §6: exclusive - never alongside the exit manager.
            if xm is not None and symbol in getattr(xm, "exits", {}):
                logger.error("Direct test sell %s refused: the exit manager already owns this exit", symbol)
                return False
            xm = None
            direct[symbol] = time.monotonic()
        elif symbol in direct and self.direct_sell_marked(symbol):
            # A direct test sell is in flight: no competing exit-manager exit.
            logger.warning("SELL %s not started: a direct test sell is already in progress", symbol)
            return False
        if xm is not None:
            state = xm.request(symbol, reason)
            self.recorder.record_decision(
                symbol=symbol, decision="sell_requested", reason=reason, sentiment_score=sentiment.score,
                sentiment_label=sentiment.label, headline_count=sentiment.article_count,
                rationale=sentiment.rationale, extra={"exit_state": state, "entry_path": entry_path},
            )
            from ..reliability import exit_manager as _em
            underway = state in (_em.REPRICING, _em.EXIT_WORKING, _em.FALLBACK_CANCEL, _em.SELLING,
                                 _em.RECONCILED)
            logger.info("SELL %s %s via exit manager (state %s): %s", symbol,
                        "underway" if underway else "not yet started", state, reason,
                        extra={"symbol": symbol, "decision": "sell_requested", "exit_state": state})
            return underway

        order = self.broker.close_position(symbol)
        if order is None and bypass_exit_manager:
            direct.pop(symbol, None)      # failed/rejected close: nothing to wait for
        if order is None:
            problem = getattr(self.broker, "last_order_problem", None) or "close_position returned no order"
            unknown = "OUTCOME UNKNOWN" in str(problem)
            logger.error("SELL %s failed: %s", symbol, problem,
                        extra={"symbol": symbol, "decision": "sell_failed"})
            self.recorder.record_notification(
                type_="error", severity="critical" if unknown else "warning",
                title=f"SELL {symbol} failed" + (" - outcome unknown, not retried" if unknown else ""),
                message=str(problem),
            )
            # The close cancels the bracket legs first, so a failed sell can
            # leave the position without a stop. Re-check protection NOW
            # (restores it if confirmed missing; never acts on UNKNOWN).
            protection = getattr(self, "protection", None)
            if protection is not None:
                try:
                    protection.sweep()
                except Exception as exc:  # noqa: BLE001
                    logger.error("Post-failure protection sweep failed for %s: %s", symbol, exc)
            return False
        logger.info("Submitted CLOSE %s: order %s (%s)", symbol, order.order_id, reason,
                    extra={"symbol": symbol, "decision": "sell", "dry_run": False,
                           "order_id": order.order_id, "reason": reason})
        ledger = getattr(self, "ledger", None)
        if ledger is not None:
            # Workstream B / L24: an accepted sell is not a trade. Provisional
            # row (price NULL, decision price kept apart), confirmed from the
            # broker's own order - now if already filled, else by the per-cycle
            # sync. No latest_price, no order.filled_avg_price-or-guess.
            self.trade_logger.log("sell", symbol, order.qty, 0.0, 0.0, sentiment, 0.0, 0.0,
                                  reason, dry_run=False, order_id=order.order_id,
                                  status=order.status, entry_path=entry_path)
            ledger.sell_submitted(symbol, order.order_id, order.qty, None, reason, entry_path,
                                  sector=sector_of(symbol))
            self.recorder.record_decision(
                symbol=symbol, decision="sell", reason=reason, sentiment_score=sentiment.score,
                sentiment_label=sentiment.label, headline_count=sentiment.article_count,
                rationale=sentiment.rationale,
                extra={"dry_run": False, "order_id": order.order_id, "status": order.status},
            )
            self.state.pop_open(symbol)
            self._after_exit_housekeeping(symbol, reason)
            return True
        self.trade_logger.log("sell", symbol, order.qty, 0.0, 0.0, sentiment, 0.0, 0.0,
                              reason, dry_run=False, order_id=order.order_id,
                              status=order.status, entry_path=entry_path)
        self.recorder.record_trade(
            action="sell", symbol=symbol, qty=order.qty, price=0.0, notional=0.0, sentiment=sentiment,
            stop_price=0.0, take_profit=0.0, reason=reason, rationale=sentiment.rationale,
            dry_run=False, order_id=order.order_id, status=order.status, sector=sector_of(symbol),
            entry_path=entry_path,
        )
        self.recorder.record_decision(
            symbol=symbol, decision="sell", reason=reason, sentiment_score=sentiment.score,
            sentiment_label=sentiment.label, headline_count=sentiment.article_count,
            rationale=sentiment.rationale,
            extra={"dry_run": False, "order_id": order.order_id, "status": order.status},
        )
        self.recorder.record_notification(
            type_="trade_executed", title=f"SELL {symbol}", message=reason,
        )
        # Real close submitted - drop this symbol's trailing-stop peak (see
        # the dry-run branch above for why).
        self.recorder.clear_position_peak(symbol)
        self.__dict__.setdefault("_mem_peaks", {}).pop(symbol, None)
        self.recorder.clear_stagnation_checkpoint(symbol)

        if self.closed_trade_logger is not None:
            exit_price = order.filled_avg_price or self.broker.latest_price(symbol)
            lot = self.state.pop_open(symbol)
            if lot is not None and exit_price is not None:
                pnl = self.closed_trade_logger.log(
                    symbol, lot["qty"], lot["entry_price"], exit_price,
                    exit_reason=reason, entry_time=lot.get("entry_time"),
                )
                pnl_pct = ((exit_price - lot["entry_price"]) / lot["entry_price"] * 100.0
                           if lot["entry_price"] else 0.0)
                self.recorder.record_closed_trade(
                    symbol=symbol, qty=lot["qty"], entry_price=lot["entry_price"],
                    exit_price=exit_price, pnl=pnl, pnl_pct=pnl_pct, exit_reason=reason,
                    entry_time=lot.get("entry_time"), buy_reason=lot.get("reason"),
                    news_summary=lot.get("rationale"), sector=lot.get("sector"),
                    confidence_score=lot.get("sentiment_score"),
                    confidence_label=lot.get("sentiment_label"),
                    market_regime=lot.get("market_regime"),
                    strategy_version=lot.get("strategy_version"),
                )
                logger.info("Closed trade %s: entry=%.2f exit=%.2f pnl=%.2f",
                            symbol, lot["entry_price"], exit_price, pnl,
                            extra={"symbol": symbol, "decision": "closed_trade",
                                   "entry_price": lot["entry_price"], "exit_price": exit_price,
                                   "pnl": pnl})
            elif exit_price is not None:
                # Same open-lot-loss scenario documented on
                # _log_closed_trade_from_history - reconstruct from the
                # trades table instead of dropping this exit.
                self._log_closed_trade_from_history(symbol, exit_price, reason)
        return True
