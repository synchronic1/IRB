"""Core RingBus runtime — the always-on inference loop."""

from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from typing import Any

import structlog

from .checkpoint import CheckpointManager
from .config import BusConfig, RingConfig
from .metrics import MetricsCollector
from .off_ramp import OffRampManager
from .station import Station
from .task import Checkpoint, OffRampedTask, RingTask, TaskStatus, Verdict

logger = structlog.get_logger("irb.core")

# What each built-in station does, keyed by class name. Surfaced in the
# dashboard legend and the agent contract so the ring's vocabulary is
# discoverable rather than folklore.
STATION_ROLES = {
    "InputGuardStation": (
        "Validates a task as it enters the ring — shape and size checks. "
        "Rejects malformed work before any inference is spent on it."
    ),
    "LLMStation": (
        "Sends the task payload to a model and replaces the payload with the "
        "reply. This is where inference happens, and where the payload is "
        "consumed: only the system prompt survives a lap."
    ),
    "JudgeStation": (
        "Scores the current payload against criteria and passes or fails it. "
        "A FAIL sends the task back for another lap instead of off-ramping."
    ),
    "ConvergenceGuardStation": (
        "Watches whether the payload has stopped changing. Stability across "
        "the configured window is what lets a task leave the ring."
    ),
    "OutputGuardStation": (
        "Final validation before a task off-ramps — the last gate between "
        "circulation and delivery."
    ),
    "ToolStation": (
        "Calls a Python function instead of a model. Deterministic work: "
        "parsing, lookups, transforms."
    ),
    "RSIStation": (
        "Recursive self-improvement. Mutates the task's own scaffolding — "
        "prompt, tool plan, reflection — and re-inserts it for validation."
    ),
}


