"""Small durable SQLite store for approvals, the order ledger, the kill switch and stages.

``synchronous=FULL`` is deliberate: an order intent must survive a power cut, because the
restart path relies on it to avoid sending the same order twice.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .file_lock import locked

_SCHEMA = """
CREATE TABLE IF NOT EXISTS approvals (
    proposal_id TEXT PRIMARY KEY,
    mode        TEXT NOT NULL,
    request     TEXT NOT NULL,
    status      TEXT NOT NULL,
    decision    TEXT,
    report      TEXT
);
CREATE TABLE IF NOT EXISTS orders (
    order_key   TEXT PRIMARY KEY,
    proposal_id TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('INTENT', 'ACCEPTED', 'REJECTED')),
    order_id    TEXT
);
CREATE TABLE IF NOT EXISTS kill_switch (
    id INTEGER PRIMARY KEY CHECK (id = 1), reason TEXT NOT NULL, tripped_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS stages (
    mode TEXT PRIMARY KEY, completed_tickets INTEGER NOT NULL DEFAULT 0,
    unlocked_by TEXT
);
"""


class StateStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._locks = path.parent / "locks"
        self._db = sqlite3.connect(path, isolation_level=None, timeout=5.0)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.executescript(_SCHEMA)
        path.chmod(0o600)

    def one(self, sql: str, *args: object) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self._db.execute(sql, args).fetchone()
        return row

    def all(self, sql: str, *args: object) -> list[sqlite3.Row]:
        return self._db.execute(sql, args).fetchall()

    def run(self, sql: str, *args: object) -> int:
        """Execute one autocommitted statement and return the affected row count."""
        return self._db.execute(sql, args).rowcount

    @contextmanager
    def exclusive(self, name: str) -> Iterator[None]:
        """Cross-process lock. The OS releases it if the holder dies. Raises if it is taken."""
        self._locks.mkdir(exist_ok=True)
        with (
            (self._locks / f"{name}.lock").open("w") as handle,
            locked(handle.fileno(), blocking=False),
        ):
            yield

    def close(self) -> None:
        self._db.close()
