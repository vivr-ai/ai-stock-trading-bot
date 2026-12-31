"""Stage 1b (F7, plan rev. 4 §7.1): per-connection DB deadline. Local and deterministic only:
a silent TCP listener, a local stalling TCP proxy, and the throwaway local Postgres cluster
(tests/pg_fixture.py; with REQUIRE_PG=1 these tests FAIL rather than skip if Postgres is absent).
No staging or production database is touched."""
import re
import socket
import threading
import time
from datetime import datetime, timezone

import psycopg2
import psycopg2.extensions as ext
import pytest

from orchestrator import db_ro
from orchestrator.db_ro import DbDeadline, DbReadError, StagingDbReader
from tests.pg_fixture import pg_url  # noqa: F401 - fixture


# ---- local network helpers --------------------------------------------------------------------
class SilentListener:
    """Accepts TCP connections and never sends a byte."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.conns = []
        self._stop = False
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        self.sock.settimeout(0.2)
        while not self._stop:
            try:
                c, _ = self.sock.accept()
                self.conns.append(c)
            except OSError:
                pass

    def close(self):
        self._stop = True
        for c in self.conns:
            c.close()
        self.sock.close()


class StallProxy:
    """Forwards to Postgres. mode='stall_response': once the client sends a simple Query ('Q')
    message, forwards only the first 5 bytes of the server's reply, then stops forwarding.
    mode='delay_start': delays every server->client chunk before the query by `delay` seconds."""

    def __init__(self, target_port, mode, delay=0.0):
        self.target_port, self.mode, self.delay = target_port, mode, delay
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.queried = threading.Event()
        self._socks = [self.sock]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            s = socket.create_connection(("127.0.0.1", self.target_port))
            self._socks += [c, s]
            threading.Thread(target=self._pipe, args=(c, s, True), daemon=True).start()
            threading.Thread(target=self._pipe, args=(s, c, False), daemon=True).start()

    def _pipe(self, src, dst, client_to_server):
        forwarded_after_query = 0
        while True:
            try:
                data = src.recv(65536)
            except OSError:
                return
            if not data:
                return
            if client_to_server:
                if data[:1] == b"Q":
                    self.queried.set()
            else:
                if self.mode == "stall_response" and self.queried.is_set():
                    if forwarded_after_query >= 5:
                        continue                                  # swallow: the client never gets the rest
                    data = data[:5 - forwarded_after_query]
                    forwarded_after_query += len(data)
                elif self.mode == "delay_start" and not self.queried.is_set():
                    time.sleep(self.delay)
            try:
                dst.sendall(data)
            except OSError:
                return

    def close(self):
        for s in self._socks:
            try:
                s.close()
            except OSError:
                pass


def _port(url):
    return int(re.search(r":(\d+)/", url).group(1))


def _via(url, port):
    return re.sub(r":\d+/", f":{port}/", url) + "?sslmode=disable"


@pytest.fixture
def track_conns(monkeypatch):
    """Records every connection the reader opens (the real connection object is used)."""
    opened = []
    real = psycopg2.connect

    def connect(*a, **k):
        c = real(*a, **k)
        opened.append(c)
        return c
    monkeypatch.setattr(psycopg2, "connect", connect)
    return opened


# ---- deadline: connect, execute, fetch ---------------------------------------------------------
def test_connect_deadline_against_a_silent_listener(track_conns):
    srv = SilentListener()
    try:
        r = StagingDbReader(f"postgresql://u@127.0.0.1:{srv.port}/d?sslmode=disable", deadline_s=1.0)
        t0 = time.monotonic()
        with pytest.raises(DbDeadline):
            r.q("SELECT 1")
        assert time.monotonic() - t0 < 2.5
    finally:
        srv.close()
    assert len(track_conns) == 1 and track_conns[0].closed != 0


def test_query_deadline_with_local_postgres(pg_url, track_conns):
    r = StagingDbReader(pg_url, deadline_s=1.0, statement_timeout_ms=60000)
    t0 = time.monotonic()
    with pytest.raises(DbDeadline):
        r.q("SELECT pg_sleep(5)")
    assert time.monotonic() - t0 < 2.5
    assert track_conns[-1].closed != 0


def test_fetch_deadline_when_the_response_stalls_mid_stream(pg_url, track_conns):
    proxy = StallProxy(_port(pg_url), "stall_response")
    try:
        r = StagingDbReader(_via(pg_url, proxy.port), deadline_s=1.5)
        t0 = time.monotonic()
        with pytest.raises(DbDeadline):
            r.q("SELECT generate_series(1, 1000) AS n")
        assert proxy.queried.is_set() and time.monotonic() - t0 < 3.0
    finally:
        proxy.close()
    assert track_conns[-1].closed != 0


def test_one_deadline_spans_connect_and_query(pg_url):
    """Each phase alone fits in the deadline; together they do not. Proves a single deadline."""
    proxy = StallProxy(_port(pg_url), "delay_start", delay=0.5)
    try:
        t0 = time.monotonic()
        StagingDbReader(_via(pg_url, proxy.port), deadline_s=10).q("SELECT 1 AS a")   # connect-dominated
        t_conn = time.monotonic() - t0
        proxy.queried.clear()
        q_s = 0.9
        deadline = max(t_conn, q_s) + 0.25
        assert t_conn + q_s > deadline + 0.15, (t_conn, deadline)   # the combination must exceed it
        r = StagingDbReader(_via(pg_url, proxy.port), deadline_s=deadline, statement_timeout_ms=60000)
        with pytest.raises(DbDeadline):
            r.q(f"SELECT pg_sleep({q_s})")
    finally:
        proxy.close()
    fast = StagingDbReader(pg_url, deadline_s=deadline, statement_timeout_ms=60000)
    assert fast.q(f"SELECT 1 AS one FROM pg_sleep({q_s})") == [{"one": 1}]    # the query alone fits


def test_server_statement_timeout_is_applied(pg_url, track_conns):
    r = StagingDbReader(pg_url, deadline_s=25.0, statement_timeout_ms=300)
    with pytest.raises(DbReadError) as ei:
        r.q("SELECT pg_sleep(5)")
    assert not isinstance(ei.value, DbDeadline)
    assert "QueryCanceled" in str(ei.value) and "statement timeout" in str(ei.value)
    assert track_conns[-1].closed != 0


# ---- read-only, results, parameters --------------------------------------------------------------
@pytest.mark.parametrize("stmt", ["CREATE TABLE ro_probe (i int)",
                                  "UPDATE bot_control SET is_paused = is_paused WHERE false",
                                  "INSERT INTO journal_events SELECT * FROM journal_events WHERE false"])
def test_writes_are_refused_server_side_through_the_async_connection(pg_url, stmt, track_conns):
    r = StagingDbReader(pg_url)
    with pytest.raises(psycopg2.errors.ReadOnlySqlTransaction):
        r._pg_query(stmt, {})                     # bypasses the client-side SELECT-only filter on purpose
    assert track_conns[-1].closed != 0


def test_q_still_refuses_non_select_statements_client_side(pg_url):
    with pytest.raises(DbReadError, match="non-SELECT"):
        StagingDbReader(pg_url).q("DELETE FROM trades")


def test_rows_come_back_as_dicts_and_every_reader_query_runs(pg_url):
    r = StagingDbReader(pg_url)
    assert r.q("SELECT 1 AS a, 'x' AS b") == [{"a": 1, "b": "x"}]
    now = datetime(2027, 1, 4, 15, 0, tzinfo=timezone.utc)
    for k, q in vars(db_ro).items():
        if k.startswith("Q_"):
            params = {n: ("t13" if n == "rid" else now) for n in re.findall(r"%\((\w+)\)s", q)}
            assert isinstance(r.q(q, **params), list), k


def test_connection_parameters(monkeypatch):
    seen = {}

    def fake_connect(dsn, **k):
        seen.update(k, dsn=dsn)
        raise psycopg2.OperationalError("refused by test")
    monkeypatch.setattr(psycopg2, "connect", fake_connect)
    with pytest.raises(DbReadError, match="OperationalError"):
        StagingDbReader("postgresql://x@127.0.0.1:1/d").q("SELECT 1")
    assert seen["async_"] == 1
    assert seen["options"] == "-c default_transaction_read_only=on -c statement_timeout=15000"
    for k, v in {"connect_timeout": 10, "keepalives": 1, "keepalives_idle": 10, "keepalives_interval": 5,
                 "keepalives_count": 3, "tcp_user_timeout": 20000}.items():
        assert seen[k] == v, k
    assert db_ro.DB_DEADLINE_S == 25.0


def test_connection_closed_when_connect_itself_errors(monkeypatch, track_conns):
    r = StagingDbReader("postgresql://u@127.0.0.1:1/d?sslmode=disable", deadline_s=2.0)  # nothing listens
    with pytest.raises(DbReadError):
        r.q("SELECT 1")
    assert track_conns and all(c.closed != 0 for c in track_conns)


# ---- no global state; other psycopg2 users unaffected ---------------------------------------------
def test_no_process_global_wait_callback_is_installed(pg_url):
    assert ext.get_wait_callback() is None
    StagingDbReader(pg_url).q("SELECT 1 AS a")
    assert ext.get_wait_callback() is None
    srv = SilentListener()
    try:
        with pytest.raises(DbDeadline):
            StagingDbReader(f"postgresql://u@127.0.0.1:{srv.port}/d?sslmode=disable", deadline_s=0.5).q("SELECT 1")
    finally:
        srv.close()
    assert ext.get_wait_callback() is None


def test_orchestrator_source_never_calls_set_wait_callback():
    import glob
    import os
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    for f in glob.glob(os.path.join(root, "orchestrator", "*.py")):
        assert not re.search(r"set_wait_callback\s*\(", open(f).read()), f


def test_ordinary_blocking_connections_are_unaffected_afterwards(pg_url):
    """A bot-style blocking connection (transactions, rollback) behaves normally after the reader ran."""
    StagingDbReader(pg_url).q("SELECT 1 AS a")
    c = psycopg2.connect(pg_url)
    try:
        assert c.async_ == 0 and c.autocommit is False
        with c.cursor() as cur:
            cur.execute("CREATE TEMP TABLE blocking_probe (i int)")
            cur.execute("INSERT INTO blocking_probe VALUES (1)")
            cur.execute("SELECT count(*) FROM blocking_probe")
            assert cur.fetchone()[0] == 1
        c.rollback()
    finally:
        c.close()
