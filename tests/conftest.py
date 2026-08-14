"""Pytest fixtures for IRB tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from irb.config import BusConfig, OffRampConfig, RingConfig, ServerConfig, StoreConfig


@pytest.fixture
def bus_config() -> BusConfig:
    return BusConfig(
        tick_interval_ms=10,
        max_turns=10,
        convergence_threshold=2,
        max_concurrent_tasks=5,
    )


@pytest.fixture
def ring_config(bus_config: BusConfig, tmp_path: Path) -> RingConfig:
    # Sinks point at tmp_path: the defaults are relative to the working
    # directory, so a test run from an install root would otherwise append
    # fixture tasks to the production off-ramp.
    return RingConfig(
        bus=bus_config,
        ring_topology=["station_a", "station_b", "station_c"],
        stations={
            "station_a": {"type": "llm", "endpoint": "http://test", "model": "test"},
            "station_b": {"type": "llm", "endpoint": "http://test", "model": "test"},
            "station_c": {"type": "output_validation", "validators": ["schema_check"]},
        },
        store=StoreConfig(type="sqlite", path=":memory:", checkpoint_interval=1),
        off_ramp=OffRampConfig(
            file_sink=str(tmp_path / "off_ramped.jsonl"),
            human_review_queue=str(tmp_path / "human_review.jsonl"),
        ),
        # Port 0 lets the OS pick a free port so parallel runs don't collide.
        server=ServerConfig(enabled=True, host="127.0.0.1", port=0),
    )
