"""Station protocol and base implementations for the Inference Ring Bus."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from typing import Any, Protocol

from .task import Checkpoint, RingTask


class HealthStatus(str, Enum):
    """Health status reported by a station."""

    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNHEALTHY = "unhealthy"


@dataclass
class StationHealth:
    """Detailed health report from a station."""

    status: HealthStatus
    latency_ms: float | None = None
    message: str | None = None


class Station(Protocol):
    """Protocol that every ring bus station must implement."""

    name: str

    async def process(self, task: RingTask) -> Checkpoint:
        """Process the task and return a checkpoint verdict."""
        ...

    async def health(self) -> StationHealth:
        """Return the current health status of this station."""
        ...


class AbstractStation(ABC):
    """Base class for stations with common helpers."""

    def __init__(self, name: str) -> None:
        self.name = name

    @abstractmethod
    async def process(self, task: RingTask) -> Checkpoint:
        """Process the task and return a checkpoint verdict."""
        raise NotImplementedError

    def _setting(self, task: RingTask, key: str, default: Any) -> Any:
        """Read a per-task override for this station, else the configured value.

        Lets a caller retarget the inference at one checkpoint — a different
        model, temperature, or prompt — for a single task.
        """
        return (task.overrides.get(self.name) or {}).get(key, default)

    async def health(self) -> StationHealth:
        """Default health: always report healthy unless overridden."""
        return StationHealth(status=HealthStatus.HEALTHY)

    def _pass(self, reason: str | None = None, retry_station: str | None = None) -> Checkpoint:
        return Checkpoint(
            station=self.name,
            verdict="PASS",
            reason=reason,
            retry_station=retry_station,
        )

    def _fail(self, reason: str, retry_station: str | None = None) -> Checkpoint:
        return Checkpoint(
            station=self.name,
            verdict="FAIL",
            reason=reason,
            retry_station=retry_station,
        )

    def _human_review(self, reason: str) -> Checkpoint:
        return Checkpoint(
            station=self.name,
            verdict="HUMAN_REVIEW",
            reason=reason,
        )
