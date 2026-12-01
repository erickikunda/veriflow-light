import json

from veriflow.pipeline_timing import by_stage, from_log, merge, stage_of


def event(step, seconds=None, repo="a", status="completed"):
    record = {"ts": "t", "repo_id": repo, "step": step, "status": status}
    if seconds is not None:
        record["duration_seconds"] = seconds
    return json.dumps(record)


def test_stage_is_the_first_word_of_the_step():
    assert stage_of("scan java/default") == "scan"
    assert stage_of("llm-discovery python") == "llm-discovery"
    assert stage_of("") == stage_of(None) == "unknown"


def test_by_stage_totals_and_orders_slowest_first():
    steps = [
        {"step": "scan java/default", "duration_seconds": 10.0},
        {"step": "scan java/java-path-v1", "duration_seconds": 5.5},
        {"step": "triage java/default", "duration_seconds": 40.25},
        {"step": "export java-default"},
    ]
    totals = by_stage(steps)
    assert list(totals) == ["triage", "scan"]
    assert totals["scan"] == {"steps": 2, "seconds": 15.5}


def test_merge_adds_repositories():
    merged = merge(
        [{"scan": {"steps": 1, "seconds": 2.0}}, {"scan": {"steps": 2, "seconds": 3.0}}, None]
    )
    assert merged == {"scan": {"steps": 3, "seconds": 5.0}}


def test_log_ignores_started_events_and_counts_truncated_lines():
    lines = [
        event("scan java/default", status="started"),
        event("scan java/default", 7.0),
        event("triage java/default", 3.0, repo="b"),
        event("scan java/default", status="retrying"),
        "",
        '{"ts": "t", "step": "triage',
    ]
    result = from_log(lines)
    assert result["malformed_lines"] == 1
    assert result["repositories"] == {
        "a": {"scan": {"steps": 1, "seconds": 7.0}},
        "b": {"triage": {"steps": 1, "seconds": 3.0}},
    }
    assert list(result["total"]) == ["scan", "triage"]
    assert "coverage" in result["interpretation"]


def test_run_level_steps_are_kept_apart_but_counted_in_the_total():
    lines = [event("initialize", 4.0, repo=None), event("scan java/default", 1.0)]
    result = from_log(lines)
    assert result["run_steps"] == {"initialize": {"steps": 1, "seconds": 4.0}}
    assert list(result["repositories"]) == ["a"]
    assert result["total"]["initialize"] == {"steps": 1, "seconds": 4.0}
