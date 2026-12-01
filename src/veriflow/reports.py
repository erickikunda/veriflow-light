"""Immutable PR scan profile reports; no source reads, analysis or model calls at publication."""

import csv
import hashlib
import html
import io
import json

from sqlalchemy import func, select

from veriflow.acquisition_provenance import summary as acquisition_summary
from veriflow.bundles import canonical
from veriflow.domain import VeriFlowError
from veriflow.intake import now
from veriflow.persistence import (
    Candidate,
    DiscoveryCall,
    EvidenceBundle,
    ImportItem,
    PublishedReport,
    Run,
    ScanAttempt,
    Snapshot,
    TriageCall,
    exclusive_worker,
)

MAX_ROWS = 10000
MAX_REPORT_BYTES = 8 * 1024 * 1024


def selected_run(session, repo_id, run_id=None):
    query = select(Run).where(Run.repo_id == repo_id)
    if run_id:
        query = query.where(Run.id == run_id)
    run = session.scalar(query.order_by(Run.created_at.desc(), Run.id.desc()).limit(1))
    if run is None:
        raise VeriFlowError("Repository/run not found")
    return run


def bounded(session, query):
    rows = list(session.scalars(query.limit(MAX_ROWS + 1)))
    if len(rows) > MAX_ROWS:
        raise VeriFlowError("Report exceeds 10,000 rows; no partial report was published")
    return rows


def advisory_reductions(history):
    """Count every advisory call that saw less than the gates normally require."""
    entries = [entry for records in history.values() for entry in records]
    windowed = [entry for entry in entries if entry.get("window")]
    return {
        "advisory_calls": len(entries),
        "unmetered_calls": sum(1 for entry in entries if entry.get("metered") is False),
        "degraded_evidence_calls": sum(1 for entry in entries if entry.get("evidence_degraded")),
        "windowed_calls": len(windowed),
        "windowed_candidates": sum(
            1 for records in history.values() if any(entry.get("window") for entry in records)
        ),
        "widened_envelope_calls": sum(
            1 for entry in entries if (entry.get("max_locations") or 8) > 8
        ),
        "partial_bundle_calls": sum(
            1 for entry in entries if entry.get("bundle_status") == "partial"
        ),
        "scope": (
            "Advisory calls that saw reduced evidence; a reduced view never confirms, "
            "dismisses or completes a candidate"
        ),
    }


