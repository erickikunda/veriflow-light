# System Design Document: VeriFlow Light — GitHub Pull Request Scanning

* **Author(s):** VeriFlow Light maintainers
* **Reviewer(s):** `[Tech Lead]`, `[Security]`, `[SRE]` — to be assigned
* **Status:** `Draft`
* **Target Release / Milestone:** `v0.1.0 (first standalone release)`
* **Relevant Tickets / PRDs:** [PR scan implementation plan](../plans/pr-scan-implementation-plan.md),
  [extraction record](../development/light-extraction.md), slice notes
  `docs/development/pr-scan-p00.md` … `pr-scan-p10.md`
* **Detailed design:** [data model and data-flow walkthrough](data-flow-design.md)

---

## 1. Executive Summary & Context

VeriFlow Light scans one GitHub pull request (PR) and returns **evidence-backed
vulnerability candidates, never verdicts**. It pins the PR head commit, captures the head
source as an immutable snapshot, runs bounded Joern profiles offline over the changed
languages, optionally adds LLM discovery over the changed hunks, gates every model call on
re-verified evidence, and publishes immutable reports and at most one PR comment. Zero
candidates never means that a change is safe.

It is a standalone repository. It has no runtime, build or support dependency on the full
VeriFlow product from which it was extracted (see section 8).

### 1.1 Problem Statement

* Reviewers need a fast, repeatable signal about security-relevant flows that a PR touches,
  inside the PR workflow, without running the PR's code and without sending more source to a
  model than the evidence needs.
* The full VeriFlow product carries CSV batch intake, CodeQL, fleet services, SBOM/OSV and
  benchmark features. Teams that only need PR scanning had to deploy and qualify all of it.
* **Engineering motivation:** a smaller surface (one CLI, one REST service, one SQLite state
  directory, one container image) is easier to secure, qualify and operate.
* **Business impact:** PR-time triage of candidate weaknesses for nine languages, with
  explicit coverage gaps, bounded model cost and an audit trail of every model call.

### 1.2 Goals & Non-Goals

* **Goals (In-Scope):**
  * Scan one GitHub.com, GitHub Enterprise Server or GitHub Enterprise Cloud PR by URL,
    bound to one pinned head SHA; a head that moves during the scan is refused.
  * Nine languages through 31 packaged Joern profile bindings and 32 query files: Java, C#,
    Python, JavaScript, TypeScript, Go, Rust, C and C++.
  * Deterministic changed-file and changed-line analysis from the GitHub REST API; every
    candidate labelled `in_diff`, `touches_diff` or `outside_diff`.
  * Optional additive LLM discovery over changed hunks, and optional advisory triage behind
    deterministic evidence gates, with per-scan budgets and request caps.
  * A REST API with API tokens and GitHub Actions OIDC, a GitHub Action, idempotent and
    deduplicated submission, resumable scans, and one maintained PR comment.
  * Exports: JSON, Markdown, HTML, scan CSV, candidate CSV and SARIF 2.1.0.
  * A read-only operator console (`veriflow ui`) on loopback: scans, candidates, reports,
    logs and insights for one state directory, without SQL or JSON reading.
* **Non-Goals (Out-of-Scope):**
  * Security verdicts, proven reachability or proof that a change is safe.
  * Impact analysis beyond the changed files (callers of changed functions, dependents).
    Joern scans the full head snapshot of the changed languages, so cross-file flows into
    changed files are found, but indirectly affected candidates are labelled `outside_diff`.
  * CodeQL, CSV batch intake, generic Git or GCS acquisition, fleet scheduling, SBOM/OSV
    and benchmark execution.
  * Multi-replica or high-availability serving (one worker per state directory).
  * Building or running the scanned application. Kotlin is not supported.
  * Actions from the console (cancel, rescan, comment, principal changes) and remote or
    multi-user console access; the API and the CLI stay the only ways to change state.

---

## 2. Requirements & Service Level Objectives (SLOs)

### 2.1 Functional Requirements

* The system must accept a PR URL from the CLI (`veriflow pr-scan`) or from
  `POST /v1/pr-scans`, resolve it through the GitHub REST API with an operator-configured
  token reference, and refuse hosts that are not configured.
* The system must compute changed files and head-side changed line ranges deterministically
  from the PR patches; a file whose patch is missing or does not parse counts as changed
  throughout, and a truncated file list is a recorded coverage gap.
