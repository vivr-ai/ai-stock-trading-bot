#!/usr/bin/env python3
"""Entry point for the news sentiment trading bot (Alpaca paper trading).

Usage:
    python main.py                 # start scheduler: every 30 min, market hours
    python main.py --once          # run one cycle now and exit (good for testing)
    python main.py --eod           # write an end-of-day performance report now and exit
    python main.py --monthly-report  # generate the monthly research report now and exit
                                    #   (calls the dashboard - see DASHBOARD_INTERNAL_URL)
    python main.py --config PATH   # use an alternate config.ini (optional; env vars
                                    #   always take precedence — see .env.example)

Configuration is env-vars-first: on Railway (or anywhere else) you do NOT need
a config.ini — set environment variables in the platform's dashboard. A
config.ini is only ever an optional local-dev convenience.
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import threading
from datetime import datetime, timezone

from bot.config import load_config
from bot.logging_utils import ClosedTradeLogger, DailySummaryLogger, TradeLogger
from bot.news import get_news_provider
from bot.deployment_guard import verify_account_identity
from bot.reliability.alerts import AlertDeduper
from bot.reliability.db_gate import DbHealthGate
from bot.reliability.heartbeat_ping import ExternalHeartbeat
from bot.reliability.journal import Journal
from bot.reliability.lease import InstanceLease, PgLeaseStore
from bot.reliability.protection import ProtectionManager
from bot.reliability.reconcile import make_reconciler
from bot.reliability.watchdog import CycleWatchdog
from bot.notifications import NotificationService, TelegramNotifier
from bot.notifications.summary import build_queued_summary
from bot.persistence import Recorder
from bot.reporting import PerformanceReporter
from bot.scheduler import start_scheduler
from bot.sentiment import get_sentiment_analyzer
from bot.state import BotState
from bot.trading import AlpacaBroker, RiskManager, SentimentStrategy
from bot.universe import get_universe_provider
from bot.utils.logging_setup import setup_logging

# NOTE: SIGTERM/SIGINT handling lives in bot/scheduler.py, which owns the
# long-running BlockingScheduler and needs the signal to actually interrupt
# scheduler.start(). One-shot modes (--once/--check/--eod/--force) run
# synchronously and exit on their own, so no separate handler is needed here.
_shutdown = threading.Event()


def _maybe_start_health_server(port) -> None:
    """Railway's 'Web Service' deploy type expects the process to bind $PORT
    and respond to HTTP requests, or it may mark the deploy unhealthy. This
    bot is a background worker with nothing to serve, but running it as a
    Web Service is a common (and reasonable) Railway setup, so we bind a
    trivial health endpoint when PORT is present. If you deploy this as a
    'Worker' service instead (recommended), PORT won't be set and this is a
    no-op."""
    if port is None:
        return
    import http.server

    log = logging.getLogger("health")

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - stdlib method name
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, fmt, *args):  # noqa: A003 - silence per-request logs
            pass

    def _serve():
        try:
            server = http.server.HTTPServer(("0.0.0.0", port), _Handler)
            log.info("Health check server listening on :%d", port)
            server.serve_forever()
        except OSError as exc:
            log.warning("Health server could not bind port %d: %s", port, exc)

    threading.Thread(target=_serve, daemon=True, name="health-server").start()


def _env_label(cfg) -> str:
    """'[STAGING]' / '[LOCAL]' prefix for alerts; empty in production so
    production messages are unchanged."""
    env = getattr(getattr(cfg, "deployment", None), "environment", "production")
    return "" if env == "production" else f"[{env.upper()}]"


from contextlib import nullcontext as _nullcontext  # noqa: E402


def report_cycle_outcome(heartbeat, outcome) -> None:
    """2E: success ping only for a completed cycle or a correctly skipped
    market-closed cycle; a standby instance (no lease) sends nothing, so if
    no instance is trading the monitor notices the silence."""
    if outcome in ("ok", "market_closed"):
        heartbeat.success(outcome)
    elif outcome == "standby":
        return
    else:
        heartbeat.fail(f"cycle did not complete: {outcome}")


def build(cfg):
    # Pick credentials for the account this mode actually connects to. PAPER
    # uses the existing ALPACA_API_KEY/SECRET_KEY; DRY_RUN and LIVE both
    # connect to the real account and need the separate ALPACA_LIVE_* keys
    # (bot/config.py's _validate already guarantees these are present for
    # those modes before we get here).
    live_mode = cfg.trading.mode in ("dry_run", "live")
    api_key = cfg.trading.live_api_key if live_mode else cfg.alpaca.api_key
    secret_key = cfg.trading.live_secret_key if live_mode else cfg.alpaca.secret_key

    # Effective dry-run: DRY_RUN mode never submits, full stop. RISK_DRY_RUN
    # remains an independent extra layer on top of that - it defaults to
    # True, so even TRADING_MODE=live with LIVE_TRADING_CONFIRMED=true won't
    # place a single real order until RISK_DRY_RUN is ALSO explicitly set to
    # false. Three separate switches have to agree before real money moves.
    cfg.risk.dry_run = cfg.risk.dry_run or (cfg.trading.mode == "dry_run")
    allow_submit = not cfg.risk.dry_run

    broker = AlpacaBroker(
        api_key, secret_key, mode=cfg.trading.mode, allow_submit=allow_submit,
        retry_attempts=cfg.retry.max_attempts, retry_base_delay=cfg.retry.base_delay_seconds,
    )
    # Refuse to run against the wrong Alpaca account (staging must prove it is
    # on its own paper account; production is checked only if
    # EXPECTED_ALPACA_ACCOUNT_NUMBER is set). Raises -> process exits before
    # any cycle or order can run. See bot/deployment_guard.py.
    account_masked = verify_account_identity(cfg, broker)
    broker.env_tag = "s" if cfg.deployment.is_staging else "p"
    universe = get_universe_provider(cfg)
    news = get_news_provider(cfg)
    analyzer = get_sentiment_analyzer(cfg)
    risk = RiskManager(cfg.risk)
    trade_logger = TradeLogger(cfg.logging.trade_log_path)
    closed_trade_logger = ClosedTradeLogger(cfg.logging.closed_trades_path)
    summary_logger = DailySummaryLogger(
        cfg.logging.daily_summary_path, cfg.logging.trade_log_path
    )
    state = BotState(cfg.logging.state_path)
    # Dashboard persistence: purely additive observability, no bearing on
    # trading decisions. No-ops automatically if DATABASE_URL isn't set.
    telegram = (TelegramNotifier(cfg.telegram.bot_token, cfg.telegram.chat_id,
                                 label=_env_label(cfg))
                if cfg.telegram.enabled else TelegramNotifier("", ""))
    base_recorder = Recorder()
    # Reliability v3 (2G): one de-duplicated, rate-limited alert channel for
    # every reliability component (Telegram directly - never via the DB).
    alerts = AlertDeduper(lambda text, severity: telegram.send(text, severity=severity))
    # Stage 2 / v3 2F: failed DB writes go to an append-only journal instead
    # of being dropped (copied into journal_events on recovery). JOURNAL_DIR
    # should point at a Railway volume so it survives redeploys.
    rel = cfg.reliability
    journal = Journal(
        rel.journal_dir or os.path.join(os.path.dirname(cfg.logging.state_path) or "logs", "journal"),
        rotate_bytes=int(rel.journal_rotate_mb * 1024 * 1024),
        max_bytes=int(rel.journal_max_mb * 1024 * 1024),
        retention_days=rel.journal_retention_days,
        on_problem=lambda key, text: alerts.raise_(key, f"JOURNAL PROBLEM: {text}", "critical"),
    )
    journal.self_test()
    durable, where = journal.durability()
    logging.getLogger("main").info("Journal at %s: %s", journal.directory, where)
    if not durable and cfg.deployment.is_staging:
        alerts.raise_("journal_not_durable", f"Journal is not durable: {where}.", "warning",
                      repeat_s=86400)
    base_recorder.journal = journal
    # v3 2G: analytics/status writes that fail after bounded retries are
    # journalled and alerted (once an hour at most); they never block trading.
    base_recorder.on_noncritical_failure = lambda err: alerts.raise_(
        "db_noncritical", "Some non-critical database writes (decisions, heartbeats, snapshots) "
        f"are failing; they are journalled and trading continues. Error: {err}", "warning", 3600)
    base_recorder.on_noncritical_recovered = lambda: alerts.resolve(
        "db_noncritical", "Non-critical database writes are succeeding again.")
    recorder = NotificationService(base_recorder, telegram=telegram)
    # Stage 2: DB health gate - blocks NEW entries while the DB is down or
    # until reconciliation succeeds (incl. after every restart), alerts
    # directly via Telegram, and never touches broker orders.
    db_gate = DbHealthGate(
        base_recorder,
        alert=lambda text, severity: telegram.send(text, severity=severity),
        reconcile=make_reconciler(base_recorder, broker, journal),
    )
    if db_gate.enabled:
        recorder.external_db_alerts = True  # the gate owns DB-outage alerts
    reporter = PerformanceReporter(
        broker, cfg.logging.trade_log_path, cfg.logging.closed_trades_path, cfg.logging.report_dir,
        recorder=recorder,
    )
    strategy = SentimentStrategy(
        cfg, broker, universe, news, analyzer, risk, trade_logger, summary_logger, state,
        closed_trade_logger=closed_trade_logger, recorder=recorder, db_gate=db_gate,
    )
    strategy.telegram = telegram
    strategy.alerts = alerts
    strategy.journal = journal
    strategy.entry_blockers = []
    # Reliability v3 (2I): single-instance trading lease. Only the holder may
    # submit, replace or cancel orders (broker.order_guard), and a new holder
    # reconciles with the broker before its first order.
    strategy.lease = None
    if rel.lease_enabled:
        if not base_recorder.enabled:
            raise ValueError("INSTANCE_LEASE_ENABLED=true requires DATABASE_URL (the lease lives in Postgres).")
        lease = InstanceLease(
            PgLeaseStore(base_recorder.database_url), name=f"trader:{account_masked}",
            reconcile=make_reconciler(base_recorder, broker, journal), alerts=alerts,
            ttl_s=rel.lease_ttl_seconds, renew_every_s=rel.lease_renew_seconds,
            max_age_s=rel.lease_max_age_seconds,
        )
        broker.order_guard = lease.can_submit
        strategy.lease = lease
        strategy.entry_blockers.append(lease.entry_blocker)
        logging.getLogger("main").info("Trading lease enabled: name=%s instance=%s", lease.name, lease.holder)
    # Reliability v3 (2H): protection sweep + restore, and its entry gate.
    import threading as _threading

    strategy.order_lock = _threading.RLock()
    strategy.protection = None
    if rel.protection_sweep_enabled:
        strategy.protection = ProtectionManager(
            broker, cfg.risk, "s" if cfg.deployment.is_staging else "p", alerts,
            lock=strategy.order_lock, dry_run=cfg.risk.dry_run,
            on_protected=lambda sym: strategy.__dict__.setdefault(
                "_protected_this_cycle", set()).add(sym),
            sweep_s=rel.protection_sweep_seconds, market_tz=cfg.schedule.market_timezone,
        )
        strategy.entry_blockers.append(strategy.protection.entry_blocker)
        strategy.protection.emergency_exit_enabled = rel.exit_manager_enabled
        if strategy.lease is not None:
            # ensure_ready, not just can_submit: after a redeploy outside
            # market hours the lease would otherwise stay un-reconciled until
            # the first trading cycle (09:00 New York), and no protection
            # sweep would run in between (staging, 10 Nov: VZ lost its stop
            # overnight and was only re-protected at 09:00). Cheap when the
            # lease is already held and fresh.
            strategy.protection.active = lambda: strategy.lease.ensure_ready()[0]
    # Reliability v3 Stage 6b: exit state machine. Off by default; config
    # validation already requires the lease when it is on. D8: no
    # submission of any kind unless the lease is verified.
    strategy.exit_manager = None
    if rel.exit_manager_enabled:
        from bot.reliability.exit_manager import ExitManager, ExitStore

        _j = getattr(strategy, "journal", None)
        strategy.exit_manager = ExitManager(
            broker, alerts, "s" if cfg.deployment.is_staging else "p",
            lock=strategy.order_lock, protection=strategy.protection,
            lease_ok=lambda: strategy.lease.can_submit("exit")[0],
            journal=(lambda kind, payload: _j.append(kind, payload)) if _j is not None else None,
            on_closed=strategy._record_managed_exit,
            market_tz=cfg.schedule.market_timezone,
            # Workstream A: the fallback's one-shot cancel deadline and
            # cancelled order IDs survive a process restart (same volume as
            # the journal).
            store=ExitStore(os.path.normpath(os.path.join(rel.journal_dir or "logs", "..", "exit_state",
                                                          "exits.json"))),
        )
        if strategy.protection is not None:
            _xm_hold = strategy.exit_manager.holds_protection
            # Decision AL §6: also hold off while a direct test sell is in flight.
            strategy.protection.hold_off = (
                lambda sym, pos, orders: strategy.direct_sell_in_progress(sym, pos, orders) or _xm_hold(sym, pos, orders))
            # Review 13 Nov: one owner per recovery - while an exit is active the
            # exit manager owns the position, the protection manager stands back.
            strategy.protection.exit_owns = strategy.exit_manager.owns_recovery
    # Workstream B (Decisions AI/AK): one writer for new-version financial
    # records (resolver + lot allocation + keyed ops). Needs the database
    # recorder; without DATABASE_URL the legacy CSV-only paths remain.
    strategy.ledger = None
    if getattr(base_recorder, "enabled", False):
        from bot.trading.ledger_writer import LedgerWriter

        strategy.ledger = LedgerWriter(
            broker, strategy.recorder, "s" if cfg.deployment.is_staging else "p",
            store_path=os.path.normpath(os.path.join(rel.journal_dir or "logs", "..", "ledger_state",
                                                     "ledger.json")))
        # Decision AL §5: unresolved financial recovery blocks new entries.
        strategy.entry_blockers.append(strategy.ledger.entry_blocker)
    # Stage 6c: staging-only fault injection (refuses to load outside staging).
    from bot.reliability.fault_injection import from_env as _faults_from_env

    faults = _faults_from_env()
    if faults is not None:
        faults.wrap(broker)
        if faults.db_window is not None:
            faults.wrap_db(recorder=base_recorder,
                           lease_store=getattr(strategy.lease, "store", None) if strategy.lease else None)
        if strategy.exit_manager is not None:
            strategy.exit_manager.faults = faults
        logging.getLogger("main").warning("STAGING_FAULTS active: %s kill_at=%s", faults.counts,
                                          sorted(faults.kill_states))
    # Review 11 Nov item 5: staging-only TEST entries, operator-triggered.
    # Outside staging the variable is ignored (the runner can't be built).
    strategy.test_entries = None
    if os.environ.get("STAGING_TEST_ENTRIES_ENABLED", "").strip().lower() in ("1", "true", "yes"):
        if not cfg.deployment.is_staging:
            logging.getLogger("main").error("STAGING_TEST_ENTRIES_ENABLED ignored: not a staging deployment")
        else:
            from bot.reliability.test_entries import TestEntryRunner
            from bot.universe.static_universe import STATIC_UNIVERSE

            _j = getattr(strategy, "journal", None)
            strategy.test_entries = TestEntryRunner(
                broker, strategy, env=dict(os.environ),
                state_dir=os.path.normpath(os.path.join(rel.journal_dir or "logs", "..", "test_entries")),
                account_verified=bool(account_masked), universe=STATIC_UNIVERSE,
                protection=strategy.protection,
                lease_ok=(lambda: strategy.lease.can_submit("entry")[0]) if strategy.lease else (lambda: False),
                journal=(lambda kind, payload: _j.append(kind, payload)) if _j is not None else None,
            )
            logging.getLogger("main").warning("STAGING TEST ENTRIES enabled (request=%r)",
                                              os.environ.get("STAGING_TEST_ENTRY_REQUEST", ""))
    return broker, summary_logger, reporter, strategy, recorder


def do_check(cfg) -> int:
    """Verify the bot can connect and read data, without placing any orders.

    Safe to run any time (even with the market closed). Prints your paper
    account balance plus a sample news+sentiment read so you know the whole
    pipeline is wired correctly.
    """
    log = logging.getLogger("check")
    ok = True

    # 1) Alpaca account / trading connectivity. --check never submits orders
    # regardless of TRADING_MODE, so allow_submit is always False here; it
    # still connects to whichever account (paper vs live) TRADING_MODE points
    # at, so --check against dry_run/live verifies the LIVE account's keys.
    live_mode = cfg.trading.mode in ("dry_run", "live")
    check_api_key = cfg.trading.live_api_key if live_mode else cfg.alpaca.api_key
    check_secret_key = cfg.trading.live_secret_key if live_mode else cfg.alpaca.secret_key
    try:
        broker = AlpacaBroker(
            check_api_key, check_secret_key, mode=cfg.trading.mode, allow_submit=False,
            retry_attempts=cfg.retry.max_attempts, retry_base_delay=cfg.retry.base_delay_seconds,
        )
        masked = verify_account_identity(cfg, broker)
        log.info("[OK] Account identity (%s): %s", cfg.deployment.environment, masked)
        acct = broker.account_snapshot()
        is_open = broker.is_market_open()
        positions = broker.open_positions()
        log.info("[OK] Alpaca connected | portfolio=$%.2f cash/bp=$%.2f equity=$%.2f | "
                 "market_open=%s | open_positions=%d",
                 acct["portfolio_value"], acct["buying_power"], acct["equity"],
                 is_open, len(positions))
    except Exception as exc:  # noqa: BLE001
        log.error("[FAIL] Alpaca connection/account: %s", exc)
        if live_mode:
            log.error("       -> check ALPACA_LIVE_API_KEY / ALPACA_LIVE_SECRET_KEY "
                      f"(TRADING_MODE={cfg.trading.mode} connects to the LIVE account).")
        else:
            log.error("       -> check ALPACA_API_KEY / ALPACA_SECRET_KEY (paper keys).")
        return 1  # nothing else will work without this

    # 2) News read (a sample ticker)
    sample = "AAPL"
    try:
        news = get_news_provider(cfg)
        articles = news.fetch(sample, cfg.news.lookback_hours, cfg.news.max_articles_per_symbol)
        log.info("[OK] News (%s) | pulled %d headlines for %s",
                 cfg.news.provider, len(articles), sample)
    except Exception as exc:  # noqa: BLE001
        ok = False
        articles = []
        log.error("[FAIL] News provider '%s': %s", cfg.news.provider, exc)

    # 3) Sentiment read on those headlines
    try:
        analyzer = get_sentiment_analyzer(cfg)
        result = analyzer.analyze(sample, articles)
        log.info("[OK] Sentiment (%s) | %s score=%.1f (%s) from %d headlines",
                 cfg.sentiment.provider, sample, result.score, result.label,
                 result.article_count)
    except Exception as exc:  # noqa: BLE001
        ok = False
        log.error("[FAIL] Sentiment provider '%s': %s", cfg.sentiment.provider, exc)

    # 4) Telegram (optional - only checked if credentials are configured)
    if cfg.telegram.enabled:
        telegram = TelegramNotifier(cfg.telegram.bot_token, cfg.telegram.chat_id, label=_env_label(cfg))
        if telegram.test():
            log.info("[OK] Telegram | test message sent")
        else:
            ok = False
            log.error("[FAIL] Telegram | could not send test message — check "
                      "TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID")
    else:
        log.info("[SKIP] Telegram not configured (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID unset)")

    if ok:
        log.info("CHECK PASSED — keys connect and the read pipeline works. "
                 "No orders were placed.")
        return 0
    log.warning("CHECK FINISHED WITH WARNINGS — Alpaca is fine but a provider above failed.")
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="News sentiment paper-trading bot")
    parser.add_argument("--config", default="config.ini",
                        help="optional local config.ini path; env vars always take precedence")
    parser.add_argument("--once", action="store_true", help="run one cycle and exit")
    parser.add_argument("--force", action="store_true",
                        help="run one cycle now, IGNORING market hours (always a safe "
                             "dry-run simulation; places no orders)")
    parser.add_argument("--check", action="store_true",
                        help="verify keys connect + print paper balance, then exit")
    parser.add_argument("--eod", action="store_true",
                        help="write the daily performance report now and exit")
    parser.add_argument("--monthly-report", action="store_true",
                        help="generate the monthly research report now (calls the dashboard) and exit")
    args = parser.parse_args()

    try:
        cfg = load_config(args.config)
    except ValueError as exc:
        # Configuration errors are the #1 cause of a crash-loop on a fresh
        # deploy. Print clearly to stderr (before logging is even set up)
        # so it's the first thing visible in Railway's deploy logs.
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1

    setup_logging(cfg.logging.log_level, cfg.logging.run_log_path, cfg.logging.log_format)
    log = logging.getLogger("main")
    _maybe_start_health_server(cfg.server.port)

    if args.check:
        return do_check(cfg)

    # --force is a safe simulation: never submit orders, even if dry_run=false.
    if args.force:
        cfg.risk.dry_run = True

    config_source = f"config.ini ({cfg.config_file_used}) + env vars" if cfg.config_file_used else "environment variables only"
    log.info("Starting | universe=%s news=%s sentiment=%s | operating mode=%s | config source: %s",
             cfg.universe.provider, cfg.news.provider, cfg.sentiment.provider,
             cfg.trading.mode.upper(), config_source)
    if cfg.trading.mode == "live":
        log.warning(
            "TRADING_MODE=live: this run connects to your LIVE Alpaca account. "
            "RISK_DRY_RUN=%s (orders %s submit).",
            cfg.risk.dry_run, "will NOT" if cfg.risk.dry_run else "WILL",
        )

    try:
        broker, summary_logger, reporter, strategy, recorder = build(cfg)
    except Exception as exc:  # noqa: BLE001
        log.error("Failed to initialize the bot: %s", exc)
        # Best-effort: even init failures are worth a row if the DB happens
        # to be reachable independently (e.g. a bad news/sentiment key, not
        # a DB problem). No-ops if DATABASE_URL isn't set. Telegram is sent
        # directly here since the full NotificationService/Recorder pairing
        # failed to build.
        NotificationService(
            Recorder(),
            telegram=TelegramNotifier(cfg.telegram.bot_token, cfg.telegram.chat_id, label=_env_label(cfg))
            if cfg.telegram.enabled else TelegramNotifier("", ""),
        ).record_notification(
            type_="error", severity="critical", title="Bot failed to start",
            message=str(exc),
        )
        return 1

    # Human-readable status line, computed AFTER build() since that's what
    # actually resolves the final dry-run state (mode + RISK_DRY_RUN combined).
    if cfg.trading.mode == "live" and not cfg.risk.dry_run:
        mode_label = "LIVE — REAL ORDERS WILL BE SUBMITTED"
    elif cfg.trading.mode == "live":
        mode_label = "LIVE account, DRY RUN (RISK_DRY_RUN=true — no orders submitted)"
    elif cfg.trading.mode == "dry_run":
        mode_label = "DRY RUN against LIVE account (no orders submitted)"
    else:
        mode_label = "PAPER" if not cfg.risk.dry_run else "PAPER, DRY RUN (no orders submitted)"
    log.info("Resolved mode: %s", mode_label)

    _commit = os.environ.get("RAILWAY_GIT_COMMIT_SHA", "")
    _env = os.environ.get("RAILWAY_ENVIRONMENT_NAME", "")
    _deploy_bits = " | ".join(
        b for b in [f"commit={_commit[:7]}" if _commit else "", f"env={_env}" if _env else ""] if b
    )
    recorder.record_notification(
        type_="bot_restart", severity="info" if cfg.trading.mode != "live" else "warning",
        title="Bot started",
        message=f"universe={cfg.universe.provider} news={cfg.news.provider} "
                f"sentiment={cfg.sentiment.provider} mode={mode_label}"
                + (f" | {_deploy_bits}" if _deploy_bits else ""),
    )
    # One row per startup for the dashboard's Live Readiness page - it can
    # only see what's written to Postgres, never Railway's env vars
    # directly. Only presence booleans are recorded, never the actual key
    # values.
    recorder.record_config_status(
        trading_mode=cfg.trading.mode, live_confirmed=cfg.trading.live_confirmed,
        risk_dry_run=cfg.risk.dry_run, allow_submit=broker.allow_submit,
        has_paper_keys=bool(cfg.alpaca.api_key and cfg.alpaca.secret_key),
        has_live_keys=bool(cfg.trading.live_api_key and cfg.trading.live_secret_key),
        has_telegram=cfg.telegram.enabled,
        commit_short=_commit[:7] if _commit else None, environment=_env or None,
    )

    def _sync_account_activities():
        # Dividends / regulatory fees / non-resident withholding only exist
        # against a real Alpaca account - paper accounts don't generate
        # these, so skip the call entirely rather than log a confusing
        # empty-result line every day. A 10-day lookback window with
        # upsert-by-activity-id (see Recorder.record_account_activities)
        # means a missed day is self-healing on the next run.
        if cfg.trading.mode == "paper":
            return
        try:
            from datetime import timedelta
            after = (datetime.now(timezone.utc).date() - timedelta(days=10)).isoformat()
            rows = broker.get_account_activities(after=after)
            if rows:
                recorder.record_account_activities(rows)
                log.info("Synced %d account activities (dividends/fees/withholding).", len(rows))
        except Exception as exc:  # noqa: BLE001 - best-effort, never block the EOD report
            log.warning("Account activities sync failed: %s", exc)

    def run_eod():
        pv = broker.account_snapshot()["portfolio_value"]
        summary_logger.write_eod(pv)
        _sync_account_activities()
        text = reporter.write()
        # Roll up anything the user configured as "daily summary only" in
        # the dashboard's Notification Settings (see bot/notifications/summary.py)
        # into this same message, so muting immediate sends doesn't mean
        # those events vanish from Telegram entirely.
        queued = build_queued_summary(recorder.database_url, "daily_summary", period_label="today")
        if queued:
            text = f"{text}\n\n{queued}"
        log.info("\n%s", text)
        recorder.record_notification(
            type_="daily_summary", severity="info", title="Daily summary generated",
            message=text,
        )
        # Weekly rollup: piggybacks on the existing daily EOD job, only does
        # anything extra on Fridays. Purely additive observability - no
        # bearing on trading decisions.
        if datetime.now(timezone.utc).weekday() == 4:
            weekly_text = reporter.write_weekly()
            queued_weekly = build_queued_summary(
                recorder.database_url, "weekly_summary", period_label="this week"
            )
            if queued_weekly:
                weekly_text = f"{weekly_text}\n\n{queued_weekly}"
            log.info("\n%s", weekly_text)
            recorder.record_notification(
                type_="weekly_summary", severity="info", title="Weekly summary generated",
                message=weekly_text,
            )

    def run_monthly_report():
        # Optional integration: the actual analysis (Performance Analytics,
        # Pattern Discovery, Strategy Health, AI narrative) lives in the
        # dashboard's TypeScript codebase - see dashboard/lib/monthlyReport.ts
        # and dashboard/app/api/monthly-report/route.ts - so this doesn't
        # duplicate that logic in Python, it just triggers it and relays the
        # result to Telegram via the existing notification pipeline. If
        # DASHBOARD_INTERNAL_URL / DASHBOARD_INTERNAL_API_KEY aren't set,
        # this quietly no-ops - the dashboard's own "Generate Report Now"
        # button still works standalone without the bot ever calling it.
        if not cfg.dashboard.internal_url or not cfg.dashboard.internal_api_key:
            log.info(
                "Monthly research report skipped: DASHBOARD_INTERNAL_URL / "
                "DASHBOARD_INTERNAL_API_KEY not configured."
            )
            return
        try:
            import requests

            resp = requests.post(
                f"{cfg.dashboard.internal_url.rstrip('/')}/api/monthly-report",
                json={"model": "haiku"},  # Haiku for scheduled runs, per the cost/latency default
                headers={"x-internal-api-key": cfg.dashboard.internal_api_key},
                timeout=120,  # report generation calls the Anthropic API server-side; give it room
            )
            if resp.status_code != 200:
                log.warning(
                    "Monthly research report request failed: HTTP %d %s",
                    resp.status_code, resp.text[:300],
                )
                return
            payload = resp.json()
            summary = payload.get("telegramSummary") or "Monthly research report generated - see the dashboard for details."
            recorder.record_notification(
                type_="monthly_research_report", severity="info",
                title="Monthly Research Report", message=summary,
            )
            log.info("Monthly research report generated and recorded.")
        except Exception as exc:  # noqa: BLE001 - best-effort, must never crash the scheduler
            log.warning("Monthly research report failed: %s", exc)

    def run_prune_old_decisions():
        # Keeps the decisions table's steady-state size bounded (see
        # bot/persistence/db.py's Recorder.prune_old_decisions for the full
        # rationale - retention window, the shadow-decision exclusion, and
        # why trades/closed_trades/notifications are never touched here).
        # Best-effort like the account-activities sync above: a failure just
        # logs a warning and the next day's run picks up where this one left
        # off, never anything that should interrupt trading.
        try:
            removed = strategy.journal.cleanup()
            if removed:
                log.info("Journal cleanup: removed %d fully-replayed segment(s).", removed)
        except Exception as exc:  # noqa: BLE001 - housekeeping only
            log.warning("Journal cleanup failed: %s", exc)
        deleted = recorder.prune_old_decisions(
            retention_days=cfg.retention.decisions_days,
            batch_size=cfg.retention.prune_batch_size,
        )
        if deleted is None:
            log.warning("decisions-table prune did not complete (see prior warning for cause).")
        elif deleted:
            log.info(
                "Pruned %d decisions row(s) older than %d days.",
                deleted, cfg.retention.decisions_days,
            )
        else:
            log.info("decisions-table prune: nothing older than %d days to delete.",
                      cfg.retention.decisions_days)

    if args.monthly_report:
        run_monthly_report()
        return 0
    if args.eod:
        run_eod()
        return 0
    if args.force:
        strategy.run_cycle(force=True, scheduler_status="one_shot")
        return 0
    if args.once:
        strategy.run_cycle(scheduler_status="one_shot")
        return 0

    # Stage 2: alert if scheduled cycles stop running during market hours.
    watchdog_telegram = getattr(strategy, "telegram", None)
    watchdog = CycleWatchdog(
        alert=(lambda text, severity: watchdog_telegram.send(text, severity=severity))
        if watchdog_telegram is not None else (lambda text, severity: None),
        timezone=cfg.schedule.market_timezone,
    )
    watchdog.start()
    # Reliability v3 (2I): renew the trading lease every 20 s in the
    # background; release it on a clean shutdown so a new deployment can
    # take over at once instead of waiting for it to expire.
    if getattr(strategy, "lease", None) is not None:
        import atexit

        strategy.lease.try_acquire()
        strategy.lease.start()
        atexit.register(strategy.lease.release)
    # Reliability v3 (2E): outside monitor, pinged only after a genuinely
    # successful cycle. Disabled until EXTERNAL_HEARTBEAT_URL is set.
    heartbeat = ExternalHeartbeat(cfg.reliability.heartbeat_url)
    if getattr(strategy, "protection", None) is not None:
        strategy.protection.heartbeat = heartbeat
        strategy.protection.start()
    if getattr(strategy, "exit_manager", None) is not None:
        strategy.exit_manager.start()
    order_lock = getattr(strategy, "order_lock", None)

    def run_cycle_safely():
        # Guards against a bug in a single cycle taking the scheduler job
        # down silently (APScheduler swallows exceptions from jobs on its
        # own). Per-symbol errors are already isolated inside run_cycle();
        # this is the outer net for anything else (e.g. summary logging).
        watchdog.mark()
        try:
            if order_lock is not None:
                with order_lock:   # the protection sweep never runs mid-cycle
                    strategy.run_cycle(scheduler_status="scheduled")
            else:
                strategy.run_cycle(scheduler_status="scheduled")
        except Exception as exc:  # noqa: BLE001
            log.exception("Critical error in scheduled cycle: %s", exc)
            recorder.notify_critical_error("scheduled cycle", str(exc))
            heartbeat.fail(f"cycle raised: {exc}")
            return
        report_cycle_outcome(heartbeat, getattr(strategy, "last_cycle_outcome", None))
        runner = getattr(strategy, "test_entries", None)
        if runner is not None and getattr(strategy, "last_cycle_outcome", None) == "ok":
            try:
                with (order_lock if order_lock is not None else _nullcontext()):
                    log.info("TEST entries: %s", runner.tick())
            except Exception as exc:  # noqa: BLE001
                log.exception("TEST entry runner failed: %s", exc)

    def on_scheduler_crash(reason: str) -> None:
        recorder.notify_scheduler_failure(reason)

    try:
        start_scheduler(
            cfg, run_cycle_safely,
            eod_fn=run_eod, shutdown_event=_shutdown, on_crash=on_scheduler_crash,
            monthly_report_fn=run_monthly_report,
            prune_fn=run_prune_old_decisions,
        )
    except Exception as exc:  # noqa: BLE001 - truly unhandled; last-resort alert before exit
        log.exception("Bot process is exiting due to an unhandled error: %s", exc)
        recorder.notify_bot_stopped_unexpectedly(str(exc))
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
