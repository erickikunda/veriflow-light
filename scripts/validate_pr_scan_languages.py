"""Native PR scans for all packaged languages using synthetic GitHub responses; no live model."""

import argparse
import json
from pathlib import Path

from validate_joern_pr_scan import REPLY, TOKEN, FixtureGitHub

from veriflow.models import ModelConfig, ReplayAdapter
from veriflow.persistence import Store
from veriflow.pr_scan import scan_pull_request
from veriflow.pr_scan_config import PrScanConfig
from veriflow.pr_scan_stages import PipelineOptions, safe_error

CASES = {
    "java": ("joern-java/vulnerable", "CWE-89"),
    "csharp": ("csharp-core/vulnerable", "CWE-89"),
    "python": ("joern-flask/vulnerable", "CWE-78"),
    "javascript": ("joern-express/javascript/vulnerable", "CWE-94"),
    "typescript": ("joern-express/typescript/vulnerable", "CWE-94"),
    "go": ("joern-go-http/vulnerable", "CWE-78"),
    "rust": ("joern-rust-env/vulnerable", "CWE-78"),
    "c": ("joern-argv/c/vulnerable", "CWE-78"),
    "cpp": ("joern-argv/cpp/vulnerable", "CWE-78"),
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--language", choices=CASES)
    args = parser.parse_args()
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=False)
    fixtures = Path(__file__).resolve().parents[1] / "tests/fixtures"
    results = []
    config = PrScanConfig.model_validate(
        {
            "schema_version": "1",
            "default_cwes": ["CWE-89"],
            "hosts": [
                {
                    "web_host": "github.com",
                    "token_env": "VERIFLOW_FIXTURE_PAT",
                    "classification": "synthetic",
                }
            ],
        }
    )
    (root / "reply.json").write_text(json.dumps(REPLY))
    options = PipelineOptions(
        config=ModelConfig(provider="replay", model="fixture"),
        adapter=ReplayAdapter(root / "reply.json"),
        joern_home=Path("/opt/joern-cli"),
        joern_repair_dir=Path("/opt/veriflow/csharp-repair"),
        rust_home=Path("/opt/rust"),
    )
    for language, (fixture, cwe) in CASES.items():
        if args.language and args.language != language:
            continue
        source = {
            p.relative_to(fixtures / fixture).as_posix(): p.read_bytes()
            for p in (fixtures / fixture).rglob("*")
            if p.is_file()
        }
        assert source, fixture
        files = [
            {
                "filename": name,
                "status": "added",
                "patch": f"@@ -0,0 +1,{len(data.decode().splitlines())} @@\n"
                + "\n".join("+" + line for line in data.decode().splitlines()),
            }
            for name, data in source.items()
        ]
        store = Store(root / language / "state")
        store.initialize()
        try:
            result = scan_pull_request(
                store,
                "https://github.com/octo/app/pull/7",
                config,
                options,
                root / language / "output",
                client=FixtureGitHub(files, source),
                environ=TOKEN,
                cwes=[cwe],
                cwe_mode="replace",
            )
            passed = (
                result["state"] == "completed"
                and bool(result["candidates"])
                and bool(result["reports"])
                and {p["language"] for p in result["profiles"]} == {language}
                and all(p["status"] == "scanned" for p in result["profiles"])
                and all(
                    (
                        root
                        / language
                        / "output"
                        / "reports"
                        / f"{language}-{p['discovery_profile']}"
                        / filename
                    ).is_file()
                    for p in result["profiles"]
                    for filename in (
                        "report.json",
                        "report.md",
                        "report.html",
                        "scan.csv",
                        "candidates.csv",
                        "results.sarif",
                    )
                )
            )
            row = {
                "language": language,
                "passed": passed,
                "state": result["state"],
                "candidates": len(result["candidates"]),
                "failure": result.get("failure"),
            }
        except Exception as exc:  # One language failing must not hide the others.
            row = {
                "language": language,
                "passed": False,
                "state": "error",
                "candidates": 0,
                "failure": safe_error(exc),
            }
        finally:
            store.close()
        results.append(row)
        (root / "case-results.json").write_text(json.dumps(results, indent=2))
    print(json.dumps(results, indent=2))
    if not all(r["passed"] for r in results):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