* The system must download the head archive with bounded size, member count and file size,
  never unpack recursively, never execute PR content, and bind the snapshot to an acquisition
  receipt (head SHA, base SHA, archive and inventory digests).
* The system must select Joern profiles from the changed languages and the effective CWE set
  (operator defaults plus `add` or `replace` request CWEs), and record unsupported CWEs and
  languages as gaps.
* The system must run evidence gates before any triage call; a failed gate abstains and never
  dismisses a candidate. Model output is labelled unverified.
* The system must answer `POST /v1/pr-scans` with `202` and a `run_id` without any network
  call, process scans in a durable queue, and resume a scan left `running` after a restart
  without a second model charge.
* The system must deduplicate a queued or running scan of the same PR, reuse a finished
  result for the same head, inputs and configuration, and honour `Idempotency-Key`.
* The system must post at most one comment per PR, update it on later scans, and never
  overwrite the comment of a newer scan.
* The system must let an operator browse one state directory in a web browser
  (`veriflow ui`): what needs attention, every scan (API and CLI), its profiles, candidates,
  coverage gaps, model calls, events, step log and reports, and aggregate insights. The
  console must listen on loopback only, require a token generated at start, and never write
  to the state directory.

### 2.2 Non-Functional Requirements & Scale Estimates

No production SLOs are defined yet. The table states design limits and the measurements
that exist; the measurements come from bounded synthetic fixtures and are not a capacity
claim.

| Metric | Baseline / Target | Notes / Assumptions |
| :--- | :--- | :--- |
| **Availability** | Single instance, no SLO | One container, one worker thread; `/v1/ready` reports `503` while the worker is down or a PAT is missing. Restart recovery is automatic. |
| **Submission Throughput** | Bounded by the per-principal rate limit (default 60/min) and `max_queue_depth` (default 100) | Above the queue depth: `503 queue_full`. Rate limit is in process memory. |
| **Scan Throughput** | 1 scan at a time per state directory | Scans are CPU/memory-bound in Joern; the JVMs of one scan run one after another. |
| **Submission Latency** | No network call on the request path | `wait_seconds` (≤ 60) lets a caller wait for a short scan. |
| **Scan Duration** | Fixture: ~6 s end to end (5.6 s Joern) for one Java PR; ~44 s for nine single-language fixture PRs | From `docs/development/light-acceptance.json` (ARM64, synthetic inputs). Real repositories take longer; per-profile query timeout default 600 s, extraction 300 s. |
| **Model Cost** | Per-scan `budget_micro_usd` (required for API scans) and `max_requests` (default 200) | Triage and discovery share the budget; verdict-cache hits cost nothing and do not count. |
| **Data Retention** | Indefinite (no automatic clean-up) | Reports are immutable; snapshots, CPGs and scan output stay in the state directory until an operator removes them. |

### 2.3 Capacity & Storage Planning

* **Storage Growth:** per scan ≈ admitted source (≤ 512 MiB limit; typically far less) +
  head archive (≤ 256 MiB) + Joern CPGs + reports and ledgers. A same-head rescan with the
  same inputs reuses the result and stores no new snapshot. Plan the `/state` volume as
  `average snapshot+CPG size × distinct PR heads scanned`, and add a clean-up procedure
  (none is automatic).
* **Network Bandwidth:** egress only to configured GitHub API and archive hosts and to model
  endpoints. Per scan: one PR metadata and file-list read (patches ≤ 8 MiB), one archive
  download (≤ 256 MiB), and bounded model calls (bundles ≤ 32 KiB, source ≤ 16 KiB each).
  Ingress is small JSON (request bodies ≤ 64 KiB declared length).
* **Memory Sizing:** Joern heap (`joern_heap_mb`, default 2048 MiB) plus about 2 GiB for the
  process; the container guide uses `--memory 8g --cpus 4`. CPU and memory grow with source
  size per language.

---

## 3. High-Level Architecture

### 3.1 Architecture Overview

