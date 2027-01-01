-- =====================================================================================
-- READ-ONLY privilege verification for orchestrator_ro (Phase 3B1). NOT EXECUTED.
-- Every statement is a SELECT. Safe to run as the operator in a READ ONLY transaction.
-- Run once BEFORE creating the role (expect "role absent") and once AFTER.
-- Before the role exists, V2/V3 return no rows and the role-dependent columns of V4-V8 are NULL
-- (or no rows): has_*_privilege() raises an error for an absent role, which would abort the
-- transaction, so those calls are only made when the role exists (Phase 4 fix; meanings unchanged).
-- =====================================================================================
BEGIN TRANSACTION READ ONLY;

-- V0. Does the role exist yet? (false before provisioning, true after)
SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'orchestrator_ro') AS orchestrator_ro_present;

-- V1. Server version (PG15+ changes PUBLIC's CREATE on schema public).
SELECT current_setting('server_version') AS server_version,
       current_setting('server_version_num')::int AS server_version_num;

-- V2. Role attributes. Expect: login t, all elevated attributes f, connlimit 3, valid_until set.
SELECT rolname, rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, rolreplication,
       rolbypassrls, rolinherit, rolconnlimit, rolvaliduntil, rolconfig
FROM pg_roles WHERE rolname = 'orchestrator_ro';

-- V3. Role memberships. Expect: no rows.
SELECT r.rolname AS member_of
FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.roleid
JOIN pg_roles u ON u.oid = m.member
WHERE u.rolname = 'orchestrator_ro';

-- V4. Table privileges on every table in public. Expect: SELECT true only on the 11 tables;
--     every write privilege false everywhere.
SELECT c.relname,
       CASE WHEN r.present THEN has_table_privilege('orchestrator_ro', c.oid, 'SELECT')     END AS sel,
       CASE WHEN r.present THEN has_table_privilege('orchestrator_ro', c.oid, 'INSERT')     END AS ins,
       CASE WHEN r.present THEN has_table_privilege('orchestrator_ro', c.oid, 'UPDATE')     END AS upd,
       CASE WHEN r.present THEN has_table_privilege('orchestrator_ro', c.oid, 'DELETE')     END AS del,
       CASE WHEN r.present THEN has_table_privilege('orchestrator_ro', c.oid, 'TRUNCATE')   END AS trn,
       CASE WHEN r.present THEN has_table_privilege('orchestrator_ro', c.oid, 'REFERENCES') END AS ref,
       CASE WHEN r.present THEN has_table_privilege('orchestrator_ro', c.oid, 'TRIGGER')    END AS trg,
       c.relrowsecurity AS rls_enabled
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace CROSS JOIN (SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'orchestrator_ro') AS present) r
WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
ORDER BY c.relname;

-- V5. Any write privilege anywhere (summary). Expect: 0.
SELECT count(*) AS tables_with_any_write_privilege
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace CROSS JOIN (SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'orchestrator_ro') AS present) r
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
  AND CASE WHEN r.present THEN (has_table_privilege('orchestrator_ro', c.oid, 'INSERT')
    OR has_table_privilege('orchestrator_ro', c.oid, 'UPDATE')
    OR has_table_privilege('orchestrator_ro', c.oid, 'DELETE')
    OR has_table_privilege('orchestrator_ro', c.oid, 'TRUNCATE')) ELSE false END;

-- V6. Schema and database privileges. Expect: usage t, create f, connect t; temp reported (see note B).
SELECT CASE WHEN r.present THEN has_schema_privilege('orchestrator_ro', 'public', 'USAGE')  END AS public_usage,
       CASE WHEN r.present THEN has_schema_privilege('orchestrator_ro', 'public', 'CREATE') END AS public_create,
       CASE WHEN r.present THEN has_database_privilege('orchestrator_ro', current_database(), 'CONNECT')   END AS db_connect,
       CASE WHEN r.present THEN has_database_privilege('orchestrator_ro', current_database(), 'CREATE')    END AS db_create,
       CASE WHEN r.present THEN has_database_privilege('orchestrator_ro', current_database(), 'TEMPORARY') END AS db_temp
