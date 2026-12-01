"""Scan and triage stages driven the way pr_scan.scan_pull_request drives them."""

import csv
import json
import re
import threading
import time
import zipfile
from collections import Counter
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_triage import FakeAdapter, policy

from veriflow import joern, joern_pipeline, models
from veriflow import pr_scan_stages as stages
from veriflow.artifacts import ArtifactStore
from veriflow.domain import VeriFlowError
from veriflow.intake import process, submit
from veriflow.models import RateLimited
from veriflow.persistence import ScanAttempt, TriageCall
from veriflow.pr_scan import scan_planned
from veriflow.pr_scan_stages import PipelineOptions, ProviderBreaker, TriageStage
from veriflow.triage import set_budget, triage_report

FIXTURES = Path(__file__).parent / "fixtures"
FLOW = json.loads((FIXTURES / "joern-spring-evidence/native-flow.json").read_text())
DEFAULT = [("java", None)]
TWO_JAVA = [("java", None), ("java", "java-spring-file-path-v1")]


@pytest.fixture
def bench(tmp_path, store, monkeypatch):
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    home = tmp_path / "tools"
    (home / "lib").mkdir(parents=True)
    (home / "lib" / f"io.joern.joern-cli-{joern.VERSION}.jar").touch()
    flows, builds = {"doc": FLOW}, []

    def fake(command, root, name, timeout):
        if name == "prepare":
            # Like a real frontend, write the CPG named by --output.
            builds.append(command)
            Path(command[command.index("--output") + 1]).write_bytes(b"synthetic cpg")
        if name == "analyze":
            # Emit the rule of the query that runs, so every profile's output decodes.
            query = (root / "query.sc").read_text()
            rule = re.search(r'"rule_id" -> "([^"]+)"', query)
            doc = {**flows["doc"], **({"rule_id": rule.group(1)} if rule else {})}
            (root / "flows.json").write_text(json.dumps(doc))

    monkeypatch.setattr(joern, "stage", fake)

    def import_run(target=store, name="source.zip", files=None):
        path = inputs / name
        # Rewriting changes ZIP timestamps and so the snapshot; reuse an unchanged archive.
        if files is None and path.exists():
            return admit(target, path)
        with zipfile.ZipFile(path, "w") as out:
            for item in (FIXTURES / "joern-java/vulnerable").glob("*.java"):
                out.writestr(item.name, item.read_text())
            for key, text in (files or {}).items():
                out.writestr(key, text)
        return admit(target, path)

    def admit(target, path):
        manifest = inputs.parent / f"{uuid4()}.csv"
        with manifest.open("w", newline="") as out:
            writer = csv.DictWriter(
                out, fieldnames=["repo_id", "source_type", "source_uri", "owner", "classification"]
            )
            writer.writeheader()
            writer.writerow(
                {
                    "repo_id": "example",
                    "source_type": "pvc",
                    "source_uri": str(path),
                    "owner": "tests",
                    "classification": "synthetic",
                }
            )
        batch = submit(target, manifest, inputs, str(uuid4()))
        return process(target, ArtifactStore(target.root), batch)["items"][0]["run_id"]

    def options(adapter=None, **changes):
        return PipelineOptions(
            config=policy(), adapter=adapter or FakeAdapter(), joern_home=home, **changes
        )

    def scan(run_id, opts, plan=DEFAULT, target=store):
        log = stages.PipelineLog(tmp_path, lambda line: None)
        entries = []
        scan_planned(target, run_id, plan, opts, log, entries)
        return entries, log

    def triage(run_id, opts, entries, breaker=None, target=store, log=None):
        log = log or stages.PipelineLog(tmp_path, lambda line: None)
        if not opts.unmetered:
            set_budget(target, run_id, opts.budget_micro_usd, opts.max_requests)
        with TriageStage(target, run_id, opts, log, breaker or ProviderBreaker()) as stage:
            for entry in entries:
                if entry.get("attempt_id"):
                    stage.add(entry)
            return stage.result(), log

    def run(run_id, opts, plan=DEFAULT, breaker=None, target=store):
        entries, log = scan(run_id, opts, plan, target)
        totals, _ = triage(run_id, opts, entries, breaker, target, log)
        return entries, totals, log

    def many(count):
        """Flows to distinct sink lines of an 8-line file give count candidates."""
        paths = [
            FLOW["paths"][0][:-1] + [{**FLOW["paths"][0][-1], "line": line}]
            for line in range(8, 8 - count, -1)
        ]
        flows["doc"] = {**FLOW, "flow_count": len(paths), "paths": paths}

    return SimpleNamespace(
        flows=flows,
        builds=builds,
        import_run=import_run,
        options=options,
        scan=scan,
        triage=triage,
        run=run,
        many=many,
        log_path=tmp_path / "pipeline.log",
    )