```
 [GitHub Action / CI client]     [Operator CLI: veriflow pr-scan | api-token-* | doctor]
            │ HTTPS (Bearer API token or GitHub OIDC JWT)          │
            ▼                                                      │
 [TLS reverse proxy] ──► [REST API: FastAPI + uvicorn]             │
                          │ auth, scopes, rate limit, 64 KiB body  │
                          ▼                                        │
                 [Service: submit / dedup / reuse]                 │
                          │ queue row (pr_scan_requests)           │
                          ▼                                        ▼
                 [Single worker thread] ───────────────► [scan_pull_request]
                                                                  │
      ┌──────────────┬──────────────┬─────────────┬───────────────┼──────────────┬────────────┐
      ▼              ▼              ▼             ▼               ▼              ▼            ▼
 [GitHub REST]  [Archive intake] [Profile plan] [Joern scan]  [LLM discovery] [Gates +     [Reports,
 resolve PR,    immutable        languages ×    offline,      changed hunks   triage]      SARIF,
 files, patch   snapshot +       CWEs           shared CPG,   (optional)      (optional)   PR comment]
 (egress)       receipt                         batch JVM                                  (egress)
      │              │              │             │               │              │            │
      └──────────────┴──────────────┴─────────────┴───────┬───────┴──────────────┴────────────┘
                                                          ▼
                           [State directory: SQLite (WAL) + artifact store + scan output]
                                                          ▲
                                                          │ read-only (mode=ro, query_only;
                                                          │ bounded file reads, digests checked)
 [Operator browser] ──HTTP on 127.0.0.1/::1──► [Operator console: veriflow ui (stdlib HTTP)]
                    one-time token → HttpOnly cookie      server-rendered HTML, no JavaScript
```

The console is a separate process. It shares no memory with the API server, takes no worker
lock and can run while a scan is in progress, because WAL readers do not block the writer.

### 3.2 Core Components & Responsibilities

* **TLS reverse proxy (operator-provided):** TLS termination, request body bounds for
  chunked bodies, exposure of only the API port to runners.
* **REST API (`pr_scan_api.py`):** routes under `/v1`, bearer/OIDC authentication, error
  envelopes, declared body limit of 64 KiB.
* **Service (`pr_scan_service.py`):** token and OIDC principals, repository scopes, per-principal
  rate limit, idempotency, deduplication, same-head reuse, durable queue, one worker thread,
  restart recovery, events, cancellation, rescan, comment posting, usage and readiness.
* **PR acquisition (`github_pr.py`):** PR resolution, head pinning, changed files and patch
  line ranges, bounded archive download into a stored ZIP, acquisition receipt.
* **Scan orchestration (`pr_scan.py`, `pr_scan_stages.py`):** CWE resolution, profile
  planning, Joern scans with CPG sharing and batched queries, LLM diff discovery, candidate
  labelling and deduplication, triage stage, exports and coverage gaps.
* **Joern engine (`joern*.py`, `profiles/joern-packaged.json`, `queries/*.sc`):** bounded
  per-language discovery profiles; C# needs a pinned frontend repair, Rust a pinned toolchain.
* **Evidence and triage (`bundles.py`, `claims.py`, `joern_claims.py`, `triage.py`,
  `llm_discovery.py`, `models.py`):** capped bundles, gates that re-verify quoted source, sink
  syntax and flow against the snapshot, provider adapters (OpenAI, Anthropic, Ollama, replay),
  budgets, the provider breaker and the verdict cache.
* **Reports (`reports.py`, `sarif_export.py`, `scanning.py`, `pr_comment.py`):** immutable,
  content-addressed profile reports with PR provenance, and one inert PR comment.
* **Operator console (`console/`, `veriflow ui`):** read-only web view of one state directory
  (scans, candidates, reports, logs, insights). Loopback only, one-time token held in memory,
  SQLite opened read-only, no JavaScript. Design in section 4.4; operator steps in the
  [console guide](../guides/console.md).
* **Persistence (`persistence.py`, Alembic `migrations/`, head `0016`):** SQLite in WAL mode and
  an artifact store under one state directory, guarded by an OS file lock.

---

## 4. Detailed Component & Data Design

### 4.1 Data Models & Schemas

* **Storage Engine Choice:** SQLite (WAL mode, foreign keys on) through SQLAlchemy 2 and
  Alembic, plus a local content-addressed artifact store. One process owns a state directory;
  `exclusive_worker` is an OS file lock, deliberately not a distributed lease.
