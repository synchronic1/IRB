"""Tests for station construction from config."""

from __future__ import annotations

from irb.cli import _build_stations
from irb.config import BusConfig, RingConfig
from irb.core import RingBus


def _config(stations: dict) -> RingConfig:
    # A ring needs at least two stations, so pad with a guard that needs no
    # endpoint. The station under test is always the first entry.
    padded = {**stations, "_guard": {"type": "output_validation", "validators": ["schema_check"]}}
    return RingConfig(
        bus=BusConfig(tick_interval_ms=10, max_turns=5, convergence_threshold=2),
        ring_topology=list(padded),
        stations=padded,
    )


def test_llm_station_receives_system_prompt() -> None:
    """The payload is overwritten each lap, so this is the only durable instruction."""
    cfg = _config({
        "model_a": {
            "type": "llm",
            "endpoint": "http://litellm.test/v1",
            "model": "muse-glimmer",
            "system_prompt": "Refine the text. Return only the improved text.",
        }
    })
    bus = RingBus(cfg)
    _build_stations(bus, cfg)

    station = bus.stations["model_a"]
    assert station.system_prompt == "Refine the text. Return only the improved text."
    assert station.model == "muse-glimmer"


def test_llm_station_without_system_prompt_is_none() -> None:
    cfg = _config({
        "model_a": {"type": "llm", "endpoint": "http://litellm.test/v1", "model": "muse"}
    })
    bus = RingBus(cfg)
    _build_stations(bus, cfg)
    assert bus.stations["model_a"].system_prompt is None


def test_rsi_station_accepts_api_key_env(monkeypatch) -> None:
    """The builder passes api_key_env; RSIStation used to reject it with a TypeError."""
    monkeypatch.setenv("IRB_TEST_KEY", "secret-value")
    cfg = _config({
        "rsi_meta": {
            "type": "rsi",
            "endpoint": "http://litellm.test/v1",
            "model": "muse",
            "api_key_env": "IRB_TEST_KEY",
        }
    })
    bus = RingBus(cfg)
    _build_stations(bus, cfg)
    assert bus.stations["rsi_meta"].api_key == "secret-value"
