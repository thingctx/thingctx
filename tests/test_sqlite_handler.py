# Copyright 2026 The thingctx Authors
# SPDX-License-Identifier: Apache-2.0
"""The SQLite local handler: confinement, binding and read-only access."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from thingctx.contrib.sqlite import make_sqlite_handler
from thingctx.netpolicy import PolicyError


def _database(tmp_path: Path) -> Path:
    path = tmp_path / "notes.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE notes(value TEXT)")
        conn.executemany("INSERT INTO notes VALUES (?)", [("alpha",), ("beta",)])
    return path


def test_refuses_without_a_database(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("THINGCTX_SQLITE_DB", raising=False)

    with pytest.raises(PolicyError, match="THINGCTX_SQLITE_DB"):
        make_sqlite_handler().query({})


def test_refuses_without_a_query(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("THINGCTX_SQLITE_DB", str(_database(tmp_path)))
    monkeypatch.delenv("THINGCTX_SQLITE_QUERY", raising=False)

    with pytest.raises(PolicyError, match="THINGCTX_SQLITE_QUERY"):
        make_sqlite_handler().query({})


def test_returns_columns_and_rows(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("THINGCTX_SQLITE_DB", str(_database(tmp_path)))
    monkeypatch.setenv("THINGCTX_SQLITE_QUERY", "SELECT value FROM notes ORDER BY value")

    assert make_sqlite_handler().query() == {
        "columns": ["value"],
        "rows": [{"value": "alpha"}, {"value": "beta"}],
    }


def test_a_value_is_bound_and_cannot_change_the_sql(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    database = _database(tmp_path)
    monkeypatch.setenv("THINGCTX_SQLITE_DB", str(database))
    monkeypatch.setenv("THINGCTX_SQLITE_QUERY", "SELECT value FROM notes WHERE value = :value")

    malicious = "alpha'; DROP TABLE notes; --"
    assert make_sqlite_handler().query({"value": malicious})["rows"] == []

    with sqlite3.connect(database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0] == 2


def test_the_connection_is_read_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    database = _database(tmp_path)
    monkeypatch.setenv("THINGCTX_SQLITE_DB", str(database))
    monkeypatch.setenv("THINGCTX_SQLITE_QUERY", "DELETE FROM notes")

    with pytest.raises(ValueError, match="readonly"):
        make_sqlite_handler().query()
