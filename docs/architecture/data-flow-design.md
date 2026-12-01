# Detailed Design: Data Model and Data-Flow Walkthrough

* **Companion to:** [System Design Document](system-design.md)
* **Status:** `Draft`
* **Scope:** VeriFlow Light at schema head `0016`. Every table, every column, which code
  writes and reads it, and the main scenarios as sequence diagrams.

This document is an abstract code walkthrough. It follows the data: what a request becomes
in the database and on disk, which function moves it to the next state, and where each
value is read again. File references are `module.py:function` under `src/veriflow/`.

---

## 1. How to read this document

* Section 2 shows where data lives: the SQLite database and the files next to it.
* Section 3 shows how the tables relate.
* Section 4 describes each table, column by column, with its writers and readers.
* Section 5 gives the state machines that the code enforces in those tables.
* Section 6 walks through the main scenarios as sequence diagrams with explanations,
  including the read-only operator console (6.10).
* Section 7 lists the invariants that tie the tables together.

Two entry points start a scan:

| Entry point | Code | Queue tables used |
| :--- | :--- | :--- |
| CLI `veriflow pr-scan URL OUTPUT …` | `cli.py:pr_scan_command` → `pr_scan.py:scan_pull_request` | none; the caller owns the output directory |
| REST `POST /v1/pr-scans` | `pr_scan_api.py` → `pr_scan_service.py:Service.submit` → worker → `scan_pull_request` | `api_principals`, `pr_scan_requests`, `pr_scan_events`, `pr_comments` |

From `scan_pull_request` onward both entry points write the same tables.

The operator console (`veriflow ui`, `console/data.py:StateReader`) only reads: it opens the
database with `mode=ro` and `query_only`, and reads `pr-scans/<id>/result.json`,
`pipeline.log`, published reports and pinned SARIF files, checking their digests where the
database records one. It writes no table.

---

## 2. Where data lives

One **state directory** (`--state-dir`, default `.veriflow`) holds everything. One process owns
it at a time: `persistence.py:Store` opens the database, and `persistence.py:exclusive_worker`
takes an OS file lock for stages that change shared state.

```
<state-dir>/
├── veriflow.db (+ -wal, -shm)        SQLite, WAL mode, foreign keys on (persistence.Store)
├── artifacts/<snapshot_id>/          immutable snapshots (artifacts.ArtifactStore)
│   ├── manifest (sealed)             file list with SHA-256 per file
│   └── tree/…                        extracted source, read-only after capture
├── scans/
│   ├── <attempt_id>/                 one Joern attempt: query.sc, flows.json, results.sarif, logs
│   ├── cpg/<key>/                    shared CPG + source copy for one language (joern_cpg.location)
│   └── batch-<uuid>/                 one batched Joern JVM run (joern_batch.run_batch)
└── pr-scans/<run_id>/                API scans only (Service.root); CLI uses its OUTPUT argument
    ├── acquisition/                  source.zip, pull-request.json, acquisition.json, input.csv
    ├── reports/<lang>-<profile>/     report.json|md|html, scan.csv, candidates.csv,
    │                                 results.sarif, scan-report.md
    ├── reports/triage-ledger.json    (+ discovery-report.json when discovery ran)
    ├── pipeline.log, steps.log       JSON-lines step log (pr_scan_stages.PipelineLog)
    └── result.json                   the scan result; its SHA-256 is stored in the database

The operator console (6.10) reads `veriflow.db`, `pr-scans/<id>/result.json` and
`pipeline.log`, the CLI `<OUTPUT>/result.json`, and `scans/<attempt_id>/results.sarif`.
It writes nothing anywhere in this tree.
```

Rules that matter for the data flow:

* The database holds identities, states, digests and bounded JSON. Large or untrusted bytes
  (archives, source, CPGs, SARIF) stay in files whose SHA-256 is recorded in a row.
* Every reader of a file checks its digest against the row before trusting it, for example
  `bundles.py:pinned_sarif` (SARIF against `scan_attempts.report.sarif_sha256`),
  `indexing.py:verified_source` (snapshot tree against `snapshots.manifest`) and
  `Service.post_comment` (`result.json` against `pr_scan_requests.result_sha256`).

---

## 3. Entity relationships

The PR scan path uses 17 tables. Arrows point from child to parent (foreign key).

```
                         ┌──────────────┐
                         │api_principals│◄────────────┐
                         └──────────────┘             │ principal_id
                                                      │
 ┌──────────────┐   ┌──────────────────┐     ┌────────┴─────────┐    ┌─────────────────┐
 │ pr_comments  │   │ pr_scan_events   │────►│ pr_scan_requests │    │ import_controls │
 │ (pull key)   │   └──────────────────┘     └────────┬─────────┘    └───────┬─────────┘
 └──────┬───────┘          request_id                 │ veriflow_run_id      │ import_id
        │ last_run_id (logical)                       │ (logical, no FK)     ▼
        └────────────────────────────────────────────►│               ┌─────────────┐
                                                      │               │  imports    │
                                                      ▼               └──────┬──────┘
┌──────────────┐  repo_id  ┌──────────┐  snapshot_id ┌──────┐  run_id ┌──────┴───────┐
│ repositories │◄──────────┤ snapshots│◄─────────────┤ runs │◄────────┤ import_items │
│              │◄──────────┴──────────┘              └──┬───┘         └──────────────┘
└──────────────┘  repo_id (runs.repo_id)                 │
                         ┌───────────────────────────────┼───────────────────────────┐
                         │ run_id                        │ run_id                    │ run_id
                  ┌──────┴────────┐               ┌──────┴──────────┐        ┌───────┴────────┐
                  │ scan_attempts │◄──────────────┤ discovery_calls │        │ triage_budgets │
                  └──────┬────────┘  attempt_id   └─────────────────┘        └────────────────┘
                         │ attempt_id                                  ┌───────────────────┐
                  ┌──────┴──────┐  candidate_id ┌──────────────────┐   │ published_reports │
                  │ candidates  │◄──────────────┤ evidence_bundles │   │ (run_id → runs)   │
                  └─────────────┘               └────────┬─────────┘   └───────────────────┘
                                                         │ bundle_id
                                                 ┌───────┴──────┐  call_id ┌──────────────┐
                                                 │ triage_calls │◄─────────┤ triage_cache │
                                                 │ (run_id→runs)│          └──────────────┘
                                                 └──────────────┘
```

Two links are logical only (no foreign key): `pr_scan_requests.veriflow_run_id → runs.id`
and `pr_comments.last_run_id → pr_scan_requests.id`. The queue and the scan data are
separate layers; the queue row points into the scan data once intake has made a run.

The schema also holds 12 tables from the full VeriFlow product, kept so that state can
upgrade (section 4.6).

---

## 4. Table reference

Conventions for every table:

* IDs are UUID4 strings (36 characters) unless the table says "content-addressed"; then the ID
  is a SHA-256 of the row content and doubles as an integrity check.
* Timestamps are ISO 8601 UTC strings (`String(40)`), written by each module's `now()`.
* `JSON` columns hold bounded documents; no source text, model prose or secrets go into the
  queue tables. Model output that is stored (call results) is labelled unverified.

### 4.1 API and queue layer (written only by the REST service)

#### `api_principals` — callers of the REST API

One row per API caller: an API-token holder or an OIDC repository. The table stores no
credential. Migration `0016` renamed it from `api_tokens` (and `token_sha256`, `token_id`)
so that names do not suggest stored secrets.

