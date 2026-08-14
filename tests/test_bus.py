"""Tests for the RingBus core loop."""

from __future__ import annotations

import asyncio

import pytest

from irb.core import RingBus
from irb.station import AbstractStation
from irb.task import Checkpoint, RingTask, TaskPayload, TaskStatus, Verdict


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


class MutatingStation(AbstractStation):
    """Rewrites the payload every pass, so the convergence hash never settles."""

    async def process(self, task: RingTask) -> Checkpoint:
        task.payload.content += "+"
        return self._pass(reason="mutated")


@pytest.mark.asyncio
async def test_stable_task_off_ramps_on_convergence(ring_config) -> None:
    """An unchanging payload converges as soon as the threshold is met.

    This previously asserted `turn_count >= 1`, which only held because
    off-ramping raised on the broken checkpoint store and the task was
    re-queued. With persistence fixed the task exits on its first stable
    window, before completing a lap.
    """
    bus = RingBus(ring_config)
    for name in ("station_a", "station_b", "station_c"):
        bus.register_station(FakePassStation(name))

    task = RingTask(payload=TaskPayload(content="test"), next_station="station_a")
    await bus.inject_task(task)

    for _ in range(8):
        await bus._tick()

    assert task.status is TaskStatus.OFF_RAMPED
    # convergence_threshold=2 → two stable hashes, i.e. two station passes
    assert len(task.history) == 2
    assert all(cp.verdict is Verdict.PASS for cp in task.history)
    # Off-ramping clears convergence tracking for the task.
    assert str(task.task_id) not in bus._convergence_window


@pytest.mark.asyncio
async def test_changing_task_circulates_until_max_turns(ring_config) -> None:
    """A payload that keeps changing never converges and laps the ring."""
    bus = RingBus(ring_config)
    for name in ("station_a", "station_b", "station_c"):
        bus.register_station(MutatingStation(name))

    task = RingTask(payload=TaskPayload(content="seed"), next_station="station_a")
    await bus.inject_task(task)

    for _ in range(60):
        await bus._tick()

    assert task.turn_count >= ring_config.bus.max_turns
    assert task.status is TaskStatus.OFF_RAMPED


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
async def test_convergence_persists_checkpoints(ring_config) -> None:
    """Off-ramping writes the task's checkpoint history to the store."""
    bus = RingBus(ring_config)
    for name in ("station_a", "station_b", "station_c"):
        bus.register_station(FakePassStation(name))

    task = RingTask(payload=TaskPayload(content="stable output"), next_station="station_a")
    await bus.inject_task(task)

    for _ in range(20):
        await bus._tick()

    assert task.status is TaskStatus.OFF_RAMPED
    stored = await bus.checkpoint_manager.load_history(task.task_id)
    assert len(stored) == len(task.history)
    assert [cp.station for cp in stored] == [cp.station for cp in task.history]
    await bus.checkpoint_manager.close()
