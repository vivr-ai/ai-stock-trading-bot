# Security and permissions assessment (Phase 2)

Each statement is marked **platform** (enforced by Railway/Alpaca/Postgres),
**code** (enforced only by this code), or **none** (residual risk).

## A. Railway token

* Proposed: a Railway **project token** scoped to `trading-bot-staging` / its one environment.
* **Platform:** cannot reach other projects (production is a separate project) or other environments.
* **Platform:** cannot run log/observability queries (so log evidence goes to the Claude reporter).
* **None:** inside staging the token *can* change any variable, redeploy, restart or remove any staging
  service, and read every staging variable including secrets. Railway offers no per-variable or
  read-only token scope that we know of; this is not claimed.
* **Code:** writes refused unless the key set is exactly the three test variables, values pass a pattern
  check, and the target project id equals the staging id (`19062fd5-…`). Variable reads return only the
  three test names; the rest of the response is discarded in memory and never logged.
* **Code:** no redeploy / restart / delete calls exist in the module.

## B. Alpaca

* Alpaca paper API keys have **no read-only scope** (platform). The staging keys could place orders.
* **Code:** one HTTP function, `method="GET"` only, base URL pinned to paper, `/v2/` paths only;
  a static test fails the build if POST/DELETE/PATCH/PUT or submit/cancel/replace/close names appear.
* **Code:** account guard (suffix N70Z) must pass before any other read.
* **None:** Railway has no egress filtering, so a code change could add writes. Mitigation: pinned
  commit in the manifest, review of the branch, CI static test. Alpaca OAuth scopes as a possible future
  isolation route: **to be investigated, not claimed.**

## Database

* **Proposed** `orchestrator_ro` role, SELECT on named tables, `default_transaction_read_only`, timeouts (not applied).
* **Code:** read-only session settings and a SELECT/WITH-only guard on every query.
* No orchestrator tables: run state lives on the orchestrator volume.

## Notifications

* Telegram bot token is never logged or included in message text (tested).
* Healthchecks `/fail` is the fallback channel if Telegram fails.

## Bot candidate

* d3befa1 is unchanged. The branch adds only `orchestrator/`, `tests/orchestrator/`,
  `tests/test_l21_coverage.py` and `.github/workflows/tests.yml`.