| Column | Type | Meaning |
| :--- | :--- | :--- |
| `id` | UUID | Principal ID. For OIDC: `uuid5(URL, "oidc:<host/owner/repo>")`, so a repository maps to one stable row. |
| `lookup_sha256` | 64 hex, unique | SHA-256 of the caller's `vfpr_…` bearer value, used only to find the row. The value itself is printed once and never stored. For OIDC: SHA-256 of the principal name (never matches a real token). |
| `label` | ≤ 100 | Operator label, or `oidc host/owner/repo`. |
| `repo_patterns` | JSON list | Lowercase `host/owner/repo` patterns; `owner`/`repo` may be `*`. The only limit on what the principal can read through results. OIDC: exactly its own repository. |
| `may_comment` | bool | May request a PR comment. |
| `rate_limit_per_minute` | int | Per-principal submission limit (enforced in memory). |
| `disabled` | bool | Refused from the next request. Disabling an OIDC row blocks that repository's workflows. |
| `created_at` | timestamp | |

* **Written by:** `pr_scan_service.py:create_principal` (CLI `api-token-create`),
  `disable_principal` (CLI `api-token-disable`), `Service.oidc_principal` (creates or refreshes
  the OIDC row on each verified workflow token).
* **Read by:** `Service.authenticate` (lookup by `lookup_sha256`), `allowed()` (pattern check on
  every route), `RateLimiter.check`, `list_principals` (CLI `api-token-list`, no values).
* **Outputs:** principals appear as `principal_id` in the CLI `api-token-*` JSON (the list key is
  `principals`) and in `GET /v1/usage`. `api-token-create` also returns the one-time `token`
  value, which is not stored.

#### `pr_scan_requests` — the queue row and final state of one API scan

| Column | Type | Meaning |
| :--- | :--- | :--- |
| `id` | UUID | The public `run_id` of the API. Also the output folder `pr-scans/<id>`. |
| `principal_id` | FK `api_principals` | Who asked. Every read route checks it through `Service._row`. |
| `idempotency_key` | ≤ 200, nullable | Caller's `Idempotency-Key`; unique with `principal_id`. |
| `body_sha256` | 64 hex | SHA-256 of the canonical request (URL, repository, number, CWEs, mode, scope, comment). Same key + other body → `409 idempotency_conflict`. |
| `dedup_key` | 64 hex, indexed | SHA-256 of repository, number, effective CWEs, triage scope, comment flag and configuration digest. A new request with the same key while a row is **queued** returns that row (`deduplicated: true`). |
| `request_key` | 64 hex, indexed, nullable | Set after PR resolution: SHA-256 of repository, number, **head SHA, base SHA**, effective CWEs, scope, configuration digest. Finds a finished result to reuse. |
| `repository` | ≤ 400, indexed | `host/owner/repo`. |
| `number` | int | PR number. |
| `pr_url` | ≤ 2048 | Normalized PR URL. |
| `request` | JSON | The canonical request plus optional `trigger` (Action metadata). The worker scans from this document. |
| `state` | ≤ 30, indexed | `queued`, `running`, then one final state (section 5.1). |
| `head_sha` | nullable | Head commit the scan resolved. |
| `veriflow_run_id` | nullable | The `runs.id` that intake created for this scan (logical link). |
| `attempts` | int | Times the worker claimed the row (a restart adds one). |
| `cancel_requested` | bool | Set by cancel while running; checked between scan steps. |
| `reused_from` | nullable | The earlier `pr_scan_requests.id` whose result was reused. |
| `result_sha256` | nullable | SHA-256 of `pr-scans/<id>/result.json`. No digest means no result. |
| `error` | ≤ 500, nullable | Safe error text (never source or secrets). |
| `created_at`, `started_at`, `finished_at` | timestamps | Queue order is `created_at, id`. |
| `comment_state` | nullable | `not_requested`, `pending`, `posted`, `updated`, `failed`, `skipped_newer_run`, `skipped_no_result`, `skipped_cancelled`. |
| `comment_url` | nullable | URL of the PR comment. |

* **Written by:** `Service.submit` → `_insert` (new row, state `queued`); `Service._claim`
  (state `running`, `attempts + 1`, `started_at`); `Hooks.on_resolved` (`head_sha`,
  `request_key`, maybe `reused_from`); `Hooks.on_run` (`veriflow_run_id`); `Service.run_one`
  (final `state`, `error`, `result_sha256`, `finished_at`, comment skip states);
  `Service.cancel` (`cancelled` or `cancel_requested`); `Service.recover` (`running` →
  `queued` at start); `Service.rescan` (new row copying `request`); `_comment_state`.
* **Read by:** `status`, `result` (`409` until final), `list` (filters by repository, number,
  head SHA, state), `events`, `candidate`, `reports`, `report`, `summary`, `comment`,
  `usage`, `_reusable` (by `request_key`), `Hooks.check_cancel`, `/v1/ready` (worker state).

#### `pr_scan_events` — ordered history of one request

| Column | Type | Meaning |
| :--- | :--- | :--- |
| `id` | autoincrement int | Global order; the `after=N` cursor of `/events`. |
| `request_id` | FK `pr_scan_requests`, indexed | |
| `created_at` | timestamp | |
| `kind` | ≤ 40 | `queued`, `started`, `acquired`, `reused`, `finished`, `cancelled`, `cancel_requested`, `requeued_after_restart`, `comment_<state>`. |
| `data` | JSON | Small facts: attempt number, head SHA, `reused_from`, final state, `rescan_of`, comment URL or a truncated error. |

* **Written by:** `Service._event`, always inside the same transaction as the state change it
  describes, so the event log and the row never disagree.
* **Read by:** `Service.events` (`GET /v1/pr-scans/{id}/events?after=N`).

#### `pr_comments` — the one comment per pull request

| Column | Type | Meaning |
| :--- | :--- | :--- |
| `pull` | PK, ≤ 420 | `host/owner/repo#number`. |
| `comment_id` | bigint, nullable | GitHub comment ID. |
| `comment_url` | nullable | |
| `last_run_id` | nullable | The request that last wrote the comment. |
| `last_run_created_at` | nullable | `created_at` of that request. A request older than this never overwrites the comment (`skipped_newer_run`). |
| `last_head_sha` | nullable | Head commit shown in the comment. |
| `body_sha256` | nullable | SHA-256 of the rendered body. |
| `updated_at` | timestamp | |

* **Written by:** `Service.post_comment` after `pr_comment.py:publish` succeeds.
* **Read by:** `Service.post_comment` (newer-run check; known `comment_id` to edit in place).
  If the row is lost, `pr_comment.py:find_comment` finds the comment again by its hidden
  marker and the PAT user as author, so a retry never creates a second comment.

### 4.2 Intake layer (archive → immutable snapshot)

PR acquisition writes an `input.csv` with one row, and intake admits it like any archive.
This reuses one audited path for bounding, digesting and sealing source.

#### `repositories`

| Column | Type | Meaning |
| :--- | :--- | :--- |
| `id` | PK, ≤ 100 | `repo_id` from the acquisition receipt: a readable name plus the first 12 hex of SHA-256(`host/owner/repo`) (`github_pr.py:PullRef.repo_id`). |
| `owner` | ≤ 200 | Host `owner` setting (default `pr-scan`). |
| `classification` | ≤ 100 | Host classification; model configs must allow it. |

* **Written by:** `intake.py:submit` (first sight of a `repo_id`). A later row with another
  owner or classification is rejected ("Repository metadata conflicts…").
* **Read by:** `intake.submit`, `reports.py` (ownership checks through `runs.repo_id`).

#### `imports` — one intake request

| Column | Type | Meaning |
| :--- | :--- | :--- |
| `id` | UUID | Import ID. |
| `idempotency_key` | unique | For PR scans: `pr-scan:` + first 48 hex of SHA-256(receipt bytes + directory). The same acquisition resumes; another directory is another import. |
| `request_sha256` | 64 hex | SHA-256 of the CSV bytes and input root. Same key + other CSV is refused. |
| `input_root` | ≤ 4096 | The acquisition directory; `source_uri` must stay inside it. |
| `created_at` | timestamp | |

