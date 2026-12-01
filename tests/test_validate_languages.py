import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


@pytest.fixture
def script(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import validate_pr_scan_languages

    return validate_pr_scan_languages


def test_one_failing_language_does_not_stop_the_others(script, tmp_path, monkeypatch):
    seen = []

    def fake_scan(store, url, config, options, output, **kwargs):
        language = output.parent.name
        seen.append(language)
        if language == "csharp":
            raise RuntimeError("source text that must not be echoed")
        return {"state": "failed", "candidates": [], "reports": [], "profiles": []}

    monkeypatch.setattr(script, "scan_pull_request", fake_scan)
    monkeypatch.setattr(sys, "argv", ["validate", "--output", str(tmp_path / "out")])
    with pytest.raises(SystemExit):
        script.main()
    assert seen == list(script.CASES)
    rows = json.loads((tmp_path / "out" / "case-results.json").read_text())
    assert [r["language"] for r in rows] == list(script.CASES)
    failed = next(r for r in rows if r["language"] == "csharp")
    assert failed["state"] == "error" and not failed["passed"]
    assert failed["failure"] == "RuntimeError: local operation failed"
