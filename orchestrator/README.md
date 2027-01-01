# Staging test orchestrator (reconciled Phase 4, 1 Jan 2027 — NOT DEPLOYED)

Runs approved staging scenarios (initial batch: T6, then L24; T4 excluded, T5 deferred) against the **staging** bot
(`trading-bot-staging`, pinned d3befa1) one at a time, unattended, and produces
evidence. It never trades: Alpaca access is GET-only (application-enforced; the paper
keys themselves are NOT read-only), DB access is read-only, and its only write is the
three staging test-control variables (an application allowlist, not a Railway permission
boundary; see SECURITY.md). Batch scope, timing and evidence classes: BATCH_AND_EVIDENCE.md.

## Status

| Part | State |
|---|---|
| Code, tests, schema definitions, docs, CI workflow | **Implemented** on branch `staging-orchestrator` (Phase 3C stages 1a–6, Phase 3D, Phase 4 SQL fix); CI green on every commit |
| Railway service, token, volume, cron | **Proposed** — not created. Settings in OPERATIONAL_HANDOVER.md (dashboard settings; Railway Config as Code is no longer available for new services) |
| `orchestrator_ro` DB role (`sql/proposed_roles.sql`) | **Proposed** — not applied |
| Healthchecks check for the orchestrator | **Proposed** — not created |
| Telegram notifications | Adapter implemented, **not configured** (`ORCH_NOTIFY` off) |
| Operator recovery guide | OPERATOR_RECOVERY_GUIDE.md (replaces the 27 Nov T1 instructions for the orchestrator) |
| Operational handover (Phase 4) | OPERATIONAL_HANDOVER.md |
| `run` command | Refuses unless `ORCH_LIVE=1` (never set) |
| `run --dry-run` | **Implemented**: read-only report; ignores ORCH_LIVE; allowlist proxies make writes unreachable |
| Batch manifest | **No final hash.** `manifests/example_batch.json` is an example (placeholder expiry) |
| Railway GraphQL operations | Validated offline against Railway's public CLI schema (6/6 valid); not yet exercised live with the orchestrator's own token. Project-token write permission unresolved (R1) |
| Gate A decision register (operator summary) | GATE_A_DECISION_REGISTER.md |
| Risk register (detail and history) | RISK_REGISTER.md |
| CRITICAL alert and human-response policy (proposed) | OPERATIONS_POLICY.md |

## Modules

| File | Role |
|---|---|
| `manifest.py` | Immutable batch manifest; canonical SHA-256 must equal the approved hash; validation refuses weakening (dropped criteria, reused ids, wrong account, missing stop condition, `until=` in request, >2 per session) |
| `specs.py` | Per-scenario criteria, each tagged with its evidence class: BROKER, JOURNAL, INVARIANT, LOG |
| `engine.py` | Sequential executor: preflight → one activation → broker-first monitoring → cleanup → verification → outcome |
| `runstate.py` | Append-only fsync'd JSONL on the orchestrator's own volume (survives restarts and the T5 DB outage); implied stops; closure records |
| `volume.py` | Stage 1a: fail-closed persistent-volume identity check (mount id, mount point, device, sentinel) and `init-volume` |
| `outbox.py` | Stage 2/4: notification journal, conditions, reconciliation, retries, cadence (CRITICAL repeats every run; Category A one silent reminder per session day), closure validity |
| `heartbeat.py` | Stage 5: liveness and throttled progress pings, phase deadlines; schedule arithmetic |
| `admin.py` | Stage 4: `close-batch` (attended, operator-attested) and `ack-alert` (record only) |
| `alpaca_ro.py` | GET-only paper Alpaca client with the N70Z account guard |
| `db_ro.py` | Read-only Postgres reader (read-only session + SELECT-only guard; per-connection 25 s deadline, Stage 1b) |
| `railway_api.py` | Staging-only adapter; reads deployments and the three test variables; writes only those three |
| `verify.py` | Criteria evaluation; protection-gap calculation reproduces the accepted T2 (7.172009 s) and T3 (7.329809 s) values |
| `notify.py` | Everything immediate (the waking-hours queue was removed, D3): CRITICAL with sound + Healthchecks `/fail`; ACTION_REQUIRED silent Telegram only; Healthchecks success pings come from `heartbeat.py` |
| `evidence.py` | JSON evidence per scenario on the volume plus chunked `ORCH_EVIDENCE` log lines |
| `nyse.py` | Eligible sessions (2026–27 holidays, early closes), slots, bot cycle times |
| `lock.py` | R5: exclusive flock on the volume, taken before any state is read and held for the whole run; released by the kernel on crash |
| `runner.py` | The only safe run order: storage guard → lock → read state → build adapters → closure → outbox → recovery gate → run; exit codes 0/3/4/5/6/7/8 (full table: OPERATOR_RECOVERY_GUIDE.md section H) |
| `dryrun.py` | Read-only dry run: manifest/hash, config names, schedule, plan, run state, guards and preflight through allowlist proxies |

## Rules the engine enforces

* Slot k of a session is used only by that session's k-th scenario (10:15, 13:15 ET). Preflight must start within 60 s of slot − 10 min; activation within 60 s of the slot. A later scenario needs the previous one PASS with cleanup verified before its preflight start, else it is deferred to the next session.
* R4: before any scheduling, an activated scenario without a terminal outcome (or a torn run-state record) halts the process with CRITICAL. It records a `recovery_halt` event and journals the alert; no Railway, broker or database call, exit 4. A human must review.
* R8: Railway errors are classified per Railway's documented semantics. An unanswered or 200-with-errors mutation is ambiguous, never "failed"; nothing is retried; read-back is required.
* R16: every variable write is preceded by a fresh, identity-checked read; no no-op write is ever sent; `cleanup_verified` needs deployment, lease, paused and broker-flat evidence; an activation that Railway confirmed but no read has verified can never be PASS. FIXED — CI validated at 9030a20 (run 52890436532); see RISK_REGISTER.md.
* One activation per scenario, ever. An intent without a recorded result (crash) is AMBIGUOUS → CRITICAL, never retried.
* No variable write (= redeploy) while a position or working exit order exists.
* The next scenario starts only after PASS and verified cleanup. FAIL, INCONCLUSIVE, NOT_RUN, CRITICAL or any implied stop stops the batch for good (exit 8 on later runs) until `close-batch`; testing continues only under a new batch id.
* T4 is refused (`runnable_unattended=False`) and excluded from the initial batch (reviewer option C).
* INVARIANT criteria (T6-8, T6-9) are INCONCLUSIVE unless listed in the manifest's `accepted_invariant_criteria`.
* LOG criteria (T5-6) are INCONCLUSIVE: no validated log-evidence mechanism exists yet, so T5 is deferred. A Claude summary is never evidence.

## Commands

```
python -m orchestrator validate --manifest orchestrator/manifests/example_batch.json
python -m orchestrator run --manifest orchestrator/manifests/example_batch.json --dry-run
python -m orchestrator init-volume --root <mount> --confirm-root <mount>          # attended, once
python -m orchestrator close-batch ...                                            # attended, TTY; see the guide
python -m orchestrator ack-alert ...                                              # records only
REQUIRE_PG=1 python -m pytest -q
```
