# Operational safety remediation plan: DESIGN ONLY (rev. 4, Phase 3B5D, 1 Jan 2027)

> **Status update (Phase 4, 1 Jan 2027): this design record is now IMPLEMENTED — NOT EXTERNALLY
> VALIDATED.** Stages 1a–6 were implemented in Phase 3C (8c98e32, ba919f9, 1be3b13, 9c5e2e4,
> c99a922, e62479e, 4cc169e), with operator decisions D1–D8; Phase 3D (9e8557f) and Phase 4
> (027a849) corrected defects. Every commit passed CI. D6 chose exit 0 for a closed batch (9 is
> not used). The text below is kept unchanged as the design record; where it says "nothing is
> implemented", read it as describing the state on 1 Jan 2027 before Phase 3C. Platform items
> marked [P] remain unvalidated (RISK_REGISTER.md, Phase 4 findings; note that Railway Config as
> Code can no longer be used for a new service).

**Nothing in this document is implemented or validated.** Revision 4 supersedes rev. 3
(Phase 3B5C), rev. 2 (Phase 3B5B) and rev. 1 (Phase 3B5A).

**GATE A: NOT PASSED. GATE B: NOT STARTED.** Baseline: `staging-orchestrator` @ `9030a20`.

Statement labels:
* **[V]** verified: code read, or observed by running local code or tools in the workspace;
* **[C]** code finding;
* **[P]** platform assumption, not validated;
* **[R]** recommendation;
* **[D]** operator decision.

Risk statuses are unchanged:
* R16 FIXED — IMPLEMENTATION AND CI VALIDATED;
* R4 and R8 FIXED;
* R2 ACCEPTED — OPERATOR ATTESTATION;
* R1 and R7 OPEN — EXTERNAL VALIDATION;
* R3, R5, R6, R9 and R13 OPEN — OPERATOR APPROVAL REQUIRED.

## 0. Changes in rev. 4
| # | Question left open by rev. 3 | Rev. 4 resolution |
|---|---|---|
| A | Python runtime: local and CI use 3.13; `.python-version` says 3.12; Railway is unknown | Runtime audit (§1A). `.python-version` is the only version pin in the repository. Nixpacks is the configured builder. **The actual Railway runtime stays [P], a Gate B item.** No 3.12 incompatibility found in the proposed design. Recommended strategy: one version everywhere, with CI covering it |
| B | The process-global `set_wait_callback` could affect other database users | Repository audit (§7.1). The bot and ten test files use psycopg2, and CI runs them in **one** pytest process with the orchestrator tests, so a global callback could leak. **Replaced** by per-connection asynchronous mode (`async_=1`) with a local `select()` loop. Nothing global changes |
| C | `close-batch` timestamps were operator-supplied | The command **generates** each timestamp when the operator confirms interactively. No supplied timestamps are accepted. A 10-minute window covers all three confirmations. Still an operator attestation, not verification (§6.3) |
| D | F7 had no exact stage | F7 is **Stage 1b**: its own commit and CI run; no dependencies; a prerequisite for Stages 2–5. Tests, fault injection and rollback are specified (§7.1, §9) |
| E | The Stage 2 interim was a one-line caveat | New §4.4: the minimum Stage 2 safety effect versus the later guarantees, plus an explicit prohibition list |
| F | Operator decisions were a plain list | §13 is a table: decision, recommendation, consequence of choosing differently, and what each blocks |
| G | New finding F10 | The repository-wide `railway.toml` would also apply to an orchestrator service built from this repository unless overridden. It sets `startCommand = python main.py`, a schema-writing `preDeployCommand` and `ON_FAILURE` restarts. This must be resolved before any provisioning (§1A, §11) |

## 0a. Changes in rev. 3 (kept for history)
| # | Issue in rev. 2 | Rev. 3 resolution |
|---|---|---|
| A | "Last matching mountinfo line = top-most mount" is not guaranteed; `os.path.ismount` was used as a rejection criterion although it cannot detect same-filesystem bind mounts | The mount entry is selected **by the opened directory's own mount id** (`/proc/self/fdinfo/<fd>` → `mnt_id`), not by line order. The top-most check uses parent ids. `st_dev` is compared through `os.major` / `os.minor`. `ismount` is informational only |
| B | "Earliest unresolved event = the condition" could hide a later, more serious event | **One condition per alert-generating source event**, with deterministic grouping only for identical repeated R4 halts |
| C | Severity and category were mixed; the cadence was ambiguous | Two independent attributes, both immutable. **CRITICAL is never downgraded.** One complete cadence table |
| D | `statement_timeout` was treated as if it bounded the client | Four separate mechanisms. A client-side deadline via psycopg2's wait callback |
| E | Two flags versus three statements | An exact `close-batch` contract: three attestations, administrative closure, every open condition listed |
| F | The F9 implied-stop set was incomplete | Audit of every stop site. **New F9b:** a non-PASS `outcome` (e.g. NOT_RUN) is terminal for R4, so a crash before `batch_stopped` could let the *next scenario* start. A complete implied-stop rule; the Stage 2 / Stage 4 boundary is defined |
| G | "≥ 930 passing" alone | Exact per-stage CI acceptance criteria |

## 1. Findings carried forward and new
* **[V]** Gaps 1–6 (rev. 1 §2) and F7–F9 (rev. 2) are re-confirmed in the code.
* **[V] F9b (new):**
  * `engine.py` L383 appends `outcome NOT_RUN` and L496 appends `not_entered` + `outcome NOT_RUN`,
    each before raising `StopBatch(ACTION_REQUIRED)`;
  * `NOT_RUN` is in `TERMINAL_OUTCOMES`, so `incomplete_activations()` (R4) ignores that scenario;
  * a crash before `_stop` writes `batch_stopped` leaves `RunState.batch_stopped` as `None`;
  * a later invocation may then run the **next** scenario.
* **[V] Runtime facts** (checked locally only):
  * the workspace runs Python 3.13.18; CI pins `python-version: "3.13"`; the repository's
    `.python-version` is `3.12`;
  * `os.statx` / `STATX_MNT_ID` are **not available** in Python 3.13 here;
  * `/proc/self/fdinfo/<fd>` for an opened directory shows a `mnt_id:` line equal to the mount id
    (field 1) of its `/proc/self/mountinfo` entry (here 29 for `/`);
  * `os.path.ismount("/tmp")` is `False` here, as expected for a directory on the root filesystem;
  * psycopg2 2.9.13 with libpq 17.0 exposes `psycopg2.extensions.set_wait_callback` and
    `psycopg2.extras.wait_select`.
  * Which Python, kernel and libpq Railway runs is [P].

## 1A. Runtime and deployment configuration audit (rev. 4)
**Read-only checks run in Phase 3B5D:**
* listing of the build and deployment files in the repository root;
* the contents of `railway.toml`, `Procfile`, `.python-version` and
  `.github/workflows/tests.yml`;
