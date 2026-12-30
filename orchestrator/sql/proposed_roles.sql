-- =====================================================================================
-- PROPOSED ONLY (Phase 3B1). NOT EXECUTED. Requires separate written approval.
-- Run by the operator, on the STAGING database only, as the database owner.
-- Run orchestrator/sql/verify_orchestrator_ro.sql (read-only) before and after.
--
-- What is a real security boundary here:
--   PLATFORM (PostgreSQL privileges): GRANT/REVOKE, role attributes, memberships.
-- What is NOT a boundary (defence in depth only):
--   SESSION: default_transaction_read_only and timeouts. Any session can change these
--            with SET; they only stop accidents.
--   APPLICATION: the SELECT/WITH-only guard in orchestrator/db_ro.py.
--
-- The password is NOT set in this file. Set it afterwards with \password orchestrator_ro
-- in psql. Never paste it into Claude or ChatGPT.
-- =====================================================================================
BEGIN;

-- 1. Role: login only, no elevated attributes, expiring, limited connections.
CREATE ROLE orchestrator_ro
    LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT
    CONNECTION LIMIT 3
    VALID UNTIL '2027-03-31 00:00:00+00';          -- reviewer to confirm the expiry

-- 2. Session defaults (NOT a security boundary).
ALTER ROLE orchestrator_ro SET default_transaction_read_only = on;
ALTER ROLE orchestrator_ro SET statement_timeout = '15s';
ALTER ROLE orchestrator_ro SET lock_timeout = '2s';
ALTER ROLE orchestrator_ro SET idle_in_transaction_session_timeout = '30s';
ALTER ROLE orchestrator_ro SET search_path = pg_catalog, public;   -- no role-named schema first

-- 3. Database and schema access: connect and look up names only.
DO $$ BEGIN
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO orchestrator_ro', current_database());
END $$;
GRANT USAGE ON SCHEMA public TO orchestrator_ro;
REVOKE CREATE ON SCHEMA public FROM orchestrator_ro;  -- no-op unless granted directly; see note A

-- 4. SELECT on exactly the tables orchestrator/db_ro.py reads. Nothing else.
GRANT SELECT ON TABLE
    public.account_activities,
    public.bot_control,
    public.bot_lease,
    public.bot_lease_events,
    public.closed_trades,
    public.decisions,
    public.journal_events,
    public.ledger_outstanding,
    public.lot_exit_allocations,
    public.portfolio_snapshots,
    public.trades
TO orchestrator_ro;
-- Deliberately NOT granted: INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER, MAINTAIN;
-- any sequence privilege; any function EXECUTE beyond PUBLIC's default; any role membership
-- (in particular pg_read_all_data, pg_write_all_data, pg_read_server_files,
-- pg_write_server_files, pg_execute_server_program, pg_signal_backend, pg_monitor).
-- information_schema and pg_indexes are readable by default and show only objects the
-- role has some privilege on.

COMMIT;

-- -------------------------------------------------------------------------------------
-- DECISIONS FOR THE REVIEWER (Gate A review, 31 Dec 2026). None is applied by this
-- script. Each is DB-wide and affects every role, so each needs separate operator approval.
--
-- This script makes NO database-wide change. Its only REVOKE is
-- "REVOKE CREATE ON SCHEMA public FROM orchestrator_ro", which applies to this role only.
-- It removes a direct grant if one exists, and cannot remove a privilege the role
-- receives through PUBLIC.
--
--  A. PUBLIC CREATE on schema public.
--     * Fact: the PG15 default (no CREATE for PUBLIC) applies only to new clusters and
--       newly created databases. Upgraded or restored databases KEEP the old grant,
--       whatever the server version. Read the live ACL first (verify script V11).
--     * Not needed for the orchestrator's own safety: with or without it, orchestrator_ro
--       cannot modify bot data (tested). The only risk it adds is that a stolen
--       orchestrator_ro password could create objects in public (CVE-2018-1058 class).
--     * A privilege granted through PUBLIC cannot be revoked for one role.
--     * The bot's scripts/apply_schema.py runs CREATE TABLE/INDEX IF NOT EXISTS, so the
--       role that runs schema changes needs CREATE itself (owner, superuser or a direct
--       grant). It must not rely on PUBLIC.
--     * Recommended: if V11 shows no PUBLIC CREATE, do nothing. If it does, revoke from
--       PUBLIC only after V12/V13 show that the bot's DB user owns the schema or is a
--       superuser, and that no other role depends on PUBLIC CREATE. Run it as a separate,
--       approved, reversible step:
--           REVOKE CREATE ON SCHEMA public FROM PUBLIC;   -- undo: GRANT CREATE ON SCHEMA public TO PUBLIC;
--  B. PUBLIC TEMPORARY. A temporary table cannot touch bot data. Revoking is DB-wide.
--     Recommended: ACCEPT. No change.
--  C. PUBLIC EXECUTE and SECURITY DEFINER functions. This is a write channel only through
--     a SECURITY DEFINER function owned by a privileged role. The repo schema has none;
--     extensions might (V8, V10). Recommended: if V8 is empty, accept. Otherwise revoke
--     EXECUTE on those functions from PUBLIC case by case, as a separate approval.
--  D. Row-level security. If any of the 11 tables has RLS enabled with no policy for this
--     role, SELECT returns zero rows silently. Verification would then be
--     INCONCLUSIVE/FAIL, never a false PASS. The repo schema has none. Recommended: V4
--     must show rls_enabled = false on all 11. Otherwise stop and redesign; do NOT add
--     BYPASSRLS.
-- -------------------------------------------------------------------------------------