* **Primary Entities:**
  * `pr_scan_requests` — the queue row and final state of one API scan (unique
    `(principal_id, idempotency_key)`; indexed `dedup_key`, `request_key`, `repository`, `state`).
  * `pr_scan_events` — ordered events per request, read with a cursor.
  * `pr_comments` — the one comment per PR and the run that last wrote it.
  * `api_principals` — API callers (token holders and OIDC repositories); only a SHA-256
    lookup digest of the bearer value is stored, never a credential.
  * `imports`, `import_items`, `runs`, `snapshots` — archive intake and immutable snapshots.
  * `scan_attempts`, `candidates` — Joern attempts and their candidates.
  * `evidence_bundles`, `triage_calls`, `triage_budgets`, `triage_cache`, `discovery_calls` —
    the model-call ledger, budgets and the verdict cache.
  * `published_reports` — immutable reports; the primary key is the SHA-256 of the content.
  * The migration history also keeps tables of the full product (for example
    `operator_reviews`, `codeql_attempts`, `rule_*`, `profile_*`, `benchmark_scorecards`) so
    that existing state can upgrade; no PR scan path writes them.
* **Partitioning:** none; one state directory per deployment. Scan output goes to
  `<state-dir>/pr-scans/<run_id>`.

```sql
-- Queue row (abridged from persistence.PrScanRequest)
CREATE TABLE pr_scan_requests (
    id               VARCHAR(36) PRIMARY KEY,
    principal_id     VARCHAR(36) NOT NULL REFERENCES api_principals(id),
    idempotency_key  VARCHAR(200),
    body_sha256      VARCHAR(64) NOT NULL,
    dedup_key        VARCHAR(64) NOT NULL,   -- queued/running deduplication
    request_key      VARCHAR(64),            -- same-head result reuse
    repository       VARCHAR(400) NOT NULL,
    number           INTEGER NOT NULL,
    state            VARCHAR(30) NOT NULL,   -- queued | running | completed | completed_with_gaps
                                             -- | no_supported_cwe | failed | cancelled
    head_sha         VARCHAR(64),
    veriflow_run_id  VARCHAR(36),
    attempts         INTEGER NOT NULL,
    cancel_requested BOOLEAN NOT NULL,
    reused_from      VARCHAR(36),
    result_sha256    VARCHAR(64),
    comment_state    VARCHAR(30),
    UNIQUE (principal_id, idempotency_key)
);
```

Report contract: `report_kind = "pr_scan_profile_report"`, `projection_version = "16"`, one
report per (language, profile) attempt, with `acquisition_provenance` of kind `github_pr`
(URL, repository, number, head and base commits, archive and receipt digests, binding state),
`verified_finding_count: null`, `security_verdict: "not_adjudicated"` and
`coverage_verified: false`.

### 4.2 API Contracts

* **Protocol:** REST + OpenAPI (FastAPI); contract golden file
  `tests/fixtures/pr-scan-openapi-v1.json`.
* **Routes:** `POST /v1/pr-scans`, `POST /v1/pr-scans/preview`, `GET /v1/pr-scans`,
  `GET /v1/pr-scans/{run_id}` (`/result`, `/events`, `/candidates/{candidate_id}`, `/reports`,
  `/reports/{report_id}?format=json|markdown|html|scan-csv|candidates-csv|sarif`, `/summary`,
  `/comment`), `POST /v1/pr-scans/{run_id}/cancel|rescan|comment`, `GET /v1/cwes`,
  `/v1/config`, `/v1/usage`, `/v1/health`, `/v1/ready`.
* **Authentication:** `Authorization: Bearer vfpr_…` (API token; only its SHA-256 lookup digest
  is stored, in `api_principals.lookup_sha256`) or a GitHub
  Actions OIDC JWT (RS256, issuer, audience, `exp`/`iat`/`nbf` with 60 s leeway, and the
  `repository` claim; the principal may scan only that repository).
* **Idempotency Strategy:** `Idempotency-Key` is unique per principal in the database; the same
  key with another body is refused with `409`. Independently, a queued or running scan of the same PR is
  returned as `deduplicated: true`, and a finished scan with the same head SHA, base SHA,
  CWE set, triage scope and configuration digest is reused (`reused_from`) with no download
  and no model call. Model calls carry stable request keys, so a resumed scan never charges a
  call twice; an HTTP 429 or a requested retry of an `unknown` call gets a new generation.

### 4.3 Caching & Data Consistency Strategy

* **Cache Pattern:** three cache-aside layers, all in the state directory:
  * same-head result reuse (`request_key`),
  * the verdict cache (`triage_cache`): a stored model decision is reused when the evidence
    bundle, model configuration, prompt, gate and review policy are identical; the evidence
    gate runs again on the reused decision,
  * optional provider prompt caching (`prompt_cache` in a model config).
  * In process memory: OIDC signing keys (10 minutes; an unknown key ID refetches at most once
    a minute) and the per-principal rate limiter.
