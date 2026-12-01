"""Read-only local preflight; presence checks are not runtime qualification."""

import shutil
import sqlite3
import sys
from importlib.resources import files
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from veriflow.joern import VERSION


def diagnose(store, joern_home=None):
    checks = []

    def add(name, status, detail, action=None):
        checks.append({"check": name, "status": status, "detail": detail, "action": action})

    python_ok = (3, 12) <= sys.version_info[:2] < (3, 15)
    add(
        "python",
        "pass" if python_ok else "fail",
        ".".join(map(str, sys.version_info[:3])),
        None if python_ok else "Use the project's supported Python version and locked environment",
    )
    config = Config()
    config.set_main_option("script_location", str(files("veriflow") / "migrations"))
    expected = ScriptDirectory.from_config(config).get_current_head()
    actual = None
    if not store.database.is_file():
        add(
            "database",
            "fail",
            "State database does not exist",
            "Run veriflow init with this --state-dir",
        )
    else:
        try:
            uri = store.database.as_uri() + "?mode=ro"
            with sqlite3.connect(uri, uri=True, timeout=1) as connection:
                versions = connection.execute("SELECT version_num FROM alembic_version").fetchall()
            actual = versions[0][0] if len(versions) == 1 else None
            add(
                "database",
                "pass" if actual == expected else "fail",
                f"Recorded schema {actual}; required schema {expected}",
                None
                if actual == expected
                else "Back up and quiesce writers, then run veriflow init",
            )
        except sqlite3.Error:
            add(
                "database",
                "fail",
                "Cannot read schema metadata",
                "Check state directory, access and database health; preserve existing data",
            )
    executable = shutil.which("java")
    add(
        "java",
        "pass" if executable else "fail",
        "Executable found on PATH; not invoked" if executable else "No Java executable on PATH",
        None if executable else "Install the pinned JDK and expose java on PATH",
    )
    if joern_home is None:
        add("joern", "not_checked", "No Joern home supplied", "Pass --joern-home")
    else:
        try:
            home = Path(joern_home).resolve(strict=True)
            present = (home / "lib" / f"io.joern.joern-cli-{VERSION}.jar").is_file()
        except (OSError, RuntimeError):
            home, present = None, False
        root = store.root.resolve()
        # The same refusal as the scanner: tooling may not come from scan artifacts.
        trusted = home is not None and not any(
            home.is_relative_to(root / part) for part in ("artifacts", "scans")
        )
        if home is None:
            add(
                "joern",
                "fail",
                "Joern home does not exist or cannot be read",
                "Check the --joern-home path and its access",
            )
        elif not present:
            add(
                "joern",
                "fail",
                "Pinned Joern jar is missing",
                f"Install Joern {VERSION} with its lib directory",
            )
        elif not trusted:
            add(
                "joern",
                "fail",
                "Joern home is inside the state artifacts or scans directory",
                "Use trusted Joern tooling outside scan artifacts",
            )
        else:
            add("joern", "pass", "Pinned Joern jar is present; tools not executed")
    existing = store.root
    while not existing.exists() and existing != existing.parent:
        existing = existing.parent
    try:
        free = shutil.disk_usage(existing).free
        add(
            "disk",
            "info",
            {"free_bytes": free, "capacity_sufficient": None},
            "Provision a quota and capacity for source, Joern graphs and logs; "
            "no universal threshold is asserted",
        )
    except OSError:
        add(
            "disk",
            "not_checked",
            "Free capacity unavailable",
            "Check the selected state filesystem",
        )
    return {
        "schema_version": "1",
        "status": "blocked"
        if any(c["status"] == "fail" for c in checks)
        else "incomplete"
        if joern_home is None
        else "preflight_passed",
        "required_database_schema": expected,
        "recorded_database_schema": actual,
        "checks": checks,
        "limitations": [
            "No Joern execution, model calls or network probes were performed.",
            "Filesystem permissions, language frontends and capacity require runtime verification.",
            "Passing preflight does not establish scan readiness or enterprise qualification.",
        ],
    }