* `python3.12` `ast.parse` of the 16 `orchestrator/*.py` files (no files written);
* `python3.12` presence checks for `os` features.

**Findings:**
* **[V] Files present:** `railway.toml`, `Procfile`, `.python-version`, `requirements.txt`.
  * **Absent:** `Dockerfile`, `nixpacks.toml`, `runtime.txt`, `pyproject.toml`,
    `.tool-versions`, `railpack.json`.
* **[V] `railway.toml`:**
  * `builder = "NIXPACKS"`;
  * `startCommand = "python main.py"`;
  * `preDeployCommand = ["python scripts/apply_schema.py && python scripts/notify_deploy.py"]`;
  * `restartPolicyType = "ON_FAILURE"`, `restartPolicyMaxRetries = 10`.
  * This is the **bot's** configuration.
* **[V] `Procfile`:** `worker: python main.py`.
* **[V] `.python-version` = `3.12`.** It is the only Python version pin in the repository.
* **[V] CI** runs `actions/setup-python` with `python-version: "3.13"`. CI therefore never
  exercises 3.12.
* **[P] What controls Railway's Python:**
  * the configured builder is Nixpacks;
  * by Nixpacks' public documentation (not re-verified in this phase), the Python version comes
    from a `NIXPACKS_PYTHON_VERSION` service variable if set, otherwise `.python-version`, then
    `runtime.txt`, then a builder default;
  * the repository cannot show whether a service variable overrides `.python-version`, or which
    3.12.x Nixpacks resolves.
  * **`.python-version` is the repository's intended version, but it is not proven to be what
    Railway runs.**
* **[V] 3.12 compatibility:**
  * all 16 orchestrator modules parse under Python 3.12.3;
  * every OS facility the design uses exists in 3.12: `os.O_NOFOLLOW`, `O_DIRECTORY`,
    `O_CLOEXEC`, `os.major`/`minor`, `os.fsencode`, `os.open` and `os.link` with `dir_fd`
    support;
  * `os.statx` is absent in both 3.12 and 3.13, and the design does not use it;
  * the psycopg2 asynchronous API used in §7.1 predates both versions.
  * **No demonstrable incompatibility.** The existing suite has never run on 3.12, though.
* **[C] F10:**
  * `railway.toml` is repository-wide config-as-code. A new orchestrator service built from this
    repository would, unless its own config file or service settings override it [P]:
    * start `python main.py` (the **bot**);
    * run `scripts/apply_schema.py` (**schema writes**) before each deploy;
    * restart on failure up to 10 times, re-raising R4 halts and alerts.
  * The orchestrator service must therefore get its **own** config: start command
    `python -m orchestrator run …`, **no** `preDeployCommand`, and a restart policy chosen under
    R5.
  * Part of R5 / Gate B provisioning. No configuration is changed in this phase.

**Recommended runtime strategy [R]** (no configuration changed):
* one Python minor version for local development, CI and Railway;
* add 3.12 to CI (a matrix of 3.12 and 3.13), or move CI to 3.12, so the version Railway is
  expected to run is the version tested.

**Gate B check:**
* read the orchestrator service's build log for the Python version Nixpacks installed, and the
  `python --version` the started process reports;
* confirm whether `NIXPACKS_PYTHON_VERSION` is set (by name only; values are not read);
* record the libpq version (`psycopg2.extensions.libpq_version()`) and the kernel version.

[D1] covers the CI change as part of the plan; the CI edit is its own commit.

## 2. Stage plan overview (unchanged order and dependencies)

| # | Stage | Depends on | Notes |
|---|---|---|---|
| 1a | Storage guard + `init-volume` | — | Own commit and CI run |
| 1b | **F7: DB timeouts (per-connection deadline)** | — | Own commit and CI run. **Prerequisite for 2–5.** Independent of 1a; either may land first |
| 2 | Notification outbox + **complete implied-stop rule (F9/F9b)** | 1a, 1b | — |
| 3 | Classification + routes + strict broker reads (F8) | 2 | — |
| 4 | Stopped-batch lifecycle, `close-batch`, optional `ack-alert` | 2, 3 | — |
| 5 | Heartbeat | 1a, 1b, **and the R5 decision** | — |
| 6 | New recovery guide + code references | 4 | — |

Still six stages: Stage 1 has two independent commits. Every commit has its own CI run. Unchanged recommendations, not decisions:
* cron is the preferred candidate, subject to validation;
* B1 only after a night-tested wake route;
* B3 is the interim restriction;
* B2 is not recommended as the Category B default.

## 3. Stage 1: storage guard (corrected mount validation)
**Configuration (operator-supplied; no Railway path is assumed):**
* `ORCH_VOLUME_ROOT`: the exact mount path the operator configured;
* `ORCH_VOLUME_ID`: the UUID from `init-volume`;
* `ORCH_STATE_DIR` must equal `ROOT/state`.

**`verify_state_storage()` sequence** (new `orchestrator/volume.py`), run first in `run_locked`:
1. **Syntax:**
   * absolute path; `os.path.normpath(root) == root`; no `.` or `..` components; no trailing
     `/`; ≤ 4096 bytes;
   * `root != "/"`.
2. **Open without symlinks:**
   * `fd = os.open("/", O_RDONLY|O_DIRECTORY)`;
   * then for each component,
     `fd = os.open(c, O_RDONLY|O_DIRECTORY|O_NOFOLLOW|O_CLOEXEC, dir_fd=fd)`;
   * any symlink gives `ELOOP` and a refusal. Traversal is impossible after step 1.
   * The result is `root_fd`.
3. **Mount id of the opened directory:**
   * read `/proc/self/fdinfo/<root_fd>` and parse `mnt_id:`;
   * if the file or field is missing or unparseable, **refuse** ("mount identity unavailable").
     Nothing is assumed.
4. **Select the mountinfo entry by id, not by order:**
   * parse `/proc/self/mountinfo`; split each line at the ` - ` separator;
   * the fields before it are mount id, parent id, `major:minor`, root, **mount point**,
     options, then optional fields;
   * decode **only** the 3-digit octal escapes `\040 \011 \012 \134` in the mount point;
   * select the entry **E with `mount id == mnt_id`**. If there is no such entry, refuse.
5. **Exact mount point:** the decoded mount point of E must equal `root` byte for byte
   (`os.fsencode`).
   * A plain directory on the container filesystem resolves to the mount id of `/` (or another
     parent mount), whose mount point differs, so it is **refused**.
6. **Top-most check (parent ids):** no other entry may have `parent id == E.mount id` **and**
   the same mount point. That would be a mount stacked on top of E.
   * Normally impossible, since the fd resolves through the top-most mount; it is a consistency
     check.
   * Failure means refuse.
7. **Device consistency:** `os.major(fstat(root_fd).st_dev)` and
   `os.minor(fstat(root_fd).st_dev)` must equal E's `major:minor`.
   * **Known limitation [P]:** on some filesystems (e.g. btrfs subvolumes, some overlay/FUSE),
     `st_dev` can differ from the mountinfo value. This check would then refuse a legitimate
     volume.
   * Design choice: fail closed. Gate B observes the real values. If they differ for Railway's
     volume type, the design is revisited, never loosened silently.
