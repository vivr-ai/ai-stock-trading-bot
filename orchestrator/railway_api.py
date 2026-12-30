"""Railway adapter (staging only).

PLATFORM PERMISSIONS (see SECURITY.md; corrected Phase 3A/3B1):
  * A Railway project token is scoped to ONE environment of ONE project (Railway docs),
    so it cannot reach the production project.
  * Within the staging environment it is NOT limited to particular services or variables.
    The three-variable allowlist below is an APPLICATION restriction, not a platform
    permission.
  * Railway docs list "Viewing build and deployment logs" among project-token actions;
    RailQL observability queries need an account/workspace token.
  * Whether a project token may call variableCollectionUpsert is NOT established by
    official documentation (R1). It must be confirmed under approval before reliance.

OPERATIONS (names, arguments and types checked against Railway's public CLI schema
snapshot, src/gql/schema.json, sha256 b3ad8346fb09396c3b92098b936081d9cb56f5f67d1a35476983cd99475789b9,
fetched 30 Dec 2026; not yet exercised against the live API):
  query projectToken: ProjectToken!                     {projectId environmentId}
  query deployments(input: DeploymentListInput!, first) {edges{node{id status ...}}}
  query deployment(id: String!): Deployment!
  query deploymentLogs(deploymentId: String!, startDate: DateTime, endDate: DateTime,
                       filter: String, limit: Int): [Log!]!
  query variables(projectId!, environmentId!, serviceId): EnvironmentVariables!
  mutation variableCollectionUpsert(input: VariableCollectionUpsertInput!): Boolean!
        input {projectId!, environmentId!, serviceId, variables!, replace=false, skipDeploys=false}

ERROR CLASSIFICATION (R8). Basis: Railway "API reliability" (railway.com/api-reliability.md)
and the GraphQL specification (request errors carry no "data" entry):
  * HTTP 400 (GRAPHQL_PARSE_FAILED / GRAPHQL_VALIDATION_FAILED / BAD_USER_INPUT) or any
    JSON error body WITHOUT a "data" key   -> REJECTED: never executed.
  * HTTP 200 with errors (incl. "Not Authorized", which Railway returns as 200 +
    INTERNAL_SERVER_ERROR) or partial data -> for a mutation AMBIGUOUS (Railway: "If you
    received a 200, the mutation ran"); for a query, a read error.
  * HTTP 429 -> REJECTED (rate limited; Railway documents mutation retry on 429)
  * HTTP 5xx, 401/403 or other statuses without a GraphQL request-error body,
    malformed bodies, timeouts, resets, refused connections, a lost response
    -> mutation AMBIGUOUS (unknown = fail closed); query read error.
  * A mutation returning anything but true -> AMBIGUOUS.
  Nothing here retries. An AMBIGUOUS mutation is never retried; the caller reads back.
"""
from __future__ import annotations

import json
import re
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

ENDPOINT = "https://backboard.railway.com/graphql/v2"
TEST_VARIABLES = ("STAGING_TEST_ENTRIES_ENABLED", "STAGING_TEST_ENTRY_REQUEST", "STAGING_FAULTS")
REQUEST_ERROR_CODES = frozenset({"GRAPHQL_PARSE_FAILED", "GRAPHQL_VALIDATION_FAILED", "BAD_USER_INPUT"})
MAX_LOG_LINES = 5000


class RailwayError(RuntimeError):
    pass


class RailwayReadError(RailwayError):
    """A query failed or returned an unusable result. Never interpreted as 'empty'."""


class AmbiguousWrite(RailwayError):
    """The mutation may or may not have been applied. Never retried."""


class RailwayRejected(RailwayError):
    """The API definitely did not execute the mutation (request error / 400 / 429)."""


class RefusedLocally(RailwayError):
    """Refused by this adapter before anything was sent."""


@dataclass(frozen=True)
class Target:
    project_id: str
    environment_id: str
    bot_service_id: str