* **Written by:** `intake.submit`, called from `pr_scan.py:import_acquisition`.
* **Read by:** `intake.process`, `intake.import_status`.

#### `import_items` — one CSV row of an import

| Column | Type | Meaning |
| :--- | :--- | :--- |
| `id` | UUID | |
| `import_id` | FK `imports`, indexed | Unique with `row_number`. |
| `row_number` | int | CSV line (2 for the single PR row). |
| `state` | indexed | `ready` → `processing` → `snapshotted`, or `rejected` / `failed`. |
| `spec` | JSON, nullable | Validated `IntakeSpec`, including `acquisition_data` (the parsed PR receipt). |
| `run_id` | FK `runs`, nullable | The run created for an admitted row. |
| `error` | ≤ 2000, nullable | Safe reason; validation errors never echo row values. |
| `attempts` | int | Capture attempts; three interrupted attempts fail the item. |

* **Written by:** `intake.submit` (row, spec, `ready`/`rejected`), `intake.process`
  (`processing`, `snapshotted`, `failed`, interrupted recovery).
* **Read by:** `intake.process`; `reports.py:projection` reads the first item of a run to get
  the acquisition provenance (`acquisition_provenance.py:summary`).

#### `import_controls` — pause/cancel revisions of an import

| Column | Type | Meaning |
| :--- | :--- | :--- |
| `import_id` | PK part, FK `imports` | |
| `revision` | PK part | Append-only revision. |
| `state` | ≤ 20 | Dispatch state; no row means `active`. |
| `request_key` | unique with `import_id` | |
| `reason` | ≤ 1000 | |
| `created_at` | timestamp | |

* **Read by:** `intake.process` and `import_status` through
  `import_controls.py:current_control`. **No PR scan path writes it**; VeriFlow Light has no
  command that pauses an import, so every PR import reads as `active`.

#### `runs` — one admitted source and everything scanned from it

| Column | Type | Meaning |
| :--- | :--- | :--- |
| `id` | UUID | The `veriflow_run_id`. Budgets, calls and reports hang off it. |
| `repo_id` | FK `repositories` | |
| `state` | ≤ 30 | `admitted` → `snapshotted`, or `failed`. |
| `profile` | ≤ 30 | CSV `scan_profile` (unused by PR scans; kept by the schema). |
| `snapshot_id` | FK `snapshots`, nullable | Set when the snapshot is sealed. |
| `created_at` | timestamp | Report selection orders runs by it. |

* **Written by:** `intake.submit` (`admitted`), `intake.process` (`snapshotted` + `snapshot_id`,
  or `failed`).
* **Read by:** `indexing.py:verified_source` / `snapshot_for_run` (every stage that reads
  source), `reports.py:selected_run`, `pr_scan_service` (via `veriflow_run_id`).

#### `snapshots` — immutable, content-addressed source

| Column | Type | Meaning |
| :--- | :--- | :--- |
| `id` | PK, 64 hex | Content-addressed snapshot ID; also `artifacts/<id>/`. |
| `repo_id` | FK `repositories` | |
| `manifest` | JSON | Sealed manifest: archive SHA-256 and size, classification, per-file path, size and SHA-256. |

* **Written by:** `intake.process` after `artifacts.py:ArtifactStore.capture` and
  `acquisition_provenance.py:verify_snapshot` (archive digest, file count and inventory digest
  must match the PR receipt). An identical snapshot is shared, not copied.
* **Read by:** `indexing.verified_source` (re-verifies the tree and compares the manifest to
  this row), `joern.py:discover`, `reports.py:projection` (classification).

### 4.3 Scan layer

#### `scan_attempts` — one Joern profile run, or one discovery-only anchor

| Column | Type | Meaning |
| :--- | :--- | :--- |
| `id` | UUID | Attempt ID; also `scans/<id>/`. |
| `run_id` | FK `runs`, indexed | |
| `created_at` | timestamp | Latest attempt per run is "current" for reports. |
| `report` | JSON | The attempt document (below). |

Key fields of `report` (written by `joern.py:discover`):

| Field | Meaning |
| :--- | :--- |
| `status` | `running` while Joern runs; then `partial` or `failed` (with `failure_kind`, `failed_stage`). Joern attempts never record `completed`, because their diagnostics are not checked; `partial` and `completed` both count as usable (`USABLE`). |
| `language`, `discovery_profile` | The (language, profile) pair; `prior_attempts` keys reuse on it. |
| `scanner.engine_id` = `joern`, `version`, `adapter_version` | Engine identity. |
| `query_sha256` | Digest of the query that ran; a changed query forces a rescan. |
| `profile_provenance` | Catalog source, mode, registry version. |
| `prepared_input` | CPG path and `shared_cpg.key`/`cpg_sha256` for CPG sharing and batching. |
| `sarif_sha256`, `raw_sarif_path`, `native_output_sha256` | Pins for the SARIF and native output files. |
| `candidate_count`, `deterministic_candidate_count`, `llm_candidate_count` | Must reconcile with `candidates` rows before a report publishes. |
| `cwe_scope`, `limitations`, `discovery_coverage`, `joern_diagnostics`, `source_mapping`, `endpoint_audit`, `language_scope` | Coverage facts that reports copy. |
| `stage_seconds`, timeouts, heap | Timing and limits. |
| `verified_finding_count: null`, `coverage_verified: false`, `security_verdict: not_adjudicated` | Fixed; candidates are never verdicts. |

* **Written by:** `joern.py:discover` (row with `running`, then final report in the same
  transaction as the candidates), `pr_scan.py:discovery_only_attempt` (anchor attempt for a
  language with LLM routes but no deterministic profile), `llm_discovery.py` (updates
  `llm_candidate_count`).
* **Read by:** `pr_scan_stages.py:prior_attempts` and `attempt_state` (reuse decisions),
  `pr_scan.py:scan_planned` (shared CPG for batching), `pr_scan.py:collect_candidates`,
  `bundles.py` (pinned SARIF), `reports.py:projection`, `sarif_export.py:get_sarif`,
  `scanning.py:scan_report`.

#### `candidates` — one deterministic or LLM-proposed candidate

| Column | Type | Meaning |
| :--- | :--- | :--- |
| `id` | UUID | `candidate_id` in the API. |
| `attempt_id` | FK `scan_attempts`, indexed | Unique with `fingerprint`. |
| `fingerprint` | 64 hex | Stable identity of the finding location and rule within the attempt. |
| `evidence` | JSON | Normalized SARIF result: `rule_id`, tool name/version, primary location (`path`, `line`, `end_line`, `sha256`), `location_status`, `origin` (`deterministic` or `llm_discovery`), `cwe`, flow steps. |

* **Written by:** `joern.py:discover` (from `sarif.py:normalize`), and
  `llm_discovery.py:_persist_candidates` (origin `llm_discovery`, attached to the anchor
  attempt).
* **Read by:** `pr_scan_stages.py:fingerprints` (triage order), `bundles.py:build_bundle`,
  `pr_scan.py:collect_candidates` (relevance labels), `reports.py:projection`,
  `Service.candidate`.

### 4.4 Evidence, model calls and budgets

#### `evidence_bundles` — what a model may see (content-addressed)

| Column | Type | Meaning |
| :--- | :--- | :--- |
| `id` | PK, 64 hex | SHA-256 of `content`; verified on every read (`bundles.py:get_bundle`). |
| `candidate_id` | FK `candidates`, indexed | |
| `content` | JSON | Capped bundle: ≤ 8 locations, ≤ 16 KiB source excerpts, ≤ 32 KiB envelope; each excerpt hashed against the snapshot manifest; `status` (`ready`/`partial`), `engine_id`, `classification`, `run_id`, `window`, `envelope`. |

