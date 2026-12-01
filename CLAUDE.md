# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

VeriFlow Light is the PR-scan feature of VeriFlow on its own: one GitHub pull request becomes
**evidence-backed vulnerability *candidates*, never verdicts**. Discovery emits candidates,
deterministic gates decide what an LLM may see, and results keep coverage gaps visible. Zero
findings never means "clean".

The PR scan stages live in `pr_scan_stages.py`. CodeQL execution, CSV batch orchestration,
generic Git acquisition and fleet services are excluded. Shared evidence, archive intake,
triage and immutable report helpers remain internal dependencies. The migration history is
retained so existing PR scan state can upgrade safely.

## Commands

```bash
uv sync --locked --extra api
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv build --wheel
```

CLI is `uv run veriflow <command>` (entry point `veriflow.cli:app`). Commands: `init`,
`doctor`, `cwes`, `acquire-pr`, `pr-scan`, `api-token-create|list|disable`, `serve`, `ui`.
`--state-dir` is a **global** option and goes before the subcommand.

Native acceptance runs only in a restricted Linux container (`scripts/validate_container.py`
with `--suite joern|joern-pr-scan|pr-scan-api|pr-scan-languages`). The `scripts/validate_*.py`
they run hardcode container paths; do not run them on the host. `work/` is gitignored scratch.

All nine languages: build `containers/Containerfile.joern`, then `Containerfile.languages`
(pinned C# repair and Rust toolchain), then `Containerfile.pr-scan-api` on top of it. The test
layer `containers/Containerfile.acceptance` adds the fixtures for `--suite pr-scan-languages`
(one case per language). See `docs/guides/languages.md` for the exact commands.

## Architecture

- `github_pr.py`: resolves a PR, pins the head SHA, reads changed files and patch line ranges,
  and acquires the head archive. Never runs PR code.
- `pr_scan.py`: one PR from acquisition to a candidate result (profile planning, Joern scan,
  optional LLM diff discovery, relevance labels, triage, coverage gaps).
- `pr_scan_cwes.py` + `profiles/pr-scan-cwes.json`: CWE routes per language.
- `pr_scan_config.py`: operator configuration; token references only.
- `pr_scan_service.py`, `pr_scan_api.py`, `pr_scan_oidc.py`: REST API, queue worker, API
  tokens, GitHub Actions OIDC. `pr_comment.py`: one PR comment.
- `console/` (`data.py`, `views.py`, `server.py`): read-only operator console (`veriflow ui`),
  stdlib HTTP on loopback only, one-time token, SQLite opened `mode=ro`; never writes.
- Joern: `joern.py`, `joern_pipeline.py`, `joern_selection.py`, `joern_batch.py`,
  `joern_profiles.py` + `profiles/joern-packaged.json` + `queries/*.sc`.
- Evidence and triage: `bundles.py`, `claims.py`, `joern_claims.py`, `triage.py`,
  `llm_discovery.py`, `models.py`.
- `persistence.py` holds the ORM models and the Alembic runner (`migrations/`, head `0016`).
  `domain.py` defines `VeriFlowError`, the only exception the CLI renders as a clean error.

## Conventions

- Language discipline is load-bearing: state what is *not* established ("candidate",
  "unverified", "discovery-only", "incomplete") as carefully as what is.
- Module docstrings are a single sentence naming the module's boundary.
- Ruff: line length 100, `E,F,I,UP,B`, target py312.
- Errors must never echo source contents. Tokens never go to the database, logs or results.
- Commit subjects are single-line imperative.
