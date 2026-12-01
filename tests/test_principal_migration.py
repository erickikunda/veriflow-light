"""Migration 0016 renames API caller storage and keeps existing rows and their links."""

import sqlite3
from importlib.resources import files

from alembic import command
from alembic.config import Config

from veriflow.persistence import Store


def migrate(store, target, direction):
    config = Config()
    config.set_main_option("script_location", str(files("veriflow") / "migrations"))
    with store.engine.begin() as connection:
        config.attributes["connection"] = connection
        getattr(command, direction)(config, target)


def columns(connection, table):
    return [row[1] for row in connection.execute(f"PRAGMA table_info({table})")]


def test_rename_keeps_rows_foreign_key_and_unique_constraint(tmp_path):
    store = Store(tmp_path / "state")
    store.initialize()
    migrate(store, "0015", "downgrade")
    with sqlite3.connect(store.database) as connection:
        connection.execute(
            "INSERT INTO api_tokens VALUES ('p1', ?, 'ci', '[]', 0, 60, 0, 'now')", ("a" * 64,)
        )
        connection.execute(
            "INSERT INTO pr_scan_requests (id, token_id, idempotency_key, body_sha256, dedup_key,"
            " repository, number, pr_url, request, state, attempts, cancel_requested, created_at)"
            " VALUES ('r1', 'p1', 'k', 'b', 'd', 'h/o/r', 1, 'u', '{}', 'queued', 0, 0, 'now')"
        )
    migrate(store, "head", "upgrade")
    with sqlite3.connect(store.database) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
        assert "api_principals" in tables and "api_tokens" not in tables
        assert "lookup_sha256" in columns(connection, "api_principals")
        assert "token_sha256" not in columns(connection, "api_principals")
        assert "principal_id" in columns(connection, "pr_scan_requests")
        assert "token_id" not in columns(connection, "pr_scan_requests")
        assert connection.execute("SELECT principal_id FROM pr_scan_requests").fetchone() == ("p1",)
        foreign = connection.execute("PRAGMA foreign_key_list(pr_scan_requests)").fetchall()
        assert [(row[2], row[3], row[4]) for row in foreign] == [
            ("api_principals", "principal_id", "id")
        ]
        schema = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'pr_scan_requests'"
        ).fetchone()[0]
        assert "UNIQUE (principal_id, idempotency_key)" in schema
        assert "token" not in schema
    store.close()


def test_downgrade_restores_the_old_names(tmp_path):
    store = Store(tmp_path / "state")
    store.initialize()
    migrate(store, "0015", "downgrade")
    with sqlite3.connect(store.database) as connection:
        assert "token_sha256" in columns(connection, "api_tokens")
        assert "token_id" in columns(connection, "pr_scan_requests")
    store.close()