* **Written by:** `bundles.py:build_bundle` (`_build_bundle` for Joern, `_build_llm_bundle` for
  LLM candidates). Identical inputs give the same ID, so a rebuild is idempotent.
* **Read by:** `triage.py:_prepare` (request body), `joern_claims.py` gates (re-verify quotes,
  sink syntax, flow), `reports.py:projection` (bundle scope per call), `Service.candidate`.

#### `triage_budgets` — per-run money and request limits

| Column | Type | Meaning |
| :--- | :--- | :--- |
| `run_id` | PK, FK `runs` | |
| `limit_micro_usd` | bigint | Budget shared by triage and discovery calls. Fixed once set. |
| `max_requests` | int (default 100) | Model-call cap for the run. Fixed once set. |

* **Written by:** `triage.py:set_budget`, called from `scan_pull_request` when the scan is
  metered (always for API scans: `service.budget_micro_usd`, `service.max_requests`).
* **Read by:** `triage.py:_prepare` and `llm_discovery.py` before every reservation. Spent
  money is the sum of `triage_calls.charged_micro_usd` and `discovery_calls.charged_micro_usd`
  of the run.

#### `triage_calls` — the advisory-call ledger

| Column | Type | Meaning |
| :--- | :--- | :--- |
| `id` | UUID | `call_id`. |
| `run_id` | FK `runs`, indexed | Unique with `request_key`. |
| `bundle_id` | FK `evidence_bundles` | The evidence that was (or would be) sent. |
| `request_key` | ≤ 200 | `pipeline-triage:<sha256(identity)[:56]>:<generation>` (`pr_scan_stages.py:request_key`). The identity covers config digest, adapter, attempt, fingerprint, bundle, policy, metering and degraded-evidence flags. |
| `request_sha256` | 64 hex | SHA-256 of body, config, adapter, prompt and gate versions, policy and preflight. Same key + other digest is refused. |
| `created_at` | timestamp | |
| `state` | ≤ 40 | Section 5.4. |
| `charged_micro_usd` | bigint | Reservation while `running`; actual price after; 0 for 429 and pre-send stops. |
| `result` | JSON | `reserved_micro_usd`, provider, model, usage, `simulated`, `metered`, `evidence_gate` (status, passed), `review_policy`, `review_preflight`, decision (labelled unverified), `source: cache` + `cached_from` for cache hits. |

* **Written by:** `triage.py:_prepare` (row in `running` with a reservation, or a final
  pre-send state such as `budget_exhausted`), `triage.py:_finish` (final state, price,
  result), `triage.py:_sweep` / `mark_interrupted` (`running` → `unknown`).
* **Read by:** `pr_scan_stages.py:request_key` (generations), `triage.py:triage_report`
  (ledger export), `reports.py:projection` (triage history per candidate, costs),
  `pr_scan.py:latest_calls`, `Service.candidate`, `Service.usage`.

#### `triage_cache` — reusable decisions (verdict cache)

| Column | Type | Meaning |
| :--- | :--- | :--- |
| `evidence_sha256` | PK, 64 hex | SHA-256 of bundle, model config, adapter, review policy and preflight (`triage.py:evidence_sha256`). |
| `call_id` | FK `triage_calls` | The call whose decision may be reused. |
| `created_at` | timestamp | |

* **Written by:** `triage.py:_finish` after a successful, gated call (not for cache hits and not
  for `reservation_exceeded`).
* **Read by:** `triage.py:_prepare` when `verdict_cache` is on. A hit is still recorded as a new
  `triage_calls` row (charged 0) and the evidence gate runs again on the reused decision.

#### `discovery_calls` — the LLM-discovery ledger

| Column | Type | Meaning |
| :--- | :--- | :--- |
| `id` | UUID | |
| `run_id` | FK `runs`, indexed | Unique with `request_key`. |
| `attempt_id` | FK `scan_attempts`, indexed | Anchor attempt that receives the proposed candidates. |
| `request_key` | ≤ 200 | `pr-discovery:<attempt>:<identity>` with generations (`pr_scan_stages.py:discovery_key`). |
| `request_sha256` | 64 hex | Digest of the diff packet and config. |
| `created_at` | timestamp | |
| `state` | ≤ 40 | `running` while in flight, then `completed`, or a failure such as `unknown`, `rate_limited`, `invalid_output`, `budget_exhausted`, `request_limit_exhausted`. A `skipped_no_marker` pass makes no call and stores no row. |
| `charged_micro_usd` | bigint | |
| `result` | JSON | Proposals (validated against the packet), usage, provider, `simulated`. |

* **Written by:** `llm_discovery.py:run_diff_discovery` → `_record_live` / `_record_replay`.
* **Read by:** `llm_discovery.py:discovery_report` (ledger export), `reports.py:projection`
  (`discovery_call_count`, costs), `scan_pull_request` (discovery charges), budget sums.

### 4.5 Reports

#### `published_reports` — immutable profile reports (content-addressed)

| Column | Type | Meaning |
| :--- | :--- | :--- |
| `id` | PK, 64 hex | SHA-256 of `content`; the `report_id`. Re-checked on every read (`reports.py:verified`). |
| `run_id` | FK `runs`, indexed | Unique with `version` and with `input_digest`. |
| `version` | int | 1, 2, … per run. |
| `input_digest` | 64 hex | SHA-256 of the projection before `version`/`created_at`. Identical state returns the existing report. |
| `created_at` | timestamp | |
| `content` | JSON | `report_kind: pr_scan_profile_report`, `projection_version: "16"`, run/attempt IDs, PR provenance, language, profile, CWE scope, coverage fields, counts, triage history per candidate (no model prose, no source), costs, `security_verdict: not_adjudicated`, limitations. |

* **Written by:** `reports.py:publish_report`, called from `pr_scan_stages.py:export_profile`.
* **Read by:** `reports.py:get_report` (ownership check through `runs.repo_id`; latest-attempt
  rule), `render_report` (JSON/Markdown/HTML/CSV), `Service.report`.

### 4.6 Tables kept from the full product (not written by any PR scan path)

| Table | Why it is still in the schema | Still read? |
| :--- | :--- | :--- |
| `source_indexes`, `indexed_files` | Python syntax and Joern inventories (`indexing.py:build_index`) | `intake.run_status` reads; no PR path builds an index |
| `codeql_attempts` | Old CodeQL route | No |
| `operator_reviews` | Operator review ledger | No |
| `rule_drafts`, `rule_approvals`, `profile_drafts`, `profile_approvals`, `profile_tests` | Runtime profile approval workflow | No |
| `rule_registries` | Approved runtime profile registry | Yes: `joern_profiles.py` reads the latest version in `--profile-mode approved`; empty means packaged profiles only |
| `benchmark_scorecards` | Benchmarks | No |

They stay so that migrations `0001`–`0016` apply unchanged and older state upgrades.

---

## 5. State machines

### 5.1 `pr_scan_requests.state`

```
             submit()                 _claim()
   (none) ───────────► queued ─────────────────► running ──────────────► completed
                         │  ▲                       │   │   run_one()     completed_with_gaps
          cancel()       │  │ recover() at start    │   │                 no_supported_cwe
          (while queued) │  └───────────────────────┘   │                 failed
                         ▼                              │ cancel_requested + check_cancel()
                     cancelled ◄────────────────────────┘
```

* Only `queued` rows absorb duplicates; a `running` row may be scanning an older head, so a new
  push makes a new row.
* `completed`, `completed_with_gaps` and `no_supported_cwe` with a `result_sha256` are
  reusable (`REUSABLE`).

### 5.2 `import_items.state` and `runs.state`

