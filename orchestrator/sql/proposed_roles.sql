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
-- DECISIONS FOR THE REVIEWER (not applied; each is DB-wide and affects every role):
--  A. PostgreSQL < 15: PUBLIC has CREATE on schema public, so this role could create its
--     own objects there. That does not modify bot data, but it allows search_path tricks
--     against other roles. Option: REVOKE CREATE ON SCHEMA public FROM PUBLIC. Check first
--     that the bot's own role owns the schema or holds CREATE directly. From PG15, PUBLIC
--     no longer has this privilege.
--  B. PUBLIC holds TEMPORARY on every database. A temporary table cannot touch bot data.
--     Revoking it is DB-wide (REVOKE TEMPORARY ON DATABASE <db> FROM PUBLIC) and could
--     affect the bot. Recommendation: accept, and record it.
--  C. PUBLIC holds EXECUTE on functions. This is a write side channel only if a SECURITY
--     DEFINER function owned by a privileged role can write. The verification script lists
--     any such function. If any exists: REVOKE EXECUTE ON FUNCTION … FROM PUBLIC, or grant
--     it by exception.
--  D. Row-level security: if any listed table has RLS enabled with no policy for this role,
--     SELECT silently returns zero rows. The verifier would then see "missing" rows and
--     yield INCONCLUSIVE or FAIL, never PASS. The verification script checks relrowsecurity.
-- -------------------------------------------------------------------------------------
