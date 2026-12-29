# Staging test orchestrator (Phase 2 build — NOT DEPLOYED)

Runs approved staging scenarios (T6, L24, T4, T5) against the **staging** bot
(`trading-bot-staging`, pinned d3befa1) one at a time, unattended, and produces
evidence. It never trades: Alpaca access is GET-only, DB access is read-only,
and its only write anywhere is the three staging test-control variables.

## Status

| Part | State |
|---|---|
| Code, tests, schema definitions, docs, CI workflow | **Implemented** on branch `staging-orchestrator` |
| Railway service, token, volume, cron | **Proposed** — not created |
| `orchestrator_ro` DB role (`sql/proposed_roles.sql`) | **Proposed** — not applied |
| Healthchecks check for the orchestrator | **Proposed** — not created |
| Telegram notifications | Adapter implemented, **not configured** (`ORCH_NOTIFY` off) |
| `run` command | Refuses unless `ORCH_LIVE=1` (never set in Phase 2) |
| Railway GraphQL operation names | To be confirmed in Phase 3 against the API |

## Modules

| File | Role |
|---|---|
| `manifest.py` | Immutable batch manifest; canonical SHA-256 must equal the approved hash; validation refuses weakening (dropped criteria, reused ids, wrong account, missing stop condition, `until=` in request, >2 per session) |
| `specs.py` | Per-scenario criteria, each tagged with its evidence class: BROKER, JOURNAL, INVARIANT, LOG |
| `engine.py` | Sequential executor: preflight → one activation → broker-first monitoring → cleanup → verification → outcome |
| `runstate.py` | Append-only fsync'd JSONL on the orchestrator's own volume (survives restarts and the T5 DB outage) |
| `alpaca_ro.py` | GET-only paper Alpaca client with the N70Z account guard |
| `db_ro.py` | Read-only Postgres reader (read-only session + SELECT-only guard) |
| `railway_api.py` | Staging-only adapter; reads deployments and the three test variables; writes only those three |
| `verify.py` | Criteria evaluation; protection-gap calculation reproduces the accepted T2 (7.172009 s) and T3 (7.329809 s) values |
| `notify.py` | CRITICAL immediate; ACTION REQUIRED queued to 07:00–21:00 Brisbane; PASS silent; Healthchecks `/start`, ping, `/fail` |
| `evidence.py` | JSON evidence per scenario on the volume plus chunked `ORCH_EVIDENCE` log lines |
| `nyse.py` | Eligible sessions (2026–27 holidays, early closes), slots, bot cycle times |

## Rules the engine enforces

* One activation per scenario, ever. An intent without a recorded result (crash) is AMBIGUOUS → CRITICAL, never retried.
* No variable write (= redeploy) while a position or working exit order exists.
* The next scenario starts only after PASS and verified cleanup. FAIL, INCONCLUSIVE, NOT_RUN or CRITICAL stops the batch for good.
* T4 is refused (`runnable_unattended=False`) until the kill_at re-fire finding is decided.
* INVARIANT criteria (T6-8, T6-9) are INCONCLUSIVE unless listed in the manifest's `accepted_invariant_criteria`.
* LOG criteria (T5-6) are INCONCLUSIVE until confirmed by the Claude reporter from service logs.

## Commands

```
python -m orchestrator validate --manifest orchestrator/manifests/example_batch.json
python -m pytest tests/orchestrator tests/test_l21_coverage.py -q
```
