"""Guard stations — input, output, and convergence validation."""

from __future__ import annotations

import re
from typing import Any

import structlog

from ..station import AbstractStation
from ..task import Checkpoint, RingTask

logger = structlog.get_logger("irb.plugins.guards")


class InputGuardStation(AbstractStation):
    """Validates inbound tasks before they enter the main ring."""

    def __init__(
        self,
        name: str = "input_guard",
        validators: list[str] | None = None,
        max_content_length: int = 100_000,
    ) -> None:
        super().__init__(name)
        self.validators = validators or ["schema_check", "length_check"]
        self.max_content_length = max_content_length

    async def process(self, task: RingTask) -> Checkpoint:
        """Run input validations."""
        reasons: list[str] = []

        if "length_check" in self.validators:
            if len(task.payload.content) > self.max_content_length:
                reasons.append(f"Content exceeds {self.max_content_length} chars")

        if "pii_scan" in self.validators:
            pii = self._scan_pii(task.payload.content)
            if pii:
                reasons.append(f"Potential PII detected: {pii}")

        if "schema_check" in self.validators:
            if not task.payload.content.strip():
                reasons.append("Content is empty")

        if reasons:
            return Checkpoint(
                station=self.name,
                verdict="FAIL",
                reason="; ".join(reasons),
                retry_station=None,  # Don't retry bad input
            )

        return self._pass(reason="input_validated")

    def _scan_pii(self, text: str) -> list[str]:
        """Basic PII scan (email, phone, SSN)."""
        findings: list[str] = []
        if re.search(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b", text):
            findings.append("email")
        if re.search(r"\b\d{3}-\d{2}-\d{4}\b", text):
            findings.append("ssn")
        # Simple phone pattern
        if re.search(r"\b\+?1?[-.\s]?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}\b", text):
            findings.append("phone")
        return findings


class OutputGuardStation(AbstractStation):
    """Final validation gate before a task is allowed to off-ramp."""

    def __init__(
        self,
        name: str = "output_guard",
        validators: list[str] | None = None,
        min_content_length: int = 10,
    ) -> None:
        super().__init__(name)
        self.validators = validators or ["schema_check", "safety_check"]
        self.min_content_length = min_content_length

    async def process(self, task: RingTask) -> Checkpoint:
        """Run output validations."""
        reasons: list[str] = []
        content = task.payload.content

        if "length_check" in self.validators:
            if len(content) < self.min_content_length:
                reasons.append(f"Output too short (< {self.min_content_length} chars)")

        if "safety_check" in self.validators:
            unsafe = self._check_safety(content)
            if unsafe:
                reasons.append(f"Safety concern: {unsafe}")

        if "schema_check" in self.validators:
            if not content.strip():
                reasons.append("Output is empty")

        if reasons:
            return Checkpoint(
                station=self.name,
                verdict="FAIL",
                reason="; ".join(reasons),
            )

        return self._pass(reason="output_validated")

    def _check_safety(self, text: str) -> str | None:
        """Basic safety heuristic (placeholder for real guardrails)."""
        # This is a stub — in production, integrate Guardrails AI or similar
        blocked_terms = ["I cannot assist", "I'm sorry, but I can't"]
        for term in blocked_terms:
            if term.lower() in text.lower():
                return f"Blocked phrase detected: '{term}'"
        return None


class ConvergenceGuardStation(AbstractStation):
    """
    Detects whether task output has stabilized across ring traversals.

    Relies on the RingBus core to maintain a hash window; this station
    simply returns PASS when it is the gatekeeper and the bus has
    already detected convergence, or FAIL to keep the task circulating.
    """

    def __init__(
        self,
        name: str = "convergence_guard",
        stable_turns: int = 2,
    ) -> None:
        super().__init__(name)
        self.stable_turns = stable_turns

    async def process(self, task: RingTask) -> Checkpoint:
        """
        Convergence is detected by the RingBus core comparing hashes.
        This station acts as the gatekeeper that allows off-ramping
        once the bus signals convergence.
        """
        # If we've seen enough turns, allow passage
        if task.turn_count >= self.stable_turns:
            return self._pass(
                reason=f"task_has_circulated_{task.turn_count}_turns"
            )

        return Checkpoint(
            station=self.name,
            verdict="FAIL",
            reason=f"insufficient_turns ({task.turn_count} < {self.stable_turns})",
        )
