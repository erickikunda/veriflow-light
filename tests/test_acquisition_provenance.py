import csv
import hashlib
import io
import json

import pytest
from test_github_pr import FakeGitHub, acquire, routes

from veriflow.artifacts import ArtifactStore
from veriflow.intake import process, submit
from veriflow.reports import get_report, publish_report, render_report


def run(output):
    return acquire(output.parent, FakeGitHub(routes()), name=output.name)


def rewrite_csv(path, updates):
    with path.open() as source:
        rows = list(csv.DictReader(source))
    rows[0].update(updates)
    with path.open("w", newline="") as target:
        writer = csv.DictWriter(target, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def test_receipt_survives_source_sidecar_removal(tmp_path, store):
    output = tmp_path / "acquired"
    receipt = run(output)
    imported = submit(store, output / "input.csv", output, "receipt")
    (output / "acquisition.json").unlink()
    assert submit(store, output / "input.csv", output, "receipt") == imported
    result = process(store, ArtifactStore(store.root), imported)
    assert result["items"][0]["state"] == "snapshotted"
    report = publish_report(store, receipt["repo_id"], result["items"][0]["run_id"])
    provenance = report["acquisition_provenance"]
    assert provenance["resolved_commit"] == receipt["head_sha"]
    assert provenance["state"] == "snapshot_bound"
    assert get_report(store, receipt["repo_id"], report_id=report["report_id"]) == report
    assert receipt["head_sha"] in render_report(report, "html")
    assert receipt["head_sha"] in render_report(report, "scan-csv")


@pytest.mark.parametrize("change", ["digest", "repo", "archive", "inventory"])
def test_receipt_mismatch_is_not_bound(tmp_path, store, change):
    output = tmp_path / "acquired"
    receipt = run(output)
    path = output / "acquisition.json"
    receipt = json.loads(path.read_text())
    if change == "repo":
        receipt["repo_id"] = "other"
    if change == "archive":
        receipt["archive_sha256"] = "a" * 64
    if change == "inventory":
        receipt["inventory_sha256"] = "b" * 64
    path.write_text(json.dumps(receipt) + "\n")
    if change != "digest":
        rewrite_csv(
            output / "input.csv",
            {"acquisition_sha256": hashlib.sha256(path.read_bytes()).hexdigest()},
        )
    imported = submit(store, output / "input.csv", output, "receipt")
    result = process(store, ArtifactStore(store.root), imported)
    item = result["items"][0]
    assert item["state"] == ("failed" if change == "inventory" else "rejected")
    if item["run_id"]:
        report = publish_report(store, receipt["repo_id"], item["run_id"])
        assert report["acquisition_provenance"]["state"] == "admitted"
        assert report["snapshot_id"] is None


def test_generic_git_receipt_is_refused(tmp_path, store):
    output = tmp_path / "acquired"
    run(output)
    path = output / "acquisition.json"
    receipt = json.loads(path.read_text())
    receipt.pop("kind")  # Generic Git receipts had no kind; this repository has no Git route.
    path.write_text(json.dumps(receipt) + "\n")
    rewrite_csv(
        output / "input.csv",
        {"acquisition_sha256": hashlib.sha256(path.read_bytes()).hexdigest()},
    )
    imported = submit(store, output / "input.csv", output, "receipt")
    result = process(store, ArtifactStore(store.root), imported)
    assert result["items"][0]["state"] == "rejected"


def test_gcs_receipt_is_refused(tmp_path, store):
    output = tmp_path / "acquired"
    run(output)
    path = output / "acquisition.json"
    receipt = json.loads(path.read_text())
    receipt["kind"] = "gcs"  # GCS acquisition is not part of this repository.
    path.write_text(json.dumps(receipt) + "\n")
    rewrite_csv(
        output / "input.csv",
        {"acquisition_sha256": hashlib.sha256(path.read_bytes()).hexdigest()},
    )
    imported = submit(store, output / "input.csv", output, "receipt")
    result = process(store, ArtifactStore(store.root), imported)
    assert result["items"][0]["state"] == "rejected"


def test_pr_fields_reach_the_csv_exports(tmp_path, store):
    output = tmp_path / "acquired"
    receipt = run(output)
    imported = submit(store, output / "input.csv", output, "receipt")
    result = process(store, ArtifactStore(store.root), imported)
    report = publish_report(store, receipt["repo_id"], result["items"][0]["run_id"])
    row = next(csv.DictReader(io.StringIO(render_report(report, "scan-csv"))))
    assert row["pr_url"] == receipt["url"] and row["pr_number"] == str(receipt["number"])
    assert row["head_commit"] == receipt["head_sha"]
    assert row["base_commit"] == receipt["base_sha"]
    assert row["pr_repository"] == receipt["repository"]
    assert row["acquisition_binding_state"] == "snapshot_bound"