class RingBus:
    """
    The Inference Ring Bus runtime.

    Tasks circulate through stations in a configured ring topology.
    Each task carries a checkpoint history. Tasks exit (off-ramp) only
    when validation passes and convergence is detected.
    """

    def __init__(self, config: RingConfig, ring_id: str = "default",
                 name: str | None = None) -> None:
        self.config = config
        self.ring_id = ring_id
        self.name = name or ring_id
        self.created_at = time.time()
        self.bus_config: BusConfig = config.bus
        self.stations: dict[str, Station] = {}
        self.ring_order: list[str] = list(config.ring_topology)
        self.task_queue: asyncio.Queue[RingTask] = asyncio.Queue()
        self.running = False
        self._shutdown_event = asyncio.Event()

        # Support components
        self.checkpoint_manager = CheckpointManager(config.store)
        self.off_ramp = OffRampManager(
            file_sink=config.off_ramp.file_sink,
            human_review_queue=config.off_ramp.human_review_queue,
            output_dir=config.off_ramp.output_dir,
            output_format=config.off_ramp.output_format,
            output_per_ring=config.off_ramp.output_per_ring,
            ring_id=ring_id,
        )
        self.metrics = MetricsCollector(enabled=config.metrics.enabled)
        self.started_at: float | None = None

        # In-flight tracking
        self._in_flight: set[str] = set()
        self._task_registry: dict[str, RingTask] = {}
        self._registry_lock = asyncio.Lock()

        # Convergence tracking: task_id → deque of recent hashes
        self._convergence_window: dict[str, deque[str]] = {}

        # Stagnation tracking: task_id → (best score seen, scored checkpoints
        # since it last improved).
        self._score_progress: dict[str, tuple[float, int]] = {}

        # Live trace: task_id → recent events, for watching a task move
        # through the ring. Bounded per task so memory stays flat.
        self._traces: dict[str, deque[dict[str, Any]]] = {}
        self._trace_seq: dict[str, int] = {}

        # Human-review delivery is terminal and must happen at most once per
        # task, even when a snapshot races with the station loop.
        self._human_review_queued: set[str] = set()

        logger.info(
            "ring_bus_initialized",
            stations=self.ring_order,
            max_turns=self.bus_config.max_turns,
            tick_interval_ms=self.bus_config.tick_interval_ms,
        )

    # ------------------------------------------------------------------
    # Station registration
    # ------------------------------------------------------------------
    def register_station(self, station: Station) -> None:
        """Register a station on the bus."""
        self.stations[station.name] = station
        logger.info("station_registered", name=station.name, type=type(station).__name__)

    def unregister_station(self, name: str) -> None:
        """Remove a station from the bus."""
        if name in self.stations:
            del self.stations[name]
            logger.info("station_unregistered", name=name)

    def add_station(self, name: str, spec: dict[str, Any], position: int | None = None) -> int:
        """Build a station from a spec and splice it into the running ring.

        Returns the index it occupies. Tasks already in flight keep their
        `next_station`, so they rejoin the new order on their next hop.
        """
        from .factory import StationBuildError, build_station

        if not name or not name.replace("_", "").replace("-", "").isalnum():
            raise StationBuildError(
                "station name must be alphanumeric, with underscores or hyphens"
            )
        if name in self.stations:
            raise StationBuildError(f"station '{name}' already exists on this ring")

        station = build_station(name, spec)
        index = len(self.ring_order) if position is None else max(0, min(position, len(self.ring_order)))
        self.ring_order.insert(index, name)
        self.config.stations[name] = dict(spec)
        self.register_station(station)
        logger.info("station_added", ring=self.ring_id, name=name,
                    type=spec.get("type"), position=index)
        return index

    def remove_station(self, name: str) -> None:
        """Take a station out of the ring.

        Refuses to leave fewer than two stations, which is the minimum a ring
        can route around.
        """
        from .factory import StationBuildError

        if name not in self.stations:
            raise LookupError(f"unknown station '{name}'")
        if len(self.ring_order) <= 2:
            raise StationBuildError("a ring needs at least two stations")

        self.ring_order = [s for s in self.ring_order if s != name]
        self.config.stations.pop(name, None)
        self.unregister_station(name)

        # Anything pointing at the removed station is rerouted to the entry
        # point rather than being stranded mid-ring.
        for task in self._task_registry.values():
            if task.next_station == name:
                task.next_station = self.ring_order[0]
        logger.info("station_removed", ring=self.ring_id, name=name)

    # ------------------------------------------------------------------
    # Task lifecycle
    # ------------------------------------------------------------------
    async def inject_task(self, task: RingTask) -> None:
        """Inject a new task onto the ring bus."""
        if task.next_station not in self.stations:
            task.next_station = self.ring_order[0]
        async with self._registry_lock:
            self._task_registry[str(task.task_id)] = task
        await self.task_queue.put(task)
        self.metrics.counter("irb_tasks_injected", 1)
        self._trace(task, "injected", station=task.next_station,
                    detail=f"{len(task.payload.content)} chars")
        logger.info("task_injected", task_id=str(task.task_id), next_station=task.next_station)

    async def snapshot_task(self, task_id: str) -> RingTask | None:
        """Mark a circulating task for human review.

        The queue may already contain the task, or a station may currently be
        processing it. The loop checks the status at both boundaries and
        queues the review record exactly once when it reaches a safe point.
        """
        async with self._registry_lock:
            task = self._task_registry.get(task_id)
            if task is None:
                return None
            if task.status is TaskStatus.CIRCULATING:
                task.status = TaskStatus.HUMAN_REVIEW
            return task

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------
    async def run(self) -> None:
        """Start the continuous ring bus loop."""
        self.running = True
        self.started_at = time.time()
        logger.info("ring_bus_started")

        try:
            while self.running and not self._shutdown_event.is_set():
                await self._tick()
        except asyncio.CancelledError:
            logger.info("ring_bus_cancelled")
        finally:
            self.running = False
            logger.info("ring_bus_stopped")

    async def _tick(self) -> None:
        """Single iteration of the bus loop."""
        # Wait for a task (with timeout to allow periodic checks)
        try:
            task = await asyncio.wait_for(
                self.task_queue.get(),
                timeout=self.bus_config.tick_interval_ms / 1000.0,
            )
        except asyncio.TimeoutError:
            return

        if task.status is TaskStatus.HUMAN_REVIEW:
            try:
                await self._queue_human_review(task)
            except Exception as exc:
                task.status = TaskStatus.FAILED
                logger.exception(
                    "human_review_delivery_error",
                    task_id=str(task.task_id),
                    error=str(exc),
                )
            return
        if task.status is not TaskStatus.CIRCULATING:
            return

        task_id = str(task.task_id)
        self._in_flight.add(task_id)
        task.current_station_start = asyncio.get_event_loop().time()

        try:
            await self._process_task(task)
        except Exception as exc:
            if task.status is not TaskStatus.CIRCULATING:
                # Terminal delivery must never put a task back into the ring.
                # A failed sink is not a successful human-review/off-ramp
                # delivery, so expose the failure without re-queueing it.
                task.status = TaskStatus.FAILED
                logger.exception(
                    "terminal_task_processing_error",
                    task_id=task_id,
                    status=task.status.value,
                    error=str(exc),
                )
                return
            logger.exception(
                "task_processing_error",
                task_id=task_id,
                station=task.next_station,
                error=str(exc),
            )
            # Emit a FAIL checkpoint and re-queue for retry
            task.add_checkpoint(
                Checkpoint(
                    station="ring_bus",
                    verdict=Verdict.FAIL,
                    reason=f"Unhandled exception: {exc}",
                    retry_station=self._default_retry_station(task),
                )
            )
            await self._requeue(task)
        finally:
            self._in_flight.discard(task_id)

    async def _process_task(self, task: RingTask) -> None:
        """Route a task to its next station and handle the checkpoint."""
        station_name = task.next_station
        station = self.stations.get(station_name)

        if station is None:
            logger.warning("station_not_found", station=station_name, task_id=str(task.task_id))
            task.add_checkpoint(
                Checkpoint(
                    station=station_name,
                    verdict=Verdict.FAIL,
                    reason=f"Station '{station_name}' not found on bus",
                    retry_station=self._default_retry_station(task),
                )
            )
            await self._requeue(task)
            return

        # Process
        logger.debug(
            "task_entering_station",
            task_id=str(task.task_id),
            station=station_name,
            turn_count=task.turn_count,
        )

        self._trace(task, "station_enter", station=station_name,
                    detail=type(station).__name__)
        started = time.monotonic()
        checkpoint = await station.process(task)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        task.add_checkpoint(checkpoint)

        verdict = checkpoint.verdict.value
        self._trace(
            task, "station_exit",
            level="warn" if verdict == "FAIL" else "info",
            station=station_name, verdict=verdict, elapsed_ms=elapsed_ms,
            score=checkpoint.score, detail=checkpoint.reason,
        )

        # A snapshot may have arrived while the station awaited an external
        # model or tool. Finish this checkpoint, queue review, and do not route
        # the task onward.
        if task.status is TaskStatus.HUMAN_REVIEW:
            await self._queue_human_review(task)
            return
        if task.status is not TaskStatus.CIRCULATING:
            return

        # A stagnating task must leave the ring regardless of verdict: on the
        # FAIL path it would otherwise never advance turn_count and so never
        # reach max_turns.
        if self._is_stagnant(task, checkpoint):
            await self._off_ramp(task, reason="stagnation")
            return

        logger.debug(
            "task_exited_station",
            task_id=str(task.task_id),
            station=station_name,
            verdict=checkpoint.verdict.value,
        )

        # Route based on verdict
        if checkpoint.verdict == Verdict.PASS:
            await self._handle_pass(task, station_name)
        elif checkpoint.verdict == Verdict.FAIL:
            await self._handle_fail(task, checkpoint)
        elif checkpoint.verdict == Verdict.HUMAN_REVIEW:
            await self._handle_human_review(task, checkpoint)

    async def _handle_pass(self, task: RingTask, current_station: str) -> None:
        """Handle a PASS checkpoint: advance to next station or off-ramp."""
        # Advance ring pointer
        next_station = self._next_station(current_station)
        task.next_station = next_station

        # Increment turn count when we complete a full lap
        if next_station == self.ring_order[0]:
            task.turn_count += 1
            logger.debug(
                "task_completed_turn",
                task_id=str(task.task_id),
                turn_count=task.turn_count,
            )
            self.metrics.counter("irb_task_turns", 1)

        # Check convergence
        if self._has_converged(task):
            await self._off_ramp(task, reason="convergence")
            return

        # Check max turns
        if task.turn_count >= self.bus_config.max_turns:
            logger.warning(
                "task_max_turns_reached",
                task_id=str(task.task_id),
                max_turns=self.bus_config.max_turns,
            )
            await self._off_ramp(task, reason="max_turns")
            return

        # Check expiry
        if task.is_expired():
            logger.warning("task_expired", task_id=str(task.task_id))
            task.status = TaskStatus.FAILED
            await self.off_ramp.handle_expired(task)
            return

        await self._requeue(task)

    async def _handle_fail(self, task: RingTask, checkpoint: Checkpoint) -> None:
        """Handle a FAIL checkpoint: route to retry station."""
        retry = checkpoint.retry_station or self._default_retry_station(task)
        task.next_station = retry
        logger.info(
            "task_failed_checkpoint",
            task_id=str(task.task_id),
            station=checkpoint.station,
            reason=checkpoint.reason,
            retry_station=retry,
        )
        self.metrics.counter("irb_checkpoints_failed", 1, tags={"station": checkpoint.station})
        self._trace(task, "retry", level="warn", station=checkpoint.station,
                    detail=f"routed back to {retry}")

        # Returning to the entry station completes a lap just as a PASS does.
        # Without this a task the judge keeps failing sat at turn_count 0 and
        # never reached max_turns.
        if retry == self.ring_order[0]:
            task.turn_count += 1
            self.metrics.counter("irb_task_turns", 1)
            if task.turn_count >= self.bus_config.max_turns:
                logger.warning(
                    "task_max_turns_reached",
                    task_id=str(task.task_id),
                    max_turns=self.bus_config.max_turns,
                )
                await self._off_ramp(task, reason="max_turns")
                return

        if task.is_expired():
            logger.warning("task_expired", task_id=str(task.task_id))
            task.status = TaskStatus.FAILED
            await self.off_ramp.handle_expired(task)
            return

        await self._requeue(task)

    def _is_stagnant(self, task: RingTask, checkpoint: Checkpoint) -> bool:
        """True when the task's best score has stopped improving.

        Only scored checkpoints count, so unscored guards never push a task
        toward the limit.
        """
        limit = self.bus_config.stagnation_limit
        if limit <= 0 or checkpoint.score is None:
            return False

        key = str(task.task_id)
        best, stalled = self._score_progress.get(key, (float("-inf"), 0))
        if checkpoint.score > best + self.bus_config.stagnation_epsilon:
            self._score_progress[key] = (checkpoint.score, 0)
            return False

        stalled += 1
        self._score_progress[key] = (best, stalled)
        if stalled < limit:
            return False

        logger.warning(
            "task_stagnated",
            task_id=key,
            best_score=None if best == float("-inf") else best,
            latest_score=checkpoint.score,
            checks_without_improvement=stalled,
        )
        self.metrics.counter("irb_tasks_stagnated", 1)
        return True

    async def _handle_human_review(self, task: RingTask, checkpoint: Checkpoint) -> None:
        """Handle a HUMAN_REVIEW checkpoint: remove from circulation."""
        task.status = TaskStatus.HUMAN_REVIEW
        logger.info(
            "task_queued_for_human_review",
            task_id=str(task.task_id),
            station=checkpoint.station,
            reason=checkpoint.reason,
        )
        await self._queue_human_review(task)

    async def _queue_human_review(self, task: RingTask) -> None:
        """Write a human-review record once for a terminal task."""
        key = str(task.task_id)
        async with self._registry_lock:
            if key in self._human_review_queued:
                return
            self._human_review_queued.add(key)
        self.metrics.counter("irb_tasks_human_review", 1)
        try:
            await self.off_ramp.handle_human_review(task)
        except Exception:
            async with self._registry_lock:
                self._human_review_queued.discard(key)
            raise

    async def _requeue(self, task: RingTask) -> None:
        """Put a task back onto the queue for continued circulation."""
        if task.status is not TaskStatus.CIRCULATING:
            return
        await self.task_queue.put(task)
        self.metrics.gauge("irb_queue_depth", self.task_queue.qsize())

    async def _off_ramp(self, task: RingTask, reason: str) -> None:
        """Remove a task from the ring and send it to the off-ramp."""
        if task.status is not TaskStatus.CIRCULATING:
            return
        task.status = TaskStatus.OFF_RAMPED
        self._trace(task, "off_ramp", level="success", detail=reason,
                    station=task.next_station)
        logger.info(
            "task_off_ramped",
            task_id=str(task.task_id),
            reason=reason,
            total_turns=task.turn_count,
            history_len=len(task.history),
        )
        self.metrics.counter("irb_tasks_off_ramped", 1, tags={"reason": reason})

        off_ramped = OffRampedTask(
            task_id=task.task_id,
            payload=task.payload,
            final_output=task.payload.content,
            history=task.history,
            total_turns=task.turn_count,
            rsi_mutations=task.rsi_mutations,
        )
        destination = self.off_ramp.output_path(off_ramped)
        if destination is not None:
            task.output_path = str(destination)
        await self.off_ramp.deliver(off_ramped)

        # Persist checkpoint history
        await self.checkpoint_manager.save_history(task.task_id, task.history)

        # Clean up per-task tracking
        self._convergence_window.pop(str(task.task_id), None)
        self._score_progress.pop(str(task.task_id), None)

    # ------------------------------------------------------------------
    # Routing helpers
    # ------------------------------------------------------------------
    def _next_station(self, current: str) -> str:
        """Return the next station in the ring."""
        try:
            idx = self.ring_order.index(current)
        except ValueError:
            # Station not in ring order — default to first
            return self.ring_order[0]
        return self.ring_order[(idx + 1) % len(self.ring_order)]

    def _default_retry_station(self, task: RingTask) -> str:
        """Determine the default retry station for a failed task."""
        # Default: go back to the first station for a fresh pass
        # In practice this could be smarter (e.g., retry the same station)
        return self.ring_order[0]

    def _has_converged(self, task: RingTask) -> bool:
        """Check if the task output has stabilized across turns."""
        threshold = self.bus_config.convergence_threshold
        if threshold <= 0:
            return False

        current_hash = task.compute_hash()
        window = self._convergence_window.setdefault(str(task.task_id), deque(maxlen=threshold + 1))
        window.append(current_hash)

        # Need at least `threshold` consecutive stable hashes
        if len(window) < threshold:
            return False

        # All hashes in the window must be identical
        return len(set(window)) == 1

    # ------------------------------------------------------------------
    # Status / introspection
    # ------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        """Return current bus status for CLI/API."""
        by_status: dict[str, int] = {}
        for task in self._task_registry.values():
            by_status[task.status.value] = by_status.get(task.status.value, 0) + 1
        return {
            "running": self.running,
            "stations": list(self.stations.keys()),
            "ring_order": self.ring_order,
            "queue_depth": self.task_queue.qsize(),
            "in_flight": len(self._in_flight),
            "total_tasks_ever": len(self._task_registry),
            "tasks_by_status": by_status,
            "uptime_seconds": (time.time() - self.started_at) if self.started_at else 0,
            "max_turns": self.bus_config.max_turns,
            "tick_interval_ms": self.bus_config.tick_interval_ms,
        }

    def describe_stations(self) -> list[dict[str, Any]]:
        """Describe each station: role, inference target, and what a caller may override.

        This is the index behind both the dashboard legend and the agent
        contract — it is derived from the live ring, so it cannot drift from
        what the bus is actually running.
        """
        described = []
        for name in self.ring_order:
            station = self.stations.get(name)
            kind = type(station).__name__ if station else "Unregistered"
            entry: dict[str, Any] = {
                "name": name,
                "type": kind,
                "role": STATION_ROLES.get(kind, "Custom station."),
                "registered": station is not None,
            }
            if station is not None:
                overridable = getattr(station, "OVERRIDABLE", ())
                if overridable:
                    entry["overridable"] = list(overridable)
                if getattr(station, "model", None):
                    entry["model"] = station.model
                if getattr(station, "allowed_models", None):
                    entry["allowed_models"] = station.allowed_models
                if getattr(station, "timeout", None) is not None:
                    entry["timeout_seconds"] = station.timeout
            described.append(entry)
        return described

    async def station_models(self, name: str) -> list[str]:
        """Models the named station's endpoint serves. Raises LookupError if absent."""
        station = self.stations.get(name)
        if station is None:
            raise LookupError(f"unknown station '{name}'")
        lister = getattr(station, "available_models", None)
        if lister is None:
            return []
        return await lister()

    def set_station_model(self, name: str, model: str) -> str:
        """Retarget a station's default model for every subsequent task.

        In-memory only: the change lasts until the process restarts, so
        irb.yaml stays the source of truth on boot.
        """
        station = self.stations.get(name)
        if station is None:
            raise LookupError(f"unknown station '{name}'")
        setter = getattr(station, "set_model", None)
        if setter is None:
            raise ValueError(f"station '{name}' runs no inference")
        previous = getattr(station, "model", None)
        setter(model)
        logger.info("station_model_changed", station=name, previous=previous, model=model)
        self.metrics.counter("irb_station_model_changed", 1, tags={"station": name})
        return previous or ""

    def validate_overrides(self, overrides: Any) -> list[str]:
        """Return human-readable reasons the overrides are unusable, if any.

        Checked at injection so a caller learns immediately, rather than the
        task failing several stations into the ring.
        """
        if not isinstance(overrides, dict):
            return ["'overrides' must be a JSON object keyed by station name"]

        errors: list[str] = []
        for station_name, settings in overrides.items():
            station = self.stations.get(station_name)
            if station is None:
                errors.append(
                    f"unknown station '{station_name}'; ring has {', '.join(self.ring_order)}"
                )
                continue
            if not isinstance(settings, dict):
                errors.append(f"overrides for '{station_name}' must be a JSON object")
                continue

            overridable = getattr(station, "OVERRIDABLE", ())
            if not overridable:
                errors.append(f"station '{station_name}' takes no inference overrides")
                continue

            for key, value in settings.items():
                if key not in overridable:
                    errors.append(
                        f"'{station_name}.{key}' is not overridable; "
                        f"allowed: {', '.join(overridable)}"
                    )
                    continue
                if key == "model":
                    if not isinstance(value, str) or not value.strip():
                        errors.append(f"'{station_name}.model' must be a non-empty string")
                        continue
                    allowed = getattr(station, "allowed_models", None)
                    if allowed and value not in allowed:
                        errors.append(
                            f"model '{value}' is not permitted at '{station_name}'; "
                            f"allowed: {', '.join(allowed)}"
                        )
                elif key == "temperature":
                    if (
                        isinstance(value, bool)
                        or not isinstance(value, (int, float))
                        or not math.isfinite(value)
                        or not 0.0 <= value <= 2.0
                    ):
                        errors.append(
                            f"'{station_name}.temperature' must be a finite number between 0 and 2"
                        )
                elif key == "max_tokens":
                    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                        errors.append(f"'{station_name}.max_tokens' must be a positive integer")
                elif key == "system_prompt":
                    if not isinstance(value, str):
                        errors.append(f"'{station_name}.system_prompt' must be a string")
                elif key == "criteria":
                    if (
                        not isinstance(value, list)
                        or not value
                        or any(not isinstance(item, str) or not item.strip() for item in value)
                    ):
                        errors.append(
                            f"'{station_name}.criteria' must be a non-empty list of strings"
                        )
                elif key == "threshold":
                    if (
                        isinstance(value, bool)
                        or not isinstance(value, (int, float))
                        or not math.isfinite(value)
                        or not 0.0 <= value <= 1.0
                    ):
                        errors.append(
                            f"'{station_name}.threshold' must be a finite number between 0 and 1"
                        )
        return errors

    # ------------------------------------------------------------------
    # Live trace
    # ------------------------------------------------------------------
    def _trace(self, task: RingTask, event: str, level: str = "info", **fields: Any) -> None:
        """Record one step of a task's journey through the ring.

        This is the runtime's own narration — what the dashboard replays as a
        terminal. It is deliberately separate from checkpoint history, which
        records verdicts; a trace also captures entries, timings, models, and
        routing decisions that never become checkpoints.
        """
        limit = self.bus_config.trace_limit
        if limit <= 0:
            return
        key = str(task.task_id)
        buffer = self._traces.get(key)
        if buffer is None:
            buffer = self._traces.setdefault(key, deque(maxlen=limit))
        # Sequence numbers are monotonic per task and survive eviction, so a
        # client polling with `since` never re-reads or skips an event.
        self._trace_seq[key] = self._trace_seq.get(key, 0) + 1
        buffer.append({
            "seq": self._trace_seq[key],
            "ts": time.time(),
            "event": event,
            "level": level,
            "turn": task.turn_count,
            **fields,
        })

    def get_trace(self, task_id: str, since: int = 0) -> dict[str, Any] | None:
        """Return a task's trace events, oldest first.

        `since` is the last sequence number the caller has seen, so polling
        returns only what is new.
        """
        if task_id not in self._task_registry:
            return None
        events = [e for e in self._traces.get(task_id, ()) if e["seq"] > since]
        return {
            "task_id": task_id,
            "latest_seq": self._trace_seq.get(task_id, 0),
            "retained": len(self._traces.get(task_id, ())),
            "dropped": max(0, self._trace_seq.get(task_id, 0) - len(self._traces.get(task_id, ()))),
            "events": events,
        }

    def _task_summary(self, task: RingTask) -> dict[str, Any]:
        """Compact task view for list endpoints."""
        last = task.history[-1] if task.history else None
        return {
            "task_id": str(task.task_id),
            "status": task.status.value,
            "turn_count": task.turn_count,
            "next_station": task.next_station,
            "content": task.payload.content,
            "created_at": task.created_at.isoformat(),
            "metadata": task.payload.metadata,
            "overrides": task.overrides,
            "output_path": task.output_path,
            "checkpoints": len(task.history),
            "last_verdict": last.verdict.value if last else None,
            "last_station": last.station if last else None,
        }

    def list_tasks(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return recent tasks, newest first."""
        tasks = sorted(
            self._task_registry.values(),
            key=lambda t: t.created_at,
            reverse=True,
        )
        return [self._task_summary(t) for t in tasks[:limit]]

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        """Return full detail for a single task, including checkpoint history."""
        task = self._task_registry.get(task_id)
        if task is None:
            return None
        detail = self._task_summary(task)
        detail["history"] = [
            {
                "station": cp.station,
                "timestamp": cp.timestamp.isoformat(),
                "verdict": cp.verdict.value,
                "reason": cp.reason,
                "retry_station": cp.retry_station,
                "score": cp.score,
                "payload_hash": cp.payload_hash,
            }
            for cp in task.history
        ]
        detail["rsi_mutations"] = [m.model_dump(mode="json") for m in task.rsi_mutations]
        return detail
