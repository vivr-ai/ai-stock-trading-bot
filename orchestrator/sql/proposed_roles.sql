-- PROPOSED ONLY (Phase 2). NOT APPLIED. Requires separate approval; the operator
-- runs it on the STAGING database only. The orchestrator keeps its run state on its
-- own volume, so no orchestrator tables and no write role are needed.
--
-- Password: set by the operator at creation with \password orchestrator_ro
-- (never pasted into Claude or ChatGPT).

CREATE ROLE orchestrator_ro LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION
  CONNECTION LIMIT 3;
ALTER ROLE orchestrator_ro SET default_transaction_read_only = on;
ALTER ROLE orchestrator_ro SET statement_timeout = '15s';
ALTER ROLE orchestrator_ro SET idle_in_transaction_session_timeout = '30s';

REVOKE ALL ON SCHEMA public FROM orchestrator_ro;
GRANT USAGE ON SCHEMA public TO orchestrator_ro;
-- Only the tables the verifier reads (see orchestrator/db_ro.py):
GRANT SELECT ON bot_control, bot_lease, bot_lease_events, journal_events, trades, closed_trades,
  lot_exit_allocations, ledger_outstanding, decisions, portfolio_snapshots, account_activities
  TO orchestrator_ro;
-- information_schema / pg_indexes are readable by default (schema check only).
-- Table names to be confirmed against the live staging schema in Phase 3 before applying.
