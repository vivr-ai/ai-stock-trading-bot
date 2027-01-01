"""Phase 5 (R3): OAuth Bearer authentication, no fallback to full-access keys, and network or
malformed responses always surfacing as AlpacaReadError. Fake HTTP only; no broker is contacted."""
import inspect
import json
import socket
import urllib.error

import pytest

from orchestrator import __main__ as CLI
from orchestrator import alpaca_ro as A
from orchestrator import dryrun as DR


def _adapter(routes, token="tok-123"):
    seen = []

    def opener(url, headers):
        seen.append((url, dict(headers)))
        for prefix, (status, body) in routes.items():
            if prefix in url:
                return status, body
        raise AssertionError(url)
    return A.AlpacaReadOnly(expected_suffix="N70Z", opener=opener, bearer_token=token), seen


ACCT = json.dumps({"account_number": "PA3XXXXN70Z", "status": "ACTIVE", "equity": "100000", "cash": "100000"})


def test_bearer_token_is_the_only_credential_sent():
    a, seen = _adapter({"/v2/account": (200, ACCT), "/v2/positions": (200, "[]"), "/v2/orders": (200, "[]")})
    assert a.auth_mode == "oauth"
    assert a.verify_account()["account"] == "*****N70Z"
    a.positions_strict(), a.open_orders_strict()
    for _, headers in seen:
        assert headers == {"Authorization": "Bearer tok-123"}
        assert not any(k.startswith("APCA-") for k in headers)
    assert all(u.startswith(A.PAPER_BASE + "/v2/") for u, _ in seen)        # paper endpoint only


def test_token_and_keys_together_are_refused_and_nothing_is_empty():
    with pytest.raises(A.AlpacaReadError, match="never both"):
        A.AlpacaReadOnly("k", "s", bearer_token="t")
    with pytest.raises(A.AlpacaReadError, match="missing"):
        A.AlpacaReadOnly()


def test_wrong_account_is_refused():
    other = json.dumps({"account_number": "PA3XXXXABCD"})
    a, _ = _adapter({"/v2/account": (200, other)})
    with pytest.raises(A.AccountGuardError):
        a.verify_account()


@pytest.mark.parametrize("status", [401, 403])
def test_expired_revoked_or_unauthorised_token_is_an_unreadable_broker(status):
    a, _ = _adapter({"/v2/account": (status, "")})
    with pytest.raises(A.AlpacaReadError, match=f"HTTP {status}"):
        a.verify_account()                                   # engine: Category B / CRITICAL, never A


def test_required_read_endpoints_are_all_gets_under_v2():
    reads = ("verify_account", "orders", "open_orders", "position", "positions", "fills",
             "positions_strict", "open_orders_strict")
    for name in reads:
        assert hasattr(A.AlpacaReadOnly, name), name
    src = inspect.getsource(A)
    assert src.count("urllib.request.Request(") == 1
    assert 'urllib.request.Request(url, headers=headers, method="GET")' in src
    for verb in ("POST", "PUT", "PATCH", "DELETE"):
        assert f'method="{verb}"' not in src
    assert not any(hasattr(A.AlpacaReadOnly, n) for n in ("submit_order", "cancel_order", "replace_order",
                                                             "close_position", "cancel_all_orders"))


@pytest.mark.parametrize("exc", [urllib.error.URLError("dns"), socket.timeout("t"), TimeoutError(),
                                 ConnectionResetError(), OSError("tls")])
def test_network_failures_become_alpaca_read_errors(monkeypatch, exc):
    a = A.AlpacaReadOnly(expected_suffix="N70Z", bearer_token="t")

    def boom(*args, **kwargs):
        raise exc
    monkeypatch.setattr(A.urllib.request, "urlopen", boom)
    with pytest.raises(A.AlpacaReadError, match="unreachable"):
        a.verify_account()


@pytest.mark.parametrize("body", ["not json", "{"])
def test_malformed_bodies_are_read_errors(body):
    a, _ = _adapter({"/v2/account": (200, body)})
    with pytest.raises(A.AlpacaReadError, match="bad JSON"):
        a.verify_account()


def test_cli_requires_the_oauth_token_and_refuses_full_access_keys(monkeypatch, tmp_path, capsys):
    assert "ALPACA_OAUTH_TOKEN" in CLI.REQUIRED
    assert not {"ALPACA_API_KEY", "ALPACA_SECRET_KEY"} & set(CLI.REQUIRED)
    import json as _j
    from orchestrator import manifest as mf
    p = tmp_path / "m.json"
    p.write_text(_j.dumps(mf.example_manifest()))
    env = {k: "x" for k in CLI.REQUIRED}
    env.update(ORCH_LIVE="1", ORCH_STAGING_PROJECT_ID=CLI.STAGING_PROJECT_ID, ALPACA_API_KEY="full-access")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    code = CLI.main(["run", "--manifest", str(p), "--approved-sha256", mf.load(p.read_text()).sha256])
    assert code == 2 and "full-access Alpaca key variables" in capsys.readouterr().out
    src = inspect.getsource(CLI._run)
    assert 'bearer_token=os.environ["ALPACA_OAUTH_TOKEN"]' in src and "ALPACA_API_KEY" not in src


def test_dry_run_blocks_when_key_variables_are_present():
    from tests.orchestrator.test_dry_run import SAFE_ENV, _text
    rep = DR.dry_run(_text(), None, {**SAFE_ENV, "ALPACA_SECRET_KEY": "x"}, adapters=None, state_path=None)
    assert rep["config"]["forbidden_present"] == ["ALPACA_SECRET_KEY"]
    assert any("full-access Alpaca key" in b for b in rep["blockers"])