def projection(session, repo_id, run_id, attempt_id):
    run = selected_run(session, repo_id, run_id)
    latest = selected_run(session, repo_id)
    attempts = select(ScanAttempt).where(ScanAttempt.run_id == run.id)
    latest_attempt = session.scalar(
        attempts.order_by(ScanAttempt.created_at.desc(), ScanAttempt.id.desc()).limit(1)
    )
    attempt = (
        latest_attempt
        if attempt_id is None
        else session.scalar(attempts.where(ScanAttempt.id == attempt_id))
    )
    if attempt_id is not None and attempt is None:
        raise VeriFlowError("Attempt does not belong to selected run")
    scan = attempt.report if attempt else {}
    candidates = (
        bounded(
            session,
            select(Candidate)
            .where(Candidate.attempt_id == attempt.id)
            .order_by(Candidate.fingerprint),
        )
        if attempt
        else []
    )
    calls = (
        bounded(
            session,
            select(TriageCall)
            .join(EvidenceBundle, TriageCall.bundle_id == EvidenceBundle.id)
            .join(Candidate, EvidenceBundle.candidate_id == Candidate.id)
            .where(Candidate.attempt_id == attempt.id, TriageCall.run_id == run.id)
            .order_by(TriageCall.created_at, TriageCall.id),
        )
        if attempt
        else []
    )
    discovery_calls = (
        bounded(
            session,
            select(DiscoveryCall)
            .where(
                DiscoveryCall.attempt_id == attempt.id,
                DiscoveryCall.run_id == run.id,
            )
            .order_by(DiscoveryCall.created_at, DiscoveryCall.id),
        )
        if attempt
        else []
    )
    bundle_rows = (
        session.execute(
            select(EvidenceBundle.id, EvidenceBundle.candidate_id, EvidenceBundle.content)
            .join(Candidate, EvidenceBundle.candidate_id == Candidate.id)
            .join(TriageCall, TriageCall.bundle_id == EvidenceBundle.id)
            .where(Candidate.attempt_id == attempt.id, TriageCall.run_id == run.id)
        ).all()
        if attempt
        else []
    )
    bundle_candidates = {row[0]: row[1] for row in bundle_rows}
    bundle_scope = {
        row[0]: {
            "window": (row[2] or {}).get("window"),
            "bundle_status": (row[2] or {}).get("status"),
            "max_locations": ((row[2] or {}).get("envelope") or {}).get("max_locations"),
        }
        for row in bundle_rows
    }
    history = {}
    for call in calls:
        result = call.result
        gate = result.get("evidence_gate") or {}
        # Deliberately omit model prose, source quotes, endpoint config and local paths.
        entry = {
            "call_id": call.id,
            "bundle_id": call.bundle_id,
            "created_at": call.created_at,
            "state": call.state,
            "disposition": result.get("disposition", "abstain"),
            "simulated": result.get("simulated"),
            "gate_version": result.get("gate_version"),
            "gate_status": gate.get("status"),
            "gate_passed": gate.get("passed"),
            "prompt_version": result.get("prompt_version"),
            "provider": result.get("provider"),
            "model": result.get("model"),
            "config_sha256": result.get("config_sha256"),
            "request_sha256": call.request_sha256,
            "usage": result.get("usage"),
            "accounted_micro_usd": call.charged_micro_usd,
            # Every bypass stays on the record; a reduced view must never read as a full one.
            "metered": result.get("metered", True),
            "evidence_degraded": result.get("evidence_degraded") or [],
            **bundle_scope.get(call.bundle_id, {}),
        }
        if result.get("review_policy") is not None:
            entry.update(review_policy=result["review_policy"], engine_id=result.get("engine_id"))
        history.setdefault(bundle_candidates[call.bundle_id], []).append(entry)
    rows = []
    for candidate in candidates:
        evidence = candidate.evidence
        location = evidence.get("evidence") or {}
        decisions = history.get(candidate.id, [])
        rows.append(
            {
                "fingerprint": candidate.fingerprint,
                "rule_id": evidence["rule_id"],
                "tool_name": evidence.get("tool_name"),
                "tool_version": evidence.get("tool_version"),
                "path": location.get("path"),
                "line": location.get("line"),
                "end_line": location.get("end_line"),
                "sha256": location.get("sha256"),
                "location_status": evidence.get("location_status"),
                "origin": evidence.get("origin", "deterministic"),
                "origins": evidence.get("origins", ["deterministic"]),
                "cwe": evidence.get("cwe"),
                "adjudication": "unreviewed",
                "triage_history": decisions,
                "latest_advisory": decisions[-1]["disposition"] if decisions else "not_triaged",
                "latest_simulated": decisions[-1]["simulated"] if decisions else None,
            }
        )
    snapshot = session.get(Snapshot, run.snapshot_id) if run.snapshot_id else None
    admitted = session.scalar(
        select(ImportItem).where(ImportItem.run_id == run.id).order_by(ImportItem.id).limit(1)
    )
    candidate_count = scan.get("candidate_count")
    if candidate_count is not None and candidate_count != len(rows):
        raise VeriFlowError("Stored candidate count does not reconcile; report not published")
    return {
        "schema_version": "1",
        "projection_version": "16",
        "report_kind": "pr_scan_profile_report",
        "repo_id": repo_id,
        "run_id": run.id,
        "snapshot_id": run.snapshot_id,
        "acquisition_provenance": acquisition_summary(
            admitted.spec if admitted else None, bool(run.snapshot_id)
        ),
        "language": scan.get("language"),
        "scanner": scan.get("scanner"),
        "discovery_coverage": scan.get("discovery_coverage"),
        "joern_diagnostics": scan.get("joern_diagnostics"),
        "source_mapping": scan.get("source_mapping"),
        "discovery_profile": scan.get("discovery_profile"),
        "cwe_scope": scan.get("cwe_scope", []),
        "endpoint_audit": scan.get("endpoint_audit"),
        "scanner_limitations": scan.get("limitations", []),
        "language_scope": scan.get("language_scope"),
        "owner": (admitted.spec or {}).get("owner") if admitted else None,
        "classification": snapshot.manifest.get("classification") if snapshot else None,
        "run_state": run.state,
        "attempt_id": attempt.id if attempt else None,
        "latest_run_id_at_publication": latest.id,
        "latest_attempt_id_at_publication": latest_attempt.id if latest_attempt else None,
        "analysis_status": scan.get("status", "not_started"),
        "execution_complete": scan.get("execution_complete", False),
        "candidate_count": candidate_count,
        "deterministic_candidate_count": scan.get("deterministic_candidate_count", candidate_count),
        "llm_candidate_count": scan.get("llm_candidate_count", 0),
        "candidate_rows": len(rows),
        # Named at the top of the report so a reduced run never reads as a complete one.
        "advisory_reductions": advisory_reductions(history),
        "verified_finding_count": None,
        "security_verdict": "not_adjudicated",
        "coverage_verified": False,
        "diagnostic_errors": scan.get("diagnostic_errors"),
        "diagnostic_warnings": scan.get("diagnostic_warnings"),
        "unmapped_candidates": scan.get("unmapped_candidates"),
        "query_sha256": scan.get("query_sha256"),
        "sarif_sha256": scan.get("sarif_sha256"),
        "triage_call_count": len(calls),
        "discovery_call_count": len(discovery_calls),
        "simulated_micro_usd": sum(
            c.charged_micro_usd for c in calls if c.result.get("simulated") is True
        )
        + sum(c.charged_micro_usd for c in discovery_calls if c.result.get("simulated") is True),
        "live_accounted_micro_usd": sum(
            c.charged_micro_usd for c in calls if c.result.get("simulated") is False
        )
        + sum(c.charged_micro_usd for c in discovery_calls if c.result.get("simulated") is False),
        "unknown_mode_micro_usd": sum(
            c.charged_micro_usd for c in calls if c.result.get("simulated") is None
        )
        + sum(c.charged_micro_usd for c in discovery_calls if c.result.get("simulated") is None),
        "cost_scope": "selected attempt only; accounted amounts are not provider invoices",
        "candidates": rows,
        "limitations": [
            "Raw candidates stay unreviewed; model output is unverified advisory text.",
            "Zero candidates is not a clean security verdict; coverage is not proven.",
            "Source excerpts, model prose and raw diagnostics are excluded from this summary.",
            "Freshness describes publication time; exact report retrieval is immutable.",
        ],
    }


