"""Phase 3B1 Tasks 4-5 (R8 + verified reads). No network: the HTTP layer is replaced by fakes
that return what Railway documents (railway.com/api-reliability.md) or what can happen on
the wire. Nothing is retried; the transport is called exactly once per operation."""
import socket
import urllib.error

import pytest

from orchestrator import railway_api as R
from orchestrator.dryrun import MUTATION_WORDS, RAILWAY_READS

P = "19062fd5-a8e4-474f-9df7-f5828b6db59b"
T = R.Target(P, "9e38c5ee-63e2-4a64-8272-8bc4342219f8", "7c411650-9c47-46ed-82ff-77255f976b65")
TOKEN = "tok_SECRET_value_0123456789abcdef"
VALUES = dict(R.CLEARED)


class Wire:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def __call__(self, url, token, body):
        self.calls.append(body)
        r = self.responses.pop(0)
        if isinstance(r, BaseException):
            raise r
        return r


def rw(*responses):
    w = Wire(*responses)
    return R.RailwayStaging(TOKEN, T, P, post=w), w


# ---- classification table (pure) -----------------------------------------------------------
@pytest.mark.parametrize("status,body,expected", [
    (200, {"data": {"x": True}}, R.OK),
    # Railway: HTTP 400 = could not be parsed or validated -> never executed
    (400, {"errors": [{"message": "x", "extensions": {"code": "GRAPHQL_PARSE_FAILED"}}]}, R.REJECTED),
    (400, {"errors": [{"extensions": {"code": "GRAPHQL_VALIDATION_FAILED"}}], "data": None}, R.REJECTED),
    (400, {"errors": [{"extensions": {"code": "BAD_USER_INPUT"}}], "data": None}, R.REJECTED),
    # GraphQL spec: a request error carries no "data" entry
    (200, {"errors": [{"message": "x"}]}, R.REJECTED),
    # Railway: denied executions return 200 + errors ("Not Authorized", INTERNAL_SERVER_ERROR)
    (200, {"errors": [{"message": "Not Authorized", "extensions": {"code": "INTERNAL_SERVER_ERROR"}}],
           "data": None}, R.AMBIGUOUS),
    # partial data + errors
    (200, {"errors": [{"message": "boom"}], "data": {"variableCollectionUpsert": None}}, R.AMBIGUOUS),
    (429, "error code: 1015", R.REJECTED),
    (429, {"errors": [{"message": "rate limited"}], "data": None}, R.REJECTED),
    (500, {"errors": [{"message": "x"}], "data": None}, R.AMBIGUOUS),
    (502, "<html>bad gateway</html>", R.AMBIGUOUS),
    (503, "", R.AMBIGUOUS),
    (401, "<html>unauthorized</html>", R.AMBIGUOUS),            # undocumented -> fail closed
    (403, "<html>Access denied | Cloudflare</html>", R.AMBIGUOUS),
    (400, {"errors": [{"extensions": {"code": "SOMETHING_NEW"}}], "data": None}, R.AMBIGUOUS),
    (200, "not json", R.AMBIGUOUS),
    (200, {"data": None}, R.AMBIGUOUS),
])
def test_classification_table(status, body, expected):
    assert R.classify(status, body)[0] == expected


def test_transport_failure_is_ambiguous():
    assert R.classify(None, None, transport_failed=True)[0] == R.AMBIGUOUS


# ---- mutation behaviour --------------------------------------------------------------------
@pytest.mark.parametrize("response,exc", [
    ((200, {"data": {"variableCollectionUpsert": True}}), None),
    ((400, {"errors": [{"extensions": {"code": "BAD_USER_INPUT"}}], "data": None}), R.RailwayRejected),
    ((429, "error code: 1015"), R.RailwayRejected),
    ((200, {"errors": [{"message": "Not Authorized", "extensions": {"code": "INTERNAL_SERVER_ERROR"}}],
            "data": None}), R.AmbiguousWrite),
    ((200, {"errors": [{"message": "x"}], "data": {"variableCollectionUpsert": None}}), R.AmbiguousWrite),
    ((500, ""), R.AmbiguousWrite),
    ((200, {"data": {"variableCollectionUpsert": False}}), R.AmbiguousWrite),   # not an explicit true
    ((200, "garbled"), R.AmbiguousWrite),
    (socket.timeout("timed out"), R.AmbiguousWrite),
    (ConnectionResetError("reset by peer"), R.AmbiguousWrite),
    (ConnectionRefusedError("refused"), R.AmbiguousWrite),
    (R.TransportError("URLError"), R.AmbiguousWrite),                     # response lost after send
])
def test_mutation_outcomes_and_never_retried(response, exc):
    r, w = rw(response)
    if exc is None:
        r.upsert_test_variables(VALUES)
    else:
        with pytest.raises(exc) as ei:
            r.upsert_test_variables(VALUES)
        assert TOKEN not in str(ei.value)
    assert len(w.calls) == 1                                              # exactly one attempt
    sent = w.calls[0]
    assert "variableCollectionUpsert" in sent["query"]
    assert sent["variables"]["i"]["replace"] is False
    assert "skipDeploys" not in sent["variables"]["i"]                    # default deploy behaviour unchanged
    assert set(sent["variables"]["i"]["variables"]) == set(R.TEST_VARIABLES)


def test_local_refusals_send_nothing():
    r, w = rw()
    with pytest.raises(R.RefusedLocally):
        r.upsert_test_variables({"ALPACA_API_KEY": "x"})
    with pytest.raises(R.RefusedLocally):
        r.upsert_test_variables({**VALUES, "STAGING_FAULTS": "a\nb"})
    assert w.calls == []