8. **`os.path.ismount(root)`:** recorded in the dry-run report as information only. **Not** a
   rejection criterion: Python documents that it cannot reliably detect same-filesystem bind
   mounts.
9. **Sentinel:**
   * `os.open(".orchestrator-volume", O_RDONLY|O_NOFOLLOW, dir_fd=root_fd)`;
   * `fstat`: a regular file, owned by the process uid, ≤ 4 KiB;
   * JSON `{"format": 1, "volume_id": ORCH_VOLUME_ID, ...}`.
   * Missing, wrong id, symlink or non-regular means refuse.
10. **State folder:**
    * `state_fd = os.open("state", O_RDONLY|O_DIRECTORY|O_NOFOLLOW, dir_fd=root_fd)`;
    * its fdinfo `mnt_id` must equal E's mount id: no separate mount on `state`.
11. **TOCTOU:**
    * all later file access (lock, run state, notification journal, evidence) is
      **relative to `state_fd`**;
    * immediately **after** the lock is acquired, steps 2–5 are repeated on the configured path;
    * the new root fd's `mnt_id`, `st_dev` and `st_ino` must equal the first `root_fd`'s;
    * this detects a remount or replacement at the path between check and lock. Refuse if not.

**Why `statx` is not used:** `STATX_MNT_ID` would give the same link as fdinfo `mnt_id`, but it
is not exposed by Python 3.12 or 3.13 [V, locally]. A `ctypes` syscall wrapper is **not**
proposed; fdinfo is sufficient, and absence of it fails closed.

**What this proves and does not prove:**
* It proves the opened state directory lives on a mount whose mount point is exactly the
  configured root, carrying this deployment's sentinel.
* It does **not** prove that the mount is a persistent Railway volume, or that it survives
  redeploys or restarts [P]. That stays a Gate B / platform validation: initialise, redeploy,
  confirm the sentinel and the mount persist.

**`init-volume --root R --confirm-root R`** (attended, one-time):
* runs steps 1–8 (it requires an exact, top-most mount);
* refuses if a sentinel exists (never overwrites, never adopts);
* refuses if anything exists other than a single `lost+found` that is an empty directory owned
  by uid 0 (any other entry: "unidentified contents; nothing changed");
* never formats, deletes or cleans;
* `mkdirat state` (0700), then fsync `state_fd` and `root_fd`;
* sentinel: `openat .orchestrator-volume.tmp` with `O_CREAT|O_EXCL|O_NOFOLLOW` (0600), write,
  fsync, `os.link(..., src_dir_fd=root_fd, dst_dir_fd=root_fd)` to the final name (fails if it
  exists), unlink the tmp file, fsync `root_fd`;
* prints the `volume_id` for the operator to configure;
* no orchestrator lock (there is no state yet); refuses if `state` exists.

**Failure behaviour:**
* exit 7;
* no lock file; no run-state or journal read or creation;
* **no adapter constructed** (no broker, Railway or DB call);
* banner: `FATAL CRITICAL - STORAGE VALIDATION FAILED (<step>) - prior activations cannot be
  ruled out; nothing read, written or called`;
* optional [D2]: one best-effort `UNJOURNALLED EMERGENCY ALERT` per channel. Its result appears
  only in the banner, as "provider accepted: yes/no — not durably recorded".

**Files:**
* `volume.py` (new);
* `runner.py`;
* `lock.py`, `runstate.py`, `evidence.py` (`dir_fd` support);
* `__main__.py`;
* `dryrun.py`.

**Must not change:** R4/R16 logic, the adapters, `bot/`, `main.py`.

## 4. Stage 2: notification outbox and the implied-stop rule

### 4.1 Event and condition model (approach A: one condition per source event)
* **Every new run-state event gets `event_id`** (uuid4). This is additive; old events are
  referenced as `legacy:<t>:<kind>:<line>`.
* **Alert-generating source events:**
  * `batch_stopped`;
  * every **implied-stop event** (§4.3);
  * `recovery_halt`;
  * and, in the notification journal only: `runstate_unreadable` (a fingerprint),
    `closure_invalid` (Stage 4).
* **Condition rule:** each source event creates **its own condition**, `condition_id =
  <batch>:<source event_id>`.
  * The single exception: repeated `recovery_halt` events (R4 appends one per invocation) map to
    the condition of the **first** `recovery_halt` with the **same** key `(sorted incomplete
    scenarios, torn_tail)`. A halt with a different key is a **new** condition.
  * An implied-stop event followed by its own `batch_stopped` maps both to **one** condition:
    the `batch_stopped` carries `stop_of=<implied event_id>`.
* **Why approach A rather than B (aggregation):**
  * nothing can be hidden behind an earlier condition, and each condition keeps its own
    immutable severity, category and acknowledgement;
  * there is no merge or escalation state machine to get wrong;
  * a new CRITICAL event is a new condition and alerts **immediately**;
  * the cost is possibly several messages in one tick, which is acceptable and labelled
    "condition k of n".

### 4.2 Outbox records and ordering
```
notify_intent {nid, attempt, condition_id, source_event_id, severity, category, route, invocation_id, t}
notify_result {nid, attempt, channel, status: accepted|failed|unknown, detail, t}
operator_ack  {ack_id, condition_id, note, operator, invocation_id, t}     (Stage 4, optional [D4])
```
* `nid = <condition_id>:initial` or `<condition_id>:repeat:<invocation_id>`.
* `detail` holds an HTTP status class or an exception type only; never a URL, token or body.
* The journal is `state/notify-<batch_id>.jsonl`: separate, append-only, fsync per record,
  torn-tail tolerant, opened via `state_fd`. Its failures never touch run state.

**Order:**
1. Append the source event to run state (fsync).
2. Reconcile: append any missing `initial` intent (fsync).
3. Call the providers.
4. Append the results (fsync).

**Reconciliation runs at every invocation** (precedence §6.2, step 5):
* derive all conditions from the durable sources;
* append an `initial` intent for each condition lacking one;
* the nids are deterministic, so running it N times gives one intent per condition.

| Crash point | Next invocation |
|---|---|
| Before 1 | Nothing recorded and nothing sent. Re-evaluated from scratch |
| Between 1 and 2 | Reconciliation creates the intent and delivers it |
| Between 2 and 3 | No result means `unknown`; re-attempted |
| During 3, or after acceptance but before 4 | `unknown`; re-attempted. A duplicate is possible, labelled `#<nid> attempt <n>` |
| A torn intent or result line | Ignored. The intent is recreated (same nid) or the result is treated as `unknown` |

`accepted` = the provider took the message. **Never** read as received, heard, seen or
acknowledged.

### 4.3 Implied stops (F9 + F9b): complete rule
**Rule [R]:**
* `RunState._apply` sets `stop_implied` when it loads any event in the set below that is **not
  followed** by a `batch_stopped` whose `stop_of` references it;
