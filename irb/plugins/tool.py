"""Tool station — executes Python functions as ring bus processors."""

from __future__ import annotations

import importlib
import inspect
from typing import Any, Callable

import structlog

from ..station import AbstractStation
from ..task import Checkpoint, RingTask

logger = structlog.get_logger("irb.plugins.tool")


class ToolStation(AbstractStation):
    """
    A station that loads and executes a Python function.

    The function must accept a `RingTask` and return a dict or string.
    """

    def __init__(
        self,
        name: str,
        module: str,
        function: str,
        timeout: int = 30,
    ) -> None:
        super().__init__(name)
        self.module_path = module
        self.function_name = function
        self.timeout = timeout
        self._func: Callable | None = None
        self._load_function()

    def _load_function(self) -> None:
        """Dynamically import and cache the target function."""
        try:
            mod = importlib.import_module(self.module_path)
            self._func = getattr(mod, self.function_name)
            if not callable(self._func):
                raise ValueError(f"'{self.function_name}' is not callable")
            logger.info(
                "tool_loaded",
                station=self.name,
                module=self.module_path,
                function=self.function_name,
            )
        except Exception as exc:
            logger.error(
                "tool_load_failed",
                station=self.name,
                error=str(exc),
            )
            raise

    async def process(self, task: RingTask) -> Checkpoint:
        """Execute the tool function and update the task payload."""
        if self._func is None:
            return Checkpoint(
                station=self.name,
                verdict="FAIL",
                reason="Tool function not loaded",
            )

        try:
            # Run synchronous functions in thread pool
            import asyncio
            result = await asyncio.wait_for(
                asyncio.get_event_loop().run_in_executor(None, self._func, task),
                timeout=self.timeout,
            )

            # Handle result
            if isinstance(result, dict):
                if "content" in result:
                    task.payload.content = result["content"]
                if "metadata" in result:
                    task.payload.metadata.update(result["metadata"])
                verdict = result.get("verdict", "PASS")
                reason = result.get("reason", "tool_executed")
            elif isinstance(result, str):
                task.payload.content = result
                verdict = "PASS"
                reason = "tool_executed"
            else:
                verdict = "PASS"
                reason = "tool_executed"

            return Checkpoint(
                station=self.name,
                verdict=verdict,
                reason=reason,
                payload_hash=task.compute_hash(),
            )

        except asyncio.TimeoutError:
            logger.warning("tool_timeout", station=self.name, task_id=str(task.task_id))
            return Checkpoint(
                station=self.name,
                verdict="FAIL",
                reason=f"Tool timed out after {self.timeout}s",
            )
        except Exception as exc:
            logger.exception("tool_error", station=self.name, task_id=str(task.task_id))
            return Checkpoint(
                station=self.name,
                verdict="FAIL",
                reason=f"Tool error: {exc}",
            )
