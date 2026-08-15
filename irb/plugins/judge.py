"""LLM-as-a-Judge station for scoring task outputs."""

from __future__ import annotations

import json
import os
from typing import Any

import structlog
from openai import AsyncOpenAI

from ..station import ModelBackedStation
from ..task import Checkpoint, RingTask

logger = structlog.get_logger("irb.plugins.judge")


class JudgeStation(ModelBackedStation):
    """
    A station that evaluates task output quality using an LLM judge.

    Scores across configurable criteria (e.g., coherence, correctness, safety).
    Returns PASS if all scores exceed thresholds, FAIL otherwise.
    """

    def __init__(
        self,
        name: str,
        endpoint: str,
        model: str,
        criteria: list[str] | None = None,
        threshold: float = 0.7,
        timeout: int = 45,
        api_key: str | None = None,
        api_key_env: str | None = None,
        allowed_models: list[str] | None = None,
    ) -> None:
        super().__init__(name)
        self.model = model
        self.endpoint = endpoint
        self.criteria = criteria or ["coherence", "correctness"]
        self.threshold = threshold
        self.timeout = timeout
        # When set, a per-task model override must name one of these.
        self.allowed_models = list(allowed_models) if allowed_models else None

        if api_key_env:
            api_key = os.environ.get(api_key_env)
        resolved_key = api_key or "sk-no-key-required"

        self.client = AsyncOpenAI(
            base_url=endpoint,
            api_key=resolved_key,
            timeout=timeout,
        )

    # Inference settings a caller may retarget per task.
    OVERRIDABLE = ("model", "criteria", "threshold")

    async def process(self, task: RingTask) -> Checkpoint:
        """Score the task output across criteria."""
        model = self._setting(task, "model", self.model)
        criteria = self._setting(task, "criteria", self.criteria)
        threshold = self._setting(task, "threshold", self.threshold)
        criteria_str = ", ".join(criteria)
        prompt = (
            f"Evaluate the following output across these criteria: {criteria_str}.\n\n"
            f"Output to evaluate:\n{task.payload.content}\n\n"
            f"Respond with ONLY a JSON object where keys are criteria and values are "
            f"floats between 0.0 and 1.0. Example: {{\"coherence\": 0.9, \"correctness\": 0.8}}"
        )

        try:
            response = await self.client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.0,
                max_tokens=256,
            )
            raw = response.choices[0].message.content or "{}"

            # Extract JSON from potential markdown fences
            if "```json" in raw:
                raw = raw.split("```json")[1].split("```")[0].strip()
            elif "```" in raw:
                raw = raw.split("```")[1].split("```")[0].strip()

            scores = json.loads(raw)
            passed = all(scores.get(c, 0.0) >= threshold for c in criteria)

            # The weakest criterion is what holds the task in the ring, so that
            # is the number the bus watches for improvement.
            values = [float(scores.get(c, 0.0)) for c in criteria]
            score = min(values) if values else None

            if passed:
                return Checkpoint(
                    station=self.name,
                    verdict="PASS",
                    reason=f"Judge scores passed: {scores}",
                    score=score,
                )
            else:
                return Checkpoint(
                    station=self.name,
                    verdict="FAIL",
                    reason=f"Judge scores failed: {scores}",
                    score=score,
                )

        except json.JSONDecodeError as exc:
            logger.warning("judge_parse_error", raw=raw, error=str(exc))
            return Checkpoint(
                station=self.name,
                verdict="FAIL",
                reason=f"Judge failed to parse scores: {exc}",
            )
        except Exception as exc:
            logger.exception("judge_error", task_id=str(task.task_id))
            return Checkpoint(
                station=self.name,
                verdict="FAIL",
                reason=f"Judge error: {exc}",
            )
