import json
import zipfile
from uuid import uuid4

import pytest
from conftest import row

from veriflow.artifacts import ArtifactStore
from veriflow.domain import VeriFlowError
from veriflow.indexing import build_index, coverage_report, verified_source
from veriflow.intake import process, submit
from veriflow.persistence import SourceIndex
from veriflow.sarif import MAX_SARIF_BYTES, normalize


@pytest.fixture
def captured_source(store, archive, manifest):
    def capture(files):
        with zipfile.ZipFile(archive, "w") as out:
            for name, text in files.items():
                out.writestr(name, text)
        batch = submit(store, manifest([row(archive)]), archive.parent, str(uuid4()))
        run_id = process(store, ArtifactStore(store.root), batch)["items"][0]["run_id"]
        build_index(store, run_id)
        return run_id

    return capture


def test_historical_index_selection(store, captured_source):
    run = captured_source({"app.py": "def f(): pass"})
    report = coverage_report(store, run)
    with store.transaction() as session:
        session.get(SourceIndex, report["index_id"]).version = "old-parser"
    assert coverage_report(store, run, report["index_id"]) == report
    with pytest.raises(VeriFlowError):
        coverage_report(store, run)


def sarif(uri="app.py", success=True):
    return {
        "version": "2.1.0",
        "runs": [
            {
                "tool": {"driver": {"name": "CodeQL"}},
                "invocations": [{"executionSuccessful": success}],
                "results": [
                    {
                        "ruleId": "py/code-injection",
                        "message": {"text": "untrusted input"},
                        "locations": [
                            {
                                "physicalLocation": {
                                    "artifactLocation": {"uri": uri},
                                    "region": {"startLine": 1},
                                }
                            }
                        ],
                    }
                ],
            }
        ],
    }


@pytest.mark.parametrize(
    "uri,mapped",
    [
        ("app.py", True),
        ("%61pp.py", True),
        ("../app.py", False),
        ("https://evil/app.py", False),
        ("file:///tmp/app.py", False),
        ("app.py?x", False),
    ],
)
def test_sarif_location_binding(store, captured_source, uri, mapped):
    run = captured_source({"app.py": "def f(): pass"})
    _, manifest, tree = verified_source(store, run)
    candidates, summary = normalize(json.dumps(sarif(uri)).encode(), manifest, tree)
    assert (candidates[0]["evidence"] is not None) == mapped
    assert candidates[0]["adjudication"] == "unreviewed"
    assert summary["execution_complete"]


def test_sarif_dedupe_diagnostics_and_limits(store, captured_source):
    run = captured_source({"app.py": "def f(): pass"})
    _, manifest, tree = verified_source(store, run)
    doc = sarif(success=False)
    doc["runs"][0]["results"] *= 2
    doc["runs"][0]["invocations"][0]["toolExecutionNotifications"] = [{"level": "error"}]
    candidates, summary = normalize(json.dumps(doc).encode(), manifest, tree)
    assert len(candidates) == 1 and summary["raw_result_count"] == 2
    assert summary["diagnostic_errors"] == 1 and not summary["execution_complete"]
    for raw in [b"{}", b"[]", b"not json", b" " * (MAX_SARIF_BYTES + 1)]:
        with pytest.raises(VeriFlowError):
            normalize(raw, manifest, tree)


def test_sarif_negative_index_and_missing_execution_status(store, captured_source):
    run = captured_source({"app.py": "def f(): pass"})
    _, manifest, tree = verified_source(store, run)
    document = sarif()
    document["runs"][0].pop("invocations")
    _, summary = normalize(json.dumps(document).encode(), manifest, tree)
    assert summary["execution_complete"] is False
    result = document["runs"][0]["results"][0]
    result.pop("ruleId")
    result["ruleIndex"] = -1
    document["runs"][0]["tool"]["driver"]["rules"] = [{"id": "a"}]
    with pytest.raises(VeriFlowError):
        normalize(json.dumps(document).encode(), manifest, tree)