def events(bench):
    return [json.loads(line) for line in bench.log_path.read_text().splitlines()]


def calls(store):
    with store.transaction() as session:
        return sorted((c.request_key, c.state) for c in session.query(TriageCall))


def ledger(store, run_id):
    return triage_report(store, run_id, 0, 1000)["calls"]


class GateAdapter(FakeAdapter):
    """Each call waits until `width` calls are in flight together, or fails after 10 s."""

    def __init__(self, width):
        super().__init__()
        self.barrier, self.lock, self.active, self.peak = threading.Barrier(width), Lock(), 0, 0

    def invoke(self, body):
        with self.lock:
            self.calls += 1
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            self.barrier.wait(timeout=10)
            return self.reply
        finally:
            with self.lock:
                self.active -= 1


class RateLimitedAdapter(FakeAdapter):
    def __init__(self, refusals):
        super().__init__()
        self.refusals = refusals

    def invoke(self, body):
        self.calls += 1
        if self.refusals:
            self.refusals -= 1
            raise RateLimited("Provider rate limit reached; the request was not processed")
        return self.reply


class LateSuccess(FakeAdapter):
    """Calls 1-2 fail at once; call 3 succeeds after the breaker has tripped."""

    def __init__(self):
        super().__init__()
        self.lock = Lock()

    def invoke(self, body):
        with self.lock:
            self.calls += 1
            number = self.calls
        if number <= 2:
            raise OSError("provider down")
        time.sleep(0.3)
        return self.reply


class SlowAdapter(FakeAdapter):
    def invoke(self, body):
        time.sleep(0.3)
        return self.reply


def test_scan_then_triage_then_resume_without_new_calls(store, bench):
    run_id = bench.import_run()
    adapter = FakeAdapter()
    entries, totals, _ = bench.run(run_id, bench.options(adapter))
    entry = entries[0]
    assert entry["status"] == "scanned" and entry["action"] == "scanned"
    assert entry["review_policy"] == "joern-spring-review-v1"
    count = entry["candidate_count"]
    assert count >= 1 and adapter.calls == count == totals["provider_calls"]
    assert entry["triage"]["status"] == "completed"
    timing = entry["triage"]["timing"]
    assert set(timing) == {"bundle_seconds", "triage_call_seconds", "provider_seconds"}
    again, totals, _ = bench.run(run_id, bench.options(adapter))
    assert again[0]["action"] == "reused" and again[0]["attempt_id"] == entry["attempt_id"]
    assert adapter.calls == count and totals["provider_calls"] == 0


def test_concurrent_triage_overlaps_provider_calls(store, bench):
    bench.many(3)
    run_id = bench.import_run()
    adapter = GateAdapter(3)
    entries, totals, _ = bench.run(run_id, bench.options(adapter, triage_concurrency=3))
    # A sequential run would break the barrier and store three unknown calls.
    assert adapter.peak == 3 and adapter.calls == 3
    assert totals["states"] == {"completed": 3} or "unknown" not in totals["states"]


def test_concurrency_does_not_change_results(tmp_path, bench):
    from veriflow.persistence import Store

    outcomes = []
    for width in (1, 4):
        bench.many(6)
        own = Store(tmp_path / f"state-{width}")
        own.initialize()
        try:
            run_id = bench.import_run(own)
            opts = bench.options(FakeAdapter(), triage_concurrency=width)
            _, totals, _ = bench.run(run_id, opts, target=own)
            rows = sorted((c["candidate_fingerprint"], c["state"]) for c in ledger(own, run_id))
        finally:
            own.close()
        outcomes.append((totals["states"], rows))
    assert outcomes[0] == outcomes[1] and len(outcomes[0][1]) == 6


def test_rate_limited_call_is_sent_again_with_backoff(store, bench, monkeypatch):
    waits = []
    monkeypatch.setattr(stages, "sleep", waits.append)
    run_id = bench.import_run()
    adapter = RateLimitedAdapter(2)
    _, totals, _ = bench.run(run_id, bench.options(adapter))
    assert adapter.calls == 3 and waits == [5, 10]
    assert "rate_limited" not in totals["states"]
    retries = [e for e in events(bench) if e.get("status") == "rate_limited_retry"]
    assert [(e["attempt"], e["wait_seconds"]) for e in retries] == [(1, 5), (2, 10)]


