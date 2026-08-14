"""Example tool plugin: logic analysis for the ToolStation."""

from __future__ import annotations

from typing import Any


def analyze_logic(task) -> dict[str, Any]:
    """
    Analyze the logic in a task's content.

    This is a stub/example tool function. In production,
    replace with real logic analysis (sympy, NLTK, etc.).
    """
    content = task.payload.content.lower()

    # Simple heuristics
    has_numbers = any(c.isdigit() for c in content)
    has_equations = "=" in content or "+" in content or "-" in content

    analysis = {
        "has_numbers": has_numbers,
        "has_equations": has_equations,
        "length": len(content),
        "word_count": len(content.split()),
    }

    # Update metadata
    task.payload.metadata["logic_analysis"] = analysis

    return {
        "content": task.payload.content,
        "metadata": {"logic_analysis": analysis},
        "verdict": "PASS",
        "reason": "logic_analysis_complete",
    }
