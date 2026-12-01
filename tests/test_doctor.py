import json
import sqlite3
from pathlib import Path

from typer.testing import CliRunner

from veriflow.cli import app
from veriflow.doctor import diagnose
from veriflow.persistence import Store


def test_missing_state_not_created(tmp_path, monkeypatch):
    monkeypatch.setattr("veriflow.doctor.shutil.which", lambda name: None)
    root = tmp_path / "missing"
    store = Store(root)
    result = diagnose(store)
    store.close()
    assert result["status"] == "blocked" and not root.exists()
    assert {c["check"] for c in result["checks"] if c["status"] == "fail"} == {"database", "java"}


def test_schema_and_query_checks(store, tmp_path, monkeypatch):
    monkeypatch.setattr("veriflow.doctor.shutil.which", lambda name: "/approved/java")
    query = tmp_path / "joern"
    (query / "lib").mkdir(parents=True)
    from veriflow.joern import VERSION

    (query / "lib" / f"io.joern.joern-cli-{VERSION}.jar").touch()
    assert diagnose(store, query)["status"] == "preflight_passed"
    assert diagnose(store)["status"] == "incomplete"
    with sqlite3.connect(store.database) as connection:
        connection.execute("UPDATE alembic_version SET version_num='0006'")
    result = diagnose(store, query)
    assert result["status"] == "blocked" and result["recorded_database_schema"] == "0006"
    with sqlite3.connect(store.database) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0006"


def test_bad_database_and_source_query_rejected(store, tmp_path, monkeypatch):
    monkeypatch.setattr("veriflow.doctor.shutil.which", lambda name: "/approved/java")
    source = store.root / "artifacts" / "source.ql"
    source.parent.mkdir()
    source.write_text("// untrusted source")
    assert diagnose(store, source)["status"] == "blocked"
    bad_root = tmp_path / "bad"
    bad_root.mkdir()
    (bad_root / "veriflow.db").write_bytes(b"not a sqlite database")
    bad = Store(bad_root)
    assert diagnose(bad)["status"] == "blocked"
    bad.close()


def test_cli_blocked_exit_and_no_credentials_in_output(store, monkeypatch):
    monkeypatch.setattr("veriflow.doctor.shutil.which", lambda name: None)
    monkeypatch.setenv("VERIFLOW_OPENAI_API_KEY", "synthetic-secret-never-print")
    result = CliRunner().invoke(app, ["--state-dir", str(store.root), "doctor"])
    assert result.exit_code == 1
    assert json.loads(result.output)["status"] == "blocked"
    assert "synthetic-secret-never-print" not in result.output


def joern_install(root):
    from veriflow.joern import VERSION

    (root / "lib").mkdir(parents=True)
    (root / "lib" / f"io.joern.joern-cli-{VERSION}.jar").touch()
    return root


def joern_check(result):
    return next(c for c in result["checks"] if c["check"] == "joern")


def test_joern_home_follows_the_scanner_rule(store, monkeypatch):
    monkeypatch.setattr("veriflow.doctor.shutil.which", lambda name: "/approved/java")
    tools = joern_install(store.root / "tools" / "joern-cli")
    assert diagnose(store, tools)["status"] == "preflight_passed"
    for part in ("artifacts", "scans"):
        inside = joern_install(store.root / part / "joern-cli")
        check = joern_check(diagnose(store, inside))
        assert check["status"] == "fail" and part in check["detail"]


def test_missing_or_unreadable_joern_home_is_a_failed_check(store, tmp_path, monkeypatch):
    monkeypatch.setattr("veriflow.doctor.shutil.which", lambda name: "/approved/java")
    missing = joern_check(diagnose(store, tmp_path / "absent"))
    assert missing["status"] == "fail" and "does not exist" in missing["detail"]
    empty = tmp_path / "empty"
    empty.mkdir()
    assert joern_check(diagnose(store, empty))["detail"] == "Pinned Joern jar is missing"

    original = Path.resolve

    def refuse(self, *args, **kwargs):
        if self == empty:
            raise PermissionError("denied")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", refuse)
    result = CliRunner().invoke(
        app, ["--state-dir", str(store.root), "doctor", "--joern-home", str(empty)]
    )
    assert result.exit_code == 1
    output = json.loads(result.output)
    assert output["status"] == "blocked" and joern_check(output)["status"] == "fail"


def test_default_api_key_variable_is_veriflow():
    from veriflow.models import ModelConfig

    config = ModelConfig(provider="replay", model="fixture")
    assert config.api_key_env == "VERIFLOW_OPENAI_API_KEY"
