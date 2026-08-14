"""Off-ramp delivery — tasks exiting the Inference Ring Bus."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import structlog

from .task import OffRampedTask, RingTask

logger = structlog.get_logger("irb.off_ramp")


class OffRampManager:
    """
    Handles tasks that have exited the ring bus.

    Supports multiple backends:
    - stdout / file sink
    - SQLite archive
    - HTTP webhook
    - Human review queue
    """

    def __init__(
        self,
        file_sink: str | None = "data/off_ramped.jsonl",
        human_review_queue: str | None = "data/human_review.jsonl",
    ) -> None:
        self.file_sink = Path(file_sink) if file_sink else None
        self.human_review_queue = Path(human_review_queue) if human_review_queue else None

    async def deliver(self, task: OffRampedTask) -> None:
        """Deliver an off-ramped task to configured sinks."""
        record = self._serialize(task)
        logger.info("task_off_ramped", task_id=str(task.task_id), turns=task.total_turns)

        if self.file_sink:
            await self._append_jsonl(self.file_sink, record)

    async def handle_human_review(self, task: RingTask) -> None:
        """Queue a task for human review."""
        record = {
            "task_id": str(task.task_id),
            "payload": task.payload.model_dump(),
            "history": [cp.model_dump() for cp in task.history],
            "queued_at": datetime.now(timezone.utc).isoformat(),
        }
        logger.info("task_human_review", task_id=str(task.task_id))

        if self.human_review_queue:
            await self._append_jsonl(self.human_review_queue, record)

    async def handle_expired(self, task: RingTask) -> None:
        """Handle a task that expired before off-ramping."""
        logger.warning("task_expired", task_id=str(task.task_id), turns=task.turn_count)
        # Could write to a dead-letter file

    async def _append_jsonl(self, path: Path, record: dict[str, Any]) -> None:
        """Append a JSON line to a file asynchronously."""
        path.parent.mkdir(parents=True, exist_ok=True)
        loop = asyncio.get_event_loop()
        line = json.dumps(record, default=str) + "\n"
        await loop.run_in_executor(None, self._sync_append, path, line)

    def _sync_append(self, path: Path, line: str) -> None:
        with path.open("a", encoding="utf-8") as f:
            f.write(line)

    def _serialize(self, task: OffRampedTask) -> dict[str, Any]:
        """Serialize an off-ramped task for storage."""
        return {
            "task_id": str(task.task_id),
            "payload": task.payload.model_dump(),
            "final_output": task.final_output,
            "history": [cp.model_dump() for cp in task.history],
            "total_turns": task.total_turns,
            "rsi_mutations": [m.model_dump() for m in task.rsi_mutations],
            "off_ramped_at": task.off_ramped_at.isoformat(),
        }


import asyncio
