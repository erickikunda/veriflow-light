import json
import subprocess
import sys
import zipfile

import pytest
from conftest import row
from sqlalchemy import func, select

from veriflow import indexing, joern_indexing
from veriflow.artifacts import ArtifactStore
from veriflow.domain import VeriFlowError
from veriflow.intake import process, run_status, submit
from veriflow.persistence import IndexedFile, SourceIndex, exclusive_worker
from veriflow.python_parser import MAX_BYTES, parse


def captured(store, archive, manifest):
    batch = submit(store, manifest([row(archive)]), archive.parent, "index-test")
    with exclusive_worker(store.root):
        return process(store, ArtifactStore(store.root), batch)["items"][0]["run_id"]


def test_inventory_scopes_and_unresolved_calls():
    result = parse(b"""@decorate()
async def outer(x=default()):
    def inner():
        return x.method()
    return inner()
class Example(base()):
    def method(self):
        return factory()()
""")
    assert result["status"] == "parsed"
    assert [s["name"] for s in result["symbols"]] == [
        "outer",
        "outer.inner",
        "Example",
        "Example.method",
    ]
    assert result["symbols"][0]["async"]
    assert {(c["expression"], c["caller"]) for c in result["calls"]} >= {
        ("decorate", "<module>"),
        ("default", "<module>"),
        ("base", "<module>"),
        ("x.method", "outer.inner"),
        ("inner", "outer"),
        ("<dynamic>", "Example.method"),
    }
    assert all(c["resolution"] == "unresolved" for c in result["calls"])


@pytest.mark.parametrize(
    "source,status",
    [
        (b"def broken(:", "parse_error"),
        (b"\xff", "parse_error"),
        (b"x" * (MAX_BYTES + 1), "size_limit"),
        (b"x=1\n" * 15000, "node_limit"),
        (b"# coding: latin1\nx='\xe9'\n", "parsed"),
    ],
)
def test_parser_gaps(source, status):
    assert parse(source)["status"] == status


def test_index_report_query_and_reuse(store, archive, manifest, monkeypatch):
    run_id = captured(store, archive, manifest)
    report = indexing.build_index(store, run_id)
    assert report["python_index_gate"] == "ready"
    assert report["parsed_python_files"] == 1
    assert report["finding_count"] is None
    assert report["security_verdict"] == "not_assessed"
    assert indexing.repository_report(store, "example") == report
    item = indexing.query_index(store, run_id)["items"][0]
    assert item["name"] == "greet"
    assert item["evidence"]["snapshot_id"] == report["snapshot_id"]
    assert item["evidence"]["end_line"] == 2
    assert indexing.query_index(store, run_id, offset=1)["items"] == []
    monkeypatch.setattr(indexing, "parse_isolated", lambda _: pytest.fail("reparsed"))
    assert indexing.build_index(store, run_id) == report
    assert run_status(store, run_id)["coverage_report_status"] == "available"
    with store.transaction() as session:
        assert session.scalar(select(func.count()).select_from(SourceIndex)) == 1


@pytest.mark.parametrize(
    "files",
    [
        {"app.py": "def broken(:"},
        {"app.py": "x = 1"},
        {"app.js": "f()"},
        {"ok.py": "def f(): pass", "bad.py": "def broken(:"},
    ],
)
def test_incomplete_or_empty_gate_blocked(store, archive, manifest, files):
    with zipfile.ZipFile(archive, "w") as out:
        for path, source in files.items():
            out.writestr(path, source)
    report = indexing.build_index(store, captured(store, archive, manifest))
    assert report["python_index_gate"] == "blocked"
    assert not report["security_analysis_performed"]


def test_process_death_checkpoint_resumes_without_partial_publication(store, archive, manifest):
    run_id = captured(store, archive, manifest)
    program = """
import os, sys
from pathlib import Path
from veriflow import indexing
from veriflow.persistence import Store, exclusive_worker
store = Store(Path(sys.argv[1]))
indexing.parse_isolated = lambda _: os._exit(42)
with exclusive_worker(store.root):
    indexing.build_index(store, sys.argv[2])
"""
    child = subprocess.run([sys.executable, "-c", program, str(store.root), run_id], timeout=20)
    assert child.returncode == 42
    with store.transaction() as session:
        assert session.scalar(select(func.count()).select_from(IndexedFile)) == 1
    with pytest.raises(VeriFlowError, match="No published"):
        indexing.coverage_report(store, run_id)
    report = indexing.build_index(store, run_id)
    assert report["python_index_gate"] == "ready"
    with store.transaction() as session:
        assert session.scalar(select(func.count()).select_from(IndexedFile)) == 2


