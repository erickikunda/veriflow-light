import pytest
from test_reports import scanned as scanned
from test_triage import evidence_fixture as evidence_fixture

from veriflow.domain import VeriFlowError
from veriflow.sarif_export import get_sarif


def test_parent_link_rejected(store, scanned, tmp_path):
    repo, _, attempt, _ = scanned
    directory = store.root / "scans" / attempt
    moved = tmp_path / "moved"
    directory.rename(moved)
    directory.symlink_to(moved, target_is_directory=True)
    with pytest.raises(VeriFlowError, match="links"):
        get_sarif(store, repo, attempt)
