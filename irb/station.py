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


class ModelBackedStation(AbstractStation):
    """A station that runs inference against an OpenAI-compatible endpoint.

    Gives the control plane a uniform way to ask what a station can run and to
    retarget it, without knowing whether it is an LLM or a judge.
    """

    client: Any
    model: str
    endpoint: str
    allowed_models: list[str] | None = None

    async def available_models(self) -> list[str]:
        """Model ids this station's endpoint serves, narrowed by any allowlist."""
        response = await self.client.models.list()
        ids = sorted(item.id for item in response.data)
        if self.allowed_models:
            allowed = set(self.allowed_models)
            # Keep the allowlist authoritative even if the endpoint is missing
            # one, so the picker cannot silently drop a permitted choice.
            return sorted({i for i in ids if i in allowed} | allowed)
        return ids

    def set_model(self, model: str) -> None:
        """Retarget this station. Raises ValueError if the allowlist forbids it."""
        if not isinstance(model, str) or not model.strip():
            raise ValueError("model must be a non-empty string")
        if self.allowed_models and model not in self.allowed_models:
            raise ValueError(
                f"model '{model}' is not permitted at '{self.name}'; "
                f"allowed: {', '.join(self.allowed_models)}"
            )
        self.model = model
