"""Read-only scan attempt reports and their Markdown rendering; never runs a scanner."""

import html

from sqlalchemy import select

from veriflow.domain import VeriFlowError
from veriflow.persistence import Candidate, Run, ScanAttempt


def scan_report(store, repo_id, run_id=None, attempt_id=None, offset=0, limit=100):
    if offset < 0 or not 1 <= limit <= 1000:
        raise VeriFlowError("Invalid candidate pagination")
    with store.transaction() as session:
        runs = select(Run).where(Run.repo_id == repo_id)
        if run_id:
            runs = runs.where(Run.id == run_id)
        run = session.scalar(runs.order_by(Run.created_at.desc(), Run.id.desc()).limit(1))
        if run is None:
            raise VeriFlowError("Repository/run not found")
        attempts = select(ScanAttempt).where(ScanAttempt.run_id == run.id)
        if attempt_id:
            attempts = attempts.where(ScanAttempt.id == attempt_id)
        attempt = session.scalar(
            attempts.order_by(ScanAttempt.created_at.desc(), ScanAttempt.id.desc()).limit(1)
        )
        if attempt is None:
            raise VeriFlowError("No static-analysis attempt for the selected run")
        items = list(
            session.scalars(
                select(Candidate.evidence)
                .where(Candidate.attempt_id == attempt.id)
                .order_by(Candidate.fingerprint)
                .offset(offset)
                .limit(limit)
            )
        )
        return {**attempt.report, "candidates": items, "offset": offset, "limit": limit}


def scan_report_markdown(report):
    return "\n".join(
        [
            "# VeriFlow Light scan attempt report",
            "",
            f"Repository: `{report['repo_id']}`; run: `{report['run_id']}`",
            f"Attempt: `{report['attempt_id']}`; status: **{report['status']}**",
            "",
            "**NOT ADJUDICATED — candidates are not verified vulnerabilities.**",
            "",
            f"Candidate count: {report['candidate_count']}; coverage verified: false.",
            f"Showing {len(report['candidates'])} entries starting at offset {report['offset']}.",
            "",
            "```text",
            *[
                html.escape(f"{item['rule_id']} | {item['location_status']} | unreviewed")
                .replace("`", "'")
                .replace("\n", " ")
                for item in report["candidates"]
            ],
            "```",
            "",
            *[f"- {item}" for item in report["limitations"]],
            "",
            "JSON includes messages/evidence references; raw SARIF retains full details.",
        ]
    )
