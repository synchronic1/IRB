"""Tests for the per-task live trace."""

from __future__ import annotations

import pytest

from irb.core import RingBus
from irb.station import AbstractStation
from irb.task import Checkpoint, RingTask, TaskPayload, Verdict


class PassStation(AbstractStation):
    async def process(self, task: RingTask) -> Checkpoint:
        return self._pass(reason="ok")


class FailStation(AbstractStation):
    async def process(self, task: RingTask) -> Checkpoint:
        return Checkpoint(station=self.name, verdict=Verdict.FAIL,
                          reason="not good enough", score=0.3)


@pytest.mark.asyncio
async def test_trace_narrates_a_task_through_the_ring(ring_config) -> None:
    bus = RingBus(ring_config)
    for name in ("station_a", "station_b", "station_c"):
        bus.register_station(PassStation(name))

    task = RingTask(payload=TaskPayload(content="hello"), next_station="station_a")
    await bus.inject_task(task)
    for _ in range(6):
        await bus._tick()

    trace = bus.get_trace(str(task.task_id))
    kinds = [e["event"] for e in trace["events"]]
    assert kinds[0] == "injected"
    assert "station_enter" in kinds
    assert "station_exit" in kinds
    assert kinds[-1] == "off_ramp"

    entered = next(e for e in trace["events"] if e["event"] == "station_enter")
    assert entered["station"] == "station_a"
    assert entered["detail"] == "PassStation"

    exited = next(e for e in trace["events"] if e["event"] == "station_exit")
    assert exited["verdict"] == "PASS"
    assert exited["elapsed_ms"] >= 0  # timing is captured for every station

    await bus.checkpoint_manager.close()


@pytest.mark.asyncio
async def test_trace_records_failures_and_retries(ring_config) -> None:
    ring_config.bus.stagnation_limit = 0
    bus = RingBus(ring_config)
    bus.register_station(FailStation("station_a"))
    bus.register_station(PassStation("station_b"))
    bus.register_station(PassStation("station_c"))

    task = RingTask(payload=TaskPayload(content="x"), next_station="station_a")
    await bus.inject_task(task)
    await bus._tick()

    events = bus.get_trace(str(task.task_id))["events"]
    exit_event = next(e for e in events if e["event"] == "station_exit")
    assert exit_event["verdict"] == "FAIL"
    assert exit_event["level"] == "warn"
    assert exit_event["score"] == 0.3
    assert any(e["event"] == "retry" for e in events)
    await bus.checkpoint_manager.close()


@pytest.mark.asyncio
async def test_since_returns_only_new_events(ring_config) -> None:
    """Polling must never re-read or skip an event."""
    bus = RingBus(ring_config)
    for name in ("station_a", "station_b", "station_c"):
        bus.register_station(PassStation(name))
    task = RingTask(payload=TaskPayload(content="x"), next_station="station_a")
    await bus.inject_task(task)
    await bus._tick()

    first = bus.get_trace(str(task.task_id))
    assert first["events"]
    again = bus.get_trace(str(task.task_id), since=first["latest_seq"])
    assert again["events"] == []

    await bus._tick()
    more = bus.get_trace(str(task.task_id), since=first["latest_seq"])
    assert all(e["seq"] > first["latest_seq"] for e in more["events"])
    await bus.checkpoint_manager.close()


@pytest.mark.asyncio
async def test_trace_window_is_bounded(ring_config) -> None:
    """A long-lived task must not grow the runtime's memory without limit."""
    ring_config.bus.trace_limit = 5
    ring_config.bus.stagnation_limit = 0
    ring_config.bus.convergence_threshold = 0
    bus = RingBus(ring_config)
    for name in ("station_a", "station_b", "station_c"):
        bus.register_station(PassStation(name))

    task = RingTask(payload=TaskPayload(content="x"), next_station="station_a")
    await bus.inject_task(task)
    for _ in range(20):
        await bus._tick()

    trace = bus.get_trace(str(task.task_id))
    assert trace["retained"] == 5
    assert trace["dropped"] > 0
    assert trace["latest_seq"] > 5
    await bus.checkpoint_manager.close()


@pytest.mark.asyncio
async def test_trace_can_be_disabled(ring_config) -> None:
    ring_config.bus.trace_limit = 0
    bus = RingBus(ring_config)
    for name in ("station_a", "station_b", "station_c"):
        bus.register_station(PassStation(name))
    task = RingTask(payload=TaskPayload(content="x"), next_station="station_a")
    await bus.inject_task(task)
    await bus._tick()
    assert bus.get_trace(str(task.task_id))["events"] == []
    await bus.checkpoint_manager.close()


@pytest.mark.asyncio
async def test_trace_of_unknown_task_is_none(ring_config) -> None:
    bus = RingBus(ring_config)
    assert bus.get_trace("no-such-task") is None