class TransportError(Exception):
    """No HTTP response was received (timeout, reset, refused, DNS, TLS)."""


def _post_json(url: str, token: str, body: dict, timeout: float = 30.0) -> Tuple[int, Any]:
    """Returns (HTTP status, parsed JSON or raw text). Raises TransportError when no
    response arrived. HTTP error statuses are returned, not raised."""
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Project-Access-Token": token})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, raw = r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        status, raw = e.code, (e.read() or b"").decode("utf-8", "replace")
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as e:
        raise TransportError(type(e).__name__) from None
    try:
        return status, json.loads(raw) if raw else {}
    except ValueError:
        return status, raw


# ---- classification ----------------------------------------------------------------------
OK, REJECTED, AMBIGUOUS = "OK", "REJECTED", "AMBIGUOUS"


def _codes(body: dict) -> List[str]:
    return [((e or {}).get("extensions") or {}).get("code", "") for e in (body.get("errors") or [])]


def classify(status: Optional[int], body: Any, transport_failed: bool = False) -> Tuple[str, str]:
    """(class, reason). Pure function; see module docstring for the rules."""
    if transport_failed or status is None:
        return AMBIGUOUS, "no response received"
    if not isinstance(body, dict):
        if status == 429:
            return REJECTED, "HTTP 429 rate limited"
        return AMBIGUOUS, f"HTTP {status} with a non-JSON body"
    errors = body.get("errors")
    if status == 200 and not errors and isinstance(body.get("data"), dict):
        return OK, "ok"
    if status == 429:
        return REJECTED, "HTTP 429 rate limited"
    if errors and "data" not in body:
        return REJECTED, f"request error before execution (HTTP {status}, codes {_codes(body)})"
    if status == 400 and errors and set(_codes(body)) and set(_codes(body)) <= REQUEST_ERROR_CODES:
        return REJECTED, f"HTTP 400 {sorted(set(_codes(body)))}"
    if status == 200 and errors:
        return AMBIGUOUS, f"executed with errors (codes {_codes(body)})"
    return AMBIGUOUS, f"HTTP {status} unclassified"


def _safe_reason(reason: str) -> str:
    return re.sub(r"[A-Za-z0-9_\-]{24,}", "<redacted>", reason)[:300]


