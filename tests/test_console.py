"""The operator console: loopback only, one-time token, read-only, escaped pages."""

import hashlib
import http.client
import json
import sqlite3
import threading
from uuid import uuid4

import pytest
from test_pr_scan_stage_runs import bench as bench  # noqa: F401
from typer.testing import CliRunner

from veriflow.cli import app
from veriflow.console.data import StateReader
from veriflow.console.server import Console, loopback_address
from veriflow.domain import VeriFlowError
from veriflow.persistence import ScanAttempt
from veriflow.reports import publish_report

HOSTILE = '<script>alert("x")</script>'


@pytest.fixture
def seeded(store, bench):
    """One API scan with result, log, events and a report; one CLI run without a result."""
    run_id = bench.import_run()
    entries, _, _ = bench.run(run_id, bench.options())
    attempt_id = entries[0]["attempt_id"]
    with store.transaction() as session:
        repo_id = session.get(ScanAttempt, attempt_id).report["repo_id"]
    report = publish_report(store, repo_id, run_id, attempt_id)
    request_id, principal_id = str(uuid4()), str(uuid4())
    with sqlite3.connect(store.database) as connection:
        connection.execute(
            "INSERT INTO api_principals VALUES (?, ?, ?, ?, 0, 60, 0, '2026-11-30T10:00:00+00:00')",
            (principal_id, "b" * 64, f"ci {HOSTILE}", json.dumps(["github.com/octo/*"])),
        )
        connection.execute(
            "INSERT INTO pr_scan_requests (id, principal_id, body_sha256, dedup_key, repository,"
            " number, pr_url, request, state, head_sha, veriflow_run_id, attempts,"
            " cancel_requested, result_sha256, created_at, started_at, finished_at,"
            " comment_state) VALUES (?, ?, 'b', 'd', 'github.com/octo/app', 7, ?, ?,"
            " 'completed_with_gaps', ?, ?, 1, 0, 'r', '2026-11-30T10:00:00+00:00',"
            " '2026-11-30T10:00:01+00:00', '2026-11-30T10:00:31+00:00', 'posted')",
            (
                request_id,
                principal_id,
                "https://github.com/octo/app/pull/7",
                json.dumps({"effective_cwes": ["CWE-89"], "cwe_mode": "add"}),
                "a" * 40,
                run_id,
            ),
        )
        connection.execute(
            "INSERT INTO pr_scan_events (request_id, created_at, kind, data) VALUES"
            " (?, '2026-11-30T10:00:01+00:00', 'started', '{\"attempt\": 1}')",
            (request_id,),
        )
    output = store.root / "pr-scans" / request_id
    output.mkdir(parents=True)
    with store.transaction() as session:
        candidate_id = session.execute(
            __import__("sqlalchemy").text("SELECT id FROM candidates LIMIT 1")
        ).scalar()
    result = {
        "state": "completed_with_gaps",
        "duration_seconds": 30.0,
        "pull_request": {
            "url": "https://github.com/octo/app/pull/7",
            "repository": "github.com/octo/app",
            "number": 7,
            "head_sha": "a" * 40,
            "base_sha": "c" * 40,
            "changed_files": 2,
            "file_list_complete": True,
        },
        "timing": {"acquire": 1.0, "scan": 20.0, "triage": 5.0},
        "candidates": [
            {
                "candidate_id": candidate_id,
                "rule_id": HOSTILE,
                "cwe": "CWE-89",
                "origin": "joern",
                "path": "App.java",
                "line": 8,
                "relevance": "in_diff",
                "triage": {"state": "evidence_rejected", "gate": {"passed": False}},
            }
        ],
        "coverage_gaps": [{"kind": "unsupported_cwe", "cwe": "CWE-1"}],
    }
    (output / "result.json").write_text(json.dumps(result))
    (output / "pipeline.log").write_text(
        json.dumps(
            {
                "ts": "2026-11-30T10:00:02+00:00",
                "step": "scan java/default",
                "status": "completed",
                "duration_seconds": 20.0,
            }
        )
        + "\nnot json\n"
    )
    cli_run = bench.import_run(name="other.zip", files={"Extra.java": "class Extra {}\n"})
    return {
        "request_id": request_id,
        "run_id": run_id,
        "cli_run": cli_run,
        "attempt_id": attempt_id,
        "candidate_id": candidate_id,
        "report_id": report["report_id"],
    }


@pytest.fixture
def console(store, seeded):
    running = Console(store.root, port=0)
    thread = threading.Thread(target=running.serve, daemon=True)
    thread.start()
    yield running
    running.close()


def get(console, path, cookie=None, host=None, method="GET"):
    connection = http.client.HTTPConnection("127.0.0.1", console.port, timeout=10)
    headers = {"Host": host or f"127.0.0.1:{console.port}"}
    if cookie:
        headers["Cookie"] = cookie
    connection.request(method, path, headers=headers)
    response = connection.getresponse()
    body = response.read()
    connection.close()
    return response, body


def signed_in(console):
    response, _ = get(console, f"/?token={console.token}")
    assert response.status == 303
    return response.getheader("Set-Cookie").split(";")[0]


def state_files(root):
    return {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.glob("veriflow.db*")
        if path.is_file()
    }


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.10", "example.com", "::", ""])
def test_only_loopback_addresses_are_accepted(host):
    with pytest.raises(VeriFlowError, match="loopback"):
        loopback_address(host)


def test_loopback_names_map_to_addresses():
    assert loopback_address("localhost") == "127.0.0.1"
    assert loopback_address("::1") == "::1"
    assert loopback_address("127.0.0.1") == "127.0.0.1"


