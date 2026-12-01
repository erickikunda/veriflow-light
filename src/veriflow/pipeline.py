"""Internal Joern scan and evidence publication helpers."""

from veriflow.domain import VeriFlowError
from veriflow.reports import publish_report


def _deterministic_scan_run(
    store,
    run_id,
    extraction_timeout=300,
    query_timeout=600,
    *,
    skip_existing=False,
    language="python",
    engine="joern",
    joern_home=None,
    joern_repair_dir=None,
    rust_home=None,
    joern_profile=None,
    advisory=None,
):
    if engine != "joern":
        raise VeriFlowError("Only the Joern scan engine is supported")
    from veriflow import joern_pipeline

    joern_pipeline.validate_options(language, joern_home)
    if not 1 <= extraction_timeout <= 3600 or not 1 <= query_timeout <= 3600:
        raise VeriFlowError("Stage timeouts must be between 1 and 3600 seconds")
    return joern_pipeline.scan_run(
        store,
        run_id,
        language,
        joern_home,
        joern_repair_dir,
        rust_home,
        extraction_timeout,
        query_timeout,
        skip_existing,
        joern_profile,
        advisory=advisory,
    )


def scan_run(store, run_id, *args, llm_discovery=None, **kwargs):
    """Run deterministic discovery first, then optional additive LLM exploration."""
    result = _deterministic_scan_run(store, run_id, *args, **kwargs)
    if llm_discovery is None:
        return result
    if "items" in result:
        return _selected_discovery(store, run_id, result, llm_discovery)
    attempt_id = result.get("attempt_id")
    if not attempt_id:
        return {
            **result,
            "llm_discovery": {
                "state": "skipped_deterministic_incomplete",
                "provider_invocations": 0,
                "live_model_calls": 0,
            },
            "hybrid_status": "partial",
        }
    from veriflow.llm_discovery import run_hybrid_discovery

    try:
        discovery = run_hybrid_discovery(store, attempt_id, llm_discovery)
    except VeriFlowError as exc:
        return {
            **result,
            "llm_discovery": {
                "state": "failed",
                "reason": str(exc),
                "provider_invocations": 0,
                "live_model_calls": 0,
            },
            "hybrid_status": "partial",
        }
    refreshed = publish_report(store, result["repo_id"], run_id, attempt_id)
    return {
        **result,
        "model_calls": result.get("model_calls", 0) + discovery["provider_invocations"],
        "live_model_calls": result.get("live_model_calls", 0) + discovery["live_model_calls"],
        "report_id": refreshed["report_id"],
        "candidate_count": refreshed["candidate_count"],
        "llm_discovery": discovery,
        "hybrid_status": "completed" if discovery["state"] == "completed" else "partial",
    }


def discovery_anchor(items, language):
    """First usable attempt of one language; LLM candidates attach to it, not to every profile."""
    return next(
        (
            item
            for item in items
            if item.get("language") == language
            and item.get("attempt_id")
            and item.get("analysis_status") in {"partial", "completed"}
        ),
        None,
    )


def _selected_discovery(store, run_id, result, options):
    """Run one additive LLM pass per detected language after automatic profile selection."""
    from dataclasses import replace

    from veriflow.llm_discovery import DISCOVERY_SUFFIXES, run_hybrid_discovery

    items = [dict(item) for item in result["items"]]
    passes = []
    # Only languages this selection scanned; detected but unrequested ones are not gaps here.
    for language in dict.fromkeys(item["language"] for item in items):
        entry = {"language": language, "provider_invocations": 0, "live_model_calls": 0}
        anchor = discovery_anchor(items, language)
        if language not in DISCOVERY_SUFFIXES:
            passes.append({**entry, "state": "unsupported_language"})
            continue
        if anchor is None:
            passes.append({**entry, "state": "skipped_deterministic_incomplete"})
            continue
        entry.update(attempt_id=anchor["attempt_id"], discovery_profile=anchor["discovery_profile"])
        try:
            discovery = run_hybrid_discovery(
                store,
                anchor["attempt_id"],
                replace(options, request_key=f"{options.request_key}:{language}"),
            )
        except VeriFlowError as exc:
            passes.append({**entry, "state": "failed", "reason": str(exc)})
            continue
        refreshed = publish_report(store, result["repo_id"], run_id, anchor["attempt_id"])
        anchor.update(
            report_id=refreshed["report_id"], candidate_count=refreshed["candidate_count"]
        )
        passes.append({**entry, **discovery})
    invocations = sum(item["provider_invocations"] for item in passes)
    return {
        **result,
        "items": items,
        "report_ids": [item["report_id"] for item in items if item.get("report_id")],
        "model_calls": result.get("model_calls", 0) + invocations,
        "live_model_calls": result.get("live_model_calls", 0)
        + sum(item["live_model_calls"] for item in passes),
        "llm_discovery": {"passes": passes, "provider_invocations": invocations},
        "hybrid_status": (
            "completed" if passes and all(p["state"] == "completed" for p in passes) else "partial"
        ),
    }