* `may_activate()` and `run_today` treat `stop_implied` exactly like `batch_stopped`.

**Severity and category:**
* the reconstructed severity is the stop site's severity if it is CRITICAL, otherwise CRITICAL
  (no broker evidence was persisted, so the category is B; §5);
* **no broker read is made for reconstruction.** It is purely from durable state and
  deterministic.

| Event (stop site) | Proves | Does not prove | Outcome uncertain? | Already covered by R4? | Implied stop |
|---|---|---|---|---|---|
| `mutation_refused` purpose=activation (L523) | No activation write was sent in this attempt; no `activation_intent` | The current control state (the read failed, or controls were armed outside the run) | Activation: certain, not sent. Controls: unknown | **No** (F9) | Yes, CRITICAL/B |
| `mutation_refused` purpose=cleanup | No cleanup write was sent | Control state; bot deployment | Cleanup: certain, not sent; controls may be armed | Yes (activation attempted, no outcome) | Yes, CRITICAL/B |
| `cleanup_unverified` (L577/609/634) | Cleanup evidence was insufficient | Whether the bot runs with cleared values | Yes | Yes | Yes, CRITICAL/B |
| `activation_contradicted` (L415) | A later read disagreed with confirmed values | Which values the bot runs | Yes | Yes | Yes, CRITICAL/B |
| `activation_result` result=ambiguous (L379, raise L387) | The write's outcome is unknown | Whether controls are armed | Yes | Yes | Yes, CRITICAL/B |
| `activation_result` result=not_applied + `outcome NOT_RUN` (L383) | The write definitely did not apply | — | No | **No** (F9b, terminal) | Yes, CRITICAL/B (fail-closed) |
| `not_entered` + `outcome NOT_RUN` (L496) | The test did not enter by expiry; cleanup ran | — | No | **No** (F9b) | Yes, CRITICAL/B |
| `outcome` FAIL / INCONCLUSIVE (`_verify_and_record`) | Verdict recorded | — | — | **No** (terminal) | Yes, the verdict's severity; with no evidence, CRITICAL/B |
| `preflight_blocked` (L246/256) | A preflight check failed | Broker state | — | No (nothing activated) | Yes, CRITICAL/B (fail-closed: a crash must not reverse the stop decision) |
| Stage 5 `phase_overrun` | A phase exceeded its deadline | Why | Yes | Depends | Yes, CRITICAL/B |

**Stop sites with no preceding event** are each safe without an implied stop:
* L232 "PASS but no cleanup verification": re-derived from state each time;
* stops after an activation without an outcome: R4.

**A static test pins every `raise StopBatch` site to one of four classes** (implied event, R4,
state-derived, terminal-outcome). A new site fails CI until it is classified.

**Stage 2 / Stage 4 boundary:**
* Stage 2 delivers the **complete safety effect**:
  * no activation and no scenario after any implied or recorded stop;
  * the reconstructed `initial` alert;
  * R4 unchanged.
* Stage 4 adds repeats, exit 8/closed, `close-batch` and `ack-alert`.
* **Interim limitation** (between Stage 2 and Stage 4): a stopped batch still exits 0 and sends
  only its initial alert, with no repeats. This is acceptable **only while unattended operation
  is prohibited**. See §4.4.

**Boundary acceptance tests (Stage 2):**
* for **each** row above: a run-state file ending with that event (simulated crash before
  `batch_stopped`), then `run_today` with the World fake. Assert:
  * zero `upsert_test_variables` calls;
  * no new `activation_intent`;
  * no preflight of another scenario;
  * status is a stop or an R4 halt;
  * exactly one reconstructed `initial` intent for the right condition (idempotent over 3
    runs);
* a file ending with `batch_stopped stop_of=X`: no second condition for X.

### 4.4 Stage 2 interim safety boundary (rev. 4)
**Stage 2 is NOT sufficient to authorise unattended operation.**

| | Minimum safety effect Stage 2 must deliver | Delivered only by later stages |
|---|---|---|
| Scenario safety | After **any** recorded stop or implied stop (§4.3 table, every row): no later activation, no scenario execution, no preflight of another scenario, no variable mutation, in any later invocation | — |
| R4 | Unchanged; an incomplete activation still halts CRITICAL | Closure-aware precedence (Stage 4) |
| Alerting | One durable, reconstructed `initial` alert per condition, retried while failed or unknown | Evidence-based category and severity (3); repeats and cadence (4); heartbeat and dead-man (5) |
| Exit code | May remain 0 for a stopped batch (interim) | Exit 8 and the closed code (4) |
| Recovery | — | `close-batch`, `ack-alert` (4); new guide (6) |

**Until all stages are accepted in CI, R5, R6 and R13 are approved, the external validations in
§12 have passed, and Gate A has passed:**
* **no** unattended orchestrator run;
* **no** staging activation through the orchestrator (attended or not), other than an explicitly
  separately approved test phase;
* **no** Gate A pass, and **no** Gate B start, on the strength of Stage 2;
* **no** deployment or operation that assumes Stage 2 is production-ready;
* **no** bypassing of any outstanding operator decision.

## 5. Severity, category and cadence (Stages 3 and 4)

**Two independent attributes, set once at the source event and never changed:**
* **Category** (broker evidence, §5.1): A, or B.
* **Severity** (event seriousness):
  * the final severity is **CRITICAL** if the site requested CRITICAL, **or** the site requested
    ACTION_REQUIRED and the category is B;
  * it is ACTION_REQUIRED **only** if the site requested ACTION_REQUIRED **and** the category is
    A.
  * There is therefore **no ACTION_REQUIRED/B**.
* **Immutable:** a CRITICAL is never downgraded by flat evidence. Later broker evidence,
  acknowledgement and closure never alter either attribute.

### 5.1 Classification (one function, `Engine._classify_stop`, used by every StopBatch path)
* **Reads (read-only):**
  * `verify_account()` must have passed in this invocation (`*N70Z`);
  * **strict** variants of `positions()` (`GET /v2/positions`) and `open_orders()`
    (`GET /v2/orders?status=open&nested=true&limit=500`).
* **Complete:**
  * HTTP 200 with a JSON **list** body (null, empty body or object means incomplete);
  * each element an object with `symbol` and `qty` (positions), or `id`, `status`, `symbol`
    (orders);
  * order count < 500 (500 means possibly truncated, so incomplete);
  * nested legs counted.
* **Fresh:** both reads completed within 60 s (monotonic) before the stop is recorded, in the
  same invocation.
* **Category A** only if complete, fresh, 0 positions and 0 open orders. Otherwise **B**,
  whatever protection is believed to exist.
* **Persisted** in `batch_stopped.evidence`:
  `{complete, positions, open_orders, read_started, read_completed, account, source}`.
* **Exempt:** storage-guard failure and implied-stop reconstruction make no reads; they are B by
  definition.

