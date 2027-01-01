# Security and permissions assessment (updated Gate A, 31 Dec 2026; reconciled Phase 4, 1 Jan 2027)

Each control is labelled:
* **platform**: enforced by Railway, Alpaca or PostgreSQL;
* **application**: enforced only by this orchestrator's code;
* **test**: enforced by CI;
* **operational**: a human procedure;
* **none**: residual risk.

Nothing here is claimed as platform-enforced least privilege unless it says platform.

> **A separate security decision is required before any credential or infrastructure is
> provisioned.** No token, role, service, volume, check, OAuth app or notification channel exists.
> See GATE_A_DECISION_REGISTER.md for the open decisions and RISK_REGISTER.md for the detail.
> R16 (mutation safety) is fixed and CI-validated at 9030a20; that is not a deployment approval.
> Phase 3C/3D/4 code is CI-validated through 027a849. Still no token, role, service, volume, check,
> OAuth app or channel exists (re-checked read-only on 1 Jan 2027: the staging project has only
> `ai-stock-trading-bot` and `Postgres`).

## Railway project token (proposed, not created)

Documented, and checked again in Phase 3B1:
* **Platform.** Scoped to one environment of one project (staging `19062fd5-…`, env
  `9e38c5ee-…`); it cannot reach production or other projects.
* **Platform, can.** Read build and deployment logs, and deploy or redeploy, in the staging
  environment (docs: `cli/deploying`, "Using project tokens").
* **Cannot.** Run RailQL observability queries (these need an account or workspace token).
* **Can (per a Railway guide).** "Access all the environment variables associated with a
  specific project and environment". That means reading every service's variables in staging,
  **including secrets**: the bot's full-access N70Z Alpaca paper keys, the staging DB password
  and the staging Telegram token.
* **No narrower scope is documented.** There is no per-service, per-variable, read-only, IP or
  expiry restriction.

**R1: variable WRITE permission is unresolved.**
* `cli/deploying.md` says project tokens "can only perform deployment-related actions".
* The CLI and GitHub-Actions guides describe project tokens as covering project-level actions
  and variables.
* Railway's public CLI source (v5.90.6) sends `railway variable set` as the same
  `variableCollectionUpsert` mutation with a `Project-Access-Token` header and does not block
  project tokens. This shows intent, not server permission.
* Not proven until an approved, attended, idempotent probe is run (RISK_REGISTER.md, gate 4).
* Phase 4 research: community reports conflict. One Railway Central Station post reports project
  tokens getting "Not Authorized" on `variableCollectionUpsert` and `serviceInstanceRedeploy`;
  the Railway API page lists project tokens for "Deployments, service-specific automation". Neither
  is authoritative for this token. **A "no" answer is a realistic outcome** and would mean the
  orchestrator cannot arm tests (fallback: a human arms each test; never a broader token).

Application safeguards. None of these is a Railway permission boundary:
* Writes are refused unless the key set is exactly the three test variables with
  pattern-checked values, and the target is the staging project id. The production project id
  is refused.
* Variable reads keep only the three test names. The full map, secrets included, is discarded in
  memory and never logged.
* There are no redeploy, restart, delete or `replace=true` calls. The mutation always sends
  `replace: false`, and default deploy behaviour is kept (no `skipDeploys`), because activation
  needs the bot restart.
* `--dry-run` exposes only allowlisted reads: projectToken, deployments, deployment,
  deploymentLogs, variables.
* Error classification (R8) never treats an unanswered or 200-with-errors mutation as failed.
  It never retries, and always reads back.

**R2 — ACCEPTED BY OPERATOR (31 Dec 2026), subject to re-audit.**
* The operator manually audited the production (`adaptable-hope`) and staging
  (`trading-bot-staging`) Railway variables and attests that no production credentials are in
  staging.
* This is an operator attestation, not verified by Claude. The token's staging-wide reach
  remains a consciously accepted residual risk.
* Re-audit before production goes LIVE and whenever production or shared credentials change.
* Production LIVE credentials must never be copied into staging.
* Production PAPER credentials are production credentials and stay segregated too.
* See RISK_REGISTER.md. This does not prove the token's permissions; R1 stays open.

**Residual (none):** a bug, a code change or a leaked token could change any staging variable,
redeploy any staging service, or read the staging secrets. The mitigations are review, the
pinned commit, CI and token rotation after the batch; none of them is a platform permission.

