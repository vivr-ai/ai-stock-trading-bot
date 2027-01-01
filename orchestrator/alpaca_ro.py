"""GET-only Alpaca PAPER reader.

This module has no order submission, replacement, cancellation or closing
function, and its single HTTP helper hard-codes method="GET". That is a
CODE-LEVEL restriction only: Alpaca trading API keys have no read-only
scope, so the credential itself could write to the paper account if it were
used by other code. See orchestrator/SECURITY.md (residual risk).

All money/quantity values are returned as strings and compared as Decimal.

Phase 5 (R3): the orchestrator authenticates with an Alpaca OAuth access token granted WITHOUT
the `trading` scope (Alpaca: "Read-only endpoint access is assumed by default"), sent as
`Authorization: Bearer`. That makes writes impossible at the broker, not only in this code.
API-key headers remain only for tests and the legacy constructor; the CLI never uses them and
refuses to start if key variables are present (no fallback to full-access keys).
A network failure (DNS, TLS, timeout, reset, truncated body) is an AlpacaReadError, so every
caller's "broker unreadable" path handles it; it never escapes as a raw exception.
"""
from __future__ import annotations

import http.client
import json
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, List, Optional, Tuple

PAPER_BASE = "https://paper-api.alpaca.markets"     # pinned: the live endpoint is never used


class AlpacaReadError(RuntimeError):
    pass


class AccountGuardError(RuntimeError):
    pass


def d(x: Any) -> Optional[Decimal]:
    try:
        return Decimal(str(x)) if x is not None and x != "" else None
    except (InvalidOperation, ValueError):
        return None


STRICT_ORDER_LIMIT = 500


def _require_rows(rows: Any, keys: tuple, what: str) -> List[dict]:
    if not isinstance(rows, list):
        raise AlpacaReadError(f"{what}: response is not a list (incomplete evidence)")
    for r in rows:
        if not isinstance(r, dict) or any(k not in r for k in keys):
            raise AlpacaReadError(f"{what}: an element lacks required fields (incomplete evidence)")
    return rows


def count_orders(rows: List[dict]) -> int:
    """Top-level open orders plus their nested legs."""
    return sum(1 + len(r.get("legs") or []) for r in rows)


def _default_ssl() -> ssl.SSLContext:
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