```
 import_items:  ready ──process()──► processing ──capture ok──► snapshotted
                  │                      │ capture/verify error ──► failed
                  └─ validation error ──► rejected      (3 interrupted attempts ──► failed)

 runs:          admitted ──────────────────────────────► snapshotted
                    └──────── capture/verify error ────► failed
```

### 5.3 `scan_attempts.report.status`

```
 running ──► partial                    (normalized SARIF and candidates stored;
    │                                    Joern never records "completed")
    └──────► failed                     (failure_kind, failed_stage; no candidates)
```

A `running` attempt left by a killed process is not reused: `scan_one` treats a non-usable
previous attempt as `previous_attempt_failed` and scans again.

### 5.4 `triage_calls.state`

```
                         _prepare()
          ┌──────────────────┼────────────────────────────────────────────┐
          ▼                  ▼                                            ▼
 incomplete_evidence   budget_exhausted / request_limit_exhausted     running (reserved)
 unsupported_rule      (nothing sent, charged 0)                          │ provider call
 (nothing sent)                                                           │ _finish()
                                                                          ▼
   completed ──gate──► advisory_unverified | evidence_rejected      rate_limited (charged 0,
   invalid_citations | invalid_rationale | invalid_output            next run sends a new
   reservation_exceeded                                              generation)
   unknown  (provider error, or swept from running after a crash; re-sent only with
             retry_unknown, as a new generation)
```

---

## 6. Scenario walkthroughs

Each diagram shows the main participants left to right. `DB:` lines name the table and the
change. Numbers in the text match the numbers in the diagram.

### 6.1 Scenario A — Submit a scan through the API

```
 Client/Action          REST API              Service                          DB
     │  POST /v1/pr-scans  │                     │                              │
     │  Bearer + Idem-Key  │                     │                              │
     │────────────────────►│ (1) body ≤ 64 KiB   │                              │
     │                     │────authenticate────►│ (2) sha256(bearer) lookup ──►│ api_principals
     │                     │                     │     or OIDC verify ─────────►│ api_principals upsert
     │                     │                     │ (3) rate limit (memory)      │
     │                     │────submit()────────►│ (4) parse URL, scope check   │
     │                     │                     │ (5) resolve CWEs, comment ok │
     │                     │                     │ (6) idempotency lookup ─────►│ pr_scan_requests
     │                     │                     │ (7) dedup lookup (queued) ──►│ pr_scan_requests
     │                     │                     │ (8) queue depth count ──────►│ pr_scan_requests
     │                     │                     │ (9) insert queued row ──────►│ pr_scan_requests +
     │                     │                     │                              │ pr_scan_events(queued)
     │                     │                     │ (10) wake worker             │
     │  202 {run_id, ...}  │◄────────────────────│ (11) optional wait ≤ 60 s    │
     │◄────────────────────│                     │                              │
```

1. `pr_scan_api.py` refuses a declared body over 64 KiB before parsing.
2. `Service.authenticate` hashes a `vfpr_…` token and looks up `api_principals.lookup_sha256`; a
   JWT goes to `oidc_principal`, which verifies it (`pr_scan_oidc.py:verify`) and creates or
   refreshes the `oidc:<repo>` row. A disabled row is refused.
3. `RateLimiter.check` counts requests per principal in process memory.
4. `Service._ref` parses the PR URL against configured hosts and checks the repository against
   `repo_patterns` (`allowed`). An unconfigured host is refused here.
5. `_resolve` applies `default_cwes` with `add`/`replace`; `_may_comment` checks the principal's `may_comment` flag
   and host `comments_enabled` when `comment: true`.
6. With an `Idempotency-Key`, an existing row with the same body is returned; another body is
   `409`.
7. Otherwise a **queued** row with the same `dedup_key` is returned with `deduplicated: true`.
8. Otherwise the queue depth (`queued` + `running`) is checked: `503 queue_full` above
   `max_queue_depth`.
9. `_insert` writes the row (`state=queued`, `attempts=0`, `comment_state=pending` or
   `not_requested`) and the `queued` event in the same transaction.
10. `wake.set()` lets the worker claim at once.
11. `_accepted` returns `202` with `run_id`, or waits up to `wait_seconds` and returns `200` with
    the result. No network call happens on this path.

### 6.2 Scenario B — The worker runs one scan (end to end)

This is the core data flow. The CLI `pr-scan` command runs the same `scan_pull_request`
without the queue rows.

```
 Worker(Service)   scan_pull_request   github_pr / GitHub   intake/artifacts   Joern stages        DB
   │ (1) _claim ────────────────────────────────────────────────────────────────────────────►│ requests: running
   │──run_one──────►│                                                                         │ events: started
   │                │ (2) resolve CWEs, classification check, preflight
   │                │ (3) resolve_pull ──►│ GET PR, files+patches (pinned head)
   │◄─on_resolved───│                     │                                                   │
   │ (4) request_key, head_sha ──────────────────────────────────────────────────────────────►│ requests, events: acquired
   │     _reusable? (see 6.3)           │
   │────────────────►│ (5) acquire_pull ──►│ GET tarball@head → repack → source.zip,
   │                │                     │ pull-request.json, acquisition.json, input.csv
   │                │ (6) import_acquisition ─────────────►│ submit ───────────────────────────►│ imports, import_items,
   │                │                                      │                                   │ repositories, runs(admitted)
   │                │                                      │ process: capture, verify receipt ─►│ snapshots, runs(snapshotted),
   │◄──on_run───────│                                      │                                   │ import_items(snapshotted)
   │ (7) veriflow_run_id ────────────────────────────────────────────────────────────────────►│ requests
   │                │ (8) plan: changed languages × CWEs → profiles
   │                │ (9) set_budget (metered) ─────────────────────────────────────────────►│ triage_budgets
   │                │ (10) scan_planned ───────────────────────────────►│ per language:       │
   │                │                                                    │ scan_one(first) ───►│ scan_attempts(running→…),
   │                │                                                    │ batch JVM (others)  │ candidates
   │                │                                                    │ scan_one(rest) ────►│ scan_attempts, candidates
   │◄─check_cancel──│ (11) between steps ─────────────────────────────────────────────────────►│ requests.cancel_requested?
   │                │ (12) discover_diff (optional) ─────────────────────────────────────────►│ discovery_calls,
   │                │                                                                         │ candidates(llm), attempts
   │                │ (13) label: collect_candidates + ChangeIndex → in_diff/touches/outside  │ (reads candidates, attempts)
   │                │ (14) TriageStage (see 6.4) ─────────────────────────────────────────────►│ evidence_bundles,
   │                │                                                                         │ triage_calls, triage_cache
   │                │ (15) export ───────────────────────────────────────────────────────────►│ published_reports
   │                │      files: reports/<lang>-<profile>/*, triage-ledger.json
   │                │ (16) coverage gaps, state, result.json
   │◄───result──────│
   │ (17) state, result_sha256, finished ────────────────────────────────────────────────────►│ requests, events: finished
   │ (18) post_comment if requested (see 6.6) ───────────────────────────────────────────────►│ pr_comments, requests
```

1. `Service._loop` calls `_claim`: the oldest `queued` row becomes `running`, `attempts + 1`,
   `started_at` set, event `started`. One worker thread, one scan at a time.
2. `scan_pull_request` resolves the CWE set before any network call, checks that each model
   config allows the host classification, and runs `pr_scan_stages.py:preflight` (live configs
   need the API key variable and, by default, a connectivity probe). The output directory is
   `pr-scans/<run_id>`; `resume=True` if it already exists.
3. `github_pr.py:resolve_pull` reads PR metadata and the changed-file list with patches,
   bounded by `limits` (file count, patch bytes, response size). `changed_lines` parses each
   patch into head-side ranges. The head SHA is pinned here.