class RailwayStaging:
    def __init__(self, token: str, target: Target, staging_project_id: str,
                 post: Callable[[str, str, dict], Tuple[int, Any]] = _post_json):
        if target.project_id != staging_project_id:
            raise RefusedLocally("target project is not the configured staging project; refusing")
        if not token:
            raise RefusedLocally("missing staging project token")
        self._token, self.t, self._post = token, target, post

    def _call(self, query: str, variables: dict) -> Tuple[str, str, Any]:
        try:
            status, body = self._post(ENDPOINT, self._token, {"query": query, "variables": variables})
        except Exception as exc:  # noqa: BLE001 - every transport failure is "no response"
            return AMBIGUOUS, f"no response ({type(exc).__name__})", None
        cls, reason = classify(status, body)
        return cls, reason, body

    def _read(self, query: str, variables: dict) -> dict:
        cls, reason, body = self._call(query, variables)
        if cls != OK:
            raise RailwayReadError(_safe_reason(f"read failed: {reason}"))
        return body["data"]

    # ---- reads (allowlisted in dryrun.RAILWAY_READS) ------------------------------------
    def project_token(self) -> Dict[str, str]:
        """Which project/environment the token belongs to. Must equal the target."""
        d = self._read("query{projectToken{projectId environmentId}}", {})
        pt = d.get("projectToken") or {}
        if not pt.get("projectId") or not pt.get("environmentId"):
            raise RailwayReadError("projectToken returned no ids")
        return {"projectId": pt["projectId"], "environmentId": pt["environmentId"],
                "matches_target": pt["projectId"] == self.t.project_id
                and pt["environmentId"] == self.t.environment_id}

    def latest_deployment(self) -> Optional[dict]:
        q = ("query($p:String!,$e:String!,$s:String!){deployments(first:1,input:{projectId:$p,"
             "environmentId:$e,serviceId:$s}){edges{node{id status createdAt serviceId environmentId meta}}}}")
        d = self._read(q, {"p": self.t.project_id, "e": self.t.environment_id, "s": self.t.bot_service_id})
        edges = ((d.get("deployments") or {}).get("edges") or [])
        node = edges[0]["node"] if edges else None
        # R16 (3B2A): identity must be POSITIVELY established; a missing id is not a match.
        if node and (node.get("serviceId") != self.t.bot_service_id
                     or node.get("environmentId") != self.t.environment_id):
            raise RailwayReadError("deployment does not belong to the bot service / staging environment")
        return node

    def expected_ids(self) -> Dict[str, str]:
        """The configured target (no network). Used by the engine to re-check identity."""
        return {"projectId": self.t.project_id, "environmentId": self.t.environment_id,
                "serviceId": self.t.bot_service_id}

    def deployment_status(self, deployment_id: str) -> dict:
        q = "query($id:String!){deployment(id:$id){id status serviceId environmentId createdAt}}"
        d = self._read(q, {"id": deployment_id})
        dep = d.get("deployment") or {}
        if dep.get("id") != deployment_id:
            raise RailwayReadError("deployment id mismatch")
        if dep.get("serviceId") != self.t.bot_service_id or dep.get("environmentId") != self.t.environment_id:
            raise RailwayReadError("deployment does not belong to the bot service / staging environment")
        return dep

    def deployment_logs(self, deployment_id: str, start_iso: str, end_iso: str,
                        limit: int = MAX_LOG_LINES) -> dict:
        """Raw log lines for ONE deployment. Returned to the caller only; never logged here.
        'complete' is False when the line count reaches the limit (possible truncation) or any
        line is tagged with another deployment."""
        if not (0 < limit <= MAX_LOG_LINES):
            raise RefusedLocally("log limit out of range")
        q = ("query($d:String!,$s:DateTime,$e:DateTime,$l:Int){deploymentLogs(deploymentId:$d,"
             "startDate:$s,endDate:$e,limit:$l){timestamp message severity tags{deploymentId serviceId environmentId}}}")
        d = self._read(q, {"d": deployment_id, "s": start_iso, "e": end_iso, "l": limit})
        lines = d.get("deploymentLogs")
        if not isinstance(lines, list):
            raise RailwayReadError("deploymentLogs returned no list")
        foreign = [x for x in lines if ((x.get("tags") or {}).get("deploymentId") not in (None, deployment_id))]
        return {"deployment_id": deployment_id, "lines": lines, "count": len(lines),
                "complete": len(lines) < limit and not foreign, "foreign_lines": len(foreign)}

    def test_variables(self) -> Dict[str, str]:
        """Returns ONLY the three test variables. The API returns the service's full
        variable map (including secrets); everything else is discarded immediately and
        never logged or stored."""
        q = "query($p:String!,$e:String!,$s:String!){variables(projectId:$p,environmentId:$e,serviceId:$s)}"
        d = self._read(q, {"p": self.t.project_id, "e": self.t.environment_id, "s": self.t.bot_service_id})
        allv = d.get("variables")
        if not isinstance(allv, dict):
            raise RailwayReadError("variables returned no map")
        out = {k: allv.get(k, "") for k in TEST_VARIABLES}
        del allv
        return out

    def verified_test_variables(self) -> Dict[str, str]:
        """R16 (Phase 3B2A): the FRESH read that must precede every variable mutation and every
        read-back. Stricter than test_variables():
          * the token must belong to the target staging project AND environment (projectToken);
          * the variables map must be a non-empty map of strings (an empty map can mean a wrong
            service id or an unusable response, and must never be read as "cleared");
          * if Railway-provided identity variables (RAILWAY_PROJECT_ID / RAILWAY_ENVIRONMENT_ID /
            RAILWAY_SERVICE_ID) are present they must equal the target. Whether the API returns
            them is UNVERIFIED (Gate B read-only check); their absence is not a failure.
        Any failure raises RailwayReadError; no value is ever included in an error message."""
        pt = self.project_token()
        if not pt["matches_target"]:
            raise RailwayReadError("token is not scoped to the target staging project/environment")
        q = "query($p:String!,$e:String!,$s:String!){variables(projectId:$p,environmentId:$e,serviceId:$s)}"
        d = self._read(q, {"p": self.t.project_id, "e": self.t.environment_id, "s": self.t.bot_service_id})
        allv = d.get("variables")
        if not isinstance(allv, dict) or not allv:
            raise RailwayReadError("variables returned no map or an empty map")
        if any(not isinstance(k, str) or not isinstance(v, str) for k, v in allv.items()):
            del allv
            raise RailwayReadError("variables map is malformed (non-string entries)")
        for key, want in (("RAILWAY_PROJECT_ID", self.t.project_id),
                          ("RAILWAY_ENVIRONMENT_ID", self.t.environment_id),
                          ("RAILWAY_SERVICE_ID", self.t.bot_service_id)):
            if key in allv and allv[key] != want:
                del allv
                raise RailwayReadError("variables map belongs to another service/environment")
        out = {k: allv.get(k, "") for k in TEST_VARIABLES}
        del allv
        return out

    # ---- the only write (NOT invoked in Phase 3B1 / 3B2A) -----------------------------------
    def upsert_test_variables(self, values: Dict[str, str]) -> None:
        """ONE call, all three variables, replace=false, default deploy behaviour.
        Raises RefusedLocally (nothing sent), RailwayRejected (definitely not executed) or
        AmbiguousWrite (may have been applied). The caller must never retry; it reads back."""
        if set(values) != set(TEST_VARIABLES):
            raise RefusedLocally(f"refusing: must set exactly {TEST_VARIABLES}")
        for k, v in values.items():
            if not isinstance(v, str) or len(v) > 200 or "\n" in v:
                raise RefusedLocally(f"refusing suspicious value for {k}")
        q = "mutation($i:VariableCollectionUpsertInput!){variableCollectionUpsert(input:$i)}"
        cls, reason, body = self._call(q, {"i": {"projectId": self.t.project_id,
                                                 "environmentId": self.t.environment_id,
                                                 "serviceId": self.t.bot_service_id,
                                                 "variables": values, "replace": False}})
        if cls == REJECTED:
            raise RailwayRejected(_safe_reason(reason))
        if cls == AMBIGUOUS:
            raise AmbiguousWrite(_safe_reason(reason))
        if (body.get("data") or {}).get("variableCollectionUpsert") is not True:
            raise AmbiguousWrite("mutation returned no explicit true")


def activation_values(request_with_until: str, faults: str) -> Dict[str, str]:
    return {"STAGING_TEST_ENTRIES_ENABLED": "true", "STAGING_TEST_ENTRY_REQUEST": request_with_until,
            "STAGING_FAULTS": faults}


CLEARED = {"STAGING_TEST_ENTRIES_ENABLED": "false", "STAGING_TEST_ENTRY_REQUEST": "", "STAGING_FAULTS": ""}


def well_formed(v) -> bool:
    """Exactly the three test variables, all strings (R16 fresh-read shape check)."""
    return isinstance(v, dict) and set(v) == set(TEST_VARIABLES) and all(isinstance(x, str) for x in v.values())


def is_cleared(v: Dict[str, str]) -> bool:
    return (v.get("STAGING_TEST_ENTRIES_ENABLED", "") in ("", "false") and not v.get("STAGING_TEST_ENTRY_REQUEST")
            and not v.get("STAGING_FAULTS"))