def test_persistent_429_never_trips_unknown_and_is_sent_again_next_run(store, bench, monkeypatch):
    monkeypatch.setattr(stages, "sleep", lambda seconds: None)
    monkeypatch.setattr(stages, "BREAKER_LIMIT", 1)
    run_id = bench.import_run()
    adapter = RateLimitedAdapter(100)
    breaker = ProviderBreaker()
    _, totals, _ = bench.run(run_id, bench.options(adapter), breaker=breaker)
    assert adapter.calls == models.RATE_LIMIT_RETRIES + 1
    assert totals["states"] == {"rate_limited": 1} and breaker.reason is None
    # Nothing was processed, so the next run sends it again without retry_unknown.
    later = FakeAdapter()
    _, totals, _ = bench.run(run_id, bench.options(later))
    assert later.calls == 1 and "rate_limited" not in totals["states"]
    keys = [key for key, _ in calls(store)]
    assert len(keys) == 2 and keys[0].endswith(":0") and keys[1].endswith(":1")


def test_lasting_429_stops_the_run(store, bench, monkeypatch):
    monkeypatch.setattr(stages, "sleep", lambda seconds: None)
    bench.many(8)
    run_id = bench.import_run()
    adapter = RateLimitedAdapter(10_000)
    breaker = ProviderBreaker()
    entries, totals, _ = bench.run(
        run_id, bench.options(adapter, triage_concurrency=2), breaker=breaker
    )
    assert breaker.reason == "provider_rate_limited" == totals["stopped"]
    tries = models.RATE_LIMIT_RETRIES + 1
    # The stop count of calls, plus the one that was in flight when the run stopped.
    assert adapter.calls <= (stages.RATE_LIMIT_STOP + 1) * tries
    assert entries[0]["triage"]["status"] == "stopped"
    assert entries[0]["triage"]["reason"] == "provider_rate_limited"


def test_breaker_stops_new_calls_while_some_are_in_flight(store, bench):
    bench.many(8)
    run_id = bench.import_run()
    adapter = FakeAdapter(error=OSError("provider down"))
    breaker = ProviderBreaker()
    entries, _, _ = bench.run(run_id, bench.options(adapter, triage_concurrency=3), breaker=breaker)
    assert breaker.reason == "provider_unavailable"
    # At most the breaker limit, plus the calls already started when it tripped.
    assert stages.BREAKER_LIMIT <= adapter.calls <= stages.BREAKER_LIMIT + 2
    assert entries[0]["triage"]["status"] == "stopped"


def test_tripped_breaker_skips_later_profiles_and_a_late_answer_does_not_reopen_it(
    store, bench, monkeypatch
):
    monkeypatch.setattr(stages, "BREAKER_LIMIT", 2)
    bench.many(8)
    run_id = bench.import_run()
    adapter = LateSuccess()
    breaker = ProviderBreaker()
    entries, totals, _ = bench.run(
        run_id, bench.options(adapter, triage_concurrency=3), TWO_JAVA, breaker
    )
    assert breaker.reason == "provider_unavailable" and adapter.calls == 3
    assert totals["stopped"] == "provider_unavailable"
    later = [e for e in entries if e.get("candidate_count")][1:]
    for entry in later:
        assert entry["triage"] == {"status": "not_started", "reason": "provider_unavailable"}


def test_rows_left_running_are_marked_unknown_before_triage(store, bench):
    run_id = bench.import_run()
    entries, _, _ = bench.run(run_id, bench.options())
    with store.transaction() as session:
        session.query(TriageCall).one().state = "running"
    adapter = FakeAdapter()
    bench.triage(run_id, bench.options(adapter, triage_concurrency=4), entries)
    assert calls(store)[0][1] == "unknown" and adapter.calls == 0


def test_failed_sweep_is_logged_and_triage_goes_on(store, bench, monkeypatch):
    def broken(store_, run_id):
        raise VeriFlowError("sweep failed")

    monkeypatch.setattr(stages, "mark_interrupted", broken)
    run_id = bench.import_run()
    entries, totals, log = bench.run(run_id, bench.options())
    sweep = [s for s in log.steps if s["step"] == "triage sweep"]
    assert sweep[0]["status"] == "failed"
    assert entries[0]["triage"]["status"] == "completed" and totals["provider_calls"] == 1


