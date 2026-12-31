"""SQLite event log. Append-only, and the database itself refuses anything else."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import threading
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from .errors import LogNotWritten
from .events import ACTORS, ALL_TYPES, Event

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    seq          INTEGER PRIMARY KEY AUTOINCREMENT,
    id           TEXT NOT NULL UNIQUE,
    ts           TEXT NOT NULL,
    type         TEXT NOT NULL,
    actor        TEXT NOT NULL,
    session_id   TEXT,
    workspace_id TEXT,
    task_id      TEXT,
    data         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_session ON events (session_id, seq);
CREATE INDEX IF NOT EXISTS events_type ON events (type, seq);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
"""

Listener = Callable[[Event], None]

# With less than this left, a disk counts as full.
ROOM = 1 << 20


def disk_full(path: Path) -> bool:
    """Whether the disk that holds `path`, or would, has no room left."""
    while not path.exists() and path != path.parent:
        path = path.parent
    return shutil.disk_usage(path).free < ROOM


class EventStore:
    """A single-writer event log. Safe to call from any thread."""

    def __init__(self, path: Path | str) -> None:
        self._lock = threading.Lock()
        self._listeners: list[Listener] = []
        self._path = path
        # What kept the last event that could not be written from it. It may have been how
        # something ended: Core.settle_unwritten sees to that, and clears this.
        self.missed: str | None = None
        if str(path) != ":memory:" and not Path(path).exists():
            # Created owner-only; SQLite gives its journal files the same mode.
            os.close(os.open(path, os.O_RDWR | os.O_CREAT, 0o600))
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        if str(path) != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(_SCHEMA)
        self._db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    @property
    def trouble(self) -> str | None:
        """Why the log could not be written, for the person. None when nothing was missed."""
        if self.missed is None:
            return None
        return f"Elamness could not write its log: {self.missed} ({self._path})"

    def subscribe(self, listener: Listener) -> None:
        """Call `listener` with every event after it is committed."""
        self._listeners.append(listener)

    def append(
        self,
        type: str,
        *,
        actor: str = "system",
        session_id: str | None = None,
        workspace_id: str | None = None,
        task_id: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> Event:
        if type not in ALL_TYPES:
            raise ValueError(f"unknown event type: {type}")
        if actor not in ACTORS:
            raise ValueError(f"unknown actor: {actor}")
        event = Event(
            type=type,
            actor=actor,
            session_id=session_id,
            workspace_id=workspace_id,
            task_id=task_id,
            data=data or {},
        )
        payload = json.dumps(event.data, separators=(",", ":"), ensure_ascii=False)
        with self._lock:
            try:
                cursor = self._db.execute(
                    "INSERT INTO events"
                    " (id, ts, type, actor, session_id, workspace_id, task_id, data)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        event.id,
                        event.ts,
                        event.type,
                        event.actor,
                        event.session_id,
                        event.workspace_id,
                        event.task_id,
                        payload,
                    ),
                )
            except sqlite3.DatabaseError as exc:  # most often: "database or disk is full"
                self.missed = str(exc)
                raise LogNotWritten(self.trouble) from exc
            event.seq = int(cursor.lastrowid or 0)
        for listener in list(self._listeners):
            listener(event)
        return event

    def read(
        self,
        *,
        after: int = 0,
        limit: int = 1000,
        session_id: str | None = None,
        types: Iterable[str] | None = None,
    ) -> list[Event]:
        clauses = ["seq > ?"]
        params: list[Any] = [after]
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        if types is not None:
            wanted = list(types)
            clauses.append(f"type IN ({','.join('?' for _ in wanted)})")
            params.extend(wanted)
        params.append(max(1, min(int(limit), 10_000)))
        query = (
            "SELECT seq, id, ts, type, actor, session_id, workspace_id, task_id, data"
            f" FROM events WHERE {' AND '.join(clauses)} ORDER BY seq LIMIT ?"
        )
        with self._lock:
            rows = self._db.execute(query, params).fetchall()
        return [_row_to_event(row) for row in rows]

    def read_all(self) -> Iterable[Event]:
        """Yield every event in order, in pages, for rebuilding state at startup."""
        after = 0
        while True:
            page = self.read(after=after, limit=5000)
            if not page:
                return
            yield from page
            after = page[-1].seq

    def last_seq(self) -> int:
        with self._lock:
            row = self._db.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()
        return int(row[0])

    def close(self) -> None:
        with self._lock:
            self._db.close()


def _row_to_event(row: sqlite3.Row) -> Event:
    return Event(
        seq=row["seq"],
        id=row["id"],
        ts=row["ts"],
        type=row["type"],
        actor=row["actor"],
        session_id=row["session_id"],
        workspace_id=row["workspace_id"],
        task_id=row["task_id"],
        data=json.loads(row["data"]),
    )
