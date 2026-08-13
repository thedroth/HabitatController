"""SQLite history. Small, boring, and survives power cuts.

Writes happen on a worker thread so a slow SD card can't stall the control
loop. WAL mode keeps a Grafana or Flask reader from blocking the writer.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (
    ts       TEXT NOT NULL,
    sensor   TEXT NOT NULL,
    value    REAL,
    ok       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS readings_ts ON readings (ts);
CREATE INDEX IF NOT EXISTS readings_sensor_ts ON readings (sensor, ts);

CREATE TABLE IF NOT EXISTS outlet_states (
    ts       TEXT NOT NULL,
    outlet   TEXT NOT NULL,
    state    INTEGER,
    level    INTEGER,
    reason   TEXT
);
CREATE INDEX IF NOT EXISTS outlet_states_ts ON outlet_states (ts);

CREATE TABLE IF NOT EXISTS events (
    ts       TEXT NOT NULL,
    level    TEXT NOT NULL,
    message  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_ts ON events (ts);
"""


class Storage:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()
        self._lock = asyncio.Lock()

    def _write(self, sensor_rows, outlet_rows) -> None:
        with self._conn:
            if sensor_rows:
                self._conn.executemany(
                    "INSERT INTO readings (ts, sensor, value, ok) VALUES (?, ?, ?, ?)",
                    sensor_rows,
                )
            if outlet_rows:
                self._conn.executemany(
                    "INSERT INTO outlet_states (ts, outlet, state, level, reason) "
                    "VALUES (?, ?, ?, ?, ?)",
                    outlet_rows,
                )

    async def log_cycle(self, now: datetime, readings, outlet_states) -> None:
        ts = now.isoformat(timespec="seconds")
        sensor_rows = [
            (ts, r.name, r.value, int(r.ok)) for r in readings.values()
        ]
        outlet_rows = [
            (
                ts,
                s.role,
                None if s.actual_on is None else int(s.actual_on),
                s.actual_level,
                s.blocked_reason,
            )
            for s in outlet_states.values()
        ]
        async with self._lock:
            try:
                await asyncio.to_thread(self._write, sensor_rows, outlet_rows)
            except sqlite3.Error as exc:
                log.error("Database write failed: %s", exc)

    async def log_event(self, now: datetime, level: str, message: str) -> None:
        async with self._lock:
            try:
                await asyncio.to_thread(
                    self._insert_event, now.isoformat(timespec="seconds"), level, message
                )
            except sqlite3.Error as exc:
                log.error("Event write failed: %s", exc)

    def _insert_event(self, ts: str, level: str, message: str) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO events (ts, level, message) VALUES (?, ?, ?)", (ts, level, message)
            )

    async def prune(self, keep_days: int = 400) -> None:
        """Keep the file from growing without bound on a small SD card."""
        cutoff = f"datetime('now', '-{int(keep_days)} days')"
        async with self._lock:
            try:
                await asyncio.to_thread(self._prune, cutoff)
            except sqlite3.Error as exc:
                log.error("Prune failed: %s", exc)

    def _prune(self, cutoff: str) -> None:
        with self._conn:
            for table in ("readings", "outlet_states", "events"):
                self._conn.execute(f"DELETE FROM {table} WHERE ts < {cutoff}")  # noqa: S608

    def close(self) -> None:
        self._conn.close()