def test_unknown_is_retried_only_on_request(store, bench):
    run_id = bench.import_run()
    entries, totals, _ = bench.run(run_id, bench.options(FakeAdapter(error=OSError("down"))))
    assert totals["states"] == {"unknown": 1}
    adapter = FakeAdapter()
    bench.triage(run_id, bench.options(adapter), entries)
    assert adapter.calls == 0
    totals, _ = bench.triage(run_id, bench.options(adapter, retry_unknown=True), entries)
    assert adapter.calls == 1 and "unknown" not in totals["states"]
    # A new request generation; the unknown row stays as it was recorded.
    states = [state for _, state in calls(store)]
    assert len(states) == 2 and states[0] == "unknown" and states[1] != "unknown"


def test_interrupt_still_records_calls_in_flight(store, bench, monkeypatch):
    bench.many(3)
    run_id = bench.import_run()
    entries, _ = bench.scan(run_id, bench.options())
    original, seen = stages.request_key, []

    def interrupt_second(*args):
        seen.append(1)
        if len(seen) == 2:
            raise KeyboardInterrupt
        return original(*args)

    monkeypatch.setattr(stages, "request_key", interrupt_second)
    with pytest.raises(KeyboardInterrupt):
        bench.triage(run_id, bench.options(SlowAdapter(), triage_concurrency=2), entries)
    states = [state for _, state in calls(store)]
    assert len(states) == 1 and states != ["running"]


def test_metered_concurrency_defers_instead_of_stopping_early(tmp_path, bench, monkeypatch):
    from veriflow.persistence import Store

    original, deferred = stages.prepare_triage, []

    def spy(*args, **kwargs):
        result = original(*args, **kwargs)
        deferred.append(result is stages.DEFERRED)
        return result

    monkeypatch.setattr(stages, "prepare_triage", spy)

    def metered(width, budget):
        bench.many(3)
        own = Store(tmp_path / f"state-{width}-{budget}")
        own.initialize()
        try:
            run_id = bench.import_run(own)
            opts = bench.options(
                FakeAdapter(), unmetered=False, budget_micro_usd=budget, triage_concurrency=width
            )
            _, totals, _ = bench.run(run_id, opts, target=own)
            reserved = [c["reserved_micro_usd"] for c in ledger(own, run_id)]
        finally:
            own.close()
        return totals, reserved

    _, probe = metered(1, 10_000_000)
    # Room for one reservation and the real charges, never for three reservations at once.
    budget = max(probe) + 1_000
    sequential, _ = metered(1, budget)
    assert not any(deferred)
    concurrent, reserved = metered(3, budget)
    assert any(deferred)
    assert sequential["states"] == concurrent["states"]
    assert "budget_exhausted" not in concurrent["states"] and len(reserved) == 3


def test_budget_stop_resumes_when_run_unmetered(store, bench):
    run_id = bench.import_run()
    entries, _ = bench.scan(run_id, bench.options())
    halted, _ = bench.triage(
        run_id, bench.options(FakeAdapter(), unmetered=False, budget_micro_usd=0), entries
    )
    assert halted["states"] == {"budget_exhausted": 1}
    assert halted["stopped"] == "budget_exhausted"
    adapter = FakeAdapter()
    totals, _ = bench.triage(run_id, bench.options(adapter), entries)
    assert adapter.calls == 1 and "budget_exhausted" not in totals["states"]


def test_profiles_of_a_language_share_one_cpg_build(store, bench):
    run_id = bench.import_run()
    entries, _ = bench.scan(run_id, bench.options(), TWO_JAVA)
    assert len(entries) == 2 and len(bench.builds) == 1


def test_no_share_cpg_builds_once_per_profile(store, bench):
    run_id = bench.import_run()
    bench.scan(run_id, bench.options(share_cpg=False), TWO_JAVA)
    assert len(bench.builds) == 2


def test_shared_cpg_gives_the_same_gated_triage(tmp_path, bench):
    from veriflow.persistence import Store

    outcomes = []
    for share in (False, True):
        own = Store(tmp_path / f"state-{share}")
        own.initialize()
        try:
            run_id = bench.import_run(own)
            bench.run(run_id, bench.options(share_cpg=share), target=own)
            outcomes.append(
                sorted(
                    (
                        c["candidate_fingerprint"],
                        c["state"],
                        (c.get("review_preflight") or {}).get("status"),
                        (c.get("review_preflight") or {}).get("passed"),
                    )
                    for c in ledger(own, run_id)
                )
            )
        finally:
            own.close()
    assert outcomes[0] == outcomes[1] and outcomes[0]
    # The reviewed Spring gate passed its native audit against the shared copy too.
    assert outcomes[1][0][2:] == ("eligible_for_advisory", True)


