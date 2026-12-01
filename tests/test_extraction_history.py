import pytest
from test_reports import scanned as scanned
from test_triage import evidence_fixture as evidence_fixture

from veriflow.domain import VeriFlowError
from veriflow.history import extraction_history


def test_scope_empty_and_invalid_page(store, scanned):
    repo, run, _, _ = scanned
    assert extraction_history(store, repo)["items"] == []
    with pytest.raises(VeriFlowError, match="Repository"):
        extraction_history(store, "other", run)
    with pytest.raises(VeriFlowError, match="Run"):
        extraction_history(store, repo, "other")
    with pytest.raises(VeriFlowError, match="pagination"):
        extraction_history(store, repo, limit=0)
