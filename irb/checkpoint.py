"""Checkpoint persistence and management."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID

import aiosqlite

from .config import StoreConfig
from .task import Checkpoint


class CheckpointManager:
    """Manages persistent storage of task checkpoint histories."""

    def __init__(self, config: StoreConfig) -> None:
        self.config = config
        self._db_path = Path(config.path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_task: asyncio.Task | None = None

    async def _ensure_init(self) -> None:
        """Lazy init: create table on first use."""
        if self._init_task is not None:
            return
        async with aiosqlite.connect(self._db_path) as db:
            await db.execute(
                """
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
                )
                """
            )
            await db.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_task_id ON checkpoints(task_id)
                """
            )
            await db.commit()
        self._init_task = asyncio.create_task(asyncio.sleep(0))  # marker

    async def save_history(self, task_id: UUID, history: list[Checkpoint]) -> None:
        """Persist a task's checkpoint history to SQLite."""
        await self._ensure_init()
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
        async with aiosqlite.connect(self._db_path) as db:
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
        await self._ensure_init()
        async with aiosqlite.connect(self._db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """
                SELECT station, timestamp, verdict, reason, retry_station, payload_hash
                FROM checkpoints
                WHERE task_id = ?
                ORDER BY timestamp ASC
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

    async def get_stats(self) -> dict:
        """Return aggregate checkpoint statistics."""
        await self._ensure_init()
        async with aiosqlite.connect(self._db_path) as db:
            async with db.execute(
                "SELECT COUNT(DISTINCT task_id) FROM checkpoints"
            ) as cursor:
                total_tasks = (await cursor.fetchone())[0]
            async with db.execute(
                "SELECT COUNT(*) FROM checkpoints WHERE verdict = 'PASS'"
            ) as cursor:
                passes = (await cursor.fetchone())[0]
            async with db.execute(
                "SELECT COUNT(*) FROM checkpoints WHERE verdict = 'FAIL'"
            ) as cursor:
                fails = (await cursor.fetchone())[0]
            return {
                "total_tasks": total_tasks,
                "passes": passes,
                "fails": fails,
            }


import asyncio
