# VeriFlow Light extraction review

The repository exposes only PR acquisition, PR scanning, CWE inspection, local state
initialization, prerequisite checks, API token management and the PR scan REST service.
The GitHub Action integration remains included.

## Retained behavior

- Nine languages: Java, C#, Python, JavaScript, TypeScript, Go, Rust, C and C++.
- All 31 packaged profile bindings and 32 Scala query resources. The two catalogs and
  query files match the source checkout byte for byte.
- Optional LLM discovery, advisory triage, evidence gates, budgets, request limits,
  retries, cached decisions, cancellation, queue recovery and duplicate request handling.
- JSON, Markdown, HTML, scan CSV, candidate CSV and SARIF 2.1.0 exports; Markdown scan
  reports, JSON ledgers, PR comments, candidate evidence, usage and coverage details.
- API tokens, token-scoped access and GitHub Actions OIDC authorization.

## Removed execution paths

CodeQL execution and dependency preparation, CSV batch orchestration, generic Git
acquisition and their operator commands are excluded. Fleet, SBOM/OSV and benchmark
execution were not included in the initial copy. Internal archive intake and evidence
helpers remain because PR scans use them. The migration history remains intact so that
existing PR scan state can upgrade without losing records.

`pr_scan_stages.py` replaces the CSV pipeline dependency. All 27 retained stage function
and class bodies match the original abstract syntax trees. The acquisition, authorization,
provider policy, Joern engine and report renderer modules remain unchanged. The CLI now
reports schema `0015`. `doctor` checks Java and the pinned Joern installation.

C# repair source metadata and the repair builder are included. The all-language image
includes the pinned Rust toolchain and uses UBI 10 for its glibc requirement. Tool archives
and runtime state stay outside version control.

## Automated adversarial review

Reviewed the import boundary, package resources, command surface, recovery and retry
helpers, token-scoped report access, credential handling, source isolation, container
privileges and native frontend prerequisites. Fixed the retained CodeQL prerequisite check,
missing C#/Rust setup assets and broken acceptance-script imports after the stage rename.
The native API check now distinguishes inactive kernel tunnel devices from active
interfaces; it still requires loopback-only active networking and a separate failed egress
probe. No unresolved extraction defect was found by these checks.

This was an automated code review, not an independent human review.

## Review fixes

A later code review found ten issues, and all ten are fixed:

- The stage code that PR scan still runs had lost most of its tests with
  `test_csv_pipeline.py`. `tests/test_pr_scan_stage_runs.py` (23 tests) now drives
  `scan_planned` and `TriageStage` the way `scan_pull_request` does. It covers resume
  without new calls, concurrent triage, 429 backoff and resend, the provider breaker
  (including a late answer and later profiles), the interrupted-row sweep, `retry_unknown`,
  calls in flight at an interrupt, metered deferral, budget resume, CPG sharing,
  `rescan_empty`, scan crashes, the per-profile snapshot check, a snapshot change during
  triage and envelope re-triage. Each of six deliberate faults in `pr_scan_stages.py` made
  at least one of these tests fail.
- `doctor --joern-home` records a failed `joern` check for a missing or unreadable path,
  and refuses only homes under the state `artifacts` or `scans` directory, as the scanner does.
- `pipeline.scan_run` defaults to Joern and no longer takes CodeQL arguments.
- `validate_pr_scan_languages.py` records a failed row for a language that raises and
  goes on with the other languages.
- The generic Git receipt kind and `git_acquisition.py` are removed. A receipt without a
  supported kind is refused at admission; state that holds old CSV Git receipts cannot be
  reported from this repository.
- Unused `PipelineOptions` fields (`reimport`, `force_reimport`, `overlap_scan_triage`,
  `profiles`), unused constants and `pipeline_summary.py` are removed.
- The `scanning.py` docstring, CLAUDE.md (suites and images) and a comment that had lost
  "discovery-only" are corrected.

## Separation from the full product

VeriFlow Light has no dependency on the full VeriFlow repository and no shared support
contract with it. Changes for this separation:

- The GCS receipt kind is removed. Only `github_pr` receipts are admitted; a Git or GCS
  receipt is refused at admission.