### 5.2 Routes [R] (actual wake capability unproven: R13 OPEN)
| Severity/category | Telegram | Healthchecks | Liveness success ping while open |
|---|---|---|---|
| ACTION_REQUIRED / A | Message, `disable_notification=true` (silent) [P] | No `/fail` | Yes |
| CRITICAL / A | Message with sound | `/fail` | **No** |
| CRITICAL / B | Message with sound | `/fail` (the intended wake route) | **No** |

**What each signal does and does not mean:**
* Telegram or Healthchecks HTTP acceptance = provider acceptance only.
* The silent flag removes sound only.
* Phone DND/Focus can silence any message.
* Wake capability is known **only** from an end-to-end night test of the chosen route.

### 5.3 Complete cadence table (per condition; each invocation = one in-window tick)
| Condition | On creation | Retries (any open condition) | Repeats | After `ack-alert` (only if D4 adopts it) | After valid closure |
|---|---|---|---|---|---|
| ACTION_REQUIRED / A | Initial, immediately | Each invocation: re-attempt every channel whose latest status for the latest attempt is failed/unknown | One silent Telegram reminder at the first invocation of each NYSE session day | No change (no repeats need reducing) | None |
| CRITICAL / A | Initial, immediately, routes above | As left | **Every invocation**, both channels, **regardless of acceptance** | Only if D4 approves: one Telegram reminder with sound per session day; Healthchecks stays down | None |
| CRITICAL / B | Initial, immediately | As left | **Every invocation**, both channels, regardless of acceptance | Only if D4 approves: as left | None |

**Rules (they apply to every row):**
* Provider **accepted** stops only the retry of that attempt, never a repeat.
* Provider **failed or unknown** means a retry at each invocation until accepted; at most one
  attempt per channel per invocation.
* An **acknowledgement** applies to exactly one `condition_id`. A new condition never inherits
  one. An acknowledgement never closes, resumes or changes severity or category.
* **Closure** ends the conditions it lists (§6.3). Conditions created later remain open.
* If D4 does **not** adopt `ack-alert`, the "Repeats" column applies until closure.

## 6. Stage 4: stopped batches, R4 and closure

### 6.1 Valid closure
A `batch_closed` event is valid only if **all** of these hold:
1. **No run-state event and no torn tail follows it.** Closed invocations write none.
2. Its `manifest` equals the approved sha256.
3. `closed_conditions` equals **every** condition open at that time.
4. `acknowledged_incomplete` equals `incomplete_activations()`.

### 6.2 Precedence per invocation
1. Storage guard. On failure: exit 7, special path.
2. `ProcessLock`. If held: exit 5, no read, no ping.
3. Load run state and the notification journal. Run state unreadable: `runstate_unreadable`
   condition, alert, exit 6.
4. **Valid closure:** terminal. Write nothing to run state; still serve any conditions created
   *after* the closure (journal only); exit with the closed code.
   * **Invalid closure:** a `closure_invalid` CRITICAL condition, then continue to step 5.
5. Outbox reconciliation (§4.2).
6. R4 (unchanged detection). Exit 4.
7. Recorded or implied stop: apply the cadence; no scenario, preflight or mutation; exit 8.
8. Normal flow.

### 6.3 `close-batch` contract (administrative closure; operator-attested, not independently verified)
```
python -m orchestrator close-batch --manifest F --approved-sha256 H \
  --close-conditions <id>[,<id>...] --reason "<text, ≥ 20 chars>" --operator "<identifier>" \
  [--acknowledge-incomplete-activation <sid> ...]
```
The command accepts **no timestamp arguments**. The attestations are collected interactively.

**Interactive attestation protocol (rev. 4):**
1. The command refuses unless stdin and stdout are a TTY. A non-interactive run exits 3 with
   nothing written.
2. It runs the storage guard, takes the **same** `ProcessLock` (exit 5 if held), loads the state,
   and validates the conditions, the incomplete-activation acknowledgement and the manifest. Any
   failure means nothing is written.
3. For each of the three attestations, in order, it prints the exact statement and instructs the
   operator to perform the check **now**. It then waits for the operator to type the exact phrase
   `CONFIRMED NOW`. Anything else aborts with nothing written.
   * At that moment the command records **`confirmed_at`** from the orchestrator process's UTC
     clock.
   * The operator may also type a short free-text note (e.g. "0 positions, 0 orders").
4. **Freshness window:** all three confirmations must fall within **10 minutes** of the first. The
   closure is written immediately after the third, inside the same window. Otherwise it aborts
   with nothing written; the operator re-runs and re-checks.
5. It appends **one** `batch_closed` (fsync) and exits 0.

**The three attestations** (literal statements shown and recorded):
1. **Broker flat:** "I am viewing Alpaca paper account *N70Z now and it shows 0 positions and 0
   open orders."
2. **Controls cleared:** "I am viewing the staging bot service variables in Railway now:
   `STAGING_TEST_ENTRIES_ENABLED=false`, `STAGING_TEST_ENTRY_REQUEST` empty and `STAGING_FAULTS`
   empty."
3. **Bot on a cleared deployment:** "The newest staging bot deployment was created after the last
   change to those variables, and its logs show no `STAGING TEST ENTRIES enabled` line."
   * The bot is **not** required to be stopped. Test entries are impossible without armed
     controls.

**Recorded:**
```
batch_closed {
  event_id, closed_at, manifest, invocation_id, reason,
  closed_conditions, acknowledged_incomplete,
  operator: {supplied: "<identifier>", process_user: "<getpass.getuser()>",
             note: "unauthenticated identifiers"},
  attestations: [{statement, confirmed_at, operator_note,
                  basis: "OPERATOR ATTESTATION — not independently verified"} x3],
  closure_type: "ADMINISTRATIVE — OPERATOR-ATTESTED",
  verification: "none performed by the orchestrator"
}
```

**What the timestamps do and do not show:**
* `confirmed_at` shows **when the operator typed the confirmation**. It does **not** show that the
  operator actually performed the check, or what they saw.
* No historical or operator-supplied time can be presented as a current check, because none is
  accepted.
* The clock is the container's own [P: clock accuracy unvalidated].
* **The operator identity is not authenticated** and is never described as evidence of who acted.

**Where it runs [P]:** it must run where the volume is mounted, i.e. an interactive shell in the
orchestrator's container (for example via the Railway CLI, operated and authenticated by the
operator). Whether an interactive TTY is available there is a Gate B item. If not, [D5] must
choose an alternative.

**Behaviour:**
* **no adapter calls** (no broker, Railway or database);
* refuses if:
  * a listed condition is unknown;
  * an open condition is missing from the list;
  * the acknowledged set does not equal `incomplete_activations()`;
  * the manifest does not match;
  * the run is not interactive;
  * the window is exceeded;
* **idempotent:** if a valid closure exists, it prints it, writes nothing and exits 0. A run
  aborted part-way writes nothing.
* **Concurrency:** the same lock as the runner; whichever holds it first excludes the other.