* **Invalidation & TTL:** cache keys include every input digest, so a change in input makes a
  new key; nothing is invalidated in place. Reports are immutable; identical state returns the
  existing report.
* **Consistency Model:** strong consistency inside one SQLite database and one process. Scans
  are bound to a pinned head SHA; a moving head during acquisition is refused, and a snapshot
  change during triage fails that profile's triage (digest mismatch).


### 4.4 Operator Console Design

**Purpose.** An operator who owns a state directory needs answers to three questions without
SQL: *what needs my attention*, *what happened in this scan*, and *what are the trends and
costs*. The console answers them from data that already exists; it adds no table, no
background job and no state.

**Modules.**

| Module | Responsibility |
| :--- | :--- |
| `console/server.py` | `Console` (bind check, token, socket, allowed `Host` values) and `ConsoleHandler` (request pipeline, routes, responses, security headers). Python stdlib `ThreadingHTTPServer`; no new dependency. |
| `console/data.py` | `StateReader`: read-only SQLite connections, schema check, bounded reads of `result.json` and `pipeline.log`, digest-checked reports and SARIF, and the queries behind every page. |
| `console/views.py` | Server-rendered HTML: layout, tables, cards, `<meter>` bars, badges. Every value goes through `html.escape`; no script is ever emitted. |
| `console/static/console.css` | The only static asset (light and dark themes); packaged in the wheel. |
| `cli.py:ui_command` | Builds a `Console`, prints the one-time URL as JSON, optionally opens the browser, serves until Ctrl-C. |

**Request pipeline** (every request, in this order):

```
 request ─► method GET/HEAD? ──no──► 405 (read-only)
              │ yes
              ▼
        Host header ∈ {127.0.0.1:port, localhost:port} (or [::1]:port)? ──no──► 403
              │ yes
              ▼
        /static/console.css? ──yes──► stylesheet (no data, no auth)
              │ no
              ▼
        ?token= present? ──yes──► constant-time compare ─ok─► 303 to same path without token,
              │ no                         │ bad              Set-Cookie vfconsole_<port>
              ▼                            ▼                  (HttpOnly; SameSite=Strict; Path=/)
        cookie vfconsole_<port> valid? ──no──► 401 "open the printed URL"
              │ yes
              ▼
        route ─► StateReader query/file read ─► views.* HTML ─► 200 + security headers
```

**Routes.**

| Route | Page | Main data |
| :--- | :--- | :--- |
| `/` | Overview | Attention counts (7 days), queue state, totals, spend, recent scans |
| `/scans?repository=&state=&kind=&page=` | Scans | `pr_scan_requests` (API) merged with `runs` that have no request (CLI), newest first, 50 per page |
| `/scans/{id}` (`?relevance=`) | Scan | Request or run, `result.json`, attempts, candidates, call ledger, budget, events, step log, published reports |
| `/scans/{id}/log` | Step log | Every event of `pipeline.log` |
| `/candidates/{id}` | Candidate | Candidate, its latest evidence bundle (digest re-checked), triage history |
| `/reports/{report_id}?format=…` (`html`, `markdown`, `json`, `scan-csv`, `candidates-csv`) | Report | `published_reports` content re-hashed, rendered by `reports.render_report` |
| `/attempts/{id}/sarif` | Download | `scans/<attempt>/results.sarif`, served only if it matches `sarif_sha256` |
| `/insights?days=…` (7, 30, 90, 365) | Insights | Aggregates over the window (table below) |
| `/principals` | Principals | `api_principals` with scan counts; no credential exists to show |

**Scan identity.** An API scan is identified by `pr_scan_requests.id`; a CLI scan by its
`runs.id` (UUIDs do not collide). `/scans/{id}` looks up a request first, then a run. The
result file of an API scan is `pr-scans/<id>/result.json`. A CLI scan's output directory is
derived from its intake row: the receipt path is `<output>/acquisition/acquisition.json`, so
the result is `<output>/result.json`. If that directory was moved or deleted, the page shows
database data and says that the result is not available.

**Read-only guarantees.**

* SQLite is opened as `file:<db>?mode=ro` with `PRAGMA query_only=ON`, one short-lived
  connection per query; no ORM session, no migration, no worker lock.
* The console refuses to start when `veriflow.db` does not exist and never creates the state
  directory. When the recorded schema differs from the packaged head, every page shows a
  banner; a query that fails on an older schema renders a "database unavailable" page.
