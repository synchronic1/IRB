"""Tests for checkpoint persistence."""

from __future__ import annotations

import pytest

from irb.checkpoint import CheckpointManager
from irb.config import StoreConfig
from irb.task import Checkpoint


@pytest.mark.asyncio
async def test_save_and_load_history() -> None:
    config = StoreConfig(type="sqlite", path=":memory:", checkpoint_interval=1)
    mgr = CheckpointManager(config)

    checkpoints = [
        Checkpoint(station="a", verdict="PASS", score=0.82),
        Checkpoint(station="b", verdict="FAIL", reason="test"),
    ]
    from uuid import uuid4
    task_id = uuid4()
    await mgr.save_history(task_id, checkpoints)
    loaded = await mgr.load_history(task_id)
    assert len(loaded) == 2
    assert loaded[0].station == "a"
    assert loaded[0].score == 0.82
    assert loaded[1].verdict.value == "FAIL"