def test_missing_state_is_refused_without_creating_it(tmp_path):
    with pytest.raises(VeriFlowError, match="does not exist"):
        StateReader(tmp_path / "absent")
    assert not (tmp_path / "absent").exists()


def test_cli_refuses_a_non_loopback_host(store):
    result = CliRunner().invoke(app, ["--state-dir", str(store.root), "ui", "--host", "0.0.0.0"])
    assert result.exit_code == 1 and "loopback" in result.output


def test_token_sign_in_sets_a_strict_cookie_and_drops_the_token(console):
    response, _ = get(console, "/")
    assert response.status == 401
    response, _ = get(console, "/?token=wrong")
    assert response.status == 401
    response, _ = get(console, f"/scans?kind=api&token={console.token}")
    cookie = response.getheader("Set-Cookie")
    assert response.status == 303 and response.getheader("Location") == "/scans?kind=api"
    assert (
        "HttpOnly" in cookie
        and "SameSite=Strict" in cookie
        and console.token not in (response.getheader("Location"))
    )
    assert get(console, "/", cookie="vfconsole_1=wrong")[0].status == 401


def test_foreign_host_header_and_writes_are_refused(console):
    cookie = signed_in(console)
    assert get(console, "/", cookie, host=f"evil.example:{console.port}")[0].status == 403
    assert get(console, "/", cookie, method="POST")[0].status == 405
    assert get(console, "/", cookie, method="DELETE")[0].status == 405


def test_every_page_renders_read_only_with_security_headers(console, seeded, store):
    before = state_files(store.root)
    cookie = signed_in(console)
    pages = [
        "/",
        "/scans",
        "/scans?kind=cli",
        "/scans?state=completed_with_gaps&repository=octo",
        f"/scans/{seeded['request_id']}",
        f"/scans/{seeded['request_id']}?relevance=in_diff",
        f"/scans/{seeded['request_id']}/log",
        f"/scans/{seeded['cli_run']}",
        f"/candidates/{seeded['candidate_id']}",
        "/insights",
        "/insights?days=7",
        "/principals",
    ]
    for path in pages:
        response, body = get(console, path, cookie)
        assert response.status == 200, path
        assert "script-src" not in response.getheader("Content-Security-Policy")
        assert response.getheader("X-Frame-Options") == "DENY"
        assert response.getheader("Cache-Control") == "no-store"
        assert b"<script" not in body, path
    assert state_files(store.root) == before


def test_scan_page_shows_result_relevance_gaps_events_and_reports(console, seeded):
    cookie = signed_in(console)
    _, body = get(console, f"/scans/{seeded['request_id']}", cookie)
    text = body.decode()
    for expected in [
        "completed_with_gaps",
        "https://github.com/octo/app/pull/7",
        "in_diff",
        "unsupported_cwe",
        "started",
        "Time by stage",
        f"/reports/{seeded['report_id']}?format=html",
        "scan java/default",
        "1 malformed lines skipped",
        "&lt;script&gt;",
    ]:
        assert expected in text, expected
    _, cli = get(console, f"/scans/{seeded['cli_run']}", cookie)
    assert b"not available" in cli


def test_hostile_text_is_escaped(console):
    cookie = signed_in(console)
    _, body = get(console, "/principals", cookie)
    assert HOSTILE.encode() not in body and b"ci &lt;script&gt;" in body


def test_reports_and_sarif_are_served_with_their_digests_checked(console, seeded, store):
    cookie = signed_in(console)
    response, body = get(console, f"/reports/{seeded['report_id']}?format=html", cookie)
    assert response.status == 200 and "sandbox" in response.getheader("Content-Security-Policy")
    response, body = get(console, f"/reports/{seeded['report_id']}?format=scan-csv", cookie)
    assert response.status == 200 and "attachment" in response.getheader("Content-Disposition")
    assert seeded["report_id"].encode() in body
    assert get(console, f"/reports/{seeded['report_id']}?format=exe", cookie)[0].status == 400
    response, body = get(console, f"/attempts/{seeded['attempt_id']}/sarif", cookie)
    assert response.status == 200 and json.loads(body)["version"] == "2.1.0"
    sarif = store.root / "scans" / seeded["attempt_id"] / "results.sarif"
    sarif.write_bytes(sarif.read_bytes() + b" ")
    response, body = get(console, f"/attempts/{seeded['attempt_id']}/sarif", cookie)
    assert response.status == 500 and b"recorded digest" in body


def test_unknown_ids_and_paths_are_not_found(console):
    cookie = signed_in(console)
    for path in [
        f"/scans/{uuid4()}",
        f"/candidates/{uuid4()}",
        f"/reports/{'0' * 64}",
        "/scans/../../etc/passwd",
        "/static/../data.py",
    ]:
        assert get(console, path, cookie)[0].status in {404}, path


def test_overview_counts_and_attention(console):
    cookie = signed_in(console)
    _, body = get(console, "/", cookie)
    text = body.decode()
    assert "Candidates" in text and "Recent scans" in text and "Model spend" in text


def test_older_schema_shows_a_banner(store, seeded):
    with sqlite3.connect(store.database) as connection:
        connection.execute("UPDATE alembic_version SET version_num = '0015'")
    running = Console(store.root, port=0)
    thread = threading.Thread(target=running.serve, daemon=True)
    thread.start()
    try:
        cookie = signed_in(running)
        _, body = get(running, "/insights", cookie)
        assert b"Schema 0015 differs" in body
    finally:
        running.close()