class AlpacaReadOnly:
    """Opener is injectable for tests: opener(url, headers) -> (status, body_text)."""

    def __init__(self, key: str = "", secret: str = "", expected_suffix: str = "N70Z",
                 opener: Optional[Callable[[str, Dict[str, str]], Tuple[int, str]]] = None,
                 timeout_s: float = 20.0, bearer_token: str = ""):
        if bearer_token:
            if key or secret:
                raise AlpacaReadError("give either an OAuth token or API keys, never both")
            self._headers = {"Authorization": f"Bearer {bearer_token}"}
            self.auth_mode = "oauth"
        else:
            if not key or not secret:
                raise AlpacaReadError("missing staging paper credentials")
            self._headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
            self.auth_mode = "api_key"
        self.expected_suffix = expected_suffix
        self._opener = opener or self._urllib_get
        self._timeout = timeout_s
        self._ssl = None if opener else _default_ssl()
        self.account_masked: Optional[str] = None

    # ---- the ONLY HTTP call in this module -------------------------------------------
    def _urllib_get(self, url: str, headers: Dict[str, str]) -> Tuple[int, str]:
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self._timeout, context=self._ssl) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, ""
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError,
                http.client.HTTPException, UnicodeDecodeError) as e:
            raise AlpacaReadError(f"broker unreachable or response unreadable ({type(e).__name__})") from None

    def _get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Tuple[int, Any]:
        if not path.startswith("/v2/"):
            raise AlpacaReadError("unexpected path")
        url = PAPER_BASE + path + ("?" + urllib.parse.urlencode(params) if params else "")
        status, body = self._opener(url, self._headers)
        if status == 200:
            try:
                return status, json.loads(body or "null")
            except json.JSONDecodeError as exc:
                raise AlpacaReadError(f"bad JSON from {path}") from exc
        return status, None

    # ---- reads -------------------------------------------------------------------------
    def verify_account(self) -> Dict[str, Any]:
        st, acct = self._get("/v2/account")
        if st != 200 or not acct:
            raise AlpacaReadError(f"account read failed (HTTP {st})")
        num = str(acct.get("account_number", ""))
        masked = "*****" + num[-4:]
        if not num.endswith(self.expected_suffix):
            raise AccountGuardError(f"account {masked} is not the staging paper account *****{self.expected_suffix}")
        self.account_masked = masked
        return {"account": masked, "status": acct.get("status"), "equity": acct.get("equity"),
                "cash": acct.get("cash")}

    def _require_guard(self) -> None:
        if self.account_masked is None:
            raise AccountGuardError("verify_account() must succeed before any other read")

    def orders(self, symbol: str, after_iso: str, until_iso: str) -> List[dict]:
        self._require_guard()
        st, rows = self._get("/v2/orders", {"status": "all", "symbols": symbol, "after": after_iso,
                                            "until": until_iso, "nested": "false", "direction": "asc",
                                            "limit": 500})
        if st != 200:
            raise AlpacaReadError(f"orders read failed (HTTP {st})")
        return list(rows or [])

    def open_orders(self) -> List[dict]:
        self._require_guard()
        st, rows = self._get("/v2/orders", {"status": "open", "nested": "true", "limit": 500})
        if st != 200:
            raise AlpacaReadError(f"open orders read failed (HTTP {st})")
        return list(rows or [])

    def position(self, symbol: str) -> Optional[dict]:
        """None = flat (HTTP 404). Any other non-200 is an error, never 'flat'."""
        self._require_guard()
        st, row = self._get(f"/v2/positions/{urllib.parse.quote(symbol)}")
        if st == 404:
            return None
        if st != 200:
            raise AlpacaReadError(f"position read failed (HTTP {st})")
        return row

    def positions(self) -> List[dict]:
        self._require_guard()
        st, rows = self._get("/v2/positions")
        if st != 200:
            raise AlpacaReadError(f"positions read failed (HTTP {st})")
        return list(rows or [])

    # ---- Stage 3 strict reads (stop classification only) -----------------------------
    # The ordinary reads above treat a 200 with a null body as "no rows". These variants are used
    # ONLY to decide Category A (evidence of flat), so anything incomplete is an error, never "flat".
    def positions_strict(self) -> List[dict]:
        self._require_guard()
        st, rows = self._get("/v2/positions")
        if st != 200:
            raise AlpacaReadError(f"positions read failed (HTTP {st})")
        return _require_rows(rows, ("symbol", "qty"), "positions")

    def open_orders_strict(self) -> List[dict]:
        self._require_guard()
        st, rows = self._get("/v2/orders", {"status": "open", "nested": "true", "limit": STRICT_ORDER_LIMIT})
        if st != 200:
            raise AlpacaReadError(f"open orders read failed (HTTP {st})")
        rows = _require_rows(rows, ("id", "status", "symbol"), "open orders")
        if len(rows) >= STRICT_ORDER_LIMIT:
            raise AlpacaReadError("open orders possibly truncated (limit reached)")
        return rows

    def fills(self, date_iso: str) -> List[dict]:
        self._require_guard()
        st, rows = self._get("/v2/account/activities/FILL", {"date": date_iso})
        if st != 200:
            raise AlpacaReadError(f"fills read failed (HTTP {st})")
        return list(rows or [])

    def order_by_client_id(self, cid: str) -> Tuple[bool, Optional[dict]]:
        """(read_ok, order|None). A failed read is NEVER reported as not-found."""
        self._require_guard()
        st, row = self._get("/v2/orders:by_client_order_id", {"client_order_id": cid})
        if st == 200:
            return True, row
        if st == 404:
            return True, None
        return False, None
