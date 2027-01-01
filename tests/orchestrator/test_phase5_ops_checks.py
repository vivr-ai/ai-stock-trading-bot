"""Phase 5: the one-off operational checks. Fake Railway API and notifier only."""
import json

import pytest

from orchestrator import ops_checks as OC
from orchestrator.railway_api import CLEARED

P, E, BOT, ORCH = "19062fd5-a8e4-474f-9df7-f5828b6db59b", "env-1", "bot-1", "orch-1"
ENV = {"RAILWAY_TOKEN": "tok", "ORCH_STAGING_PROJECT_ID": P, "ORCH_STAGING_ENV_ID": E, "ORCH_BOT_SERVICE_ID": BOT}


class FakeApi:
    """Routes GraphQL by query text; records every mutation."""

    def __init__(self, upsert=(200, {"data": {"variableCollectionUpsert": True}}), orch_vars=None,
                 bot_vars=None, token_env=E, redeploy_orch=False):
        self.upsert, self.mutations = upsert, []
        self.orch_vars = dict(orch_vars or {"ORCH_LIVE": ""})
        self.bot_vars = dict(bot_vars if bot_vars is not None else {**CLEARED, "SECRET": "s3cr3t"})
        self.token_env, self.redeploy_orch = token_env, redeploy_orch
        self.orch_dep, self.bot_dep = "od-1", "bd-1"

    def __call__(self, url, token, body):
        q, v = body["query"], body["variables"]
        if q.startswith("mutation"):
            self.mutations.append(v)
            st, resp = self.upsert
            if st == 200 and (resp.get("data") or {}).get("variableCollectionUpsert"):
                self.orch_vars.update(v["i"]["variables"])
                if self.redeploy_orch:
                    self.orch_dep = "od-2"
            return st, resp
        if "projectToken" in q:
            return 200, {"data": {"projectToken": {"projectId": P, "environmentId": self.token_env}}}
        if "variables(" in q:
            return 200, {"data": {"variables": self.orch_vars if v["s"] == ORCH else self.bot_vars}}
        if "deployments(" in q:
            dep = self.orch_dep if v["s"] == ORCH else self.bot_dep
            node = {"id": dep, "status": "SUCCESS", "createdAt": "2026-12-29T17:01:02.731Z", "serviceId": v["s"],
                    "environmentId": E, "meta": {}}
            return 200, {"data": {"deployments": {"edges": [{"node": node}]}}}
        raise AssertionError(q)


def _probe(api, env=ENV, **kw):
    return OC.permission_probe(OC._adapter(env, post=api), ORCH, env, sleep=lambda s: None, watch_s=120, poll_s=60,
                               **kw)


def test_identity_reports_shape_only_and_never_values(capsys):
    api = FakeApi(bot_vars={**CLEARED, "ALPACA_SECRET_KEY": "s3cr3t", "RAILWAY_SERVICE_ID": BOT})
    res = OC.identity(OC._adapter(ENV, post=api))
    assert res["ok"] and res["token_matches_staging_target"]
    assert res["bot_variables_shape"]["RAILWAY_SERVICE_ID"] == "equal"
    assert res["bot_variables_shape"]["test_keys_exactly_cleared"] is True
    assert res["bot_latest_deployment"]["createdAt_parses"]
    assert "s3cr3t" not in json.dumps(res)


def test_identity_fails_on_wrong_token_scope_or_foreign_identity():
    assert not OC.identity(OC._adapter(ENV, post=FakeApi(token_env="other")))["ok"]
    res = OC.identity(OC._adapter(ENV, post=FakeApi(bot_vars={**CLEARED, "RAILWAY_SERVICE_ID": "someone-else"})))
    assert not res["ok"] and res["bot_variables_shape"]["RAILWAY_SERVICE_ID"] == "DIFFERENT"


def test_probe_happy_path_one_write_on_the_orchestrator_only():
    api = FakeApi()
    res = _probe(api)
    assert res["ok"] and res["writes_sent"] == 1 and len(api.mutations) == 1
    i = api.mutations[0]["i"]
    assert i["serviceId"] == ORCH and i["skipDeploys"] is True and i["replace"] is False
    assert list(i["variables"]) == [OC.PROBE_VAR]
    assert res["B_variable_write_permitted"] == "yes" and res["C_skipDeploys_honoured"] == "yes"
    assert api.bot_vars == {**CLEARED, "SECRET": "s3cr3t"}                     # bot untouched


def test_probe_detects_a_deploy_despite_skipdeploys():
    res = _probe(FakeApi(redeploy_orch=True))
    assert not res["ok"] and res["C_skipDeploys_honoured"] == "no" and res["new_orchestrator_deployment"]


@pytest.mark.parametrize("upsert,expect", [
    ((200, {"data": None, "errors": [{"message": "Not Authorized"}]}), "INCONCLUSIVE"),
    ((400, {"errors": [{"extensions": {"code": "BAD_USER_INPUT"}}]}), "rejected"),
])
def test_probe_ambiguous_or_rejected_is_never_retried(upsert, expect):
    api = FakeApi(upsert=upsert)
    res = _probe(api)
    assert len(api.mutations) == 1 and not res["ok"] and expect in res["B_variable_write_permitted"]


def test_probe_refuses_when_already_run_or_pointed_at_the_bot():
    assert "already set" in _probe(FakeApi(), env={**ENV, OC.PROBE_VAR: "x"})["refused"]
    api = FakeApi(orch_vars={OC.PROBE_VAR: "earlier"})
    assert "already exists" in _probe(api)["refused"] and api.mutations == []
    r = OC.permission_probe(OC._adapter(ENV, post=FakeApi()), BOT, ENV, sleep=lambda s: None)
    assert "never the bot" in r["refused"]
    api = FakeApi(token_env="other")
    assert "not scoped" in _probe(api)["refused"] and api.mutations == []


class FakeNotifier:
    def __init__(self):
        self.sent = []

    def send_channels(self, msg, channels, ref="", silent=False):
        self.sent.append((msg.severity, tuple(channels), silent, msg.what))
        return {c: "accepted" for c in channels}

    def hc_ping(self, note=""):
        self.sent.append(("ping", note))
        return True


@pytest.mark.parametrize("kind,expect", [("critical", ("CRITICAL", ("telegram",), False)),
                                         ("silent", ("ACTION_REQUIRED", ("telegram",), True)),
                                         ("fail", ("CRITICAL", ("healthchecks",), False))])
def test_notify_test_sends_one_labelled_test(kind, expect):
    n = FakeNotifier()
    res = OC.notify_test(kind, {}, notifier=n)
    assert res["ok"] and n.sent[0][:3] == expect and "TEST ONLY" in n.sent[0][3]


def test_notify_test_ping():
    n = FakeNotifier()
    assert OC.notify_test("ping", {}, notifier=n)["healthchecks_ping"] is True
