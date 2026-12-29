"""Railway adapter (staging only).

PLATFORM PERMISSIONS - what is and is not enforced (see SECURITY.md):
  * A Railway project token is scoped to ONE environment of ONE project
    (Railway docs). It therefore cannot reach the production project.
  * Within the staging environment it is NOT limited to particular services
    or variables. The three-variable allowlist below is a CODE restriction,
    not a platform permission: a compromised orchestrator holding the token
    could change any staging variable or trigger staging deployments.
  * Railway docs: project tokens cannot run observability (log) queries.
    So this adapter has no log access at all - by design.
  * The exact GraphQL operations a project token may call (variables read and
    upsert, deployments read) must be CONFIRMED in Phase 3 against the live
    API before any reliance; if variable upsert is not permitted, activation
    and cleanup stay in a Claude scheduled task (as for T1-T3).
"""
from __future__ import annotations

import json
import urllib.request
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

ENDPOINT = "https://backboard.railway.com/graphql/v2"
TEST_VARIABLES = ("STAGING_TEST_ENTRIES_ENABLED", "STAGING_TEST_ENTRY_REQUEST", "STAGING_FAULTS")


class RailwayError(RuntimeError):
    pass


class AmbiguousWrite(RailwayError):
    """The upsert may or may not have been applied (timeout / 5xx / no response)."""


@dataclass(frozen=True)
class Target:
    project_id: str
    environment_id: str
    bot_service_id: str


def _post_json(url: str, token: str, body: dict, timeout: float = 30.0) -> Tuple[int, dict]:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Project-Access-Token": token})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, json.loads(r.read().decode() or "{}")


class RailwayStaging:
    def __init__(self, token: str, target: Target, staging_project_id: str,
                 post: Callable[[str, str, dict], Tuple[int, dict]] = _post_json):
        if target.project_id != staging_project_id:
            raise RailwayError("target project is not the configured staging project; refusing")
        if not token:
            raise RailwayError("missing staging project token")
        self._token, self.t, self._post = token, target, post

    def _gql(self, query: str, variables: dict) -> dict:
        try:
            st, data = self._post(ENDPOINT, self._token, {"query": query, "variables": variables})
        except Exception as exc:  # noqa: BLE001
            raise AmbiguousWrite(f"no response: {type(exc).__name__}") from exc
        if st != 200 or data.get("errors"):
            raise RailwayError(f"GraphQL error (HTTP {st}): {str(data.get('errors'))[:300]}")
        return data.get("data") or {}

    # ---- reads -----------------------------------------------------------------------
    def latest_deployment(self) -> Optional[dict]:
        q = ("query($p:String!,$e:String!,$s:String!){deployments(first:1,input:{projectId:$p,"
             "environmentId:$e,serviceId:$s}){edges{node{id status createdAt meta}}}}")
        d = self._gql(q, {"p": self.t.project_id, "e": self.t.environment_id, "s": self.t.bot_service_id})
        edges = ((d.get("deployments") or {}).get("edges") or [])
        return edges[0]["node"] if edges else None

    def test_variables(self) -> Dict[str, str]:
        """Returns ONLY the three test variables. The API returns the service's
        full variable map (including secrets); everything else is discarded
        immediately and never logged or stored."""
        q = "query($p:String!,$e:String!,$s:String!){variables(projectId:$p,environmentId:$e,serviceId:$s)}"
        d = self._gql(q, {"p": self.t.project_id, "e": self.t.environment_id, "s": self.t.bot_service_id})
        allv = d.get("variables") or {}
        out = {k: allv.get(k, "") for k in TEST_VARIABLES}
        del allv
        return out

    # ---- the only write ---------------------------------------------------------------
    def upsert_test_variables(self, values: Dict[str, str]) -> None:
        """ONE call, all three variables. Raises AmbiguousWrite when the outcome
        is unknown; the caller must NOT retry blindly but read back."""
        if set(values) != set(TEST_VARIABLES):
            raise RailwayError(f"refusing: must set exactly {TEST_VARIABLES}")
        for k, v in values.items():
            if not isinstance(v, str) or len(v) > 200 or "\n" in v:
                raise RailwayError(f"refusing suspicious value for {k}")
        q = ("mutation($i:VariableCollectionUpsertInput!){variableCollectionUpsert(input:$i)}")
        self._gql(q, {"i": {"projectId": self.t.project_id, "environmentId": self.t.environment_id,
                            "serviceId": self.t.bot_service_id, "variables": values, "replace": False}})


def activation_values(request_with_until: str, faults: str) -> Dict[str, str]:
    return {"STAGING_TEST_ENTRIES_ENABLED": "true", "STAGING_TEST_ENTRY_REQUEST": request_with_until,
            "STAGING_FAULTS": faults}


CLEARED = {"STAGING_TEST_ENTRIES_ENABLED": "false", "STAGING_TEST_ENTRY_REQUEST": "", "STAGING_FAULTS": ""}


def is_cleared(v: Dict[str, str]) -> bool:
    return (v.get("STAGING_TEST_ENTRIES_ENABLED", "") in ("", "false") and not v.get("STAGING_TEST_ENTRY_REQUEST")
            and not v.get("STAGING_FAULTS"))
