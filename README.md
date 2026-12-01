# VeriFlow Light

VeriFlow Light scans one GitHub pull request and gives **evidence-backed vulnerability
candidates, never verdicts**. Zero candidates does not mean that the change is safe.

It is the PR-scan feature of VeriFlow, without the other features (CSV batch intake, CodeQL
operator commands, benchmarks, SBOM/OSV, the fleet service).

## What a PR scan does

1. Resolves the pull request through the GitHub REST API and pins its head commit. A head that
   moves during the scan is refused.
2. Gets the changed-file list and parses each patch into changed head lines. This is
   deterministic code, not a model. A list cut by a limit is recorded as a coverage gap.
3. Downloads the head archive as an immutable snapshot. PR code is never run.
4. Selects Joern profiles from the languages of the changed files and the effective CWE set,
   and scans the **full head snapshot** offline.
5. Optional: additive LLM discovery over the changed hunks.
6. Labels each candidate `in_diff`, `touches_diff` or `outside_diff` from its flow locations.
7. Runs evidence gates, then optional advisory triage. Model output is unverified.
8. Writes a result with the coverage gaps kept visible. Optional: one PR comment.

## Languages and reports

The packaged PR scan profiles support **Java, C#, Python, JavaScript, TypeScript, Go,
Rust, C and C++**. Each profile has a bounded source/sink and CWE scope. Language
support does not imply complete framework or vulnerability coverage. Use `veriflow cwes`
to inspect the available routes. Unsupported files and CWEs remain visible in results.

C# requires the pinned frontend repair. Rust requires `rustc`, `cargo` and `rust-src`.
See [language setup](docs/guides/languages.md) for local and container configuration.

Each completed profile exports JSON, Markdown, HTML, scan CSV, candidate CSV and SARIF
2.1.0. The CLI also writes a Markdown scan report and JSON triage/discovery ledgers.
The API serves the same six formats at
`GET /v1/pr-scans/{run_id}/reports/{report_id}?format=...` with format values `json`,
`markdown`, `html`, `scan-csv`, `candidates-csv` and `sarif`. PR comments, candidate
evidence, scan summaries, usage and coverage details remain available.

## Quick start

```sh
uv sync --locked                 # add --extra api for `veriflow serve`
uv run veriflow --state-dir .veriflow init
uv run veriflow --state-dir .veriflow doctor --joern-home /path/to/joern-cli
uv run veriflow cwes             # CWE routes; runs no tool
```

Scan one pull request (the configuration holds token references, never a token):

```sh
uv run veriflow --state-dir .veriflow pr-scan https://github.com/OWNER/REPO/pull/N work/pr-1 \
  --config pr-scan.json --advisory-config examples/triage-replay-config.json \
  --replay examples/triage-replay-response.json --joern-home /path/to/joern-cli
```

## Commands

| Command | Purpose |
|---|---|
| `init` | Create or upgrade the local SQLite schema |
| `doctor` | Inspect local prerequisites; runs no tool |
| `cwes` | Show CWE routes or resolve an effective CWE set |
| `acquire-pr` | Acquire one PR head as an archive; does not scan |
| `pr-scan` | Acquire, scan, discover and triage one PR |
| `api-token-create` / `-list` / `-disable` | Manage PR-scan API tokens |
| `serve` | Serve the PR-scan REST API with one local worker (`api` extra) |
| `ui` | Read-only operator console on loopback; prints a one-time URL with a token |

`--state-dir` is a global option and goes before the command.

## Guides

- [Operator console](docs/guides/console.md)
- [PR scan API: operator guide](docs/guides/pr-scan-api.md)
- [GitHub Action guide](docs/guides/pr-scan-github-action.md)
- [System design](docs/architecture/system-design.md)
- [Data model and data-flow walkthrough](docs/architecture/data-flow-design.md)
- [Implementation plan](docs/plans/pr-scan-implementation-plan.md) and slice notes in
  `docs/development/pr-scan-p*.md`

## Development

```sh
uv sync --locked --extra api
uv run pytest
uv run ruff check . && uv run ruff format --check .
uv build --wheel
```

Unit tests never run Joern, a JDK or a live model. Native acceptance runs in a restricted Linux
container:

```sh
uv build
docker build -f containers/Containerfile.joern -t veriflow:joern-linux-poc .
docker build -f containers/Containerfile.joern-pr-scan \
  -t veriflow:joern-pr-scan-linux-poc .
uv run python scripts/validate_container.py work/<new-dir> --suite joern-pr-scan \
  --image veriflow:joern-pr-scan-linux-poc
```

The Joern base image needs the pinned JDK and Joern archives in `work/container-inputs/`.
Building the image needs registry/package access. Acceptance scans run with no external network.
For all languages, build `containers/Containerfile.languages` and use it as the API base.
See [language setup](docs/guides/languages.md).

The Python package and command retain the name `veriflow` for API and operator compatibility.
This repository has no dependency on the full VeriFlow checkout. Historical database migrations
remain for safe state upgrades; they do not expose fleet, benchmark or batch scan features.
