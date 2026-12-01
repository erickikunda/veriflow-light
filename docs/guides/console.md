# Operator console

The console is a read-only web view of one state directory. It shows scans, candidates,
reports, logs and insights from the database, the scan result files and the step logs. It
never changes the state directory and never calls GitHub or a model.

The console shows **candidates and unverified model output, never a security verdict**.

## Start

```sh
veriflow --state-dir /srv/veriflow ui
veriflow --state-dir /srv/veriflow ui --port 0 --open-browser   # any free port, open the browser
```

The command prints a URL such as `http://127.0.0.1:8765/?token=…`. Open that exact URL. The
console then sets a cookie and removes the token from the address bar. Stop it with Ctrl-C.

- The token is random, new each time the console starts, and never stored.
- The console listens only on a loopback address: `127.0.0.1` (default), `::1` or
  `localhost`. Any other `--host` is refused.
- To use it from another machine, use an SSH tunnel to the loopback port, for example
  `ssh -L 8765:127.0.0.1:8765 host`, and open the printed URL locally.
- The state directory must exist (`veriflow init`). The console does not create or migrate it.
  If the recorded schema differs from this version, every page shows a warning.

## Pages

| Page | What it answers |
|---|---|
| **Overview** | What needs attention now (long-running or failed scans, failed Joern profiles, stopped triage, failed PR comments), counts, model spend, recent scans |
| **Scans** | API scans and CLI runs in one list; filter by repository, state and kind |
| **Scan** | PR and commits, state, time by stage, profiles (with SARIF download), candidates with relevance, triage state, unverified model assessment and gate result, coverage gaps, model calls and budget, events, step log, immutable reports (HTML, Markdown, JSON, CSV) |
| **Candidate** | Rule, location, evidence-bundle excerpts (plain text), triage history with gate status, unverified assessment, uncalibrated confidence and charges |
| **Insights** | For 7, 30, 90 or 365 days: scan outcomes and durations, triage outcomes, gate pass rate, cache hits, candidates by language and profile, top rules, hot files, spend by day, profile failures, coverage gap kinds, repositories |
| **Principals** | API callers (API-token holders and OIDC repositories), their repository patterns, limits, state and scan counts; no credential |

CLI scans show their result, coverage gaps and timing only while their output directory (the
`OUTPUT` argument of `pr-scan`) still exists; the database data is always shown.

## Security

- **Read-only:** SQLite is opened with `mode=ro` and `PRAGMA query_only`. Only `GET` and `HEAD`
  are accepted; other methods get `405`.
- **Authentication:** the one-time token becomes an `HttpOnly`, `SameSite=Strict` cookie; it is
  compared in constant time. Request lines are not logged, so the token never reaches a log.
- **DNS rebinding:** a request whose `Host` header is not the console's loopback address and
  port is refused (`403`).
- **Content:** every value is HTML-escaped; no JavaScript is sent; the Content-Security-Policy
  allows only the console's own stylesheet and forbids framing. Rendered HTML reports are
  served in a CSP sandbox. External links (PR, comment) open with `noopener noreferrer`.
- **Integrity:** report links re-check the report's SHA-256, evidence bundles show whether
  their digest matches, and SARIF is served only when it matches the digest recorded on the
  attempt.
- Evidence excerpts are source code from the scanned repository. Anyone with the console URL
  can read them, as anyone with access to the state directory can.

## Limits

- One process, no paging cache: large state directories make the Insights page slower.
- Coverage-gap insights read the result files of the latest 200 API scans in the window.
- The console does not cancel, rescan, comment or manage principals; use the API or the CLI.
