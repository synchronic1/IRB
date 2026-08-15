"""LLM inference station using OpenAI-compatible endpoints."""

from __future__ import annotations

import os

import structlog
from openai import AsyncOpenAI

from ..config import DEFAULT_INFERENCE_TIMEOUT_SECONDS, effective_inference_timeout
from ..station import HealthStatus, ModelBackedStation, StationHealth
from ..task import Checkpoint, RingTask

logger = structlog.get_logger("irb.plugins.llm")


class LLMStation(ModelBackedStation):
    """
    A station that sends task content to an LLM and updates
    the task payload with the model's response.
    """

    def __init__(
        self,
        name: str,
        endpoint: str,
        model: str,
        temperature: float = 0.7,
        max_tokens: int = 2048,
        timeout: int = DEFAULT_INFERENCE_TIMEOUT_SECONDS,
        api_key: str | None = None,
        api_key_env: str | None = None,
        system_prompt: str | None = None,
        allowed_models: list[str] | None = None,
    ) -> None:
        super().__init__(name)
        self.model = model
        self.endpoint = endpoint
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.timeout = effective_inference_timeout(timeout)
        self.system_prompt = system_prompt
        # When set, a per-task model override must name one of these.
        self.allowed_models = list(allowed_models) if allowed_models else None

        # Resolve API key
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
    OVERRIDABLE = ("model", "temperature", "max_tokens", "system_prompt")

    async def process(self, task: RingTask) -> Checkpoint:
        """Send task payload to LLM and update task with response."""
        model = self._setting(task, "model", self.model)
        temperature = self._setting(task, "temperature", self.temperature)
        max_tokens = self._setting(task, "max_tokens", self.max_tokens)
        system_prompt = self._setting(task, "system_prompt", self.system_prompt)

        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": task.payload.content})

        try:
            logger.debug(
                "llm_request",
                station=self.name,
                task_id=str(task.task_id),
                model=model,
                overridden=model != self.model,
            )
            response = await self.client.chat.completions.create(
                model=model,
                messages=messages,  # type: ignore[arg-type]
                temperature=temperature,
                max_tokens=max_tokens,
            )
            output = response.choices[0].message.content or ""
            task.payload.content = output

            return Checkpoint(
                station=self.name,
                verdict="PASS",
                reason=f"llm_response_generated ({model})",
                payload_hash=task.compute_hash(),
            )
        except Exception as exc:
            logger.exception("llm_error", station=self.name, task_id=str(task.task_id))
            return Checkpoint(
                station=self.name,
                verdict="FAIL",
                reason=f"LLM error: {exc}",
            )

    async def health(self) -> StationHealth:
        """Quick health check via a minimal model call or connection test."""
        try:
            # Try a minimal completion to verify connectivity
            await self.client.chat.completions.create(
                model=self.model,
                messages=[{"role": "user", "content": "hi"}],
                max_tokens=1,
            )
            return StationHealth(status=HealthStatus.HEALTHY)
        except Exception as exc:
            return StationHealth(
                status=HealthStatus.UNHEALTHY,
                message=str(exc),
            )
