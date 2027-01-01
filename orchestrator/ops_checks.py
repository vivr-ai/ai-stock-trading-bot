"""Phase 5 one-off operational checks, run attended inside the staging-orchestrator service.

  python -m orchestrator.ops_checks identity
      R7, read-only: the project token's identity, the bot's latest deployment (raw createdAt and
      whether it parses) and the SHAPE of the bot's variables map: key count, whether Railway
      identity keys are present and equal the target, whether the three test keys are present and
      exactly CLEARED. No value is ever printed.

  python -m orchestrator.ops_checks permission-probe --orch-service-id <id> --confirm-probe
      R1 (plan A2). ONE variableCollectionUpsert of ORCH_PERMISSION_PROBE=<UTC time> on the
      orchestrator's OWN service with skipDeploys=true and replace=false, classified by R8, never
      retried. Refuses if the probe variable already exists (in this process's environment or in a
      fresh read), so a redeploy caused by the write can never send a second write. Then reads it
      back and watches for new deployments of the orchestrator and the bot for 10 minutes.
      The probe never touches the bot's variables.

  python -m orchestrator.ops_checks notify-test --kind critical|silent|ping|fail
      R6: one clearly labelled TEST notification through the production notifier; prints the
      per-channel provider result only.

Every command prints one JSON object and exits 0 when its checks pass, 1 otherwise.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from typing import Callable, Dict, Optional

from .railway_api import (AMBIGUOUS, OK, REJECTED, TEST_VARIABLES, RailwayReadError, RailwayStaging, Target,
                          _safe_reason, is_cleared)
from .verify import ts

PROBE_VAR = "ORCH_PERMISSION_PROBE"
WATCH_S, POLL_S = 600, 60


def _adapter(env: Dict[str, str], post=None) -> RailwayStaging:
    from .__main__ import STAGING_PROJECT_ID
    t = Target(env.get("ORCH_STAGING_PROJECT_ID", ""), env.get("ORCH_STAGING_ENV_ID", ""),
               env.get("ORCH_BOT_SERVICE_ID", ""))
    kw = {"post": post} if post else {}
    return RailwayStaging(env.get("RAILWAY_TOKEN", ""), t, STAGING_PROJECT_ID, **kw)


def identity(r: RailwayStaging) -> dict:
    out: dict = {"check": "identity", "ok": False}
    pt = r.project_token()
    out["token_matches_staging_target"] = pt["matches_target"]
    dep = r.latest_deployment() or {}
    out["bot_latest_deployment"] = {"id_prefix": str(dep.get("id", ""))[:8], "status": dep.get("status"),
                                    "createdAt_raw": dep.get("createdAt"),
                                    "createdAt_parses": ts(dep.get("createdAt")) is not None,
                                    "service_matches": dep.get("serviceId") == r.t.bot_service_id}
    q = "query($p:String!,$e:String!,$s:String!){variables(projectId:$p,environmentId:$e,serviceId:$s)}"
    d = r._read(q, {"p": r.t.project_id, "e": r.t.environment_id, "s": r.t.bot_service_id})
    allv = d.get("variables")
    shape = {"is_map": isinstance(allv, dict), "key_count": len(allv) if isinstance(allv, dict) else 0}
    if isinstance(allv, dict):
        for key, want in (("RAILWAY_PROJECT_ID", r.t.project_id), ("RAILWAY_ENVIRONMENT_ID", r.t.environment_id),
                          ("RAILWAY_SERVICE_ID", r.t.bot_service_id)):
            shape[key] = "absent" if key not in allv else ("equal" if allv[key] == want else "DIFFERENT")
        shape["test_keys_present"] = all(k in allv for k in TEST_VARIABLES)
        shape["test_keys_exactly_cleared"] = is_cleared({k: allv.get(k, "") for k in TEST_VARIABLES}) \
            and all(k in allv for k in TEST_VARIABLES)
    del allv
    out["bot_variables_shape"] = shape
    out["ok"] = bool(pt["matches_target"] and out["bot_latest_deployment"]["createdAt_parses"]
                     and out["bot_latest_deployment"]["service_matches"] and shape["is_map"]
                     and "DIFFERENT" not in shape.values())
    return out


def _orch_vars(r: RailwayStaging, orch_service_id: str) -> dict:
    q = "query($p:String!,$e:String!,$s:String!){variables(projectId:$p,environmentId:$e,serviceId:$s)}"
    d = r._read(q, {"p": r.t.project_id, "e": r.t.environment_id, "s": orch_service_id})
    v = d.get("variables")
    if not isinstance(v, dict):
        raise RailwayReadError("orchestrator variables returned no map")
    return v


def _latest(r: RailwayStaging, service_id: str) -> Optional[str]:
    q = ("query($p:String!,$e:String!,$s:String!){deployments(first:1,input:{projectId:$p,"
         "environmentId:$e,serviceId:$s}){edges{node{id}}}}")
    d = r._read(q, {"p": r.t.project_id, "e": r.t.environment_id, "s": service_id})
    edges = ((d.get("deployments") or {}).get("edges") or [])
    return edges[0]["node"]["id"] if edges else None


def permission_probe(r: RailwayStaging, orch_service_id: str, env: Dict[str, str],
                     sleep: Callable[[float], None] = time.sleep,
                     now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                     watch_s: int = WATCH_S, poll_s: int = POLL_S) -> dict:
    out: dict = {"check": "permission_probe", "ok": False, "writes_sent": 0}
    if not orch_service_id or orch_service_id == r.t.bot_service_id:
        out["refused"] = "the probe targets only the orchestrator's own service, never the bot"
        return out
    if env.get(PROBE_VAR):
        out["refused"] = f"{PROBE_VAR} is already set in this deployment's environment: a probe already ran " \
                         "(possibly this deployment was created by the probe's own write). Never retried."
        return out
    pt = r.project_token()
    if not pt["matches_target"]:
        out["refused"] = "token is not scoped to the staging project/environment"
        return out
    before = _orch_vars(r, orch_service_id)
    if PROBE_VAR in before:
        out["refused"] = f"{PROBE_VAR} already exists on the orchestrator service; never retried"
        return out
    del before
    orch0, bot0 = _latest(r, orch_service_id), _latest(r, r.t.bot_service_id)
    value = now().strftime("%Y%m%dT%H%M%SZ")
    mutation = ("mutation($i:VariableCollectionUpsertInput!){variableCollectionUpsert(input:$i)}")
    cls, reason, body = r._call(mutation, {"i": {"projectId": r.t.project_id, "environmentId": r.t.environment_id,
                                                 "serviceId": orch_service_id, "variables": {PROBE_VAR: value},
                                                 "replace": False, "skipDeploys": True}})
    out["writes_sent"] = 1
    explicit_true = cls == OK and (body.get("data") or {}).get("variableCollectionUpsert") is True
    out["classification"] = cls
    out["reason"] = _safe_reason(reason)
    out["explicit_true"] = explicit_true
    try:
        after = _orch_vars(r, orch_service_id)
        out["read_back"] = "present_equal" if after.get(PROBE_VAR) == value else \
            ("present_different" if PROBE_VAR in after else "absent")
        del after
    except RailwayReadError as exc:
        out["read_back"] = f"unreadable ({_safe_reason(str(exc))})"
    new_orch = new_bot = False
    waited = 0
    while waited < watch_s:
        sleep(poll_s)
        waited += poll_s
        try:
            new_orch = new_orch or _latest(r, orch_service_id) != orch0
            new_bot = new_bot or _latest(r, r.t.bot_service_id) != bot0
        except RailwayReadError:
            out.setdefault("watch_read_failures", 0)
            out["watch_read_failures"] += 1
    out["watched_seconds"] = waited
    out["new_orchestrator_deployment"] = new_orch
    out["new_bot_deployment"] = new_bot
    if cls == OK and explicit_true and out["read_back"] == "present_equal":
        out["B_variable_write_permitted"] = "yes"
        out["C_skipDeploys_honoured"] = "yes" if not new_orch else "no"
    elif cls == REJECTED:
        out["B_variable_write_permitted"] = "rejected before execution (R8); not proven either way if 429"
    else:
        out["B_variable_write_permitted"] = "INCONCLUSIVE (ambiguous; CRITICAL finding; never retried)"
    out["ok"] = (cls == OK and explicit_true and out["read_back"] == "present_equal" and not new_orch
                 and not new_bot)
    out["cleanup"] = f"operator deletes {PROBE_VAR} from the orchestrator service; then re-read to confirm absent"
    return out


def notify_test(kind: str, env: Dict[str, str], notifier=None) -> dict:
    from .notify import ACTION_REQUIRED, CRITICAL, Message, Notifier
    n = notifier or Notifier(env.get("TELEGRAM_BOT_TOKEN", ""), env.get("TELEGRAM_CHAT_ID", ""),
                             env.get("HEALTHCHECK_ORCH_URL", ""), enabled=env.get("ORCH_NOTIFY") == "1")
    label = "TEST ONLY (Phase 5 notification test; no action needed)"
    if kind == "ping":
        return {"check": "notify_test", "kind": kind, "healthchecks_ping": bool(n.hc_ping(label))}
    sev = CRITICAL if kind in ("critical", "fail") else ACTION_REQUIRED
    msg = Message(sev, "TEST", "-", label, True, "not checked (test)", "None: this is a test", "none")
    if kind == "fail":
        res = n.send_channels(msg, ("healthchecks",), ref="test:fail")
    else:
        res = n.send_channels(msg, ("telegram",), ref=f"test:{kind}", silent=(kind == "silent"))
    return {"check": "notify_test", "kind": kind, "results": res,
            "ok": all(v == "accepted" for v in res.values())}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="orchestrator.ops_checks")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("identity")
    pp = sub.add_parser("permission-probe")
    pp.add_argument("--orch-service-id", required=True)
    pp.add_argument("--confirm-probe", action="store_true", required=True)
    nt = sub.add_parser("notify-test")
    nt.add_argument("--kind", choices=("critical", "silent", "ping", "fail"), required=True)
    a = p.parse_args(argv)
    env = dict(os.environ)
    try:
        if a.cmd == "identity":
            res = identity(_adapter(env))
        elif a.cmd == "permission-probe":
            res = permission_probe(_adapter(env), a.orch_service_id, env)
        else:
            res = notify_test(a.kind, env)
    except RailwayReadError as exc:
        res = {"check": a.cmd, "ok": False, "error": _safe_reason(str(exc))}
    print("OPS_CHECK " + json.dumps(res, default=str, sort_keys=True), flush=True)
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
