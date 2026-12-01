from collections import Counter
from pathlib import Path

import pytest
from test_triage import FakeAdapter, policy

from veriflow import pipeline
from veriflow import pr_scan_stages as stages
from veriflow.domain import VeriFlowError
from veriflow.joern_claims import policy_for
from veriflow.llm_discovery import DiscoveryOptions
from veriflow.pr_scan_stages import PipelineOptions


def test_breaker_stays_tripped_and_counts_429_separately():
    breaker = stages.ProviderBreaker(limit=3, rate_limit=2)
    for state in ("unknown", "rate_limited", "unknown", "unknown"):
        breaker.record(state)
    # A 429 between unknowns neither resets nor adds to the unknown count.
    assert breaker.reason == "provider_unavailable"
    breaker.record("completed")
    assert breaker.tripped and breaker.reason == "provider_unavailable"
    limited = stages.ProviderBreaker(limit=3, rate_limit=2)
    for state in ("rate_limited", "completed", "rate_limited", "rate_limited"):
        limited.record(state)
    assert limited.reason == "provider_rate_limited"


def test_policy_for_maps_only_reviewed_profiles():
    assert policy_for("java", None) == "joern-spring-review-v1"
    assert policy_for("python", "python-flask-system-v1") == "joern-flask-review-v1"
    assert policy_for("python", "python-flask-sql-v1") is None
    assert policy_for("kotlin", None) is None


def test_selected_discovery_runs_per_language(monkeypatch):
    from veriflow import llm_discovery

    seen = []

    def fake(store, attempt_id, options):
        seen.append((attempt_id, options.request_key))
        return {"state": "completed", "provider_invocations": 1, "live_model_calls": 0}

    monkeypatch.setattr(llm_discovery, "run_hybrid_discovery", fake)
    monkeypatch.setattr(
        pipeline,
        "publish_report",
        lambda store, repo, run, attempt: {"report_id": f"r-{attempt}", "candidate_count": 3},
    )
    result = {
        "repo_id": "repo",
        "detected_languages": ["go", "java", "kotlin", "python"],
        "items": [
            {"language": "java", "attempt_id": "j0", "analysis_status": "failed"},
            {
                "language": "java",
                "attempt_id": "j1",
                "analysis_status": "partial",
                "discovery_profile": "java-spring-file-path-v1",
                "report_id": "old",
            },
            {"language": "go", "status": "scope_error", "report_id": None},
            {"language": "kotlin", "status": "unsupported_language", "report_id": None},
        ],
        "model_calls": 0,
    }
    options = DiscoveryOptions(policy(), None, "key")
    merged = pipeline._selected_discovery(None, "run", result, options)
    assert seen == [("j1", "key:java")]
    states = {p["language"]: p["state"] for p in merged["llm_discovery"]["passes"]}
    assert states == {
        "go": "skipped_deterministic_incomplete",
        "java": "completed",
        "kotlin": "unsupported_language",
    }
    assert merged["report_ids"] == ["r-j1"] and merged["model_calls"] == 1
    assert merged["hybrid_status"] == "partial"


def test_paged_collects_every_page():
    calls = list(range(2500))

    def fetch(offset):
        return {"total": len(calls), "calls": calls[offset : offset + 1000], "offset": offset}

    assert stages.paged(fetch, "calls")["calls"] == calls


def test_llm_candidates_use_exploratory_gate_and_ungated_can_be_skipped(monkeypatch):
    seen = []
    engines = {"det": "joern", "llm": "llm_discovery"}
    monkeypatch.setattr(stages, "fingerprints", lambda store, attempt: ["det", "llm"])
    monkeypatch.setattr(
        stages,
        "build_bundle",
        lambda store, attempt, fp, envelope: {"bundle_id": fp, "engine_id": engines[fp]},
    )
    monkeypatch.setattr(stages, "request_key", lambda *args: "k")

    def fake_triage(store, bundle_id, config, adapter, key, *, review_policy, **kwargs):
        seen.append((bundle_id, review_policy))
        return {"state": "completed"}

    monkeypatch.setattr(stages, "prepare_triage", fake_triage)
    log = stages.PipelineLog(Path("/nonexistent"), lambda line: None)
    log.path = None
    entry = {"attempt_id": "a", "review_policy": "joern-spring-review-v1"}
    opts = PipelineOptions(config=policy(), adapter=FakeAdapter(), joern_home=Path("."))
    states = Counter()
    adapter = stages.CountingAdapter(FakeAdapter())
    breaker = stages.ProviderBreaker()
    stages.triage_candidates(None, "run", entry, opts, adapter, log, "t", states, breaker)
    assert seen == [("det", "joern-spring-review-v1"), ("llm", None)]
    seen.clear()
    ungated = {**entry, "review_policy": None}
    skip = PipelineOptions(
        config=policy(), adapter=FakeAdapter(), joern_home=Path("."), ungated_triage=False
    )
    stages.triage_candidates(None, "run", ungated, skip, adapter, log, "t", states, breaker)
    assert seen == [("llm", None)] and states["skipped_ungated"] == 1


def test_with_retry_waits_out_lock_contention(monkeypatch):
    from sqlalchemy.exc import OperationalError

    monkeypatch.setattr(stages, "sleep", lambda seconds: None)
    log = stages.PipelineLog(Path("/nonexistent"), lambda line: None)
    log.path = None
    errors = [
        VeriFlowError(stages.WORKER_BUSY),
        OperationalError("BEGIN", {}, Exception("database is locked")),
    ]

    def flaky():
        if errors:
            raise errors.pop(0)
        return "done"

    assert stages.with_retry(log, "x", flaky) == "done"
    with pytest.raises(VeriFlowError, match="different"):
        stages.with_retry(log, "x", lambda: (_ for _ in ()).throw(VeriFlowError("different")))
