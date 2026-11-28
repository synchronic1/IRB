"""Configuration models and loader for IRB."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator

# Model calls are awaited by the ring until the provider responds or this
# safety ceiling is reached.  Ten minutes leaves room for long generations
# and hidden reasoning while still preventing a permanently stuck request.
DEFAULT_INFERENCE_TIMEOUT_SECONDS = 600


def effective_inference_timeout(timeout: int) -> int:
    """Return the minimum timeout allowed for a model-backed station.

    Older deployment configs may still contain the former 45/60 second
    values.  Raising those values here keeps a stale config from reintroducing
    premature model timeouts after an upgrade.
    """
    return max(int(timeout), DEFAULT_INFERENCE_TIMEOUT_SECONDS)


class BusConfig(BaseModel):
    """Core bus runtime settings."""

    tick_interval_ms: int = 100
    max_turns: int = 50
    convergence_threshold: int = 2
    max_concurrent_tasks: int = 10
    # Off-ramp a task whose best score has not improved across this many
    # scored checkpoints. Without it, a task the judge keeps failing never
    # advances turn_count and circulates forever. 0 disables.
    stagnation_limit: int = 3
    # How much a score must rise to count as improvement.
    stagnation_epsilon: float = 0.01
    # Events retained per task for the live trace. Bounded so a long-lived
    # task cannot grow the runtime's memory without limit. 0 disables.
    trace_limit: int = 200


class LLMStationConfig(BaseModel):
    """Configuration for an LLM inference station."""

    type: Literal["llm"]
    endpoint: str
    model: str
    temperature: float = 0.7
    max_tokens: int = 2048
    timeout: int = DEFAULT_INFERENCE_TIMEOUT_SECONDS
    api_key_env: str | None = None


class JudgeStationConfig(BaseModel):
    """Configuration for an LLM-as-a-Judge station."""

    type: Literal["judge"]
    endpoint: str
    model: str
    criteria: list[str] = Field(default_factory=list)
    max_tokens: int = 2000
    timeout: int = DEFAULT_INFERENCE_TIMEOUT_SECONDS
    api_key_env: str | None = None


class ToolStationConfig(BaseModel):
    """Configuration for a Python tool/function station."""

    type: Literal["tool"]
    module: str
    function: str
    timeout: int = 30


class GuardStationConfig(BaseModel):
    """Configuration for input/output/convergence guard stations."""

    type: Literal["input_validation", "output_validation", "convergence"]
    validators: list[str] = Field(default_factory=list)
    hash_algorithm: Literal["blake3"] = "blake3"
    stable_turns: int = 2


class RSIStationConfig(BaseModel):
    """Configuration for the Recursive Self-Improvement station."""

    type: Literal["rsi"]
    endpoint: str
    model: str
    mutation_strategies: list[str] = Field(default_factory=list)
    max_mutations_per_task: int = 5
    timeout: int = DEFAULT_INFERENCE_TIMEOUT_SECONDS
    api_key_env: str | None = None


class DeadLetterStationConfig(BaseModel):
    """Configuration for the dead-letter (failure handling) station."""

    type: Literal["dead_letter"]
    queue_path: str = "data/dead_letter"


StationConfig = (
    LLMStationConfig
    | JudgeStationConfig
    | ToolStationConfig
    | GuardStationConfig
    | RSIStationConfig
    | DeadLetterStationConfig
)


class LoggingConfig(BaseModel):
    """Structured logging settings."""

    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    format: Literal["json", "console"] = "json"


class MetricsConfig(BaseModel):
    """Prometheus metrics export settings."""

    enabled: bool = True
    port: int = 9090
    path: str = "/metrics"


class StoreConfig(BaseModel):
    """Persistence settings."""

    type: Literal["sqlite"] = "sqlite"
    path: str = "data/irb.db"
    checkpoint_interval: int = 10


class OffRampConfig(BaseModel):
    """Where tasks go when they leave the ring.

    These are explicit so that tests and alternate deployments can redirect
    them; they were previously hardcoded relative to the working directory,
    which meant a test run would append to the production sink.
    """

    # The readable artifact: one file per off-ramped task. Markdown by
    # default because a task's payload is usually a document, and a JSON
    # string is the wrong container to hand back to a person.
    output_dir: str | None = "data/output"
    output_format: Literal["md", "txt", "json"] = "md"
    # Per-ring subdirectories keep rings from mixing in one folder.
    output_per_ring: bool = True

    # The append-only machine log, kept alongside the documents.
    file_sink: str | None = "data/off_ramped.jsonl"
    human_review_queue: str | None = "data/human_review.jsonl"


class ServerConfig(BaseModel):
    """Control-plane HTTP server.

    Serves the API, the dashboard, and the metrics endpoint on one port so a
    running bus can actually be reached — without it, `irb run` listens on
    nothing and no task can ever be injected into it.
    """

    enabled: bool = True
    # Loopback by default: exposing the control plane is an explicit decision.
    # A non-loopback bind requires IRB_API_TOKEN (enforced by ControlServer).
    host: str = "127.0.0.1"
    port: int = 9090


class RingConfig(BaseModel):
    """Top-level IRB configuration."""

    bus: BusConfig = Field(default_factory=BusConfig)
    ring_topology: list[str] = Field(default_factory=list)
    stations: dict[str, Any] = Field(default_factory=dict)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    metrics: MetricsConfig = Field(default_factory=MetricsConfig)
    store: StoreConfig = Field(default_factory=StoreConfig)
    off_ramp: OffRampConfig = Field(default_factory=OffRampConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)

    @field_validator("ring_topology")
    @classmethod
    def _topology_non_empty(cls, v: list[str]) -> list[str]:
        if len(v) < 2:
            raise ValueError("ring_topology must contain at least 2 stations")
        if len(set(v)) != len(v):
            raise ValueError("ring_topology must contain unique stations")
        return v

    def get_station_config(self, name: str) -> dict[str, Any] | None:
        """Return raw config dict for a named station."""
        return self.stations.get(name)


def load_config(path: str | Path) -> RingConfig:
    """Load IRB configuration from a YAML file."""
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")
    with path.open("r", encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    cfg = RingConfig.model_validate(raw)
    # Containers have to bind beyond loopback; let the environment opt in
    # explicitly rather than shipping a permissive default.
    host = os.environ.get("IRB_HOST")
    if host:
        cfg.server.host = host
    port = os.environ.get("IRB_PORT")
    if port:
        cfg.server.port = int(port)
    return cfg
