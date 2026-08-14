"""Checkpoint persistence and management."""

from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import UUID

import aiosqlite

from .config import StoreConfig
from .task import Checkpoint

_SCHEMA = """
CREATE TABLE IF NOT EXISTS checkpoints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    station TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    verdict TEXT NOT NULL,
    reason TEXT,
    retry_station TEXT,
    payload_hash TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_task_id ON checkpoints(task_id);
"""


class CheckpointManager:
    """Manages persistent storage of task checkpoint histories."""

    def __init__(self, config: StoreConfig) -> None:
        self.config = config
        self._db_path = Path(config.path)
        # ":memory:" is a sentinel, not a filesystem path — it has no parent
        # directory to create, and every connection to it is a separate
        # database, which is why this manager holds one open for its lifetime.
        self._in_memory = config.path == ":memory:"
        if not self._in_memory:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    async def _conn(self) -> aiosqlite.Connection:
        """Return the shared connection, creating the schema on first use."""
        if self._db is not None:
            return self._db
        async with self._lock:
            # Re-check: another caller may have connected while we waited.
            if self._db is not None:
                return self._db
            db = await aiosqlite.connect(self._db_path)
            db.row_factory = aiosqlite.Row
            await db.executescript(_SCHEMA)
            await db.commit()
            self._db = db
        return self._db

    async def close(self) -> None:
        """Close the shared connection."""
        async with self._lock:
            if self._db is not None:
                await self._db.close()
                self._db = None

    async def save_history(self, task_id: UUID, history: list[Checkpoint]) -> None:
        """Persist a task's checkpoint history to SQLite."""
        if not history:
            return
        db = await self._conn()
        records = [
            (
                str(task_id),
                cp.station,
                cp.timestamp.isoformat(),
                cp.verdict.value,
                cp.reason,
                cp.retry_station,
                cp.payload_hash,
            )
            for cp in history
        ]
        await db.executemany(
            """
            INSERT INTO checkpoints
            (task_id, station, timestamp, verdict, reason, retry_station, payload_hash)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            records,
        )
        await db.commit()

    async def load_history(self, task_id: UUID) -> list[Checkpoint]:
        """Load a task's checkpoint history from SQLite."""
        db = await self._conn()
        async with db.execute(
            """
            SELECT station, timestamp, verdict, reason, retry_station, payload_hash
            FROM checkpoints
            WHERE task_id = ?
            ORDER BY id ASC
            """,
            (str(task_id),),
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            Checkpoint(
                station=row["station"],
                timestamp=row["timestamp"],
                verdict=row["verdict"],
                reason=row["reason"],
                retry_station=row["retry_station"],
                payload_hash=row["payload_hash"],
            )
            for row in rows
        ]

    async def get_stats(self) -> dict[str, int]:
        """Return aggregate checkpoint statistics."""
        db = await self._conn()
        async with db.execute(
            """
            SELECT
                COUNT(DISTINCT task_id) AS total_tasks,
                COALESCE(SUM(verdict = 'PASS'), 0) AS passes,
                COALESCE(SUM(verdict = 'FAIL'), 0) AS fails
            FROM checkpoints
            """
        ) as cursor:
            row = await cursor.fetchone()
        return {
            "total_tasks": row["total_tasks"],
            "passes": row["passes"],
            "fails": row["fails"],
        }
