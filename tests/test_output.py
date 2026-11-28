"""Tests for where an off-ramped task's document is written."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from irb.off_ramp import OffRampManager
from irb.task import Checkpoint, OffRampedTask, TaskPayload


def _task(content="# Spec\n\nBody text.", metadata=None) -> OffRampedTask:
    return OffRampedTask(
        task_id=uuid4(),
        payload=TaskPayload(content=content, metadata=metadata or {}),
        final_output=content,
        history=[
            Checkpoint(station="input_guard", verdict="PASS", reason="ok"),
            Checkpoint(station="judge", verdict="FAIL", reason="scores low", score=0.4),
            Checkpoint(station="judge", verdict="PASS", reason="scores ok", score=0.8),
        ],
        total_turns=2,
        off_ramped_at=datetime(2026, 8, 15, 12, 30, 0, tzinfo=UTC),
    )


@pytest.mark.asyncio
async def test_markdown_is_the_default_output(tmp_path) -> None:
    manager = OffRampManager(
        file_sink=str(tmp_path / "log.jsonl"),
        output_dir=str(tmp_path / "output"),
        ring_id="spec-refiner",
    )
    task = _task()
    await manager.deliver(task)

    written = list((tmp_path / "output" / "spec-refiner").glob("*.md"))
    assert len(written) == 1
    assert written[0].name.startswith("20260815-123000-")

    body = written[0].read_text()
    # Frontmatter carries provenance, the body is the document itself.
    assert body.startswith("---\n")
    assert f"task_id: {task.task_id}" in body
    assert "ring: spec-refiner" in body
    assert "turns: 2" in body
    assert "final_score: 0.8" in body
    assert "best_score: 0.8" in body
    assert "# Spec\n\nBody text." in body
    # Checkpoint history is appended as a table.
    assert "| judge | FAIL | 0.40 |" in body


@pytest.mark.asyncio
async def test_output_path_can_be_named_at_injection(tmp_path) -> None:
    target = tmp_path / "output" / "custom" / "my-spec.md"
    manager = OffRampManager(
        file_sink=None,
        output_dir=str(tmp_path / "output"),
        ring_id="default",
    )
    await manager.deliver(_task(metadata={"output_path": str(target)}))

    assert target.is_file()
    assert "# Spec" in target.read_text()
    # The default location is not also used.
    assert not (tmp_path / "output" / "default").exists()


@pytest.mark.asyncio
async def test_output_path_outside_the_output_dir_is_refused(tmp_path) -> None:
    """A task cannot choose a path outside the configured output directory."""
    outside = tmp_path / "escaped.md"
    manager = OffRampManager(
        file_sink=None,
        output_dir=str(tmp_path / "output"),
        ring_id="default",
    )
    await manager.deliver(_task(metadata={"output_path": str(outside)}))

    assert not outside.exists()
    written = list((tmp_path / "output" / "default").glob("*.md"))
    assert len(written) == 1


@pytest.mark.asyncio
async def test_output_format_cannot_choose_an_executable_suffix(tmp_path) -> None:
    manager = OffRampManager(
        file_sink=None, output_dir=str(tmp_path / "out"), ring_id="default"
    )
    path = manager.output_path(_task(metadata={"output_format": "py"}))
    assert path is not None
    assert path.suffix == ".md"


@pytest.mark.asyncio
async def test_format_can_be_overridden_per_task(tmp_path) -> None:
    manager = OffRampManager(
        file_sink=None, output_dir=str(tmp_path / "out"), ring_id="default"
    )
    await manager.deliver(_task(metadata={"output_format": "txt"}))

    written = list((tmp_path / "out" / "default").glob("*.txt"))
    assert len(written) == 1
    # Plain text is the payload alone, with no frontmatter.
    assert written[0].read_text().startswith("# Spec")


@pytest.mark.asyncio
async def test_per_ring_directories_can_be_flattened(tmp_path) -> None:
    manager = OffRampManager(
        file_sink=None, output_dir=str(tmp_path / "out"),
        output_per_ring=False, ring_id="whatever",
    )
    await manager.deliver(_task())
    assert list((tmp_path / "out").glob("*.md"))
    assert not (tmp_path / "out" / "whatever").exists()


@pytest.mark.asyncio
async def test_jsonl_log_records_the_document_path(tmp_path) -> None:
    """The machine log points at the document, so both stay usable."""
    import json

    log = tmp_path / "log.jsonl"
    manager = OffRampManager(
        file_sink=str(log), output_dir=str(tmp_path / "out"), ring_id="default"
    )
    await manager.deliver(_task())

    record = json.loads(log.read_text().strip())
    assert record["output_path"].endswith(".md")
    assert record["final_output"].startswith("# Spec")


@pytest.mark.asyncio
async def test_a_bad_output_path_does_not_lose_the_record(tmp_path) -> None:
    log = tmp_path / "log.jsonl"
    manager = OffRampManager(file_sink=str(log), output_dir=str(tmp_path / "out"))
    # A path inside the output directory whose parent is a file cannot be created.
    blocker = tmp_path / "out" / "blocker"
    blocker.parent.mkdir(parents=True, exist_ok=True)
    blocker.write_text("not a directory")
    await manager.deliver(_task(metadata={"output_path": str(blocker / "x.md")}))

    import json
    record = json.loads(log.read_text().strip())
    assert "output_error" in record
    assert record["final_output"].startswith("# Spec")


@pytest.mark.asyncio
async def test_output_can_be_disabled(tmp_path) -> None:
    manager = OffRampManager(file_sink=None, output_dir=None)
    task = _task()
    assert manager.output_path(task) is None
    await manager.deliver(task)  # must not raise


@pytest.mark.asyncio
async def test_judge_reports_an_empty_reply_instead_of_scoring_zero() -> None:
    """An exhausted token budget is a broken call, not a score of 0.0.

    Scoring it 0.0 failed every task and fed the bus a fake "no improvement"
    signal, which is how the judge appeared to work while never scoring.
    """
    from types import SimpleNamespace

    from irb.plugins.judge import JudgeStation
    from irb.task import RingTask

    station = JudgeStation(name="judge", endpoint="http://test/v1", model="m")

    class _Completions:
        async def create(self, **kwargs):
            assert kwargs["max_tokens"] == 2000  # not the old hardcoded 256
            return SimpleNamespace(choices=[SimpleNamespace(
                message=SimpleNamespace(content=""), finish_reason="length")])

    station.client = SimpleNamespace(chat=SimpleNamespace(completions=_Completions()))
    task = RingTask(payload=TaskPayload(content="x"), next_station="judge")

    checkpoint = await station.process(task)
    assert checkpoint.verdict.value == "FAIL"
    assert checkpoint.score is None  # no fake zero
    assert "budget" in checkpoint.reason
