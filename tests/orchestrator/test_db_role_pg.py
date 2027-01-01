"""Phase 3B1 Task 7: the proposed orchestrator_ro role, proven on a THROWAWAY LOCAL Postgres
cluster (tests/pg_fixture.py: private temp cluster, random port). No staging or production
database is touched. Applies the bot's real db/schema.sql, then the proposed role script,
then connects AS orchestrator_ro and checks what it can and cannot do."""
import re
from datetime import datetime, timezone

import psycopg2
import pytest

from orchestrator import db_ro
from tests.pg_fixture import pg_url  # noqa: F401 - fixture
from tests.test_ledger_b_pg import ROOT, db, new_schema

ROLE_SQL = open(f"{ROOT}/orchestrator/sql/proposed_roles.sql").read()
VERIFY_SQL = open(f"{ROOT}/orchestrator/sql/verify_orchestrator_ro.sql").read()


def granted_tables():
    block = re.search(r"GRANT SELECT ON TABLE(.*?)TO orchestrator_ro", ROLE_SQL, re.S).group(1)
    return sorted(t.strip().removeprefix("public.") for t in block.replace("\n", " ").split(",") if t.strip())


def reader_tables():
    names = set()
    for k, q in vars(db_ro).items():
        if k.startswith("Q_"):
            names |= set(re.findall(r"\b(?:FROM|JOIN)\s+([a-z_]+)\b", q))
    return sorted(names - {"information_schema", "pg_indexes"})


def test_grant_list_matches_exactly_the_tables_the_reader_queries():
    assert granted_tables() == reader_tables()


def _code(sql):
    """SQL without comment lines and without string literals (privilege names appear in literals)."""
    body = "\n".join(l for l in sql.splitlines() if not l.strip().startswith("--"))
    return re.sub(r"'[^']*'", "''", body)


def statements(sql):
    """(label, statement) pairs; label from the preceding '-- Vn.' comment."""
    out, label, buf = [], None, []
    for line in sql.splitlines():
        m = re.match(r"\s*-- (V\d+)\.", line)
        if m:
            label = m.group(1)
        if line.strip().startswith("--") or not line.strip():
            continue
        buf.append(line)
        if line.rstrip().endswith(";"):
            out.append((label, "\n".join(buf).rstrip().rstrip(";")))
            buf = []
    return out


def test_scripts_contain_no_write_statements_outside_comments():
    for sql in (VERIFY_SQL,):
        body = _code(sql)
        assert not re.search(r"\b(INSERT|UPDATE|DELETE|TRUNCATE|CREATE|ALTER|DROP|GRANT|REVOKE)\b", body, re.I)
        assert "BEGIN TRANSACTION READ ONLY" in body and "ROLLBACK" in body
    body = _code(ROLE_SQL)
    assert not re.search(r"\bGRANT\s+(INSERT|UPDATE|DELETE|TRUNCATE|ALL|REFERENCES|TRIGGER)\b", body, re.I)
    assert not re.search(r"\bPASSWORD\b", body, re.I)                  # never a password in the file
    assert not re.search(r"\bGRANT\s+pg_", body, re.I)                 # no role membership


@pytest.fixture
def role_db(pg_url):
    url = db(pg_url, "orchro_test")
    admin = psycopg2.connect(url)
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(new_schema())
        cur.execute("DROP OWNED BY orchestrator_ro" if _role_exists(cur) else "SELECT 1")
        cur.execute("DROP ROLE IF EXISTS orchestrator_ro")
        cur.execute(ROLE_SQL.replace("BEGIN;", "").replace("COMMIT;", ""))
    role_url = url.replace("postgresql://postgres@", "postgresql://orchestrator_ro@")
    yield admin, role_url
    with admin.cursor() as cur:
        cur.execute("ROLLBACK")                                   # in case a test left a transaction open
        cur.execute("DROP OWNED BY orchestrator_ro")
    admin.close()
    c = psycopg2.connect(url.rsplit("/", 1)[0] + "/postgres")
    c.autocommit = True
    with c.cursor() as cur:
        cur.execute("DROP DATABASE IF EXISTS orchro_test")
        cur.execute("DROP ROLE IF EXISTS orchestrator_ro")
    c.close()


def _role_exists(cur):
    cur.execute("SELECT 1 FROM pg_roles WHERE rolname='orchestrator_ro'")
    return cur.fetchone() is not None


def _params(q):
    now = datetime(2027, 1, 4, 15, 0, tzinfo=timezone.utc)
    return {n: ("t13" if n == "rid" else now) for n in re.findall(r"%\((\w+)\)s", q)}