def test_empty_profile_rescanned_only_with_flag(store, bench):
    bench.flows["doc"] = {**FLOW, "paths": [], "flow_count": 0}
    run_id = bench.import_run()
    entries, _ = bench.scan(run_id, bench.options())
    assert entries[0]["candidate_count"] == 0
    again, _ = bench.scan(run_id, bench.options())
    assert again[0]["action"] == "reused"
    bench.flows["doc"] = FLOW
    rescanned, log = bench.scan(run_id, bench.options(rescan_empty=True))
    assert rescanned[0]["action"] == "scanned" and rescanned[0]["candidate_count"] >= 1
    scan_step = next(s for s in log.steps if s["step"] == "scan java/default")
    assert scan_step["reason"] == "empty_rescan_requested"


def test_scan_crash_keeps_the_profile_row_without_source_text(store, bench, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("synthetic crash with /private/source/text")

    monkeypatch.setattr(joern_pipeline, "scan_run", boom)
    run_id = bench.import_run()
    entries, _ = bench.scan(run_id, bench.options(), TWO_JAVA)
    assert [e["status"] for e in entries] == ["scan_error", "scan_error"]
    assert "source/text" not in json.dumps(entries)


def test_triage_verifies_the_snapshot_per_profile_not_per_candidate(store, bench, monkeypatch):
    verifies, bundles = [], []
    original_verify, original_bundle = ArtifactStore.verify, stages.build_bundle

    def counting(self, snapshot_id):
        verifies.append(snapshot_id)
        return original_verify(self, snapshot_id)

    def bundle(*args, **kwargs):
        before = len(verifies)
        try:
            return original_bundle(*args, **kwargs)
        finally:
            bundles.append(len(verifies) - before)

    bench.many(3)
    run_id = bench.import_run()
    entries, _ = bench.scan(run_id, bench.options())
    monkeypatch.setattr(ArtifactStore, "verify", counting)
    monkeypatch.setattr(stages, "build_bundle", bundle)
    adapter = FakeAdapter()
    bench.triage(run_id, bench.options(adapter), entries)
    assert entries[0]["triage"]["status"] == "completed"
    # The first bundle makes the scope's full check; later bundles reuse it.
    assert bundles == [1, 0, 0]
    assert len(verifies) == 2 and adapter.calls == len(bundles)


def test_snapshot_change_during_triage_fails_that_profile(store, bench, monkeypatch):
    original = stages.build_bundle

    def bundle(store_, attempt_id, fingerprint, envelope):
        result = original(store_, attempt_id, fingerprint, envelope)
        with store_.transaction() as session:
            snapshot_id = session.get(ScanAttempt, attempt_id).report["snapshot_id"]
        tree = ArtifactStore(store_.root).path(snapshot_id) / "tree"
        target = next(path for path in sorted(tree.rglob("*")) if path.is_file())
        target.chmod(0o600)
        target.write_bytes(target.read_bytes() + b"\n")
        return result

    run_id = bench.import_run()
    entries, _ = bench.scan(run_id, bench.options())
    monkeypatch.setattr(stages, "build_bundle", bundle)
    bench.triage(run_id, bench.options(), entries)
    triage = entries[0]["triage"]
    assert triage["status"] == "failed" and "digest mismatch" in triage["error"]


def test_envelope_change_triages_again_without_key_conflict(store, bench):
    from veriflow.envelope import resolve

    run_id = bench.import_run()
    entries, _, _ = bench.run(run_id, bench.options(FakeAdapter()))
    adapter = FakeAdapter()
    envelope = resolve(None, {"max_locations": 4})
    totals, _ = bench.triage(run_id, bench.options(adapter, envelope=envelope), entries)
    assert adapter.calls == 1
    assert "operation_error" not in totals["states"]
    assert len({key for key, _ in calls(store)}) == 2


def test_triage_counts_states_across_profiles(store, bench):
    run_id = bench.import_run()
    entries, totals, _ = bench.run(run_id, bench.options(), TWO_JAVA)
    per_profile = Counter()
    for entry in entries:
        per_profile.update((entry.get("triage") or {}).get("states", {}))
    assert dict(per_profile) == totals["states"]
