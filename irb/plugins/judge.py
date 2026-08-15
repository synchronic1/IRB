"""LLM-as-a-Judge station for scoring task outputs."""

from __future__ import annotations

import json
import os

import structlog
from openai import AsyncOpenAI

from ..config import DEFAULT_INFERENCE_TIMEOUT_SECONDS, effective_inference_timeout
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
        timeout: int = DEFAULT_INFERENCE_TIMEOUT_SECONDS,
        # A reasoning model spends this budget on hidden reasoning before it
        # emits the scores. 256 was enough for the JSON alone and nothing
        # else, so every call came back empty and scored 0.0.
        max_tokens: int = 2000,
        api_key: str | None = None,
        api_key_env: str | None = None,
        allowed_models: list[str] | None = None,
    ) -> None:
        super().__init__(name)
        self.model = model
        self.endpoint = endpoint
        self.criteria = criteria or ["coherence", "correctness"]
        self.threshold = threshold
        self.timeout = effective_inference_timeout(timeout)
        self.max_tokens = max_tokens
        # When set, a per-task model override must name one of these.
        self.allowed_models = list(allowed_models) if allowed_models else None

        if api_key_env:
            api_key = os.environ.get(api_key_env)
        resolved_key = api_key or "sk-no-key-required"

        self.client = AsyncOpenAI(
            base_url=endpoint,
            api_key=resolved_key,
            timeout=self.timeout,
        )

        if self.timeout != timeout:
            logger.warning(
                "inference_timeout_raised",
                station=self.name,
                configured_timeout=timeout,
                effective_timeout=self.timeout,
                minimum_timeout=DEFAULT_INFERENCE_TIMEOUT_SECONDS,
            )

    # Inference settings a caller may retarget per task.
    OVERRIDABLE = ("model", "criteria", "threshold", "max_tokens")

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
                max_tokens=self._setting(task, "max_tokens", self.max_tokens),
            )
            choice = response.choices[0]
            raw = choice.message.content or ""
            if not raw.strip():
                # An empty reply is a broken call, not a bad answer. Scoring it
                # 0.0 would fail the task and, worse, feed the bus a fake
                # "no improvement" signal. Report it with no score instead.
                detail = (
                    f"exhausted its {self._setting(task, 'max_tokens', self.max_tokens)}-token "
                    "budget before answering (reasoning tokens consumed it)"
                    if getattr(choice, "finish_reason", None) == "length"
                    else "returned no content"
                )
                logger.warning(
                    "judge_empty_response",
                    station=self.name, task_id=str(task.task_id), model=model,
                    finish_reason=getattr(choice, "finish_reason", None),
                )
                return Checkpoint(
                    station=self.name,
                    verdict="FAIL",
                    reason=f"Judge {detail}; raise max_tokens for this station",
                )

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