**It never:**
* resumes;
* touches variables;
* sets `cleanup_verified`;
* changes outcomes (CRITICAL stays CRITICAL);
* implies broker verification;
* closes conditions created after it;
* allows reuse: the manifest loader refuses a batch id whose state holds a valid
  `batch_closed`.

**Closed exit code for later invocations:** 0 or 9 **remains open [D6]**. Railway's treatment of
non-zero cron exits is unvalidated [P].

### 6.4 `ack-alert` (optional; D4)
`ack-alert --manifest F --approved-sha256 H --condition <id> --operator "<identifier>" --note "<text>"`
* storage guard plus lock;
* refuses an unknown or closed condition;
* appends `operator_ack` to the **notification journal only**;
* a duplicate is recorded with `duplicate=true` and has no further effect;
* its only effect is the §5.3 "After ack-alert" column, and only if D4 approves.

## 7. Stage 1b (F7: database timeouts) and Stage 5 (heartbeat)

### 7.1 Stage 1b: database timeouts (F7; rev. 4 design)
**Repository audit (read-only `grep`, Phase 3B5D):**
* **[V] Orchestrator:** `orchestrator/db_ro.py` `StagingDbReader._pg_query` is the **only**
  psycopg2 user in `orchestrator/`.
  * It opens a new connection per query (`connect_timeout=10`,
    `options="-c default_transaction_read_only=on"`), runs `set_session(readonly=True)` and
    `SET TRANSACTION READ ONLY`, fetches, rolls back and closes.
  * `orchestrator/` has **no** threads, asyncio, multiprocessing or `signal.alarm`, and does not
    import `bot`, `scripts` or `main`.
* **[V] Elsewhere:**
  * `bot/persistence/db.py`, `bot/bot_control.py` and `bot/strategy_version.py` call
    `psycopg2.connect` at many sites;
  * at least 10 test files use psycopg2 (e.g. `test_lease_pg.py`, `test_journal_durable.py`,
    `test_failure_injection.py`).
  * Nothing in the repository calls `set_wait_callback` today: `get_wait_callback()` returned
    `None` locally.
* **[C] Consequence:**
  * in production the bot and the orchestrator are separate processes, so a global callback
    would not cross between them;
  * **but CI runs the whole suite in one pytest process.** An orchestrator test that set a global
    callback would silently change the behaviour of every later bot database test in that
    process;
  * any future code sharing a process would inherit it too.
  * The rev. 3 global-callback design is therefore **withdrawn**.

**Rev. 4 design: per-connection asynchronous mode (no global state):**

| # | Mechanism | Setting | Basis |
|---|---|---|---|
| 1 | Connection establishment | Covered by the overall deadline in row 3; `connect_timeout=10` kept as a libpq parameter | [V] libpq parameter, in use |
| 2 | Server-side statement execution | `options="-c default_transaction_read_only=on -c statement_timeout=15000"` | PostgreSQL GUC |
| 3 | Client-side deadline (connect + execute + fetch) | `psycopg2.connect(dsn, async_=1, …)`, then a local loop: `conn.poll()` → `select()` on `conn.fileno()` with the **remaining** time of one 25 s deadline; the same loop after `cur.execute(...)` until `POLL_OK`, then `fetchall()` (the result is already in memory). On deadline, **`conn.close()`** and raise `DbReadError("db deadline")`. Never `conn.cancel()` | [V] `async_=1` returns immediately, `poll`/`fileno` work and `close()` closes (local probe, no server). Full behaviour **not** runtime-tested against a server in this phase |
| 4 | TCP dead-peer detection | `keepalives=1, keepalives_idle=10, keepalives_interval=5, keepalives_count=3, tcp_user_timeout=20000` | libpq parameters; `tcp_user_timeout` needs libpq ≥ 12 on Linux [V libpq 17 locally; P Railway] |

**Behavioural consequences [C]:**
* Asynchronous connections are always autocommit. `set_session(readonly=True)` and
  `SET TRANSACTION READ ONLY` are dropped.
* Read-only is still enforced by `default_transaction_read_only=on` (each statement runs in an
  implicit read-only transaction) and by the planned R9 role.
* Snapshot semantics do not change: today each query already uses its own connection and
  transaction.
* No `COPY` or named cursors are used.
* `RealDictCursor` usage must be confirmed in the implementation tests.

**Why it covers all three phases:** one monotonic deadline, created before `connect`, bounds every
`select()`:
* the asynchronous connect (DNS, TCP, TLS, authentication) is polled under it;
* execute and fetch are polled under it;
* `fetchall()` then reads only buffered rows.

Every exit path (deadline, `OperationalError`, other exceptions) closes the connection in
`finally`.

**Unrelated consumers:** untouched by construction. There is no global setting, and the bot's
and scripts' code are not modified.

**Stage 1b acceptance tests** (local and deterministic; no external systems):
* **Connect deadline:** a local TCP listener on `127.0.0.1:0` that accepts and never replies.
  The deadline (injected, e.g. 1 s) fires; `DbReadError`; the connection is closed; elapsed time
  is under deadline + 0.5 s.
* **Query deadline:** a throwaway local PostgreSQL (the existing `test_db_role_pg` harness),
  `SELECT pg_sleep(5)` with an injected 1 s deadline and the statement timeout raised.
  `DbReadError`; closed.
* **Fetch / stall mid-response:** a local TCP proxy between the client and the local PostgreSQL
  that stops forwarding server-to-client bytes after the first result bytes. The deadline fires.
* **Server timeout:** with `statement_timeout=500`, `SELECT pg_sleep(5)` raises `QueryCanceled`,
  wrapped as `DbReadError`.
* **Read-only:** an `INSERT … WHERE false` and a `CREATE TEMP TABLE` through the asynchronous
  connection are refused (read-only transaction).
* **Parameters:** a spy on `psycopg2.connect` sees `async_=1`, the keepalive set,
  `tcp_user_timeout` and both `-c` options.
* **No global change:** `psycopg2.extensions.get_wait_callback()` is `None` before and after
  every orchestrator query. A static test: no `set_wait_callback` anywhere in `orchestrator/`.
* **Unrelated consumers:** the whole suite in one process, including the bot's psycopg2 tests,
  passes unchanged. **The PostgreSQL-backed tests must actually run in CI, not be skipped**; the
  CI log counts are checked.
* **Mutation checks:** deadline not passed to `select`; `close()` missing on the deadline path;
  falling back to blocking mode. Each must fail a test.

**Rollback:**
* revert the single Stage 1b commit; it touches only `db_ro.py` and its tests;
* the orchestrator returns to blocking queries (the F7 gap reopens) and nothing else changes;
* if any unexpected database behaviour appears, Stages 2–5 do not proceed until 1b is fixed or
  reverted.

