"""Run the PR-scan fixture suites in a restricted Linux container and export reports."""

import argparse
import json
import subprocess
import time
import uuid
from pathlib import Path

# Suite -> (command run in the container, results file, exact case count).
SUITES = {
    "pr-scan-languages": (
        "/opt/veriflow-venv/bin/python /opt/veriflow/scripts/validate_pr_scan_languages.py "
        "--output /work/acceptance",
        "case-results.json",
        9,
    ),
    "joern": (
        "/opt/veriflow-venv/bin/python /opt/veriflow/joern_acceptance.py",
        "joern-results.json",  # Joern writes case-results directly to /reports.
        9,
    ),
    "joern-pr-scan": (
        "/opt/veriflow-venv/bin/python /opt/veriflow/scripts/validate_joern_pr_scan.py "
        "--joern-home /opt/joern-cli --output /work/acceptance",
        "case-results.json",
        5,
    ),
    "pr-scan-api": (
        "/opt/veriflow-venv/bin/python /opt/veriflow/scripts/validate_pr_scan_api.py "
        "--joern-home /opt/joern-cli --output /work/acceptance",
        "case-results.json",
        6,
    ),
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New local output directory")
    parser.add_argument("--image", default="veriflow:joern-pr-scan-linux-poc")
    parser.add_argument("--suite", choices=sorted(SUITES), default="joern-pr-scan")
    args = parser.parse_args()
    scan, results_file, expected = SUITES[args.suite]
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    name = "veriflow-smoke-" + uuid.uuid4().hex[:12]
    inspected = json.loads(subprocess.check_output(["docker", "image", "inspect", args.image]))[0]
    if inspected["Architecture"] != "arm64" or inspected["Os"] != "linux":
        raise RuntimeError("This acceptance recipe requires a Linux ARM64 image")
    image = inspected["Id"]  # Run the inspected immutable local image ID, not a moving tag.
    command = [
        "docker",
        "create",
        "--name",
        name,
        "--platform",
        "linux/arm64",
        "--user",
        "1000710000:0",
        "--read-only",
        "--network",
        "none",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges:true",
        "--cpus",
        "2",
        "--memory",
        "4g",
        "--pids-limit",
        "256",
        "--tmpfs",
        "/work:rw,exec,nosuid,nodev,size=1073741824,mode=0770,gid=0",
        "--tmpfs",
        "/tmp:rw,exec,nosuid,nodev,size=1073741824,mode=1777",
        "--mount",
        f"type=bind,src={output},dst=/reports",
        "--entrypoint",
        "/bin/bash",
        image,
        "-euc",
        "mkdir /reports/diagnostics\n"
        "export_artifacts() {\n"
        'find /work -name "*.log" '
        "-exec cp --parents {} /reports/diagnostics/ \\; || true\n"
        f"if [ -f /work/acceptance/{results_file} ]; then "
        f"cp /work/acceptance/{results_file} /reports/case-results.json; fi\n"
        "if [ -d /work/acceptance ]; then "
        "find /work/acceptance -maxdepth 1 -type f "
        "\\( -name '*.html' -o -name '*.csv' -o -name '*.md' -o -name '*.json' \\) "
        "-exec cp {} /reports/ \\;\nfi\n"
        "}\ntrap export_artifacts EXIT\n"
        "/opt/veriflow-venv/bin/python /opt/veriflow/runtime_probe.py > /reports/runtime.json\n"
        "/opt/veriflow-venv/bin/python -m pip inspect > /reports/python-packages.json\n"
        "rpm -qa | sort > /reports/os-packages.txt\n"
        "java -version > /reports/java-version.txt 2>&1\n"
        f"{scan} > /reports/cli.log 2>&1\n",
    ]
    subprocess.run(command, check=True, capture_output=True)
    started = time.monotonic()
    try:
        (output / "container-config.json").write_bytes(
            subprocess.check_output(["docker", "inspect", name])
        )
        try:
            result = subprocess.run(["docker", "start", "-a", name], timeout=3600)
        except subprocess.TimeoutExpired:
            subprocess.run(["docker", "kill", name], check=False, capture_output=True)
            raise
        finally:
            state = json.loads(subprocess.check_output(["docker", "inspect", name]))[0]["State"]
            (output / "container-state.json").write_text(json.dumps(state, indent=2))
        passed = result.returncode == 0 and (output / "case-results.json").exists()
        if passed:
            cases = json.loads((output / "case-results.json").read_text())
            passed = len(cases) == expected and all(case["passed"] for case in cases)
        summary = dict(
            passed=passed,
            image_id=image,
            architecture=inspected["Architecture"],
            elapsed_seconds=round(time.monotonic() - started, 3),
            ocp_qualified=False,
            scope="Local restricted Linux fixture validation",
            suite=args.suite,
        )
        (output / "validation.json").write_text(json.dumps(summary, indent=2))
        print(json.dumps(summary))
        if not passed:
            raise SystemExit("Container acceptance failed; inspect output diagnostics")
    finally:
        subprocess.run(["docker", "rm", "--force", name], check=False, capture_output=True)


if __name__ == "__main__":
    main()