## Alpaca credentials

* The **Trading API paper keys** (account `*****N70Z`) **are not read-only**. No permission
  setting is documented for them; they can place, replace and cancel orders.
* Read-only / custom key permissions exist only in Alpaca's **Broker API** credential management.
  They are not available to this account type.
* **Preferred future design: read-only OAuth (UNVERIFIED end to end).** Alpaca documents that
  omitting `scope` assumes read-only access, that `env=paper` limits the grant to a paper
  account, and that `trading` is the scope for placing, cancelling or modifying orders. This
  would be a broker-enforced read-only credential. It requires:
  * registering an Alpaca Connect app (documented with an application-review step);
  * a whitelisted redirect URI;
  * a one-time authorisation by Vivek;
  * a server-side code exchange with the client secret.

  Not documented: token expiry, refresh, revocation, the exact set of read-only endpoints, and
  that a trading call without the scope is refused. None of it is tested, and no order may be
  placed to test it.
* Today, GET-only behaviour is enforced **in orchestrator code and CI only**:
  * one HTTP function, `method="GET"`;
  * the paper base URL pinned;
  * `/v2/` paths only;
  * the N70Z guard first;
  * a static CI test.

  It is not enforced by the credentials, and not by a network egress restriction (none is
  documented for Railway).
* **Residual even with OAuth.** The staging bot's full-access keys stay in the staging
  environment, where the Railway project token can read them (above). OAuth removes the
  orchestrator's own ability to trade; it does not remove that exposure.

## Database (proposed `orchestrator_ro`, not created)

* **Platform (once created):**
  * `sql/proposed_roles.sql` grants CONNECT, USAGE on public, and SELECT on exactly the 11
    tables `db_ro.py` reads;
  * no write privileges, memberships, sequences or elevated attributes;
  * an expiring login; connection limit 3.
* **Session (not a boundary):** `default_transaction_read_only`, timeouts and the search_path
  pin.
* **Application:** the SELECT/WITH-only guard in `db_ro.py`.
* **Test:** `tests/orchestrator/test_db_role_pg.py` applies the role to the bot's real schema on a
  throwaway local PostgreSQL 16 cluster. It shows that every reader query works and that writes
  and CREATE are refused by privilege even with read-only mode switched off.
  `sql/verify_orchestrator_ro.sql` is the read-only check for the real staging DB (not run).
  Phase 4 fixed it so the pre-provisioning run completes (before the fix, V4 aborted the
  transaction when the role did not exist, and V5–V14 returned nothing).
* **Decisions recorded in the SQL file** (DB-wide, not applied): PUBLIC CREATE on public before
  PG15; PUBLIC TEMPORARY; PUBLIC EXECUTE and SECURITY DEFINER functions; RLS.

## Process safety

* **R5 lock.**
  * Platform: Railway documents that replicas cannot be used with volumes, and that it
    prevents multiple deployments from being active and mounted at once.
  * Application: `lock.py` takes an exclusive flock on the volume before any state is read, held
    for the whole run, which covers every process inside the container. The kernel releases it
    on crash.
  * Test: real multi-process tests.
* **R4 recovery gate (application).** An activated scenario with no terminal outcome halts the
  process with CRITICAL before any scheduling decision. It records a `recovery_halt` event and
  journals the alert, and makes no Railway, broker or database call. A notification that was not
  delivered is reported as not delivered, and the process exits 4.
* **Storage guard (application, Stage 1a).** The state volume's mount identity, mount point,
  device and sentinel are checked before the lock or any state is read; any doubt exits 7 with
  nothing read, written or called. State I/O goes through the validated directory descriptor.
* **Platform caveat (Phase 4 research).** Railway documents that cron skips a tick while the
  previous run is active, but a Railway employee acknowledged that the skip "isn't currently
  happening" (Central Station, undated, not stated as fixed). Whether overlapping cron runs can
  mount the same volume is undocumented. The flock covers one container only. See R5.

## Notifications

* The Telegram token is never logged or included in message text (tested). Healthchecks `/fail`
  is the second channel.
* Nothing is configured; `ORCH_NOTIFY` is off. `--dry-run` never constructs a notifier.
* Healthchecks ping URLs are secrets too (anyone holding one can send signals to the check).

## Bot candidate

* d3befa1 is unchanged: the bot/ tree and main.py are identical to d3befa1, and this is checked
  in the reports.
