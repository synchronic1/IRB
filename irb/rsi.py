"""Recursive Self-Improvement (RSI) station logic."""

from __future__ import annotations

import json
import os
from typing import Any

import structlog

from .station import AbstractStation
from .task import Checkpoint, Mutation, RingTask, TaskPayload

logger = structlog.get_logger("irb.rsi")


class RSIStation(AbstractStation):
    """
    Recursive Self-Improvement station.

    Receives tasks tagged for improvement, applies mutations
    (prompt rewrite, tool plan patch), and re-inserts them
    into the ring for empirical validation.
    """

    def __init__(
        self,
        name: str = "rsi_meta",
        endpoint: str | None = None,
        model: str | None = None,
        mutation_strategies: list[str] | None = None,
        max_mutations: int = 5,
        api_key: str | None = None,
        api_key_env: str | None = None,
    ) -> None:
        super().__init__(name)
        self.endpoint = endpoint
        self.model = model
        self.mutation_strategies = mutation_strategies or ["prompt_rewrite"]
        self.max_mutations = max_mutations
        if api_key_env:
            api_key = os.environ.get(api_key_env)
        self.api_key = api_key
        self._client = None

    async def process(self, task: RingTask) -> Checkpoint:
        """Apply an RSI mutation to the task and return PASS to continue circulation."""
        if len(task.rsi_mutations) >= self.max_mutations:
            logger.warning(
                "rsi_max_mutations_reached",
                task_id=str(task.task_id),
                count=len(task.rsi_mutations),
            )
            return self._pass(reason="max_mutations_reached")

        # Select mutation strategy
        strategy = self._select_strategy(task)
        mutation = await self._apply_mutation(task, strategy)

        if mutation:
            task.rsi_mutations.append(mutation)
            logger.info(
                "rsi_mutation_applied",
                task_id=str(task.task_id),
                strategy=strategy,
                description=mutation.description,
            )
            return self._pass(reason=f"applied_mutation:{strategy}")

        return self._pass(reason="no_mutation_applied")

    def _select_strategy(self, task: RingTask) -> str:
        """Select the best mutation strategy for this task."""
        # Simple round-robin; could be smarter (e.g., based on failure pattern)
        used = {m.strategy for m in task.rsi_mutations}
        for strategy in self.mutation_strategies:
            if strategy not in used:
                return strategy
        # All strategies used — cycle back to first
        return self.mutation_strategies[0]

    async def _apply_mutation(self, task: RingTask, strategy: str) -> Mutation | None:
        """Apply a mutation strategy to the task."""
        if strategy == "prompt_rewrite":
            return await self._mutate_prompt(task)
        elif strategy == "tool_plan_patch":
            return await self._mutate_tool_plan(task)
        elif strategy == "reflection":
            return await self._mutate_reflection(task)
        else:
            logger.warning("unknown_mutation_strategy", strategy=strategy)
            return None

    async def _mutate_prompt(self, task: RingTask) -> Mutation | None:
        """Rewrite the system/instruction prompt based on checkpoint history."""
        # Extract failure patterns from history
        failures = [cp for cp in task.history if cp.verdict.value == "FAIL"]
        if not failures:
            return None

        last_failure = failures[-1]
        original = task.payload.content

        # Simple heuristic: append a reflection note to the content
        # In production, this would call an LLM to rewrite the prompt
        reflection = (
            f"\n\n[Reflection: previous attempt failed at '{last_failure.station}'"
            f" with reason: {last_failure.reason}. Adjusting approach.]"
        )
        task.payload.content = original + reflection

        return Mutation(
            station=self.name,
            strategy="prompt_rewrite",
            description=f"Appended reflection based on failure at {last_failure.station}",
            diff=f"+ {reflection}",
        )

    async def _mutate_tool_plan(self, task: RingTask) -> Mutation | None:
        """Modify the tool execution plan embedded in task metadata."""
        plan = task.payload.metadata.get("tool_plan")
        if not plan:
            return None

        # Simple heuristic: mark the plan as revised
        task.payload.metadata["tool_plan_revised"] = True
        task.payload.metadata["tool_plan_version"] = task.payload.metadata.get("tool_plan_version", 0) + 1

        return Mutation(
            station=self.name,
            strategy="tool_plan_patch",
            description="Incremented tool plan revision",
            diff=json.dumps({"tool_plan_revised": True}, indent=2),
        )

    async def _mutate_reflection(self, task: RingTask) -> Mutation | None:
        """Add a structured reflection to task metadata."""
        reflections = task.payload.metadata.setdefault("reflections", [])
        reflection = {
            "turn": task.turn_count,
            "history_summary": f"{len(task.history)} checkpoints",
            "note": "Auto-generated reflection to guide next pass.",
        }
        reflections.append(reflection)

        return Mutation(
            station=self.name,
            strategy="reflection",
            description=f"Added reflection at turn {task.turn_count}",
            diff=json.dumps(reflection, indent=2),
        )