* Files are read only if they are regular files, not symbolic links, and under a size limit
  (result 32 MiB, step log 4 MiB, SARIF 64 MiB). IDs in paths must match UUID or SHA-256
  patterns, so a path cannot leave its directory.

**Rendering choices.** Pages are server-rendered with no JavaScript, so the Content Security
Policy can forbid scripts entirely (`default-src 'none'; style-src 'self'`). Bars are native
`<meter>` elements, so no inline style is needed. Filters are plain `GET` forms. Untrusted text
(rule IDs, messages, model explanations, source excerpts, principal labels) is escaped and
shown as text; model output is always labelled unverified and confidence uncalibrated.

**Insights** (all bounded by the chosen window, computed per request):

| Insight | Source |
| :--- | :--- |
| Scan outcomes; median, p90 and max duration | `pr_scan_requests` state, `started_at`/`finished_at` |
| Triage outcomes; evidence-gate pass rate; unverified assessments; cache hits | `triage_calls.state`, `json_extract(result, ...)` |
| Candidates by language and profile; failed profile runs | `scan_attempts` × `candidates` |
| Most frequent rules; hot files; candidate origin | `candidates.evidence` |
| Model spend by day | `triage_calls` + `discovery_calls` `charged_micro_usd` |
| Profile failures by stage and kind | `scan_attempts.report.failed_stage/failure_kind` |
| Coverage gap kinds | `coverage_gaps` in the result files of the latest 200 API scans |
| Repositories | `runs` × `scan_attempts` × `candidates` |

**Attention rules** (Overview, last 7 days unless stated): scans `running` for more than one
hour; `failed` scans; failed Joern profile runs; triage calls ending `budget_exhausted`,
`request_limit_exhausted`, `unknown` or `rate_limited`; PR comments in state `failed`.

---

## 5. Resilience, Scalability & Failure Modes

### 5.1 Horizontal Scaling & Bottlenecks

* **Compute:** one worker thread per state directory; Joern is the bottleneck. Scale up
  (CPU, memory, `joern_heap_mb`) or run separate deployments with separate state directories
  and principal scopes. Batched profiles share one CPG and one JVM per language to reduce cost.
* **Database:** single-writer SQLite; not shared across hosts. Network file systems are not
  supported for the state directory.
* **Provider calls:** up to `triage_concurrency` (default 4) calls in flight per scan; budget
  reservations defer, rather than fail, when the budget is full only of calls in flight.

### 5.2 Failure Scenarios & Blast Radius Mitigation

| Failure Scenario | Impact | Mitigation / Recovery Mechanism |
| :--- | :--- | :--- |
| **Process or container restart mid-scan** | Running scan interrupted | At start, `running` rows return to the queue and resume in their own directory; rows left `running` in the call ledger become `unknown` and are never sent again unless retry is requested. |
| **Model provider down** | Triage stops | Provider breaker trips after 3 consecutive `unknown` calls; no new calls for the scan; calls in flight still finish and are recorded; the result shows the stop reason. |
| **Model provider rate limiting (429)** | Delayed triage | Exponential backoff per call; after 3 calls still refused, the scan stops triage (`provider_rate_limited`); refused calls are sent again on the next run with no charge. |
| **Budget or request cap reached** | Triage incomplete | Stop with `budget_exhausted` / `request_limit_exhausted`; recorded as a gap, never as a negative result. |
| **GitHub API or archive host unavailable** | Scan fails at acquisition | Bounded timeouts; the scan ends `failed` with a safe error; the caller can rescan. |
| **PR head moves during the scan** | Scan refused | Head SHA is pinned; acquisition refuses a moving head; the GitHub Action starts a new scan on the new push. |
| **Joern stage fails or times out** | Profile has no usable attempt | That profile is `scan_error`/`scan_failed`; other profiles continue; the gap is reported. A missing tool is a failure, never an empty success. |
| **Snapshot tampered with during triage** | Wrong evidence risk | Per-profile verification scope detects a digest mismatch and fails that profile's triage. |
| **Noisy caller** | Queue saturation | Per-principal rate limit (default 60/min), `max_queue_depth` (`503 queue_full`), deduplication. |
| **State disk full** | Writes fail | No automatic clean-up yet; operators must monitor and prune `/state`. |
| **Console: database locked or older schema** | Console page cannot be read | The page says so and suggests backup + `veriflow init`; the console never retries a write or migrates. Scans are not affected. |
| **Console: CLI output directory moved** | No result, gaps or timing for that CLI scan | Database data still shown; the page says the result is not available. |
| **Console: port in use** | Console does not start | `veriflow ui` exits 1 with `Cannot listen on host:port`; use `--port 0` for a free port. |