def test_real_transport_maps_http_errors_to_status_and_network_errors_to_transport(monkeypatch):
    import io

    def raise_http(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {},
                                     io.BytesIO(b'{"errors":[{"extensions":{"code":"BAD_USER_INPUT"}}],"data":null}'))
    monkeypatch.setattr(R.urllib.request, "urlopen", raise_http)
    st, body = R._post_json(R.ENDPOINT, TOKEN, {"query": "x"})
    assert st == 400 and body["errors"][0]["extensions"]["code"] == "BAD_USER_INPUT"

    def raise_net(req, timeout):
        raise urllib.error.URLError("timed out")
    monkeypatch.setattr(R.urllib.request, "urlopen", raise_net)
    with pytest.raises(R.TransportError) as ei:
        R._post_json(R.ENDPOINT, TOKEN, {"query": "x"})
    assert TOKEN not in str(ei.value)


# ---- reads: failures are never "empty" ---------------------------------------------------
@pytest.mark.parametrize("response", [
    (500, ""), (429, "x"), (200, {"errors": [{"message": "Not Authorized"}], "data": None}),
    socket.timeout(), (200, {"data": {"variables": None}}),
])
def test_read_failures_raise_read_error_not_empty(response):
    r, _ = rw(response)
    with pytest.raises(R.RailwayReadError):
        r.test_variables()


def test_project_token_read_and_target_match():
    r, w = rw((200, {"data": {"projectToken": {"projectId": P, "environmentId": T.environment_id}}}))
    assert r.project_token()["matches_target"] is True
    assert w.calls[0]["query"] == "query{projectToken{projectId environmentId}}"
    r, _ = rw((200, {"data": {"projectToken": {"projectId": "465228b8-prod", "environmentId": "e"}}}))
    assert r.project_token()["matches_target"] is False


def test_deployment_reads_check_service_and_environment():
    good = {"id": "d1", "status": "SUCCESS", "serviceId": T.bot_service_id, "environmentId": T.environment_id}
    r, _ = rw((200, {"data": {"deployment": good}}))
    assert r.deployment_status("d1")["status"] == "SUCCESS"
    r, _ = rw((200, {"data": {"deployment": dict(good, serviceId="other")}}))
    with pytest.raises(R.RailwayReadError):
        r.deployment_status("d1")
    r, _ = rw((200, {"data": {"deployments": {"edges": [{"node": dict(good, environmentId="prod-env")}]}}}))
    with pytest.raises(R.RailwayReadError):
        r.latest_deployment()


def test_deployment_logs_completeness_and_foreign_lines():
    line = {"timestamp": "2027-01-04T15:17:09Z", "message": "m", "severity": "info", "tags": {"deploymentId": "d1"}}
    r, w = rw((200, {"data": {"deploymentLogs": [line, line]}}))
    out = r.deployment_logs("d1", "2027-01-04T15:15:00Z", "2027-01-04T17:20:00Z", limit=10)
    assert out["complete"] and out["count"] == 2
    v = w.calls[0]["variables"]
    assert v == {"d": "d1", "s": "2027-01-04T15:15:00Z", "e": "2027-01-04T17:20:00Z", "l": 10}
    r, _ = rw((200, {"data": {"deploymentLogs": [line] * 10}}))
    assert r.deployment_logs("d1", "a", "b", limit=10)["complete"] is False        # possibly truncated
    other = dict(line, tags={"deploymentId": "d2"})
    r, _ = rw((200, {"data": {"deploymentLogs": [line, other]}}))
    out = r.deployment_logs("d1", "a", "b", limit=10)
    assert out["complete"] is False and out["foreign_lines"] == 1
    with pytest.raises(R.RefusedLocally):
        rw()[0].deployment_logs("d1", "a", "b", limit=10 ** 6)


def test_new_reads_are_allowlisted_and_no_allowlisted_name_mutates():
    for name in ("project_token", "latest_deployment", "deployment_status", "deployment_logs", "test_variables"):
        assert name in RAILWAY_READS
    assert "upsert_test_variables" not in RAILWAY_READS
    assert not [n for n in RAILWAY_READS for m in MUTATION_WORDS if m in n]


def test_queries_match_the_public_schema_operation_names():
    """Names/argument names checked against Railway's public CLI schema snapshot (sha256 in
    module doc). Checked on the query strings the adapter actually sends."""
    sent = []
    ok = {"data": {"projectToken": {"projectId": P, "environmentId": T.environment_id},
                   "deployments": {"edges": []}, "variables": {},
                   "deployment": {"id": "d1", "serviceId": T.bot_service_id, "environmentId": T.environment_id},
                   "deploymentLogs": [], "variableCollectionUpsert": True}}
    r = R.RailwayStaging(TOKEN, T, P, post=lambda u, t, b: sent.append(b["query"]) or (200, ok))
    r.project_token(); r.latest_deployment(); r.deployment_status("d1")
    r.deployment_logs("d1", "a", "b", limit=10); r.test_variables(); r.upsert_test_variables(VALUES)
    text = " ".join(sent)
    for op in ("projectToken{projectId environmentId}", "deployments(first:1,input:{projectId:$p,",
               "deployment(id:$id)", "deploymentLogs(deploymentId:$d,startDate:$s,endDate:$e,limit:$l)",
               "$s:DateTime", "variables(projectId:$p,environmentId:$e,serviceId:$s)",
               "variableCollectionUpsert(input:$i)", "VariableCollectionUpsertInput!"):
        assert op in text, op