FROM (SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'orchestrator_ro') AS present) r;

-- V7. Sequence privileges. Expect: no rows with any true.
SELECT c.relname,
       has_sequence_privilege('orchestrator_ro', c.oid, 'USAGE')  AS usage,
       has_sequence_privilege('orchestrator_ro', c.oid, 'UPDATE') AS upd
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace CROSS JOIN (SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'orchestrator_ro') AS present) r
WHERE c.relkind = 'S' AND n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND CASE WHEN r.present THEN (has_sequence_privilege('orchestrator_ro', c.oid, 'USAGE')
    OR has_sequence_privilege('orchestrator_ro', c.oid, 'UPDATE')) ELSE false END;

-- V8. Possible write side channels: SECURITY DEFINER functions outside the system schemas
--     that this role may execute. Expect: no rows (otherwise see note C).
--     Before the role exists it lists every such function with executable_by_role NULL (review them all).
SELECT n.nspname, p.proname, pg_get_userbyid(p.proowner) AS owner, p.provolatile,
       CASE WHEN r.present THEN has_function_privilege('orchestrator_ro', p.oid, 'EXECUTE') END
         AS executable_by_role
FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace CROSS JOIN (SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'orchestrator_ro') AS present) r
WHERE p.prosecdef AND n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND CASE WHEN r.present THEN has_function_privilege('orchestrator_ro', p.oid, 'EXECUTE') ELSE true END;

-- V9. Default privileges that could grant future objects to PUBLIC or this role. Review any rows.
SELECT pg_get_userbyid(d.defaclrole) AS for_role, n.nspname, d.defaclobjtype, d.defaclacl
FROM pg_default_acl d LEFT JOIN pg_namespace n ON n.oid = d.defaclnamespace;

-- V10. Installed extensions (some add PUBLIC-executable functions). Review.
SELECT extname, extversion FROM pg_extension ORDER BY extname;

-- V11. Public schema owner and ACL (decision A). A grant like "=UC/..." means PUBLIC has CREATE.
--      The PG15 default does not apply to upgraded or restored databases, so read it, do not assume.
SELECT n.nspname, pg_get_userbyid(n.nspowner) AS owner, n.nspacl,
       has_schema_privilege('public', n.oid, 'CREATE') AS public_role_can_create
FROM pg_namespace n WHERE n.nspname = 'public';

-- V12. Database owner and every login role, with attributes (who runs the bot and schema changes?).
SELECT pg_get_userbyid(d.datdba) AS database_owner FROM pg_database d WHERE d.datname = current_database();
SELECT rolname, rolsuper, rolcreaterole, rolcreatedb, rolcanlogin FROM pg_roles
WHERE rolname NOT LIKE 'pg\_%' ORDER BY rolname;

-- V13. Owners of the 11 tables the orchestrator reads. They also show they exist with these exact names.
SELECT c.relname, pg_get_userbyid(c.relowner) AS owner
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relname IN ('account_activities', 'bot_control', 'bot_lease', 'bot_lease_events',
  'closed_trades', 'decisions', 'journal_events', 'ledger_outstanding', 'lot_exit_allocations',
  'portfolio_snapshots', 'trades')
ORDER BY c.relname;

-- V14. Connection headroom for CONNECTION LIMIT 3.
SELECT current_setting('max_connections')::int AS max_connections,
       (SELECT count(*) FROM pg_stat_activity) AS connections_now;

ROLLBACK;

-- -------------------------------------------------------------------------------------
-- OPTIONAL WRITE PROBE: proves refusal at the privilege level. Needs separate approval.
-- Run AS orchestrator_ro. The probe must fail with "permission denied", and it is rolled
-- back regardless. Do not run it if any of V4-V8 shows an unexpected privilege.
--
--   BEGIN;
--   SET LOCAL transaction_read_only = off;         -- bypass the session default on purpose
--   UPDATE public.bot_control SET paused = paused WHERE false;   -- expect: permission denied
--   ROLLBACK;
-- -------------------------------------------------------------------------------------
