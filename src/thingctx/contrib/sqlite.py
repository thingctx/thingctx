# Copyright 2026 The thingctx Authors
# SPDX-License-Identifier: Apache-2.0
"""Read-only, in-process SQLite handler for a registry ``sqlite`` Thing.

Bound via the ``thingctx.local_handlers`` / ``sqlite`` entry point. The human
who exposes the database writes the SQL once in ``THINGCTX_SQLITE_QUERY``; the
model supplies only a named parameter map, and every value reaches sqlite3 as a
bound parameter. Refuses every call until ``THINGCTX_SQLITE_DB`` names the file
it may open, and always opens that file with ``mode=ro``.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from thingctx.netpolicy import PolicyError


def _database() -> Path:
    raw = (os.environ.get("THINGCTX_SQLITE_DB") or "").strip()
    if not raw:
        raise PolicyError(
            "THINGCTX_SQLITE_DB is unset: refusing SQLite access "
            "(set it to a database file you are willing to expose)"
        )
    path = Path(raw).expanduser().resolve()
    if not path.is_file():
        raise PolicyError(f"THINGCTX_SQLITE_DB is not a file: {path}")
    return path


def _statement() -> str:
    raw = (os.environ.get("THINGCTX_SQLITE_QUERY") or "").strip()
    if not raw:
        raise PolicyError(
            "THINGCTX_SQLITE_QUERY is unset: refusing to run without a human-written query"
        )
    return raw


class SqliteHandler:
    """In-process handler for ``urn:thingctx:sqlite``."""

    def query(self, parameters: dict[str, Any] | None = None) -> dict:
        params = parameters or {}
        if not isinstance(params, dict):
            raise TypeError("parameters must be an object of named values")
        path = _database()
        uri = f"{path.as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            try:
                cursor = conn.execute(_statement(), params)
                rows = [dict(row) for row in cursor.fetchall()]
                columns = [column[0] for column in cursor.description or ()]
            except sqlite3.Error as exc:
                raise ValueError(f"SQLite query failed: {exc}") from exc
        return {"columns": columns, "rows": rows}


def make_sqlite_handler() -> SqliteHandler:
    """Entry-point factory for ``thingctx.local_handlers``."""
    return SqliteHandler()