def publish_report(store, repo_id, run_id=None, attempt_id=None):
    store.require_initialized()
    with exclusive_worker(store.root), store.transaction() as session:
        body = projection(session, repo_id, run_id, attempt_id)
        digest = hashlib.sha256(canonical(body)).hexdigest()
        existing = session.scalar(
            select(PublishedReport).where(
                PublishedReport.run_id == body["run_id"], PublishedReport.input_digest == digest
            )
        )
        if existing:
            return verified(existing)
        version = 1 + (
            session.scalar(
                select(func.max(PublishedReport.version)).where(
                    PublishedReport.run_id == body["run_id"]
                )
            )
            or 0
        )
        content = {**body, "report_version": version, "created_at": now()}
        encoded = canonical(content)
        if len(encoded) > MAX_REPORT_BYTES:
            raise VeriFlowError("Report exceeds 8 MiB; no partial report was published")
        identity = hashlib.sha256(encoded).hexdigest()
        record = PublishedReport(
            id=identity,
            run_id=body["run_id"],
            version=version,
            input_digest=digest,
            created_at=content["created_at"],
            content=content,
        )
        session.add(record)
        return verified(record)


def verified(record):
    if hashlib.sha256(canonical(record.content)).hexdigest() != record.id:
        raise VeriFlowError("Report integrity check failed")
    return {"report_id": record.id, **record.content}


