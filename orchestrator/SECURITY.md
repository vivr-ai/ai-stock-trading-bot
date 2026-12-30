# Security and permissions assessment (corrected in Phase 3A, 30 Dec 2026)

Each control is labelled **platform** (enforced by Railway, Alpaca or Postgres),
**application** (enforced only by this orchestrator's code and CI), or **none**
(residual risk). Nothing here is claimed as platform-enforced least privilege.

> **A separate security decision is required before any credential or
> infrastructure is provisioned.** No token, role, service, volume, check or
> notification channel exists yet.

## Railway project token (proposed, not created)

Source: Railway documentation (Public API token types; "Using project tokens";
`railway logs`; RailQL observability). Not yet verified with a real token.

| What the staging project token can do | Control |
|---|---|
| Reach only one environment of one project (staging `19062fd5-…`, env `9e38c5ee-…`); not production, not other projects | **platform** |
| Run RailQL observability queries | **cannot** (platform: needs an account/workspace token) |
| **Read build and deployment logs** (`railway logs` / `deploymentLogs`) | **can** — platform-permitted |
| **Deploy and redeploy services** in the staging environment | **can** — platform-permitted |
| **Read and write variables of every service in that environment, including secrets** (the bot, the staging database service if it lives there, and the orchestrator itself) | **can** — platform-permitted |
| Be limited to one service, to three variables, or to read-only | **not available** (no such scope found in the docs) |

Correction to Phase 2: the Phase 2 note said the token "cannot run log queries".
That is true only of RailQL observability queries; **deployment logs are readable
with a project token**.

Application-level safeguards (not Railway permission boundaries):
* `railway_api.py` refuses writes unless the key set is exactly the three test
  variables with pattern-checked values, and the target is the staging project id.
* Variable reads return only the three test names. The full variable map,
  including secrets, does arrive in memory and is discarded; it is never logged.
* The module contains no redeploy, restart or delete calls. `--dry-run` wraps the
  adapter in an allowlist proxy that exposes only `latest_deployment` and
  `test_variables`.
* The production project id is refused by the CLI.

**Residual risk (none):** a code change, a bug, or a leaked token could change any
staging variable or redeploy any staging service. Mitigations are review, the pinned
commit, CI and tests, not platform permissions.

## Alpaca paper keys

* The staging paper keys (account `*****N70Z`) **do not have read-only permissions**.
  Alpaca offers no read-only API key scope; the keys can place, replace and cancel
  orders on the paper account.
* GET-only behaviour is enforced **in orchestrator code and CI only** (application):
  one HTTP function with `method="GET"`, paper base URL pinned, `/v2/` paths only;
  a CI static test fails if write verbs or order-function names appear; the N70Z
  account guard runs before any other read.
* It is **not** enforced by the credentials and **not** by a network egress
  restriction (Railway has no egress filter here).
* Alpaca OAuth scopes as a narrower route: not investigated, not claimed.

## Database

* Proposed `orchestrator_ro` role (SELECT on named tables,
  `default_transaction_read_only`, timeouts) in `sql/proposed_roles.sql`: **not
  applied**. It would be a platform control once created.
* Application: read-only session settings and a SELECT/WITH-only guard on every query.
* No orchestrator tables are needed: run state lives on the orchestrator's volume.

## Notifications

* The Telegram bot token is never logged or included in message text (tested).
* Healthchecks `/fail` is the fallback channel. Nothing is configured; `ORCH_NOTIFY` is off.
* `--dry-run` never constructs a notifier; every notifier attribute is refused.

## Bot candidate

* d3befa1 is unchanged: the git tree of `bot/` and the blob of `main.py` are identical to
  d3befa1. The branch adds only `orchestrator/`, `tests/orchestrator/`, L21/Gap C tests and
  `.github/workflows/tests.yml`.