### 7.2 Heartbeat (implemented only after the R5 decision)
**Candidate schedule [R, not validated on Railway]:**
* Railway cron `*/30 13-20 * * 1-5` UTC: 13:00–20:30 UTC on weekdays;
* EST: 08:00–15:30 ET. EDT: 09:00–16:30 ET.
* T6 preflight is at 10:05 ET (margin 2 h 05 m or 1 h 05 m); L24's hard limit is 15:30 ET.
* Process lifetime ≤ about 7.5 h [P].
* DST changes on 14 Mar and 7 Nov 2027, both Sundays.

**Healthchecks:**
* a cron check with the same expression, in UTC, with 20 min grace [P];
* holidays and ineligible days still invoke and ping liveness;
* weekends expect nothing.

**Pings:**
* liveness after the guard and lock, unless a CRITICAL condition is open (§5.2);
* progress at most once per 5 min, only when a loop iteration completed and
  `now < phase_deadline + 5 min`;
* phases: `wait_preflight`, `wait_slot`, `await_deployment` (600 s), `monitor` (its existing
  deadlines), `cleanup`;
* a phase overrun means the pings stop, then `phase_overrun` (implied stop) and CRITICAL;
* exit 5 never pings;
* no background thread.

**Healthy versus stuck:**
* healthy = an iteration of a bounded phase loop completed before its deadline (handled
  dependency errors still count; they surface through the engine's own stops);
* stuck = no iteration completes (a hung call), or the phase deadline has passed.

With every adapter bounded (Alpaca 20 s, Railway 30 s, notifications 8 s, DB 25 s), a single
call cannot keep the process alive indefinitely. A hung main thread stops pinging, and
Healthchecks detects it in about ≤ 50 min [P].

**Unresolved until platform validation [P]:**
* cron overlap / skip-while-running;
* a 7.5 h runtime;
* volumes on cron;
* redeploy and process replacement;
* tick accuracy;
* persistence;
* exit-code handling.

## 8. Stage 6: recovery guide
**[R]** A new `orchestrator/OPERATOR_RECOVERY_GUIDE.md`, plus a project copy. The old T1 guide
is to be marked superseded later; its history is kept.

Sections:

| Section | Content |
|---|---|
| A, B | The three variables and their states; check all three |
| C, D | Manual clear: CRITICAL, not `cleanup_verified` |
| E | R4 |
| F | Category B first steps |
| G | Pause state |
| H | Unresolved exits |
| I | `ack-alert` versus `close-batch`, with the exact attestations of §6.3 |
| J | New batch id |
| K | Never-do list |
| L | Safe-to-proceed checklist |

**Code references to update:**
* `engine.py` `_stop` (L747, old path);
* the `recovery_gate` action text;
* the `__main__.fatal_notify` text;
* the storage banner.

## 9. Per-stage specification
| Stage | Changes (files) | Must not change | Required tests (local, deterministic, no network) | Failure injection | Platform dependency | Rollback / fail-closed | Evidence to proceed |
|---|---|---|---|---|---|---|---|
| 1a | `volume.py` (new); `runner.py`; `lock.py`, `runstate.py`, `evidence.py` (`dir_fd`); `__main__.py`; `dryrun.py` | R4/R16 logic; adapters; `bot/`; `main.py` | Mountinfo fixture parsing (escapes, optional fields, stacked mounts by parent id); selection by fdinfo `mnt_id` (injected `/proc` reader); ordinary directory refused; wrong mount point; same-`st_dev` bind mount **accepted** when mnt_id and mount point match; `st_dev` mismatch refused; symlinked root, component or state (real temp dirs); `..`; state missing or outside the root; separate mount on `state`; sentinel missing, wrong, symlink or oversized; `init-volume` (non-empty, `lost+found` variants, existing sentinel, link-collision); post-lock path change refused | fdinfo absent; mountinfo unreadable; spies show **no lock file, no RunState, no `build_deps`, no adapter** on any refusal | Real Railway mount shape; persistence | Revert the commit. Refusal = exit 7 | CI green on the SHA; mutation checks (select by last line; drop mnt_id; drop `NOFOLLOW`; restore `makedirs`; make `ismount` decisive) each fail a test |
| 1b | `db_ro.py` (`_pg_query` only) and its tests | `bot/`, `scripts/`, every other psycopg2 user; read-only semantics; no global psycopg2 setting | §7.1 acceptance tests | Silent listener; stalled proxy; `pg_sleep`; server timeout | libpq and kernel version on Railway (`tcp_user_timeout`) | Revert the single commit; Stages 2–5 wait | CI green with the PostgreSQL tests actually executed; mutation checks |
| 2 | `outbox.py` (new); `runstate.py` (`event_id`, `stop_implied`); `notify.py` (structured results); `engine.py` (`_stop`, `recovery_gate`, `_refuse_mutation`); `__main__.py` | Classification; cadence; exit codes | §4.3 boundary tests (every row); one condition per source; repeated identical R4 gives one condition, a different R4 key a new one; reconciliation idempotent (3 runs); static stop-site classification test | Crash at each §4.2 boundary; torn notify tail; accepted-without-result gives unknown then retry; both providers fail | None | Revert. A notify-journal failure never affects run state | CI green; mutation checks (drop F9b rows; aggregate to the earliest condition; skip reconciliation) |
| 3 | `engine.py` (`_classify_stop`, all StopBatch sites); `alpaca_ro.py` (strict variants only); `notify.py` (silent flag; remove queue) | Existing monitoring reads; R16 | A vs B: flat; non-flat; unreadable; 200 null body; object body; 500 rows; stale; missing; guard failure. CRITICAL with flat evidence stays CRITICAL. ACTION_REQUIRED with B becomes CRITICAL. Severity and category immutable on reload. Routes per §5.2 | Provider failures per route | Telegram silent flag | Revert | CI green; mutation checks (accept a null body; downgrade CRITICAL; drop freshness) |
| 4 | `engine.py` (precedence §6.2); `runstate.py` (closure validity); `__main__.py` (`close-batch`, `ack-alert`); `runner.py` (exit codes) | R4 detection; scenarios; outcomes | Precedence order; R4 then valid closure is terminal with no more R4; closure missing a condition, wrong acknowledged set, or wrong manifest refused; non-TTY refused; wrong confirmation phrase aborts with no write; 10-minute window exceeded aborts (fake clock); `confirmed_at` comes from the clock, and no timestamp argument exists (argparse test); recorded basis and closure-type strings exact; abort mid-protocol writes nothing; idempotent re-close; closed batch writes no run state; reuse refused; a condition created after closure still alerts; concurrent close-batch and runner (lock); ack: duplicate, wrong condition, closed condition, no close, no resume, no severity change, no inheritance by a new condition; cadence table, row by row | Crash during the close write (torn closure means invalid) | Railway exit codes (0 or 9) | Revert | CI green; mutation checks (R4 before closure; ack closes; acceptance stops repeats; closure covers later conditions) |
| 5 | `notify.py`, `engine.py` (phases), `runner.py` (heartbeat) | Business logic; `db_ro.py` (done in 1b) | Healthy wait cadence; throttling; phase overrun; lock-held no ping; non-session day; weekend (no invocation); holiday; DST schedule arithmetic for 13 Mar, 15 Mar, 6 Nov and 8 Nov 2027; CRITICAL open means no success ping | Hung adapter (a blocking fake) stops pings; a phase overrun stops pings | All §7.2 [P]; **R5 first** | Revert | CI green; then platform validation |
| 6 | `OPERATOR_RECOVERY_GUIDE.md`; the text references | Logic | Message names the new guide; the guide lists all three variables and all three attestations | — | None | Revert | Operator review |

## 10. CI and test acceptance criteria (every stage, before it is accepted)
1. **All baseline tests pass:** the 930 passing at `9030a20`, plus all tests accepted in earlier
   stages.
2. **All newly added tests run and pass.** The new total = the previous total plus the new tests
   (reported exactly).
3. The **only skip** is the pre-existing `tests/test_ledger_apply.py:123` "export not present".
   **No new unexplained skips** or xfails.
4. No existing assertion is weakened or removed (diff review).
5. The targeted failure-injection and mutation checks for the stage pass, i.e. each guard's
   mutant fails at least one test.
6. `git diff --check` is clean.
7. `bot/` tree `c230cfa144dbde8ddf0af8163e135355af384391` and `main.py` blob
   `5edaf4d08c82d5e1e9a814169dc5c4e4a717f29f` are unchanged.
8. The dry run is still read-only (allowlist tests pass).
9. No network access in tests.
10. The CI `tests` workflow succeeds **on the exact pushed SHA**.
11. Tests that need PostgreSQL actually run in CI and are counted, not skipped (Stage 1b and every later stage).

Each commit (1a, 1b, 2, 3, 4, 5, 6) has its own CI run and is accepted before the next begins.

## 11. Remaining design limitations (explicit)
* The `st_dev` equality (§3 step 7) may refuse legitimate volumes on some filesystems. That is a
  deliberate fail-closed choice, pending Gate B observation.
* Mount validation cannot prove persistence.
* Interim between Stage 2 and Stage 4: stopped batches exit 0 with only an initial alert.
  **Unattended operation is not permitted until all six stages, R5, R6 and R13 are complete.**
* Provider acceptance is the strongest delivery evidence available. Human receipt is shown only
  by acknowledgement (if adopted) or operator action.
* The client DB deadline relies on psycopg2's asynchronous mode. It will be tested locally only,
  and has not been runtime-tested against a server in this design phase.
* The Railway Python version is unproven; CI does not yet test 3.12 (§1A).
* F10: an orchestrator service must not inherit the bot's `railway.toml` (start command,
  schema-writing pre-deploy, restart policy). It needs its own configuration under R5.