def get_report(store, repo_id, report_id=None, run_id=None):
    with store.transaction() as session:
        if report_id:
            record = session.scalar(
                select(PublishedReport)
                .join(Run)
                .where(PublishedReport.id == report_id, Run.repo_id == repo_id)
            )
            if record is None or (run_id and record.run_id != run_id):
                raise VeriFlowError("Report does not belong to repository/run")
        else:
            run = selected_run(session, repo_id, run_id)
            record = session.scalar(
                select(PublishedReport)
                .where(PublishedReport.run_id == run.id)
                .order_by(PublishedReport.version.desc())
                .limit(1)
            )
            if record is None:
                raise VeriFlowError("No published report for selected run; no fallback was used")
            verified(record)
            latest_attempt = session.scalar(
                select(ScanAttempt.id)
                .where(ScanAttempt.run_id == run.id)
                .order_by(ScanAttempt.created_at.desc(), ScanAttempt.id.desc())
                .limit(1)
            )
            if record.content["attempt_id"] != latest_attempt:
                raise VeriFlowError(
                    "Latest attempt has no current report; publish it or select an exact report ID"
                )
        return verified(record)


def csv_cell(value):
    text = "" if value is None else str(value)
    # Quoting alone does not neutralize spreadsheet formulas, including whitespace prefixes.
    return (
        "'" + text
        if text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r", "\n"))
        else text
    )


MARKDOWN_ESCAPES = {character: f"&#{ord(character)};" for character in "\\`*_{}[]()#+-.!|&<>\"'"}


def markdown_cell(value):
    # One pass: escaping sequentially re-escaped the '#' inside earlier entities.
    text = "unknown" if value is None else str(value)
    text = "".join(MARKDOWN_ESCAPES.get(character, character) for character in text)
    return text.replace("\n", " ").replace("\r", " ")


