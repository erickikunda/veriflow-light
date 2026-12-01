"""Read-only queries over a state directory's database, scan results and step logs."""

import hashlib
import json
import re
import sqlite3
import statistics
from contextlib import closing
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from pathlib import Path

from veriflow.bundles import canonical
from veriflow.domain import VeriFlowError

UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
SHA256 = re.compile(r"[0-9a-f]{64}")
PAGE_SIZE = 50
MAX_RESULT_BYTES = 32 * 1024 * 1024
MAX_LOG_BYTES = 4 * 1024 * 1024
MAX_SARIF_BYTES = 64 * 1024 * 1024
INSIGHT_RESULT_FILES = 200
FINAL = {"completed", "completed_with_gaps", "no_supported_cwe", "failed", "cancelled"}
TRIAGE_STOPS = ("budget_exhausted", "request_limit_exhausted", "unknown", "rate_limited")


def loads(value, default=None):
    if value is None:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def parse_time(value):
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def cutoff(days):
    return (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")


def read_bounded(path, limit):
    """Bytes of a regular, non-symlink file no larger than limit, or None."""
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
            return None
        return path.read_bytes()
    except OSError:
        return None


def expected_schema():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config()
    config.set_main_option("script_location", str(files("veriflow") / "migrations"))
    return ScriptDirectory.from_config(config).get_current_head()


class StateReader:
    """Every connection is read-only (mode=ro and query_only); nothing here can write."""

    def __init__(self, root):
        self.root = Path(root).resolve()
        self.database = self.root / "veriflow.db"
        if not self.database.is_file():
            raise VeriFlowError(
                "State database does not exist; run veriflow init with this --state-dir"
            )
        self.expected_schema = expected_schema()

    def connect(self):
        connection = sqlite3.connect(
            f"{self.database.as_uri()}?mode=ro", uri=True, timeout=5, check_same_thread=False
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        return connection

    def rows(self, sql, parameters=()):
        with closing(self.connect()) as connection:
            return [dict(row) for row in connection.execute(sql, parameters)]

    def one(self, sql, parameters=()):
        found = self.rows(sql, parameters)
        return found[0] if found else None

    def scalar(self, sql, parameters=()):
        row = self.one(sql, parameters)
        return next(iter(row.values())) if row else None

    # Schema

    def schema(self):
        try:
            recorded = self.scalar("SELECT version_num FROM alembic_version")
        except sqlite3.Error:
            recorded = None
        return {
            "recorded": recorded,
            "expected": self.expected_schema,
            "current": recorded == self.expected_schema,
        }

    # Files written by scans

    def output_directory(self, scan_id, request):
        """Where a scan wrote result.json and its step log; None when unknown."""
        if request is not None:
            return self.root / "pr-scans" / scan_id
        item = self.one(
            "SELECT spec FROM import_items WHERE run_id = ? ORDER BY row_number LIMIT 1",
            (scan_id,),
        )
        receipt = (loads(item["spec"], {}) if item else {}).get("acquisition_receipt")
        if not receipt:
            return None
        # A CLI scan's receipt is <output>/acquisition/acquisition.json.
        path = Path(receipt)
        return path.parent.parent if path.name == "acquisition.json" else None

    def result(self, directory):
        if directory is None:
            return None
        raw = read_bounded(directory / "result.json", MAX_RESULT_BYTES)
        data = loads(raw.decode("utf-8", "replace")) if raw is not None else None
        return data if isinstance(data, dict) else None

    def steps(self, directory):
        """Finished steps from the step log; malformed lines are counted, not raised."""
        if directory is None:
            return None
        raw = read_bounded(directory / "pipeline.log", MAX_LOG_BYTES)
        if raw is None:
            return None
        events, malformed = [], 0
        for line in raw.decode("utf-8", "replace").splitlines():
            event = loads(line)
            if not isinstance(event, dict):
                malformed += 1
                continue
            events.append(event)
        return {"events": events, "malformed": malformed}

    # Overview

    def overview(self):
        week = cutoff(7)
        requests = {
            row["state"]: row["n"]
            for row in self.rows("SELECT state, count(*) AS n FROM pr_scan_requests GROUP BY state")
        }
        stale = cutoff(1 / 24)
        attention = {
            "failed_recent": self.scalar(
                "SELECT count(*) FROM pr_scan_requests WHERE state = 'failed' AND created_at >= ?",
                (week,),
            ),
            "running_long": self.scalar(
                "SELECT count(*) FROM pr_scan_requests WHERE state = 'running' AND started_at < ?",
                (stale,),
            ),
            "triage_stops_recent": self.scalar(
                f"SELECT count(*) FROM triage_calls WHERE created_at >= ? AND state IN "
                f"({','.join('?' * len(TRIAGE_STOPS))})",
                (week, *TRIAGE_STOPS),
            ),
            "failed_attempts_recent": self.scalar(
                "SELECT count(*) FROM scan_attempts WHERE created_at >= ? "
                "AND json_extract(report, '$.status') = 'failed'",
                (week,),
            ),
            "comment_failures_recent": self.scalar(
                "SELECT count(*) FROM pr_scan_requests WHERE comment_state = 'failed' "
                "AND created_at >= ?",
                (week,),
            ),
        }
        spend = self.one(
            "SELECT "
            "(SELECT coalesce(sum(charged_micro_usd), 0) FROM triage_calls) AS triage_total, "
            "(SELECT coalesce(sum(charged_micro_usd), 0) FROM discovery_calls) AS discovery_total, "
            "(SELECT coalesce(sum(charged_micro_usd), 0) FROM triage_calls WHERE created_at >= ?) "
            "AS triage_week, "
            "(SELECT coalesce(sum(charged_micro_usd), 0) FROM discovery_calls "
            "WHERE created_at >= ?) AS discovery_week",
            (week, week),
        )
        return {
            "requests": requests,
            "queued": requests.get("queued", 0),
            "running": requests.get("running", 0),
            "cli_runs": self.scalar(
                "SELECT count(*) FROM runs WHERE id NOT IN (SELECT veriflow_run_id FROM "
                "pr_scan_requests WHERE veriflow_run_id IS NOT NULL)"
            ),
            "runs": self.scalar("SELECT count(*) FROM runs"),
            "attempts": self.scalar("SELECT count(*) FROM scan_attempts"),
            "candidates": self.scalar("SELECT count(*) FROM candidates"),
            "triage_calls": self.scalar("SELECT count(*) FROM triage_calls"),
            "repositories": self.scalar("SELECT count(*) FROM repositories"),
            "attention": attention,
            "spend": {
                "total": spend["triage_total"] + spend["discovery_total"],
                "week": spend["triage_week"] + spend["discovery_week"],
            },
            "recent": self.scans(page=1, size=10)["items"],
        }

    # Scans

    def _candidate_counts(self, run_ids):
        run_ids = [r for r in run_ids if r]
        if not run_ids:
            return {}
        marks = ",".join("?" * len(run_ids))
        return {
            row["run_id"]: row["n"]
            for row in self.rows(
                f"SELECT a.run_id, count(c.id) AS n FROM scan_attempts a "
                f"LEFT JOIN candidates c ON c.attempt_id = a.id WHERE a.run_id IN ({marks}) "
                f"GROUP BY a.run_id",
                run_ids,
            )
        }

    def scans(self, repository=None, state=None, kind=None, page=1, size=PAGE_SIZE):
        """API scans and CLI runs in one list, newest first."""
        page = max(1, page)
        wanted = page * size + 1
        api, cli = [], []
        if kind in (None, "", "api"):
            where, parameters = ["1 = 1"], []
            if repository:
                where.append("r.repository LIKE ?")
                parameters.append(f"%{repository}%")
            if state:
                where.append("r.state = ?")
                parameters.append(state)
            api = [
                {
                    "kind": "api",
                    "id": row["id"],
                    "repository": row["repository"],
                    "number": row["number"],
                    "head_sha": row["head_sha"],
                    "state": row["state"],
                    "created_at": row["created_at"],
                    "started_at": row["started_at"],
                    "finished_at": row["finished_at"],
                    "principal": row["label"],
                    "run_id": row["veriflow_run_id"],
                    "reused_from": row["reused_from"],
                    "comment_state": row["comment_state"],
                }
                for row in self.rows(
                    "SELECT r.*, p.label FROM pr_scan_requests r "
                    "LEFT JOIN api_principals p ON p.id = r.principal_id "
                    f"WHERE {' AND '.join(where)} ORDER BY r.created_at DESC, r.id DESC LIMIT ?",
                    (*parameters, wanted),
                )
            ]
        if kind in (None, "", "cli") and state in (None, "", "cli_run"):
            for row in self.rows(
                "SELECT r.id, r.repo_id, r.state, r.created_at, i.spec FROM runs r "
                "LEFT JOIN import_items i ON i.run_id = r.id "
                "WHERE r.id NOT IN (SELECT veriflow_run_id FROM pr_scan_requests "
                "WHERE veriflow_run_id IS NOT NULL) ORDER BY r.created_at DESC, r.id DESC LIMIT ?",
                (wanted * 2,),
            ):
                pull = (loads(row["spec"], {}) or {}).get("acquisition_data") or {}
                name = pull.get("repository") or row["repo_id"]
                if repository and repository.lower() not in (name or "").lower():
                    continue
                cli.append(
                    {
                        "kind": "cli",
                        "id": row["id"],
                        "repository": name,
                        "number": pull.get("number"),
                        "head_sha": pull.get("head_sha"),
                        "state": f"run {row['state']}",
                        "created_at": row["created_at"],
                        "started_at": row["created_at"],
                        "finished_at": None,
                        "principal": "CLI",
                        "run_id": row["id"],
                        "reused_from": None,
                        "comment_state": None,
                    }
                )
        merged = sorted(api + cli, key=lambda r: (r["created_at"] or "", r["id"]), reverse=True)
        start = (page - 1) * size
        items = merged[start : start + size]
        counts = self._candidate_counts([item["run_id"] for item in items])
        for item in items:
            item["candidates"] = counts.get(item["run_id"], 0) if item["run_id"] else None
            item["duration_seconds"] = duration(item["started_at"], item["finished_at"])
            if item["kind"] == "cli":
                result = self.result(self.output_directory(item["id"], None))
                if result:
                    item["state"] = result.get("state", item["state"])
                    item["duration_seconds"] = result.get("duration_seconds")
        return {"items": items, "page": page, "has_next": len(merged) > start + size}

    def request(self, scan_id):
        return self.one(
            "SELECT r.*, p.label AS principal FROM pr_scan_requests r "
            "LEFT JOIN api_principals p ON p.id = r.principal_id WHERE r.id = ?",
            (scan_id,),
        )

    def scan(self, scan_id):
        if not UUID.fullmatch(scan_id or ""):
            return None
        request = self.request(scan_id)
        run_id = request["veriflow_run_id"] if request else scan_id
        run = self.one("SELECT * FROM runs WHERE id = ?", (run_id,)) if run_id else None
        if request is None and run is None:
            return None
        if request is not None:
            request["request"] = loads(request["request"], {})
        directory = self.output_directory(scan_id, request)
        result = self.result(directory)
        item = (
            self.one(
                "SELECT spec FROM import_items WHERE run_id = ? ORDER BY row_number LIMIT 1",
                (run_id,),
            )
            if run_id
            else None
        )
        pull = (loads(item["spec"], {}) if item else {}).get("acquisition_data") or {}
        attempts = []
        if run_id:
            for row in self.rows(
                "SELECT a.id, a.created_at, a.report, count(c.id) AS stored FROM scan_attempts a "
                "LEFT JOIN candidates c ON c.attempt_id = a.id WHERE a.run_id = ? "
                "GROUP BY a.id ORDER BY a.created_at, a.id",
                (run_id,),
            ):
                report = loads(row["report"], {})
                attempts.append(
                    {
                        "id": row["id"],
                        "created_at": row["created_at"],
                        "language": report.get("language"),
                        "profile": report.get("discovery_profile"),
                        "engine": (report.get("scanner") or {}).get("engine_id"),
                        "status": report.get("status"),
                        "candidates": row["stored"],
                        "failed_stage": report.get("failed_stage"),
                        "failure_kind": report.get("failure_kind"),
                        "stage_seconds": report.get("stage_seconds") or {},
                        "has_sarif": bool(report.get("sarif_sha256")),
                    }
                )
        candidates = self._scan_candidates(run_id, result)
        usage = self._usage(run_id)
        return {
            "id": scan_id,
            "kind": "api" if request else "cli",
            "request": request,
            "run": run,
            "run_id": run_id,
            "pull": result.get("pull_request") if result else None,
            "receipt_pull": pull,
            "result": result,
            "result_source": str(directory / "result.json") if result else None,
            "attempts": attempts,
            "candidates": candidates,
            "usage": usage,
            "events": self.rows(
                "SELECT id, created_at, kind, data FROM pr_scan_events WHERE request_id = ? "
                "ORDER BY id",
                (scan_id,),
            )
            if request
            else [],
            "reports": self.reports(run_id) if run_id else [],
            "steps": self.steps(directory),
            "log_available": directory is not None and (directory / "pipeline.log").is_file(),
        }

    def _scan_candidates(self, run_id, result):
        """Rows from result.json when present (relevance, triage); else from the database."""
        if result and isinstance(result.get("candidates"), list):
            return [
                {
                    "candidate_id": row.get("candidate_id"),
                    "rule_id": row.get("rule_id"),
                    "cwe": row.get("cwe"),
                    "language": row.get("language"),
                    "profile": row.get("discovery_profile"),
                    "origin": row.get("origin"),
                    "path": row.get("path"),
                    "line": row.get("line"),
                    "relevance": row.get("relevance"),
                    "triage_state": (row.get("triage") or {}).get("state"),
                    "assessment": (row.get("triage") or {}).get("model_assessment_unverified"),
                    "gate_passed": ((row.get("triage") or {}).get("gate") or {}).get("passed"),
                    "duplicate_of": row.get("duplicate_of")
                    or (row.get("triage") or {}).get("duplicate_of"),
                }
                for row in result["candidates"]
            ]
        if not run_id:
            return []
        rows = []
        for row in self.rows(
            "SELECT c.id, c.evidence, a.report FROM candidates c JOIN scan_attempts a "
            "ON a.id = c.attempt_id WHERE a.run_id = ? ORDER BY a.created_at, c.fingerprint",
            (run_id,),
        ):
            evidence, report = loads(row["evidence"], {}), loads(row["report"], {})
            location = evidence.get("evidence") or {}
            rows.append(
                {
                    "candidate_id": row["id"],
                    "rule_id": evidence.get("rule_id"),
                    "cwe": evidence.get("cwe"),
                    "language": report.get("language"),
                    "profile": report.get("discovery_profile"),
                    "origin": evidence.get("origin", "joern"),
                    "path": location.get("path"),
                    "line": location.get("line"),
                    "relevance": None,
                    "triage_state": None,
                    "assessment": None,
                    "gate_passed": None,
                    "duplicate_of": None,
                }
            )
        return rows

    def _usage(self, run_id):
        if not run_id:
            return None
        triage = self.rows(
            "SELECT state, count(*) AS n, coalesce(sum(charged_micro_usd), 0) AS charged "
            "FROM triage_calls WHERE run_id = ? GROUP BY state ORDER BY n DESC",
            (run_id,),
        )
        discovery = self.rows(
            "SELECT state, count(*) AS n, coalesce(sum(charged_micro_usd), 0) AS charged "
            "FROM discovery_calls WHERE run_id = ? GROUP BY state ORDER BY n DESC",
            (run_id,),
        )
        budget = self.one(
            "SELECT limit_micro_usd, max_requests FROM triage_budgets WHERE run_id = ?", (run_id,)
        )
        cache_hits = self.scalar(
            "SELECT count(*) FROM triage_calls WHERE run_id = ? "
            "AND json_extract(result, '$.source') = 'cache'",
            (run_id,),
        )
        return {
            "triage": triage,
            "discovery": discovery,
            "budget": budget,
            "cache_hits": cache_hits,
            "charged": sum(r["charged"] for r in triage) + sum(r["charged"] for r in discovery),
        }

    # Candidates

    def candidate(self, candidate_id):
        if not UUID.fullmatch(candidate_id or ""):
            return None
        row = self.one(
            "SELECT c.id, c.fingerprint, c.evidence, c.attempt_id, a.run_id, a.report "
            "FROM candidates c JOIN scan_attempts a ON a.id = c.attempt_id WHERE c.id = ?",
            (candidate_id,),
        )
        if row is None:
            return None
        report = loads(row["report"], {})
        bundles = []
        for bundle in self.rows(
            "SELECT id, content FROM evidence_bundles WHERE candidate_id = ?", (candidate_id,)
        ):
            content = loads(bundle["content"], {})
            bundles.append(
                {
                    "id": bundle["id"],
                    "verified": hashlib.sha256(canonical(content)).hexdigest() == bundle["id"],
                    "content": content,
                }
            )
        calls = []
        for call in self.rows(
            "SELECT t.id, t.created_at, t.state, t.charged_micro_usd, t.result, t.bundle_id "
            "FROM triage_calls t JOIN evidence_bundles b ON b.id = t.bundle_id "
            "WHERE b.candidate_id = ? ORDER BY t.created_at, t.id",
            (candidate_id,),
        ):
            result = loads(call["result"], {})
            decision = result.get("decision") or {}
            gate = result.get("evidence_gate") or {}
            calls.append(
                {
                    "id": call["id"],
                    "created_at": call["created_at"],
                    "state": call["state"],
                    "charged": call["charged_micro_usd"],
                    "source": result.get("source", "model"),
                    "provider": result.get("provider"),
                    "model": result.get("model"),
                    "simulated": result.get("simulated"),
                    "gate_status": gate.get("status"),
                    "gate_passed": gate.get("passed"),
                    "review_policy": result.get("review_policy"),
                    "disposition": result.get("disposition"),
                    "assessment": decision.get("verdict"),
                    "confidence": decision.get("confidence"),
                    "rationale": decision.get("rationale"),
                    "bundle_id": call["bundle_id"],
                }
            )
        request = self.one(
            "SELECT id FROM pr_scan_requests WHERE veriflow_run_id = ? "
            "ORDER BY created_at DESC LIMIT 1",
            (row["run_id"],),
        )
        return {
            "id": row["id"],
            "fingerprint": row["fingerprint"],
            "evidence": loads(row["evidence"], {}),
            "attempt_id": row["attempt_id"],
            "run_id": row["run_id"],
            "scan_id": request["id"] if request else row["run_id"],
            "language": report.get("language"),
            "profile": report.get("discovery_profile"),
            "bundles": bundles,
            "calls": calls,
        }

    # Reports and SARIF

    def reports(self, run_id):
        return [
            {**row, "language": row["language"], "profile": row["profile"]}
            for row in self.rows(
                "SELECT id, version, created_at, "
                "json_extract(content, '$.attempt_id') AS attempt_id, "
                "json_extract(content, '$.language') AS language, "
                "json_extract(content, '$.discovery_profile') AS profile, "
                "json_extract(content, '$.candidate_count') AS candidate_count "
                "FROM published_reports WHERE run_id = ? ORDER BY version",
                (run_id,),
            )
        ]

    def report(self, report_id):
        """A published report whose content still hashes to its ID, or None."""
        if not SHA256.fullmatch(report_id or ""):
            return None
        row = self.one("SELECT id, content FROM published_reports WHERE id = ?", (report_id,))
        if row is None:
            return None
        content = loads(row["content"], {})
        if hashlib.sha256(canonical(content)).hexdigest() != row["id"]:
            raise VeriFlowError("Report integrity check failed")
        return {"report_id": row["id"], **content}

    def sarif(self, attempt_id):
        """SARIF bytes of an attempt, only when they match the pinned digest."""
        if not UUID.fullmatch(attempt_id or ""):
            return None
        row = self.one("SELECT report FROM scan_attempts WHERE id = ?", (attempt_id,))
        digest = (loads(row["report"], {}) if row else {}).get("sarif_sha256")
        if not digest:
            return None
        raw = read_bounded(self.root / "scans" / attempt_id / "results.sarif", MAX_SARIF_BYTES)
        if raw is None or hashlib.sha256(raw).hexdigest() != digest:
            raise VeriFlowError("SARIF is missing or differs from its recorded digest")
        return raw

    # Principals

    def principals(self):
        return self.rows(
            "SELECT p.id, p.label, p.repo_patterns, p.may_comment, p.rate_limit_per_minute, "
            "p.disabled, p.created_at, count(r.id) AS scans, max(r.created_at) AS last_scan "
            "FROM api_principals p LEFT JOIN pr_scan_requests r ON r.principal_id = p.id "
            "GROUP BY p.id ORDER BY p.created_at, p.id"
        )

    # Insights

    def insights(self, days=30):
        since = cutoff(days)
        finished = self.rows(
            "SELECT state, started_at, finished_at FROM pr_scan_requests "
            "WHERE created_at >= ? AND finished_at IS NOT NULL",
            (since,),
        )
        durations = [
            d
            for d in (duration(r["started_at"], r["finished_at"]) for r in finished)
            if d is not None
        ]
        outcomes = {}
        for row in finished:
            outcomes[row["state"]] = outcomes.get(row["state"], 0) + 1
        gaps, read = {}, 0
        for row in self.rows(
            "SELECT id FROM pr_scan_requests WHERE created_at >= ? AND result_sha256 IS NOT NULL "
            "ORDER BY created_at DESC LIMIT ?",
            (since, INSIGHT_RESULT_FILES),
        ):
            result = self.result(self.root / "pr-scans" / row["id"])
            if result is None:
                continue
            read += 1
            for gap in result.get("coverage_gaps") or []:
                kind = gap.get("kind", "unknown")
                gaps[kind] = gaps.get(kind, 0) + 1
        return {
            "days": days,
            "outcomes": sorted(outcomes.items(), key=lambda kv: -kv[1]),
            "durations": summary(durations),
            "by_profile": self.rows(
                "SELECT json_extract(a.report, '$.language') AS language, "
                "json_extract(a.report, '$.discovery_profile') AS profile, "
                "count(DISTINCT a.id) AS attempts, count(c.id) AS candidates, "
                "sum(json_extract(a.report, '$.status') = 'failed') AS failed "
                "FROM scan_attempts a LEFT JOIN candidates c ON c.attempt_id = a.id "
                "WHERE a.created_at >= ? GROUP BY 1, 2 ORDER BY candidates DESC, attempts DESC",
                (since,),
            ),
            "top_rules": self.rows(
                "SELECT json_extract(c.evidence, '$.rule_id') AS rule_id, count(*) AS n "
                "FROM candidates c JOIN scan_attempts a ON a.id = c.attempt_id "
                "WHERE a.created_at >= ? GROUP BY 1 ORDER BY n DESC LIMIT 10",
                (since,),
            ),
            "hot_files": self.rows(
                "SELECT r.repo_id, json_extract(c.evidence, '$.evidence.path') AS path, "
                "count(*) AS n FROM candidates c JOIN scan_attempts a ON a.id = c.attempt_id "
                "JOIN runs r ON r.id = a.run_id WHERE a.created_at >= ? "
                "AND json_extract(c.evidence, '$.evidence.path') IS NOT NULL "
                "GROUP BY 1, 2 ORDER BY n DESC LIMIT 10",
                (since,),
            ),
            "origins": self.rows(
                "SELECT coalesce(json_extract(c.evidence, '$.origin'), 'joern') AS origin, "
                "count(*) AS n FROM candidates c JOIN scan_attempts a ON a.id = c.attempt_id "
                "WHERE a.created_at >= ? GROUP BY 1 ORDER BY n DESC",
                (since,),
            ),
            "triage_states": self.rows(
                "SELECT state, count(*) AS n FROM triage_calls WHERE created_at >= ? "
                "GROUP BY state ORDER BY n DESC",
                (since,),
            ),
            "gate": self.rows(
                "SELECT CASE json_extract(result, '$.evidence_gate.passed') WHEN 1 THEN 'passed' "
                "WHEN 0 THEN 'not_passed' ELSE 'not_reached' END AS outcome, count(*) AS n "
                "FROM triage_calls WHERE created_at >= ? GROUP BY 1 ORDER BY n DESC",
                (since,),
            ),
            "assessments": self.rows(
                "SELECT coalesce(json_extract(result, '$.decision.verdict'), 'none') AS verdict, "
                "count(*) AS n FROM triage_calls WHERE created_at >= ? GROUP BY 1 ORDER BY n DESC",
                (since,),
            ),
            "cache": self.one(
                "SELECT count(*) AS calls, "
                "coalesce(sum(json_extract(result, '$.source') = 'cache'), 0) AS hits "
                "FROM triage_calls WHERE created_at >= ?",
                (since,),
            ),
            "spend_by_day": self.rows(
                "SELECT day, sum(charged) AS charged, sum(calls) AS calls FROM ("
                "SELECT substr(created_at, 1, 10) AS day, charged_micro_usd AS charged, 1 AS calls "
                "FROM triage_calls WHERE created_at >= ? UNION ALL "
                "SELECT substr(created_at, 1, 10), charged_micro_usd, 1 FROM discovery_calls "
                "WHERE created_at >= ?) GROUP BY day ORDER BY day",
                (since, since),
            ),
            "failures": self.rows(
                "SELECT coalesce(json_extract(report, '$.failed_stage'), 'unknown') AS stage, "
                "coalesce(json_extract(report, '$.failure_kind'), 'unknown') AS kind, "
                "count(*) AS n FROM scan_attempts WHERE created_at >= ? "
                "AND json_extract(report, '$.status') = 'failed' GROUP BY 1, 2 ORDER BY n DESC",
                (since,),
            ),
            "gaps": sorted(gaps.items(), key=lambda kv: -kv[1]),
            "gap_results_read": read,
            "repositories": self.rows(
                "SELECT r.repo_id, count(DISTINCT r.id) AS runs, max(r.created_at) AS last_run, "
                "count(c.id) AS candidates FROM runs r "
                "LEFT JOIN scan_attempts a ON a.run_id = r.id "
                "LEFT JOIN candidates c ON c.attempt_id = a.id "
                "WHERE r.created_at >= ? GROUP BY r.repo_id ORDER BY candidates DESC, runs DESC "
                "LIMIT 20",
                (since,),
            ),
        }


def duration(started, finished):
    start, end = parse_time(started), parse_time(finished)
    if start is None or end is None:
        return None
    return round((end - start).total_seconds(), 1)


def summary(values):
    if not values:
        return None
    ordered = sorted(values)
    return {
        "count": len(ordered),
        "median": round(statistics.median(ordered), 1),
        "p90": round(ordered[min(len(ordered) - 1, int(len(ordered) * 0.9))], 1),
        "max": round(ordered[-1], 1),
    }
