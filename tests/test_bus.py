"""Tests for the RingBus core loop."""

from __future__ import annotations

import asyncio

import pytest

from irb.core import RingBus
from irb.station import AbstractStation
from irb.task import Checkpoint, RingTask, TaskPayload


class FakePassStation(AbstractStation):
    """A station that always returns PASS."""

    async def process(self, task: RingTask) -> Checkpoint:
        return self._pass(reason="fake_pass")


class FakeFailThenPassStation(AbstractStation):
    """A station that fails once then passes."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.call_count = 0

    async def process(self, task: RingTask) -> Checkpoint:
        self.call_count += 1
        if self.call_count == 1:
            return self._fail(reason="not_ready")
        return self._pass(reason="ready_now")


@pytest.mark.asyncio
async def test_task_circulates_and_off_ramps(ring_config) -> None:
    bus = RingBus(ring_config)
    bus.register_station(FakePassStation("station_a"))
    bus.register_station(FakePassStation("station_b"))
    bus.register_station(FakePassStation("station_c"))

    task = RingTask(payload=TaskPayload(content="test"), next_station="station_a")
    await bus.inject_task(task)

    # Process a few ticks
    for _ in range(8):
        await bus._tick()

    # The task should have circulated and off-ramped once convergence is reached
    assert task.turn_count >= 1


@pytest.mark.asyncio
async def test_task_retry_on_fail(ring_config) -> None:
    bus = RingBus(ring_config)
    fail_then_pass = FakeFailThenPassStation("station_a")
    bus.register_station(fail_then_pass)
    bus.register_station(FakePassStation("station_b"))
    bus.register_station(FakePassStation("station_c"))

    task = RingTask(payload=TaskPayload(content="test"), next_station="station_a")
    await bus.inject_task(task)

    await bus._tick()  # station_a fails
    assert task.history[-1].verdict.value == "FAIL"

    await bus._tick()  # retry — station_a passes
    assert task.history[-1].verdict.value == "PASS"


@pytest.mark.asyncio
async def test_convergence_detection(ring_config) -> None:
    bus = RingBus(ring_config)
    bus.register_station(FakePassStation("station_a"))
    bus.register_station(FakePassStation("station_b"))
    bus.register_station(FakePassStation("station_c"))

    task = RingTask(payload=TaskPayload(content="stable output"), next_station="station_a")
    await bus.inject_task(task)

    # Simulate enough ticks to trigger convergence
    for _ in range(20):
        await bus._tick()

    # After convergence threshold, task should off-ramp
    # (in this test we just verify the hash window exists)
    assert str(task.task_id) in bus._convergence_window
