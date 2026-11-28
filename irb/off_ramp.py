"""Off-ramp delivery — tasks exiting the Inference Ring Bus."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import structlog

from .task import OffRampedTask, RingTask

logger = structlog.get_logger("irb.off_ramp")

# The only document formats a task may name. Anything else falls back to the
# configured default, so a task cannot choose an executable extension.
DOCUMENT_SUFFIXES = frozenset({"md", "markdown", "txt", "json"})


class OffRampManager:
    """
    Handles tasks that have exited the ring bus.

    Supports multiple backends:
    - stdout / file sink
    - SQLite archive
    - HTTP webhook
    - Human review queue
    """

    def __init__(
        self,
        file_sink: str | None = "data/off_ramped.jsonl",
        human_review_queue: str | None = "data/human_review.jsonl",
        output_dir: str | None = "data/output",
        output_format: str = "md",
        output_per_ring: bool = True,
        ring_id: str = "default",
    ) -> None:
        self.file_sink = Path(file_sink) if file_sink else None
        self.human_review_queue = Path(human_review_queue) if human_review_queue else None
        # Resolved once so confinement checks compare against a stable root.
        self.output_dir = Path(output_dir).expanduser().resolve() if output_dir else None
        self.output_format = output_format
        self.output_per_ring = output_per_ring
        self.ring_id = ring_id

    def output_path(self, task: OffRampedTask) -> Path | None:
        """Where this task's document will be written.

        A task may name its own path at injection, but only inside the
        configured output directory and only with a document extension;
        otherwise it lands under the configured output directory, in a
        per-ring subdirectory.
        """
        metadata = task.payload.metadata or {}
        override = metadata.get("output_path")
        if override:
            confined = self._confined_path(override)
            if confined is not None:
                return confined
            # Never honour an escape attempt: fall through to the safe default.
            logger.warning(
                "output_path_override_rejected",
                task_id=str(task.task_id),
                requested=str(override),
            )
        if not self.output_dir:
            return None

        directory = self.output_dir / self.ring_id if self.output_per_ring else self.output_dir
        stamp = task.off_ramped_at.strftime("%Y%m%d-%H%M%S")
        suffix = self._safe_suffix(metadata.get("output_format"))
        return directory / f"{stamp}-{str(task.task_id)[:8]}.{suffix}"

    def _confined_path(self, override: Any) -> Path | None:
        """Resolve a task-named path, or None if it leaves the output directory."""
        if self.output_dir is None:
            return None
        candidate = Path(str(override)).expanduser()
        if not candidate.is_absolute():
            candidate = self.output_dir / candidate
        try:
            resolved = candidate.resolve()
        except OSError:
            return None
        # resolve() follows symlinks, so this also rejects symlink escapes.
        if not resolved.is_relative_to(self.output_dir):
            return None
        if resolved.suffix.lstrip(".").lower() not in DOCUMENT_SUFFIXES:
            return None
        return resolved

    def _safe_suffix(self, requested: Any) -> str:
        """A document extension from the allowlist, or the configured default."""
        suffix = str(requested).lstrip(".").lower() if requested else ""
        return suffix if suffix in DOCUMENT_SUFFIXES else self.output_format

    async def deliver(self, task: OffRampedTask) -> None:
        """Deliver an off-ramped task to configured sinks."""
        record = self._serialize(task)
        logger.info("task_off_ramped", task_id=str(task.task_id), turns=task.total_turns)

        destination = self.output_path(task)
        if destination is not None:
            try:
                await self._write_document(destination, task)
                record["output_path"] = str(destination)
                logger.info("task_output_written", task_id=str(task.task_id), path=str(destination))
            except OSError as exc:
                # A bad output path must not cost the task its machine record.
                logger.error(
                    "task_output_write_failed",
                    task_id=str(task.task_id), path=str(destination), error=str(exc),
                )
                record["output_error"] = str(exc)

        if self.file_sink:
            await self._append_jsonl(self.file_sink, record)

    async def _write_document(self, path: Path, task: OffRampedTask) -> None:
        suffix = path.suffix.lstrip(".").lower()
        if suffix == "json":
            body = json.dumps(self._serialize(task), indent=2, default=str)
        elif suffix in ("md", "markdown"):
            body = self._render_markdown(task)
        else:
            body = task.final_output
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, self._sync_write, path, body)

    def _sync_write(self, path: Path, body: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Write then rename so a reader never sees a half-written document.
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_text(body, encoding="utf-8")
        tmp.replace(path)

    def _render_markdown(self, task: OffRampedTask) -> str:
        """The task's output as a document, with its provenance in frontmatter."""
        scored = [cp for cp in task.history if cp.score is not None]
        meta = task.payload.metadata or {}

        lines = [
            "---",
            f"task_id: {task.task_id}",
            f"ring: {self.ring_id}",
            f"off_ramped_at: {task.off_ramped_at.isoformat()}",
            f"turns: {task.total_turns}",
            f"checkpoints: {len(task.history)}",
        ]
        if scored:
            lines.append(f"final_score: {scored[-1].score}")
            lines.append(f"best_score: {max(cp.score for cp in scored)}")
        if meta:
            lines.append("metadata:")
            for key, value in meta.items():
                lines.append(f"  {key}: {json.dumps(value, default=str)}")
        lines += ["---", "", task.final_output.rstrip(), ""]

        if task.history:
            lines += ["", "---", "", "## Checkpoint history", ""]
            lines.append("| station | verdict | score | reason |")
            lines.append("|---|---|---|---|")
            for cp in task.history:
                reason = (cp.reason or "").replace("|", "\\|").replace("\n", " ")
                score = "" if cp.score is None else f"{cp.score:.2f}"
                lines.append(f"| {cp.station} | {cp.verdict.value} | {score} | {reason[:120]} |")
            lines.append("")
        return "\n".join(lines)

    async def handle_human_review(self, task: RingTask) -> None:
        """Queue a task for human review."""
        record = {
            "task_id": str(task.task_id),
            "payload": task.payload.model_dump(),
            "history": [cp.model_dump() for cp in task.history],
            "queued_at": datetime.now(timezone.utc).isoformat(),
        }
        logger.info("task_human_review", task_id=str(task.task_id))

        if self.human_review_queue:
            await self._append_jsonl(self.human_review_queue, record)

    async def handle_expired(self, task: RingTask) -> None:
        """Handle a task that expired before off-ramping."""
        logger.warning("task_expired", task_id=str(task.task_id), turns=task.turn_count)
        # Could write to a dead-letter file

    async def _append_jsonl(self, path: Path, record: dict[str, Any]) -> None:
        """Append a JSON line to a file asynchronously."""
        path.parent.mkdir(parents=True, exist_ok=True)
        loop = asyncio.get_event_loop()
        line = json.dumps(record, default=str) + "\n"
        await loop.run_in_executor(None, self._sync_append, path, line)

    def _sync_append(self, path: Path, line: str) -> None:
        with path.open("a", encoding="utf-8") as f:
            f.write(line)

    def _serialize(self, task: OffRampedTask) -> dict[str, Any]:
        """Serialize an off-ramped task for storage."""
        return {
            "task_id": str(task.task_id),
            "payload": task.payload.model_dump(),
            "final_output": task.final_output,
            "history": [cp.model_dump() for cp in task.history],
            "total_turns": task.total_turns,
            "rsi_mutations": [m.model_dump() for m in task.rsi_mutations],
            "off_ramped_at": task.off_ramped_at.isoformat(),
        }