---

## 6. Security, Compliance & Observability

### 6.1 Security & Data Governance

* **Authentication & Authorization:** every caller is a principal in `api_principals`: an
  API-token holder with repository patterns (`host/owner/repo`, `owner`/`repo` may be `*`),
  optional comment permission and a per-principal rate limit, or a GitHub OIDC repository
  limited to the repository named in its workflow token. The GitHub PAT can read every
  repository it can reach, so principal repository patterns are the effective read boundary.
  Queue rows refer to their caller by `pr_scan_requests.principal_id`.
* **Secrets:** configuration holds token references (`token_env`, `token_file`); a `token`
  field is refused. Model API keys come from the environment variable a model config names
  (default `VERIFLOW_OPENAI_API_KEY`). Secrets are never written to the database, logs,
  results or reports; errors never echo source contents.
* **Untrusted input handling:** PR code is never executed or built; archives are not unpacked
  recursively; links, special files, LFS pointers and oversized files are omitted and listed.
  PR comment text is made inert (escaped HTML/Markdown, code-spanned mentions, URLs and hex).
* **Data minimisation to models:** only capped evidence bundles (≤ 8 locations, ≤ 16 KiB
  source, ≤ 32 KiB envelope) or changed hunks with 8 lines of context; host classification
  must be allowed by the model config, and live models need `allow_source_transmission`.
* **Data Protection:** TLS at the reverse proxy or `--ssl-certfile/--ssl-keyfile`; encryption
  at rest is the responsibility of the volume. The container runs non-root, read-only root
  file system, all capabilities dropped, `no-new-privileges`, egress limited to GitHub and
  model hosts; Joern needs no network.
* **Operator console:** binds only to a loopback address (other `--host` values are refused);
  requires a random token generated at start (32 bytes, never stored or logged) that is
  exchanged once for an `HttpOnly`, `SameSite=Strict` cookie; refuses foreign `Host` headers
  (DNS rebinding) and every method except `GET`/`HEAD`; sends a strict CSP with no script,
  `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer` and `Cache-Control: no-store`; serves
  rendered HTML reports in a CSP sandbox. It shows evidence excerpts, which are source code from
  scanned repositories, to anyone holding the URL — the same exposure as read access to the
  state directory.
* **Auditing:** every model call is recorded (state, digests, usage, charges, gate result);
  reports are immutable and content-addressed; acquisition receipts bind snapshots to the
  pinned head. Remote history is not authenticated.

### 6.2 Observability & Telemetry

* **Available today:**
  * `/v1/health` (liveness) and `/v1/ready` (schema, Joern home, worker, PAT presence).
  * Per-scan JSON-lines step log (`pipeline.log`), ordered events (`/v1/pr-scans/{id}/events`),
    stage timings in each result (`acquire`, `import`, `scan`, `llm_discovery`, `triage`,
    `export`), triage timing per profile.
  * `/v1/usage` — calls, cache hits, tokens and recorded charges per day for a principal.
  * `veriflow doctor` — read-only preflight (Python, schema, Java, pinned Joern, disk).
  * `veriflow ui` — read-only operator console with attention items and insights (outcomes,
    durations, gate pass rate, spend by day, failures, coverage gap kinds).
* **Not available yet:** metrics export, request latency histograms and distributed tracing.
  Golden signals must be derived from the reverse proxy and container runtime.

---

## 7. Migration, Deployment & Rollout Strategy

### 7.1 Phased Rollout Plan

1. **Phase 1 (Qualification):** build the images (`Containerfile.joern` →
   `Containerfile.languages` → `Containerfile.pr-scan-api`), run `veriflow doctor` and the
   restricted container suites `pr-scan-languages` and `pr-scan-api` with no external network.
2. **Phase 2 (Pilot):** one deployment with replay or low-budget model configs, OIDC enabled
   for a few repositories, comments enabled for one host; compare candidates with reviewer
   judgement.
3. **Phase 3 (Expansion):** add repositories to OIDC patterns or API-token principals, enable live models
   with explicit budgets, enable comments per host.

### 7.2 Zero-Downtime Data Migration