def test_integrity_and_latest_report_do_not_fallback(store, archive, manifest):
    run_id = captured(store, archive, manifest)
    report = indexing.build_index(store, run_id)
    submit(store, manifest([row(archive)]), archive.parent, "new-run")
    with pytest.raises(VeriFlowError, match="no captured"):
        indexing.repository_report(store, "example")
    assert indexing.repository_report(store, "example", run_id) == report
    path = ArtifactStore(store.root).path(report["snapshot_id"]) / "tree/project/app.py"
    path.chmod(0o600)
    path.write_text("changed")
    with pytest.raises(VeriFlowError):
        indexing.build_index(store, run_id)
    # Read-only materialized historical report requires no source reads.
    assert indexing.coverage_report(store, run_id) == report


def test_source_is_not_executed(store, archive, manifest, tmp_path):
    marker = tmp_path / "executed"
    with zipfile.ZipFile(archive, "w") as out:
        out.writestr("app.py", f"open({str(marker)!r}, 'w').write('bad')\ndef f(): pass")
    indexing.build_index(store, captured(store, archive, manifest))
    assert not marker.exists()


def test_migrate_existing_intake_database(store, archive, manifest):
    from importlib.resources import files

    from alembic import command
    from alembic.config import Config

    # Seed intake data with the current application before recreating the old schema.
    run_id = captured(store, archive, manifest)
    config = Config()
    config.set_main_option("script_location", str(files("veriflow") / "migrations"))
    with store.engine.begin() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, "0001")
    store.initialize()
    assert indexing.build_index(store, run_id)["python_index_gate"] == "ready"


def test_subprocess_timeout_becomes_coverage_gap(monkeypatch):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("parser", 10)

    monkeypatch.setattr(indexing.subprocess, "run", timeout)
    assert indexing.parse_isolated(b"x = 1")["status"] == "timeout"


def test_joern_backend_and_neutral_comparison(store, archive, manifest, tmp_path, monkeypatch):
    run_id = captured(store, archive, manifest)
    home = tmp_path / "joern"
    (home / "lib").mkdir(parents=True)
    (home / "lib" / "io.joern.joern-cli-4.0.625.jar").touch()
    for executable in ("pysrc2cpg", "joern"):
        (home / executable).touch()

    def fake_stage(command, root, name, timeout):
        assert timeout == 30
        if name == "prepare":
            (root / "cpg.bin").write_bytes(b"fixture-cpg")
        else:
            (root / "inventory.json").write_text(
                json.dumps(
                    {
                        "schema_version": "1",
                        "engine_id": "joern",
                        "language": "python",
                        "represented_files": [str(root / "source/project/app.py")],
                        "symbols": [
                            {
                                "file": str(root / "source/project/app.py"),
                                "name": "project.app.greet",
                                "simple_name": "greet",
                                "line": 1,
                                "end_line": 2,
                                "kind": "function",
                                "async": False,
                            }
                        ],
                        "calls": [],
                    }
                )
            )

    monkeypatch.setattr(joern_indexing, "stage", fake_stage)
    joern = indexing.build_index(store, run_id, "joern", home, 30)
    assert joern["index_backend"] == "joern"
    assert joern["python_index_gate"] == "ready"
    assert (
        indexing.query_index(store, run_id, index_id=joern["index_id"])["items"][0]["simple_name"]
        == "greet"
    )
    comparison = indexing.compare_indexes(store, run_id, home, 30)
    assert comparison["snapshot_id"] == joern["snapshot_id"]
    assert comparison["comparison"]["exact_symbol_overlap"] == 1
    assert comparison["interpretation"].startswith("Neutral")


def test_index_backend_validation(store):
    with pytest.raises(VeriFlowError, match="syntax or joern"):
        indexing.build_index(store, "unused", "unknown")