def test_role_can_run_every_reader_query(role_db):
    _, url = role_db
    c = psycopg2.connect(url)
    c.set_session(readonly=True)
    with c.cursor() as cur:
        for k, q in vars(db_ro).items():
            if k.startswith("Q_"):
                cur.execute(q, _params(q))
                cur.fetchall()
    c.close()


@pytest.mark.parametrize("stmt", [
    "UPDATE public.bot_control SET is_paused = is_paused WHERE false",
    "DELETE FROM public.trades WHERE false",
    "INSERT INTO public.journal_events SELECT * FROM public.journal_events WHERE false",
    "TRUNCATE public.decisions",
    "CREATE TABLE public.evil (x int)",
    "CREATE TEMP TABLE probe (x int)",
])
def test_writes_are_refused_by_privileges_even_with_read_only_session_switched_off(role_db, stmt):
    _, url = role_db
    c = psycopg2.connect(url)
    try:
        with c.cursor() as cur:
            cur.execute("SET transaction_read_only = off")              # bypass the session default
            if stmt.startswith("CREATE TEMP"):
                cur.execute(stmt)                                       # PUBLIC TEMPORARY (note B): allowed,
                cur.execute("SELECT count(*) FROM pg_class WHERE relpersistence='t'")   # touches no bot data
                return
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                cur.execute(stmt)
    finally:
        c.rollback()
        c.close()


def test_verification_script_reports_the_expected_privileges(role_db):
    admin, _ = role_db
    with admin.cursor() as cur:
        cur.execute("SELECT current_setting('server_version_num')::int")
        version = cur.fetchone()[0]
        results = {}
        for label, stmt in statements(VERIFY_SQL):
            cur.execute(stmt)
            if label and stmt.lstrip().upper().startswith("SELECT"):
                results[label] = cur.fetchall()
        cur.execute("ROLLBACK")
    (login, canlogin, sup, cdb, crole, repl, bypass, inherit, connlimit, valid, config) = results["V2"][0]
    assert canlogin and not (sup or cdb or crole or repl or bypass or inherit) and connlimit == 3 and valid
    assert "default_transaction_read_only=on" in config
    assert results["V3"] == []                                          # no memberships
    v4 = {row[0]: row[1:] for row in results["V4"]}
    assert sorted(t for t, r in v4.items() if r[0]) == granted_tables()  # SELECT on exactly the 11
    assert not any(any(r[1:7]) for r in v4.values())                    # no write privilege anywhere
    assert not any(r[7] for t, r in v4.items() if t in granted_tables())  # no RLS on the 11
    assert results["V5"] == [(0,)]
    usage, create, connect, dbcreate, temp = results["V6"][0]
    assert usage and connect and not dbcreate
    if version >= 150000:
        assert not create
    assert results["V7"] == [] and results["V8"] == []


def test_verification_script_runs_to_the_end_before_the_role_exists(pg_url):
    """Phase 4: the Gate B run happens BEFORE orchestrator_ro is created. Every check must run
    (no aborted transaction), role-dependent values must be NULL/empty, and the role-independent
    checks (V1, V9-V14, RLS in V4) must still return their data."""
    url = db(pg_url, "orchro_prerole")
    admin = psycopg2.connect(url)
    admin.autocommit = True
    try:
        with admin.cursor() as cur:
            cur.execute(new_schema())
            cur.execute("SELECT count(*) FROM pg_roles WHERE rolname = 'orchestrator_ro'")
            if cur.fetchone()[0]:                       # the cluster is shared: make the role absent here
                cur.execute("DROP OWNED BY orchestrator_ro")
                cur.execute("DROP ROLE orchestrator_ro")
            results = {}
            for label, stmt in statements(VERIFY_SQL):
                cur.execute(stmt)                       # raises on the old script (role absent)
                if label and stmt.lstrip().upper().startswith("SELECT"):
                    results.setdefault(label, []).append(cur.fetchall())
            cur.execute("ROLLBACK")
    finally:
        admin.close()
    r = {k: v[0] for k, v in results.items()}
    assert r["V0"] == [(False,)] and r["V2"] == [] and r["V3"] == []
    v4 = {row[0]: row[1:] for row in r["V4"]}
    assert set(granted_tables()) <= set(v4)                                 # tables listed, with RLS
    assert all(all(x is None for x in row[:7]) for row in v4.values())       # privileges not evaluated
    assert r["V5"] == [(0,)] and r["V6"] == [(None,) * 5] and r["V7"] == []
    assert r["V1"] and r["V11"] and len(r["V13"]) == 11 and r["V14"]
    assert results["V12"][0] and results["V12"][1]                          # both V12 queries ran