4. `Hooks.on_resolved` computes `request_key` (includes head and base SHA) and stores it with
   `head_sha`; event `acquired`. If a reusable result exists, the scan stops here (6.3).
5. `acquire_pull` downloads the tarball **of the pinned head**, repacks it into a stored ZIP
   (links, special files, LFS pointers, oversized files omitted and listed), and writes the
   receipt `acquisition.json` (head/base SHA, archive and inventory digests, omissions) and a
   one-row `input.csv`. A moving head is refused.
6. `import_acquisition` admits it through intake: `submit` creates `imports`, `import_items`,
   maybe `repositories`, and `runs` (`admitted`); the receipt is parsed into
   `spec.acquisition_data` (`acquisition_provenance.py:admit`; only `github_pr` receipts are
   accepted). Under `exclusive_worker`, `process` captures the archive into
   `artifacts/<snapshot_id>/`, checks it against the receipt (`verify_snapshot`), and writes
   `snapshots` and `runs.snapshot_id` (`snapshotted`).
7. `Hooks.on_run` stores `veriflow_run_id` on the queue row.
8. `changed_languages` maps extensions of non-removed changed files to languages;
   `pr_scan_cwes.support` intersects them with the CWE catalog; `plan_profiles` picks
   (language, profile) pairs in catalog order. Unsupported CWEs and languages become gaps.
9. For metered scans `set_budget` writes `triage_budgets` once for the run.
10. `scan_planned` groups the plan by language. For each language `scan_one` runs the first
    profile (`joern_pipeline.scan_run` → `joern.discover`): a `scan_attempts` row in `running`,
    Joern stages in `scans/<attempt_id>/` (CPG in `scans/cpg/<key>/`, shared by the language),
    then candidates and the final report in one transaction. The other batchable profiles run
    in one Joern JVM against the shared CPG (`joern_batch.run_batch`), and `scan_one` stores
    each as its own attempt. A previous usable attempt with the same query digest is reused
    (`action: reused`).
11. `Hooks.check_cancel` reads `cancel_requested` between steps and raises `ScanCancelled`.
12. With discovery on, `discover_diff` sends changed hunks per language (only when a hunk has a
    CWE marker, unless `skip_without_marker` is off) and stores proposals as `candidates` with
    origin `llm_discovery` on an anchor attempt (6.5).
13. `verified_source` re-verifies the snapshot. `collect_candidates` reads every attempt's
    candidates, builds a location key, and `ChangeIndex.relevance` labels each one from the
    changed lines. `deduplicate` merges rows with one location key (Joern rows lead), and
    `triage_plan` selects candidates for triage (`relevant` scope: those touching the diff).
14. `TriageStage` triages the selected candidates profile by profile (6.4).
15. `export` publishes one `published_reports` row per attempt and writes six report files,
    the scan report Markdown, SARIF and the run ledgers.
16. `coverage_gaps` lists file-list truncation, omitted files, unparsed patches, unsupported
    CWEs, profiles not scanned, incomplete triage and incomplete discovery. `run_state` gives
    `failed`, `no_supported_cwe`, `completed_with_gaps` or `completed`. `result.json` is written.
17. `run_one` stores the final state, a safe error and `result_sha256` (SHA-256 of
    `result.json`), and event `finished`.
18. If a comment was requested and a result exists, `post_comment` runs (6.6); a comment
    failure never changes the scan state.

### 6.3 Scenario C — Same-head reuse and deduplication

```
 Client        Service.submit                 DB                       Worker / Hooks
   │ POST (same PR)  │                          │                              │
   │────────────────►│ dedup_key matches a ────►│ queued row exists?           │
   │                 │ queued row               │  yes → return it             │
   │◄── 202 deduplicated:true ──────────────────│  (no new row)                │
   │                 │                          │                              │
   │ POST (after the first finished, same head) │                              │
   │────────────────►│ new queued row ─────────►│ pr_scan_requests(queued)     │
   │◄── 202 ─────────│                          │                              │
   │                 │                          │◄──────── _claim ─────────────│
   │                 │                          │  resolve_pull (metadata only)│
   │                 │                          │◄── on_resolved: request_key ─│
   │                 │                          │  _reusable(request_key):     │
   │                 │                          │  REUSABLE state + digest ───►│ source run found
   │                 │                          │  reused_from = source ◄──────│ read pr-scans/<source>/result.json
   │                 │                          │  event: reused               │ write own result.json
   │                 │                          │  state = source's state ◄────│ (no download, no model call)
```

* Deduplication (`dedup_key`) happens at submit time and only against `queued` rows: the queued
  row reads the newest head when it starts, so one scan covers both requests.
* Reuse (`request_key`) happens after PR resolution, because it needs the head and base SHA.
  The new row keeps its own `run_id`, records `reused_from`, copies the earlier result into its
  own `result.json`, and stores its own `result_sha256`. No archive download, no intake and no
  model call happen.

### 6.4 Scenario D — Triage of one candidate (gates, budget, cache, ledger)

```
 TriageStage / triage_candidates      bundles / gates          triage._prepare / _finish        Provider       DB
   │ (1) enter: calls_in_flight lock, sweep ──────────────────────────────────────────────────────────────────►│ triage_calls running→unknown
   │ (2) for each selected fingerprint (sorted)
   │──build_bundle──────────────────►│ excerpts hashed vs manifest ────────────────────────────────────────────►│ evidence_bundles
   │ (3) policy: profile gate, or exploratory gate for LLM origin
   │ (4) request_key(identity, generation) ◄─────────────────────────────────────────────────────────────────────│ triage_calls (by key prefix)
   │──prepare(defer=True)────────────────────────────────────────►│ (5) existing key? return stored result
   │                                                              │ (6) review_preflight (gate)
   │                                                              │ (7) budget/request check ─────────────────►│ triage_budgets, sums
   │                                                              │     full only of in-flight → DEFERRED
   │                                                              │ (8) cache lookup ──────────────────────────►│ triage_cache
   │                                                              │ (9) insert call: running + reservation ───►│ triage_calls
   │ (10) cache hit → finish locally; else submit to pool ───────────────────────────────►│ invoke (429 backoff)
   │◄─────────────────────────────────────────────────────────────────── reply ──────────│
   │──finish_triage──────────────────────────────────────────────►│ (11) price, citations, evidence gate
   │                                                              │      final state + charge ────────────────►│ triage_calls
   │                                                              │ (12) cache insert (gated success) ────────►│ triage_cache
   │ (13) breaker.record(state); stop on budget/limit/breaker
   │ (14) drain all calls in flight before returning (also on errors and interrupts)
```

1. `TriageStage.__enter__` takes the "calls in flight" lock and runs `sweep_interrupted`:
   `triage_calls` rows still `running` from a dead process become `unknown` (they may have been
   charged, so they are never sent again automatically).
2. `triage_candidates` walks the attempt's fingerprints in order, skipping those not selected.
   `verification_scope()` makes one full snapshot check per profile; each excerpt is still
   hashed as it is read.
3. A Joern candidate uses its profile's review policy; an LLM candidate always uses the
   exploratory gate; an ungated candidate may be skipped (`ungated_triage`).
4. `request_key` derives a stable key from the identity. The generation number advances only
   after `rate_limited`, or after `unknown` when `retry_unknown` is set.
5. `_prepare` returns the stored result if the key exists (resume never re-sends) and refuses
   a key reused with another request digest.
6. The review preflight runs the deterministic gate checks before anything is sent.
7. The reservation (estimated input + max output tokens) is checked against
   `triage_budgets.limit_micro_usd` minus the run's charges and against `max_requests`. If the
   budget is full only of calls in flight, `_prepare` returns `DEFERRED`; the stage drains and
   retries once without deferral. Otherwise a pre-send stop is stored (`budget_exhausted`,
   `request_limit_exhausted`, `incomplete_evidence`, `unsupported_rule`) with charge 0.