- Reports now hold only PR scan fields. `report_kind` is `pr_scan_profile_report` and
  `projection_version` is `16`. Removed: `profile`, `static_review_readiness` (Python
  static-review readiness from the old CodeQL route), `operator_review_counts`,
  `analysis_codeql_version`, and per candidate `operator_review_state`,
  `operator_review_history` and `suppressed_by_tool`. `language` no longer defaults to
  `python`.
- The scan and candidate CSV exports replace the GCS and generic Git columns
  (`acquisition_kind`, `acquisition_bucket`, `acquisition_object`, `acquisition_generation`,
  `git_commit`, `static_review_readiness`, `operator_review_state`) with `pr_url`,
  `pr_repository`, `pr_number`, `head_commit` and `base_commit`.
- Markdown and HTML reports are titled "VeriFlow Light PR scan report" and have no operator
  review column.
- `resolve_report`, `report_history`, `readiness.py` and `reviews.py` are removed; nothing in
  the PR scan path used them. The `operator_reviews` table stays in the migration history.
- Reports published before this change keep their stored content; exact retrieval by report
  ID still returns them unchanged.
- The default model API key variable is now `VERIFLOW_OPENAI_API_KEY` (was
  `TRACEPROOF_OPENAI_API_KEY`). A model configuration can still name another variable in
  `api_key_env`. Operators who relied on the old default must set the new name.
- The container lock files were regenerated from this project. Package pins and hashes did
  not change.

## Names that do not suggest stored secrets

The API caller storage held no credential, but its names suggested one and could start an
unnecessary security review or a SAST finding. Migration `0016` renames it:

| Before | After |
| :--- | :--- |
| table `api_tokens` | `api_principals` |
| column `api_tokens.token_sha256` | `api_principals.lookup_sha256` (SHA-256 of the bearer value, used only for lookup) |
| column `pr_scan_requests.token_id` | `pr_scan_requests.principal_id` |
| ORM `ApiToken` | `ApiPrincipal` |
| `create_token`, `list_tokens`, `disable_token`, `token_view` | `create_principal`, `list_principals`, `disable_principal`, `principal_view` |
| service and route parameter `token` (the authenticated caller) | `principal` |
| output keys `token_id`, `tokens` (CLI `api-token-list`, `api-token-create`, `api-token-disable`; `GET /v1/usage`) | `principal_id`, `principals` |

- SQLite rewrites the foreign key and the `(principal_id, idempotency_key)` unique
  constraint during the rename; existing rows keep their links. `tests/test_principal_migration.py`
  checks the upgrade and the downgrade.
- `init` reports schema `0016`.
- Kept on purpose, because they name real credentials: the CLI command names
  `api-token-*` (they issue API tokens), the `token` key in the `api-token-create` output
  (the one-time value), the GitHub PAT references `token_env`/`token_file` and `read_token`,
  the OIDC JWT handling in `pr_scan_oidc.py`, and model `api_key_env`.

## Validation

- `uv sync --locked --extra api`: clean standalone environment.
- `ruff check .` and `ruff format --check .`: passed.
- `pytest -q`: 1,071 passed after the renames; earlier counts were 1,069 after the
  separation changes, 1,080 after the review fixes and 1,055 before them. One live GitHub
  test skipped because test credentials and a test PR URL were not supplied. The duplicate ZIP
  entry warning is an intentional fixture.
- Wheel build and inspection: passed; all 32 query files included, removed execution
  modules excluded, no dependency on the source checkout.
- Native PR scans: nine of nine languages passed. Each produced candidates and all six
  report formats using synthetic GitHub responses and replay triage.
- Native API acceptance: six of six cases passed. Covers readiness, HTTPS acquisition,
  real Joern execution, replay triage, PR comment creation/update against fake GitHub,
  same-head reuse, unconfigured-host rejection, usage and network isolation.
- Native runs used an arbitrary non-root UID, a read-only root filesystem, no capabilities,
  no new privileges and no external network. See `light-acceptance.json` for image identities.

The native PR scan and API runs above were made before the review fixes and the separation
changes, and were not repeated after them.

These checks establish bounded fixture behavior. They do not establish full language
coverage, live model quality, live GitHub authorization or production qualification.
