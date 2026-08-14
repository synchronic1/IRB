"""Pytest fixtures for IRB tests."""

from __future__ import annotations

import pytest

from irb.config import BusConfig, RingConfig, StoreConfig


@pytest.fixture
def bus_config() -> BusConfig:
    return BusConfig(
        tick_interval_ms=10,
        max_turns=10,
        convergence_threshold=2,
        max_concurrent_tasks=5,
    )


@pytest.fixture
def ring_config(bus_config: BusConfig) -> RingConfig:
    return RingConfig(
        bus=bus_config,
        ring_topology=["station_a", "station_b", "station_c"],
        stations={
            "station_a": {"type": "llm", "endpoint": "http://test", "model": "test"},
            "station_b": {"type": "llm", "endpoint": "http://test", "model": "test"},
            "station_c": {"type": "output_validation", "validators": ["schema_check"]},
        },
        store=StoreConfig(type="sqlite", path=":memory:", checkpoint_interval=1),
    )