8. With the verdict cache on, `evidence_sha256` is looked up in `triage_cache`.
9. The call row is inserted as `running` with the reservation as its charge, so a crash leaves a
   conservative charge on the ledger.
10. A cache hit is finished on the same thread (charge 0, `source: cache`). Otherwise the body
    goes to the thread pool (`triage_concurrency` calls at most); `send` retries HTTP 429 with
    backoff and logs `rate_limited_retry`.
11. `_finish` prices the usage, validates citations and rationale, runs the evidence gate, and
    stores the final state (`advisory_unverified`, `evidence_rejected`, `invalid_*`,
    `reservation_exceeded`, `rate_limited` with charge 0, or `unknown`).
12. A gated success adds a `triage_cache` row for later reuse.
13. `ProviderBreaker.record` stops new calls after 3 consecutive `unknown` or 3 consecutive
    persistent 429 outcomes; budget and request-limit stops end the run's triage.
14. `drain()` in a `finally` block records every call in flight before the stage returns, even on
    an error or a keyboard interrupt.

### 6.5 Scenario E — Additive LLM discovery over changed hunks

```
 discover_diff                 llm_discovery.run_diff_discovery           Provider        DB
   │ (1) per language with LLM routes
   │ (2) anchor = a Joern attempt of the language, or discovery_only_attempt ──────────────────►│ scan_attempts (anchor)
   │ (3) key = discovery_key(pr-discovery:<attempt>:<identity>) ◄─────────────────────────────────│ discovery_calls
   │──────────────────────────────►│ (4) build_diff_packet: hunks + 8 lines context, CWE markers
   │                               │ (5) no marker and skip → state skipped_no_marker (no call)
   │                               │ (6) budget check, insert running ───────────────────────────►│ discovery_calls
   │                               │──────────────── invoke ───────────────►│
   │                               │◄─────────────── proposals ─────────────│
   │                               │ (7) validate proposals against the packet
   │                               │ (8) record result + charge ─────────────────────────────────►│ discovery_calls
   │                               │ (9) persist candidates (origin llm_discovery) ──────────────►│ candidates, attempt count
   │◄──────── pass summary ────────│
```

1. Languages come from `discovery_languages(support)`: supported CWEs whose route allows LLM
   discovery.
2. Proposed candidates must hang off an attempt. `pipeline.py:discovery_anchor` picks a Joern
   attempt of the language; a language with LLM routes but no deterministic profile gets an
   attempt made by `discovery_only_attempt`.
3. `discovery_key` gives a stable key with generations, like triage.
4. `build_diff_packet` sends only changed hunks with 8 lines of context, for the target CWEs.
5. With `skip_without_marker` (default), no call is made when no hunk has a CWE marker. This is
   a coverage gap (`llm_discovery_not_completed`), never a negative result.
6. The call is checked against the same run budget and request cap as triage.
7. Proposals are checked against the packet (paths, lines, quoted text) before storage.
8. The call row stores the outcome and charge (`rate_limited` is re-sent on the next run).
9. Accepted proposals become `candidates` with `origin: llm_discovery`; they are later
   triaged only through the exploratory gate.

### 6.6 Scenario F — Post or update the one PR comment

```
 Service.post_comment              DB                          pr_comment.publish        GitHub
   │ (1) read row, result digest ─►│ pr_scan_requests            │                          │
   │ (2) check result.json SHA-256 │                             │                          │
   │ (3) newer-run check ─────────►│ pr_comments                 │                          │
   │     older than last writer → comment_state skipped_newer_run│                          │
   │ (4) render(result) (inert text, no source)                  │                          │
   │──────────────────────────────────────────────────────────►│ (5) known id → PATCH ───►│
   │                                                             │     else find by marker  │
   │                                                             │     and author → PATCH,  │
   │                                                             │     or POST new ────────►│
   │◄──────────────── action, id, url ───────────────────────────│ (6) retries with backoff │
   │ (7) upsert ──────────────────►│ pr_comments                 │                          │
   │ (8) comment_state, url, event►│ pr_scan_requests, events    │                          │
```

1. The request's `result_sha256` and creation time are read.
2. `result.json` must hash to `result_sha256`; otherwise `comment_state = failed`
   (`result_integrity`).
3. If `pr_comments.last_run_created_at` is newer than this request, the comment is left alone
   (`skipped_newer_run`). A later scan therefore always wins.
4. `pr_comment.render` escapes HTML/Markdown, turns mentions, URLs and commit-like hex into code
   spans, and shows model output as unverified. It contains no source text.
5. `publish` edits the known comment, or finds it by the hidden marker **and** the PAT user as
   author, or creates it. A lost response cannot create a second comment.
6. Transient errors retry with backoff; "may not write" stops at once.
7. `pr_comments` stores the comment ID, URL, last writer, head SHA and body digest.
8. The request gets `comment_state` (`posted`/`updated`/`failed`/…) and a `comment_<state>` event.
   `POST /v1/pr-scans/{id}/comment` runs the same function again for a final scan.

### 6.7 Scenario G — Restart recovery and resume

```
 Process start (Service.start)          DB                              Worker
   │ (1) migrate schema ──────────────►│ alembic_version → 0016
   │ (2) recover(): running → queued ─►│ pr_scan_requests, events(requeued_after_restart)
   │ (3) start worker thread ─────────────────────────────────────────►│ _claim (attempts+1)
   │                                                                    │ scan_pull_request(resume=True)
   │                                   │◄── (4) existing_acquisition: reuse receipt + metadata
   │                                   │◄── (5) intake: same idempotency key → same import/run
   │                                   │◄── (6) scan_one: reuse usable attempts with same query
   │                                   │◄── (7) TriageStage sweep: running calls → unknown
   │                                   │◄── (8) request_key: recorded calls are not re-sent
```

1. The server applies migrations at start.
2. `recover` puts every `running` request back to `queued` with an event.
3. The worker claims it again; `attempts` grows, and the output directory already exists, so the
   scan runs with `resume=True`.
4. `existing_acquisition` reuses a finished acquisition directory; a broken one is moved aside to
   `acquisition-failed-N` and acquisition starts again.
5. The intake key is derived from the receipt and directory, so `submit` returns the same import
   and run; `process` skips already snapshotted items and recovers interrupted ones.
6. `prior_attempts` + `attempt_state` reuse usable attempts with an unchanged query digest; a
   failed or still-`running` attempt is scanned again.
7. Calls left `running` become `unknown` and keep their reserved charge.
8. Every other recorded call is found by its request key and returned without a new provider
   call, so a restarted scan is never charged twice.

### 6.8 Scenario H — Cancel

```
 Client             Service.cancel                    DB                         Worker
   │ POST cancel ───►│ row queued?  → state cancelled ►│ requests, events(cancelled)
   │                 │ row running? → cancel_requested►│ requests, events(cancel_requested)
   │                 │                                 │◄── check_cancel between steps ──│
   │                 │                                 │    ScanCancelled raised          │
   │                 │                                 │    calls in flight drained       │
   │                 │                                 │◄── run_one: state cancelled ─────│
   │                 │                                 │    comment_state skipped_cancelled
```

* A queued scan ends at once. A running scan stops at the next `check_cancel` point (between
  acquisition, intake, scans, discovery and triage); provider calls already in flight are still
  finished and recorded. A final scan answers `409 already_final`.

### 6.9 Scenario I — Read results and reports