def render_report(report, format="json"):
    if format == "json":
        return canonical(report).decode()
    if format in {"scan-csv", "candidates-csv"}:
        common = {
            key: report[key]
            for key in (
                "report_id",
                "report_version",
                "schema_version",
                "repo_id",
                "run_id",
                "snapshot_id",
                "analysis_status",
                "candidate_count",
                "verified_finding_count",
                "coverage_verified",
            )
        }
        provenance = report.get("acquisition_provenance") or {}
        common["pr_url"] = provenance.get("url")
        common["pr_repository"] = provenance.get("repository")
        common["pr_number"] = provenance.get("number")
        common["head_commit"] = provenance.get("resolved_commit")
        common["base_commit"] = provenance.get("base_commit")
        common["acquisition_archive_sha256"] = provenance.get("archive_sha256")
        common["acquisition_binding_state"] = provenance.get("state")
        common["cwe_scope"] = canonical(report.get("cwe_scope", [])).decode()
        common["discovery_profile"] = report.get("discovery_profile")
        common["language"] = report.get("language")
        common["unselected_languages"] = canonical(
            (report.get("language_scope") or {}).get("unselected_languages", [])
        ).decode()
        fields = list(common)
        if format == "candidates-csv":
            fields += [
                "fingerprint",
                "rule_id",
                "path",
                "line",
                "adjudication",
                "latest_advisory",
                "latest_simulated",
            ]
            rows = [
                {**common, **{key: item.get(key) for key in fields if key not in common}}
                for item in report["candidates"]
            ]
        else:
            rows = [common]
        output = io.StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows({key: csv_cell(value) for key, value in row.items()} for row in rows)
        return output.getvalue()
    # Render every summary field, including history, without treating untrusted text as markup.
    pretty = json.dumps(report, indent=2, ensure_ascii=False)
    notice = "NOT INDEPENDENTLY VERIFIED — candidates and unverified model output, not a verdict."
    summary = (
        f"Repository: {report['repo_id']} | Analysis: {report['analysis_status']} | "
        f"Language: {report.get('language') or 'unknown'} | "
        f"Profile: {report.get('discovery_profile') or 'default'} | "
        f"Candidates: {report['candidate_count']} | Coverage verified: false"
    )
    reductions = report.get("advisory_reductions") or {}
    if any(
        reductions.get(field)
        for field in (
            "unmetered_calls",
            "degraded_evidence_calls",
            "windowed_calls",
            "widened_envelope_calls",
            "partial_bundle_calls",
        )
    ):
        summary += (
            f" | Reduced advisory evidence: {reductions['degraded_evidence_calls']} degraded, "
            f"{reductions['windowed_calls']} windowed, "
            f"{reductions['partial_bundle_calls']} partial, "
            f"{reductions['widened_envelope_calls']} widened, "
            f"{reductions['unmetered_calls']} unmetered"
        )
    headings = [
        "Rule",
        "Location",
        "Static status",
        "Latest advisory",
        "Mode",
        "Triage calls",
    ]
    rows = [
        [
            item["rule_id"],
            f"{item['path'] or 'unmapped'}:{item['line'] or '?'}",
            item["adjudication"],
            item["latest_advisory"],
            "replay"
            if item.get("latest_simulated") is True
            else "live"
            if item.get("latest_simulated") is False
            else "unknown / not triaged",
            len(item["triage_history"]),
        ]
        for item in report["candidates"]
    ]
    metadata = (
        f"Owner: {report['owner']} | Classification: {report['classification']} | "
        f"Version: {report['report_version']}"
    )
    provenance = report.get("acquisition_provenance")
    if provenance:
        metadata += (
            f" | GitHub PR: {provenance['url']} head {provenance['resolved_commit']}"
            f" | Source binding: {provenance['state']} (remote history unauthenticated)"
        )
    if format == "markdown":
        safe = html.escape(pretty).replace("`", "&#96;")
        table = (
            "| " + " | ".join(headings) + " |\n| " + " | ".join(["---"] * len(headings)) + " |\n"
        )
        table += "\n".join(
            "| " + " | ".join(markdown_cell(cell) for cell in row) + " |" for row in rows
        )
        return (
            f"# VeriFlow Light PR scan report\n\n**{notice}**\n\n"
            + markdown_cell(summary)
            + "\n\n"
            + markdown_cell(metadata)
            + "\n\n"
            + table
            + "\n\nDetails and advisory history:\n\n"
            + f"```text\n{safe}\n```\n"
        )
    if format == "html":
        table = (
            "<table><thead><tr>"
            + "".join(f"<th>{heading}</th>" for heading in headings)
            + "</tr></thead><tbody>"
        )
        table += "".join(
            "<tr>" + "".join(f"<td>{html.escape(str(cell))}</td>" for cell in row) + "</tr>"
            for row in rows
        )
        table += "</tbody></table>"
        return (
            '<!doctype html><html lang="en"><meta charset="utf-8">'
            '<meta http-equiv="Content-Security-Policy" content="default-src &#39;none&#39;; '
            'style-src &#39;unsafe-inline&#39;">'
            "<title>VeriFlow Light PR scan report</title><style>body{font:16px system-ui;"
            "max-width:1100px;margin:2rem auto;padding:1rem}"
            "pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f3f4f6;padding:1rem}"
            "table{border-collapse:collapse;width:100%}th,td{text-align:left;"
            "border-bottom:1px solid #ddd;padding:.6rem;overflow-wrap:anywhere}</style>"
            f"<h1>VeriFlow Light PR scan report</h1><p><strong>{notice}</strong></p>"
            f"<p>{html.escape(summary)}</p><p>{html.escape(metadata)}</p>{table}"
            "<details><summary>Report details and advisory history</summary>"
            f"<pre>{html.escape(pretty)}</pre></details></html>"
        )
    raise VeriFlowError("Format must be json, markdown, html, scan-csv or candidates-csv")
