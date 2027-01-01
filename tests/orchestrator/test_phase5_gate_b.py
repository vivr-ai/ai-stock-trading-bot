"""Phase 5: the Gate B runner end to end on a throwaway local PostgreSQL (REQUIRE_PG=1 in CI).
Local evidence only; the real run happens against staging in a temporary Railway service."""
import json

import psycopg2
import pytest

from orchestrator import gate_b as GB
from tests.pg_fixture import pg_url  # noqa: F401
from tests.test_ledger_b_pg import db, new_schema


def _lines(capsys):
    return [json.loads(l[7:]) for l in capsys.readouterr().out.splitlines() if l.startswith("GATE_B ")]


@pytest.fixture
def fresh_db(pg_url, monkeypatch):
    url = db(pg_url, "gateb_test")
    c = psycopg2.connect(url)
    c.autocommit = True
    with c.cursor() as cur:
        cur.execute(new_schema())
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname='orchestrator_ro'")
        if cur.fetchone():
            cur.execute("DROP OWNED BY orchestrator_ro")
            cur.execute("DROP ROLE orchestrator_ro")
    c.close()
    monkeypatch.setenv("ADMIN_DATABASE_URL", url)
    monkeypatch.setenv("ORCH_RO_PASSWORD", "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8")
    yield url
    c = psycopg2.connect(url)
    c.autocommit = True
    with c.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname='orchestrator_ro'")
        if cur.fetchone():
            cur.execute("DROP OWNED BY orchestrator_ro")
            cur.execute("DROP ROLE orchestrator_ro")
    c.close()


def test_pre_provision_post_end_to_end(fresh_db, monkeypatch, capsys):
    assert GB.main(["pre"], require_private_host=False) == 0
    pre = _lines(capsys)
    assert pre[-1]["ok"] and pre[-1]["stop_conditions"] == []
    assert any(l.get("check") == "V0" and l["rows"] == [{"orchestrator_ro_present": False}] for l in pre)
    assert GB.main(["provision"], require_private_host=False) == 0
    prov = _lines(capsys)
    assert prov[-1]["ok"] and "A1b2C3" not in json.dumps(prov)              # password never printed
    monkeypatch.setenv("ORCH_RO_URL", fresh_db.replace("postgresql://postgres@", "postgresql://orchestrator_ro@"))
    assert GB.main(["post"], require_private_host=False) == 0
    post = _lines(capsys)[-1]
    assert post["ok"] and post["expectation_failures"] == []
    assert post["effective_probes"] == {k: "ok" for k in ("select_granted_table", "update_bot_control",
                                                          "insert_decisions", "create_table_public")}
    assert post["login_test"]["default_read_only"] == "on" and post["login_test"]["write_attempt"] != "allowed"
    assert GB.main(["provision"], require_private_host=False) == 1              # idempotent: refuses a second time
    assert "role already exists (V0)" in _lines(capsys)[-1]["refused"]


def test_identity_requires_a_railway_private_host(fresh_db, capsys):
    assert GB.main(["pre"]) == 1                                                # localhost is not *.railway.internal
    assert "identity not established" in _lines(capsys)[-1]["error"]


def test_provision_refuses_a_weak_password(fresh_db, monkeypatch, capsys):
    monkeypatch.setenv("ORCH_RO_PASSWORD", "short")
    assert GB.main(["provision"], require_private_host=False) == 1
    assert "ORCH_RO_PASSWORD" in _lines(capsys)[-1]["refused"]


def test_stop_conditions_catch_rls_and_missing_tables():
    r = {"V0": [{"orchestrator_ro_present": False}], "V13": [{"relname": t} for t in GB.TABLES[:-1]],
         "V4": [{"relname": "trades", "rls_enabled": True}], "V8": [], "V14": [{"max_connections": 100,
                                                                                 "connections_now": 99}]}
    s = GB.stop_conditions(r)
    assert any("missing tables" in x for x in s) and any("RLS" in x for x in s) and any("V14" in x for x in s)