```
 Client                         Service                              DB / files
   │ GET /result ──────────────►│ _row (principal scope) ───────────►│ pr_scan_requests (state, digest)
   │                            │ 409 until FINAL                    │
   │                            │ read result.json, check SHA-256 ──►│ pr-scans/<id>/result.json
   │◄── result JSON ────────────│                                    │
   │ GET /reports/{report_id}?format=sarif|csv|… ─────────────────────►│
   │                            │ get_report(repo_id, report_id) ───►│ published_reports (verify id),
   │                            │ ownership via runs.repo_id         │ runs
   │                            │ render_report / get_sarif ────────►│ scans/<attempt>/results.sarif
   │◄── document ───────────────│                                    │ (digest pinned in attempt)
   │ GET /candidates/{id} ─────►│ candidate + bundles + call history►│ candidates, evidence_bundles,
   │◄── evidence + history ─────│                                    │ triage_calls
```

* Every read route checks `principal_id`/`repo_patterns` first (`Service._row`); another
  principal's run is not found.
* `result` refuses non-final scans (`409 not_final`) and scans without a result
  (`409 no_result`).
* Reports are verified by recomputing the content SHA-256; SARIF bytes are re-hashed against
  the attempt's `sarif_sha256`.

### 6.10 Scenario J — Operator console session (read-only)

```
 Operator / browser            veriflow ui (Console)        StateReader                  State directory
   │ veriflow --state-dir D ui ──►│ (1) loopback_address(host)   │                              │
   │                              │     refuse non-loopback      │                              │
   │                              │ (2) StateReader(D) ─────────►│ veriflow.db exists? ────────►│ (no create)
   │                              │ (3) token = random 32 bytes  │                              │
   │◄── JSON {url: …?token=…} ────│     bind 127.0.0.1:port      │                              │
   │ GET /?token=T ──────────────►│ (4) Host check, compare T    │                              │
   │◄── 303 Location: /  ─────────│     Set-Cookie vfconsole_<port> (HttpOnly, SameSite=Strict)│
   │ GET / (cookie) ─────────────►│ (5) cookie check, route      │                              │
   │                              │──── overview() ─────────────►│ (6) mode=ro, query_only ────►│ pr_scan_requests,
   │                              │                              │     aggregate queries        │ triage_calls, attempts…
   │◄── HTML (escaped, no JS) ────│◄──── dicts ──────────────────│                              │
   │ GET /scans/{id} ────────────►│──── scan(id) ───────────────►│ (7) request or run ─────────►│ DB rows
   │                              │                              │     result.json, pipeline.log►│ files (bounded,
   │                              │                              │                              │ no symlinks)
   │ GET /reports/{rid}?format=…─►│──── report(rid) ────────────►│ (8) re-hash content = rid ──►│ published_reports
   │◄── report (HTML in sandbox) ─│     render_report()          │                              │
   │ GET /attempts/{aid}/sarif ──►│──── sarif(aid) ─────────────►│ (9) file SHA-256 = pinned ──►│ scans/<aid>/results.sarif
   │ POST … ─────────────────────►│ (10) 405, nothing written    │                              │
   │ Ctrl-C ─────────────────────►│ (11) shutdown; token gone    │                              │
```

1. `cli.py:ui_command` builds a `Console`. `console/server.py:loopback_address` accepts only
   `127.0.0.1`, `::1` or `localhost`; any other host ends the command with exit 1.
2. `console/data.py:StateReader` requires an existing `veriflow.db` and reads the packaged
   Alembic head for the schema check. It never creates the directory or runs a migration.
3. The token is `secrets.token_urlsafe(32)`, held only in the `Console` object. The URL is
   printed once as JSON; request lines are never logged.
4. `ConsoleHandler.route` first checks the `Host` header against the bound address and port
   (DNS rebinding defence), then compares the `token` query value in constant time and
   answers `303` to the same path without the token, setting the cookie.
5. Every later request needs the cookie `vfconsole_<port>` (the port keeps two consoles on one
   machine apart). Routes match only UUID or SHA-256 shaped IDs.
6. Each query opens its own connection with `mode=ro` and `PRAGMA query_only=ON`. WAL readers
   do not block the API server's writer, so the console can run during scans. The schema
   banner appears when `alembic_version` differs from the packaged head.
7. `StateReader.scan` looks up `pr_scan_requests` first, then `runs`, and reads the result and
   step log from `pr-scans/<id>/` (API) or from the directory above the CLI receipt. Files must
   be regular, not symbolic links, and under size limits; a missing file is shown as "not
   available", never as an empty result.
8. `StateReader.report` recomputes SHA-256 of the stored content and refuses a mismatch;
   `reports.render_report` renders the format. HTML reports get `default-src 'none'; sandbox`.
9. `StateReader.sarif` serves the SARIF bytes only when they hash to the attempt's
   `sarif_sha256`.
10. Any method except `GET`/`HEAD` gets `405`; no handler can write.
11. Ctrl-C stops the server; the token existed only in memory and is no longer valid.

**What each console page reads**

| Page | Tables (read-only) | Files |
| :--- | :--- | :--- |
| Overview | `pr_scan_requests`, `runs`, `scan_attempts`, `candidates`, `triage_calls`, `discovery_calls`, `repositories`, `api_principals` | `result.json` of CLI rows shown |
| Scans | `pr_scan_requests` + `api_principals` (API), `runs` + `import_items` (CLI), `scan_attempts` + `candidates` (counts) | CLI `result.json` for state and duration |
| Scan | `pr_scan_requests`, `runs`, `import_items`, `scan_attempts`, `candidates`, `triage_calls`, `discovery_calls`, `triage_budgets`, `pr_scan_events`, `published_reports` | `result.json`, `pipeline.log` |
| Step log | `pr_scan_requests` / `import_items` (to find the directory) | `pipeline.log` |
| Candidate | `candidates`, `scan_attempts`, `evidence_bundles`, `triage_calls`, `pr_scan_requests` | — |
| Report | `published_reports` | — |
| SARIF download | `scan_attempts` (`sarif_sha256`) | `scans/<attempt_id>/results.sarif` |
| Insights | `pr_scan_requests`, `scan_attempts`, `candidates`, `runs`, `triage_calls`, `discovery_calls` | `result.json` of the latest 200 API scans in the window |
| Principals | `api_principals`, `pr_scan_requests` | — |

Candidate rows on the scan page come from `result.json` when it exists, because only the
result holds relevance labels, deduplication and the triage view; otherwise they come from
`candidates` without those fields.

---

## 7. Cross-table invariants

| Invariant | Enforced by |
| :--- | :--- |
| One `pr_scan_requests` row per `(principal_id, idempotency_key)` | Unique constraint + `409` on another body |
| At most one queued row per `dedup_key` absorbs duplicates | `Service.submit` lookup in the same transaction |
| A request with `result_sha256` has a `result.json` with that digest | `run_one` writes both; readers re-hash |
| One `runs` row per admitted acquisition; a snapshot is shared by identical content | `imports.idempotency_key`, content-addressed `snapshots.id` |
| A snapshot matches its PR receipt (archive, file count, inventory digest) | `acquisition_provenance.verify_snapshot` |
| An attempt's `candidate_count` equals its `candidates` rows | `reports.projection` refuses to publish otherwise |
| One `candidates` row per `(attempt_id, fingerprint)` | Unique constraint |
| Bundle, report IDs are SHA-256 of their content | `get_bundle`, `reports.verified` |
| One model call per `(run_id, request_key)`; a key never changes its request | Unique constraints + `request_sha256` check |
| Run spend ≤ `triage_budgets.limit_micro_usd` (reservations included) | `triage._prepare`, `llm_discovery` budget checks |
| A comment is written only by the newest request of its PR | `pr_comments.last_run_created_at` check |
| The console never writes | `mode=ro` + `query_only` connections, `GET`/`HEAD` only, no migration |
| No secret value in any table | Only a SHA-256 lookup digest per bearer value (`api_principals.lookup_sha256`); config holds references; errors are safe text |