* `close-batch` timestamps show when confirmations were typed, not that checks happened. The
  operator identity is unauthenticated. TTY availability on Railway is unvalidated.
* **Stage 2 alone never authorises unattended operation** (§4.4).
* Several alerts per tick are possible when several conditions are open.

## 12. Remaining external validation [P]
* **Railway:**
  * mountinfo shape and `st_dev` of the volume;
  * fdinfo `mnt_id` availability;
  * persistence;
  * flock and fsync;
  * cron with a volume;
  * 7.5 h runtime;
  * skip-while-running;
  * redeploy during a run;
  * tick accuracy;
  * exit codes (0 or 9);
  * Python, kernel and libpq versions (build log, `python --version`, whether
    `NIXPACKS_PYTHON_VERSION` is set — by name only);
  * the orchestrator service's own config-as-code (not the bot's `railway.toml`; F10);
  * an interactive TTY in the orchestrator container, for `close-batch`;
  * container clock accuracy.
* **Healthchecks:** cron-check semantics; repeated `/fail` while down; wake-capable integrations
  and plans.
* **Telegram:** `disable_notification`; night DND/Focus.
* **The end-to-end night test of the Category B route** (required before R13 can close).

## 13. Outstanding operator decisions [D] (the same eight; none made)
| # | Decision required | Current recommendation | If chosen differently | Blocks |
|---|---|---|---|---|
| D1 | Approve rev. 4: the stage order (1a, 1b, 2–6), the Stage 2 boundary (§4.4), and the CI runtime alignment | Approve as written | Another order risks starting notification work on unbounded DB calls or unguarded storage. Without CI alignment, the expected Railway version stays untested | All implementation |
| D2 | `ORCH_VOLUME_ROOT` / `ORCH_VOLUME_ID`; `STATE_DIR = ROOT/state`; attended `init-volume`; the fail-closed `st_dev` rule; whether to send the unjournalled emergency alert on storage failure | Adopt everything; emergency alert yes, clearly labelled | Without the guard, state on ephemeral storage silently defeats R4. Without the emergency alert, a storage failure shows only in logs and on the dead-man | Stage 1a; Gate B provisioning; unattended operation |
| D3 | Category A delivery | Immediate and silent (Telegram `disable_notification`) | Loud delivery disturbs nights for non-urgent events. A queue needs a waking-hours tick, or the alert is lost | Stage 3; R6 |
| D4 | Cadence; whether to adopt `ack-alert`; whether an ack may reduce CRITICAL repeats to a daily reminder | CRITICAL repeats every in-window tick until closure. `ack-alert` optional; a reduction only if explicitly approved | No ack: alerts keep coming until closure (safe, noisier). Ack with reduction: fewer alerts, so a silenced but unresolved condition relies on the daily reminder | Stage 4; R13; unattended operation |
| D5 | The `close-batch` contract: three attestations, command-generated `confirmed_at`, the 10-minute window, the `CONFIRMED NOW` phrase, listing every open condition, the exact acknowledged set, interactive TTY | Adopt. If Gate B shows no TTY on Railway, choose an alternative then | Supplied timestamps would let old checks pass as current. Looser lists could close unseen conditions | Stage 4; recovery guide; unattended operation |
| D6 | Exit codes 7 and 8; 0 or 9 for a closed batch | 7 and 8 as proposed. Closed batch: 0, plus disabling the cron after closure (pending Railway behaviour) | Code 9 may make Railway report every later tick as failed or retry it [P] | Stage 4; R5 |
| D7 | Heartbeat schedule and phase-deadline rule (after the R5 decision) | Candidate `*/30 13-20 * * 1-5` UTC; a 5-minute progress throttle; 20-minute grace. (F7 placement is now fixed technically as Stage 1b and no longer part of D7) | Longer intervals lengthen hang detection. A background-thread heartbeat could mask a hung process | Stage 5; R5; unattended operation |
| D8 | A new recovery guide, or an in-place update | A new `OPERATOR_RECOVERY_GUIDE.md`; the old T1 guide marked superseded | In-place editing mixes T1 history with the current procedure | Stage 6; unattended operation |

None of these blocks Gate A by itself. Gate A remains NOT PASSED on its own open risks (R1, R3,
R5, R6, R7, R9, R13). Gate B remains NOT STARTED.
