"""Tests for the RingBus core loop."""

from __future__ import annotations

from pathlib import Path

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
async def test_snapshot_is_terminal_and_is_not_requeued(ring_config) -> None:
    """A snapshot removes a queued task from circulation exactly once."""
    bus = RingBus(ring_config)
    for name in ("station_a", "station_b", "station_c"):
        bus.register_station(FakePassStation(name))

    task = RingTask(payload=TaskPayload(content="review me"), next_station="station_a")
    await bus.inject_task(task)
    snapshotted = await bus.snapshot_task(str(task.task_id))

    assert snapshotted is task
    assert task.status is TaskStatus.HUMAN_REVIEW
    await bus._tick()
    assert task.status is TaskStatus.HUMAN_REVIEW
    assert bus.task_queue.qsize() == 0

    # A second loop pass cannot duplicate the review record or reintroduce the
    # task into circulation.
    await bus._tick()
    review_lines = Path(ring_config.off_ramp.human_review_queue).read_text().splitlines()
    assert len(review_lines) == 1
    assert str(task.task_id) in review_lines[0]
    await bus.checkpoint_manager.close()


@pytest.mark.asyncio
async def test_terminal_delivery_failure_marks_failed_without_requeue(
    ring_config, tmp_path
) -> None:
    """A broken terminal sink must not make an off-ramped task circulate forever."""
    ring_config.bus.convergence_threshold = 1
    ring_config.off_ramp.output_dir = None
    ring_config.off_ramp.file_sink = str(tmp_path)  # a directory, not a file
    bus = RingBus(ring_config)
    for name in ("station_a", "station_b", "station_c"):
        bus.register_station(FakePassStation(name))

    task = RingTask(payload=TaskPayload(content="sink failure"), next_station="station_a")
    await bus.inject_task(task)
    await bus._tick()

    assert task.status is TaskStatus.FAILED
    assert bus.task_queue.qsize() == 0
    assert len(task.history) == 1
    await bus.checkpoint_manager.close()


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


class ScoringStation(AbstractStation):
    """A judge that fails with a fixed (or rising) score."""

    def __init__(self, name: str, scores: list[float]) -> None:
        super().__init__(name)
        self.scores = scores
        self.calls = 0

    async def process(self, task: RingTask) -> Checkpoint:
        score = self.scores[min(self.calls, len(self.scores) - 1)]
        self.calls += 1
        return Checkpoint(station=self.name, verdict=Verdict.FAIL,
                          reason=f"score {score}", score=score)


@pytest.mark.asyncio
async def test_flat_score_off_ramps_instead_of_circulating_forever(ring_config) -> None:
    """The bug: a task the judge keeps failing never advanced turn_count.

    It now leaves the ring once its best score stops improving.
    """
    ring_config.bus.stagnation_limit = 3
    bus = RingBus(ring_config)
    judge = ScoringStation("station_a", [0.4])  # never improves
    bus.register_station(judge)
    bus.register_station(FakePassStation("station_b"))
    bus.register_station(FakePassStation("station_c"))

    task = RingTask(payload=TaskPayload(content="x"), next_station="station_a")
    await bus.inject_task(task)
    for _ in range(40):
        await bus._tick()

    assert task.status is TaskStatus.OFF_RAMPED
    # First score sets the baseline, then three checks without improvement.
    assert judge.calls == 4
    await bus.checkpoint_manager.close()


@pytest.mark.asyncio
async def test_improving_score_keeps_circulating(ring_config) -> None:
    """Improvement resets the counter, so a task making progress is not cut off."""
    ring_config.bus.stagnation_limit = 2
    bus = RingBus(ring_config)
    judge = ScoringStation("station_a", [0.1, 0.3, 0.5, 0.7, 0.9])
    bus.register_station(judge)
    bus.register_station(FakePassStation("station_b"))
    bus.register_station(FakePassStation("station_c"))

    task = RingTask(payload=TaskPayload(content="x"), next_station="station_a")
    await bus.inject_task(task)
    for _ in range(5):
        await bus._tick()

    assert task.status is TaskStatus.CIRCULATING
    assert judge.calls == 5
    await bus.checkpoint_manager.close()


@pytest.mark.asyncio
async def test_failing_task_advances_turns_and_hits_max(ring_config) -> None:
    """Returning to the entry station on FAIL completes a lap, so max_turns applies."""
    ring_config.bus.stagnation_limit = 0  # isolate the turn-counting fix
    ring_config.bus.max_turns = 3
    bus = RingBus(ring_config)
    bus.register_station(ScoringStation("station_a", [0.4]))
    bus.register_station(FakePassStation("station_b"))
    bus.register_station(FakePassStation("station_c"))

    task = RingTask(payload=TaskPayload(content="x"), next_station="station_a")
    await bus.inject_task(task)
    for _ in range(30):
        await bus._tick()

    assert task.turn_count >= 3
    assert task.status is TaskStatus.OFF_RAMPED
    await bus.checkpoint_manager.close()