* Schema changes are Alembic migrations applied at server start (`veriflow init` for CLI
  use). Migration `0016` renamed `api_tokens` to `api_principals` (`token_sha256` →
  `lookup_sha256`, `pr_scan_requests.token_id` → `principal_id`) in place; existing rows keep
  their links. The history from the full product is kept so that its PR scan state can upgrade.
* Reports published before a contract change keep their stored content; exact retrieval by
  report ID returns them unchanged. State holding Git or GCS receipts from the full product
  cannot be reported from VeriFlow Light.
* The service has one worker; an upgrade is stop → back up `/state` → start the new image.
  Scans left `running` resume. There is no zero-downtime path today.

### 7.3 Rollback Criteria & Triggers

* **Hard Stop Triggers:** `/v1/ready` not ready after start; container acceptance failure;
  scans ending `failed` for previously passing repositories; unexpected model charges.
* **Rollback Action:** stop the container, restore the `/state` backup taken before the
  upgrade (migrations are not assumed to be reversible), start the previous image.

---

## 8. Alternatives Considered & Trade-offs

| Alternative Evaluated | Why It Was Considered | Why It Was Rejected / Trade-off |
| :--- | :--- | :--- |
| **Keep PR scan inside the full VeriFlow product** | One codebase, shared fixes | Operators had to deploy and qualify CodeQL, CSV, fleet and other features they do not use; larger attack surface. Trade-off: fixes are no longer shared. |
| **Copy only the import closure, unchanged** | Fastest extraction | Left CodeQL and CSV code that PR scan never calls; removed in favour of `pr_scan_stages.py`. |
| **CodeQL as the scan engine** | Mature query packs | Compiled languages need a build to create a database; Joern profiles build a CPG from source without building the application. |
| **Scan only changed files** | Lower cost | Misses flows from unchanged files into changed code; the full head snapshot of changed languages is scanned instead, with relevance labels. |
| **LLM-only discovery** | Broad coverage | Unverifiable and costly; LLM discovery is additive, bounded to changed hunks, and its candidates must pass the exploratory gate. |
| **PostgreSQL and multiple workers** | Horizontal scale | More operations work; SQLite with one worker is enough for the first release. The full product's fleet design is not reused. |
| **Console as a JavaScript single-page app over a JSON API** | Richer interaction (sorting, charts) | Needs a script-enabled CSP, a second API surface and a build step; server-rendered HTML with `<meter>` bars covers the questions with a smaller attack surface. |
| **Console inside the FastAPI `serve` process** | One process, reuse of auth | `serve` is a network service for CI callers with bearer tokens; mixing a browser session there widens its exposure. A separate loopback process needs no extra dependency and can run where no API runs (CLI-only use). |
| **No authentication on loopback** | Simpler start | Any local process or web page (through DNS rebinding) could read source excerpts; the one-time token plus the `Host` check closes both. |
| **Console with actions (cancel, rescan, comment)** | One place to operate | Would need CSRF protection and write access to the database; the console stays read-only and points to the API/CLI. |
| **The caller (Action) posts the comment** | Fewer server permissions | Runner tokens would need write scopes per repository; the server posts one marked comment with its own PAT instead. |

---

## 9. Open Questions & Action Items

- [ ] *SLOs:* define availability and scan-duration targets from pilot measurements on real
  repositories (only synthetic fixture timings exist).
- [ ] *Re-qualification:* repeat the native `pr-scan-languages` and `pr-scan-api` container
  runs after the review fixes and the report contract change.
- [ ] *Retention:* design automatic clean-up of snapshots, CPGs and scan output in `/state`.
- [ ] *Scale:* decide whether multiple workers or a shared database are needed; today the
  rate limiter and OIDC key cache are per process.
- [ ] *Impact analysis:* decide whether to add a diff closure (callers and dependents of changed
  code) beyond the current relevance labels.
- [ ] *Readiness:* `/v1/ready` checks PAT presence and format only; decide whether to probe
  GitHub.
- [ ] *Request bounds:* chunked request bodies are not bounded by the API; document or enforce
  the reverse proxy limit in the deployment.
- [ ] *Observability:* add metrics export and request latency histograms.
- [ ] *Console scale:* Insights queries run per request without a cache; measure on a large
  state directory and add indexes or pre-aggregation if needed.
- [ ] *Console scope:* decide whether operators need exports of insights (CSV) or several state
  directories in one console.
- [ ] *Reviewers:* assign Tech Lead, Security and SRE reviewers and move the status to
  `In Review`.
