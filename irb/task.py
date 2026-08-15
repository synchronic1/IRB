"""Core task data models for the Inference Ring Bus."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, field_validator


class TaskPayload(BaseModel):
    """The actual content being processed."""

    content: str
    attachments: list[Attachment] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class Attachment(BaseModel):
    """File or data attached to a task."""

    name: str
    mime_type: str
    data: bytes | str  # bytes for binary, str for text


class Verdict(str, Enum):
    """Checkpoint validation verdict."""

    PASS = "PASS"
    FAIL = "FAIL"
    HUMAN_REVIEW = "HUMAN_REVIEW"


class Checkpoint(BaseModel):
    """A single validation checkpoint appended to a task's history."""

    station: str
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    verdict: Verdict
    reason: str | None = None
    retry_station: str | None = None
    # Quality signal from a scoring station, 0.0–1.0. The bus watches this to
    # detect a task that is circulating without getting better.
    score: float | None = None
    # Optional hash of the task payload at this checkpoint
    payload_hash: str | None = None


class Mutation(BaseModel):
    """A logged mutation applied by the RSI station."""

    station: str
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    strategy: str
    description: str
    diff: str | None = None  # unified diff or description of change


class TaskStatus(str, Enum):
    """Lifecycle status of a task on the bus."""

    CIRCULATING = "circulating"
    OFF_RAMPED = "off_ramped"
    HUMAN_REVIEW = "human_review"
    FAILED = "failed"
    CONVERGED = "converged"


class RingTask(BaseModel):
    """A task token circulating on the Inference Ring Bus."""

    task_id: UUID = Field(default_factory=uuid4)
    turn_count: int = 0
    payload: TaskPayload
    history: list[Checkpoint] = Field(default_factory=list)
    next_station: str
    convergence_hash: str | None = None
    rsi_mutations: list[Mutation] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    deadline: datetime | None = None
    status: TaskStatus = TaskStatus.CIRCULATING

    # Where this task's document was written when it left the ring.
    output_path: str | None = None

    # Per-task inference control: station name → {model, temperature, ...}.
    # Stations fall back to their configured values for anything absent, so a
    # caller can retarget one checkpoint's model without touching irb.yaml.
    overrides: dict[str, dict[str, Any]] = Field(default_factory=dict)

    # Internal tracking (not persisted directly)
    current_station_start: datetime | None = None

    @field_validator("deadline")
    @classmethod
    def _validate_deadline(cls, v: datetime | None) -> datetime | None:
        if v is not None and v.tzinfo is None:
            raise ValueError("deadline must be timezone-aware")
        return v

    def compute_hash(self) -> str:
        """Compute a stable hash of the current payload for convergence detection."""
        content = self.payload.content.encode("utf-8")
        return hashlib.blake2b(content, digest_size=16).hexdigest()

    def is_expired(self) -> bool:
        """Check if the task has exceeded its deadline."""
        if self.deadline is None:
            return False
        return datetime.now(timezone.utc) > self.deadline

    def add_checkpoint(self, checkpoint: Checkpoint) -> None:
        """Append a checkpoint and update internal state."""
        self.history.append(checkpoint)
        if checkpoint.verdict == Verdict.PASS:
            self.convergence_hash = self.compute_hash()

    def to_summary(self) -> dict[str, Any]:
        """Human-readable summary for CLI/API."""
        return {
            "task_id": str(self.task_id),
            "turn_count": self.turn_count,
            "status": self.status.value,
            "next_station": self.next_station,
            "history_count": len(self.history),
            "created_at": self.created_at.isoformat(),
            "deadline": self.deadline.isoformat() if self.deadline else None,
        }


class OffRampedTask(BaseModel):
    """A task that has exited the ring bus."""

    task_id: UUID
    payload: TaskPayload
    final_output: str
    history: list[Checkpoint]
    total_turns: int
    off_ramped_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    rsi_mutations: list[Mutation] = Field(default_factory=list)
