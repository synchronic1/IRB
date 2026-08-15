"""Building stations from plain dictionaries.

Extracted from the CLI so the same code path serves a ring assembled from
irb.yaml at boot and a station added to a running ring from the dashboard.
STATION_TYPES doubles as the schema the UI renders its "add a process" form
from, so a new station type only has to be described in one place.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import structlog

from .config import DEFAULT_INFERENCE_TIMEOUT_SECONDS
from .station import Station

logger = structlog.get_logger("irb.factory")


class StationBuildError(ValueError):
    """A station spec could not be turned into a station."""


# name → {label, description, fields}. `fields` describes what a caller must
# supply; the dashboard builds its form from this.
STATION_TYPES: dict[str, dict[str, Any]] = {
    "llm": {
        "label": "Model",
        "description": "Sends the payload to a model and replaces it with the reply.",
        "fields": [
            {"name": "endpoint", "type": "string", "required": True,
             "help": "OpenAI-compatible base URL, e.g. http://host:4000/v1"},
            {"name": "model", "type": "string", "required": True},
            {"name": "system_prompt", "type": "text", "required": False,
             "help": "Survives every lap; the payload does not."},
            {"name": "temperature", "type": "number", "required": False, "default": 0.7},
            {"name": "max_tokens", "type": "number", "required": False, "default": 2048},
            {"name": "timeout", "type": "number", "required": False,
             "default": DEFAULT_INFERENCE_TIMEOUT_SECONDS,
             "help": "Maximum wait for generation, including long reasoning (seconds)."},
            {"name": "api_key_env", "type": "string", "required": False},
        ],
    },
    "judge": {
        "label": "Judge",
        "description": "Scores the payload against criteria and passes or fails it.",
        "fields": [
            {"name": "endpoint", "type": "string", "required": True},
            {"name": "model", "type": "string", "required": True},
            {"name": "criteria", "type": "list", "required": False,
             "default": ["coherence", "correctness"]},
            {"name": "threshold", "type": "number", "required": False, "default": 0.7},
            {"name": "max_tokens", "type": "number", "required": False, "default": 2000,
             "help": "Must cover hidden reasoning as well as the scores."},
            {"name": "timeout", "type": "number", "required": False,
             "default": DEFAULT_INFERENCE_TIMEOUT_SECONDS,
             "help": "Maximum wait for judging, including long reasoning (seconds)."},
            {"name": "api_key_env", "type": "string", "required": False},
        ],
    },
    "tool": {
        "label": "Python process",
        "description": "Runs a Python function on the task. Deterministic work, no inference.",
        "fields": [
            {"name": "script", "type": "string", "required": False,
             "help": "Path to a .py file. Use this or module."},
            {"name": "module", "type": "string", "required": False,
             "help": "Importable module path, e.g. mypkg.steps"},
            {"name": "function", "type": "string", "required": True,
             "help": "Function in that file/module taking a RingTask"},
            {"name": "timeout", "type": "number", "required": False, "default": 30},
        ],
    },
    "input_validation": {
        "label": "Input guard",
        "description": "Validates a task entering the ring.",
        "fields": [{"name": "validators", "type": "list", "required": False,
                    "default": ["schema_check", "length_check"]}],
    },
    "output_validation": {
        "label": "Output guard",
        "description": "Final validation before a task off-ramps.",
        "fields": [{"name": "validators", "type": "list", "required": False,
                    "default": ["schema_check", "length_check"]}],
    },
    "convergence": {
        "label": "Convergence guard",
        "description": "Releases a task once the payload stops changing.",
        "fields": [{"name": "stable_turns", "type": "number", "required": False, "default": 2}],
    },
    "rsi": {
        "label": "RSI",
        "description": "Mutates the task's own scaffolding and re-inserts it.",
        "fields": [
            {"name": "endpoint", "type": "string", "required": False},
            {"name": "model", "type": "string", "required": False},
            {"name": "mutation_strategies", "type": "list", "required": False,
             "default": ["prompt_rewrite"]},
            {"name": "max_mutations_per_task", "type": "number", "required": False, "default": 5},
            {"name": "api_key_env", "type": "string", "required": False},
        ],
    },
}


def _load_script_module(path_str: str, station_name: str):
    """Import a standalone .py file so a user can drop in a script by path."""
    path = Path(path_str).expanduser()
    if not path.is_file():
        raise StationBuildError(f"script not found: {path}")
    if path.suffix != ".py":
        raise StationBuildError(f"script must be a .py file: {path}")

    module_name = f"irb_station_{station_name}_{abs(hash(str(path.resolve())))}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise StationBuildError(f"could not load script: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        sys.modules.pop(module_name, None)
        raise StationBuildError(f"script raised on import: {exc}") from exc
    return module_name


def validate_spec(spec: Any) -> list[str]:
    """Return reasons this spec cannot become a station."""
    if not isinstance(spec, dict):
        return ["station spec must be a JSON object"]
    stype = spec.get("type")
    if stype not in STATION_TYPES:
        return [f"unknown station type '{stype}'; known: {', '.join(sorted(STATION_TYPES))}"]

    errors = []
    for field in STATION_TYPES[stype]["fields"]:
        if field["required"] and not spec.get(field["name"]):
            errors.append(f"'{field['name']}' is required for type '{stype}'")
    if stype == "tool" and not (spec.get("script") or spec.get("module")):
        errors.append("a tool station needs either 'script' or 'module'")
    return errors


def build_station(name: str, spec: dict[str, Any]) -> Station:
    """Turn a station spec into a live station, or raise StationBuildError."""
    problems = validate_spec(spec)
    if problems:
        raise StationBuildError("; ".join(problems))

    # Imported lazily: plugins pull in the OpenAI SDK, and a ring made only of
    # guards should not pay for that.
    from .plugins.guards import (
        ConvergenceGuardStation,
        InputGuardStation,
        OutputGuardStation,
    )
    from .plugins.judge import JudgeStation
    from .plugins.llm import LLMStation
    from .plugins.tool import ToolStation
    from .rsi import RSIStation

    stype = spec["type"]
    try:
        if stype == "llm":
            return LLMStation(
                name=name,
                endpoint=spec["endpoint"],
                model=spec["model"],
                temperature=spec.get("temperature", 0.7),
                max_tokens=spec.get("max_tokens", 2048),
                timeout=spec.get("timeout", DEFAULT_INFERENCE_TIMEOUT_SECONDS),
                api_key_env=spec.get("api_key_env"),
                system_prompt=spec.get("system_prompt"),
                allowed_models=spec.get("allowed_models"),
            )
        if stype == "judge":
            return JudgeStation(
                name=name,
                endpoint=spec["endpoint"],
                model=spec["model"],
                criteria=spec.get("criteria"),
                threshold=spec.get("threshold", 0.7),
                timeout=spec.get("timeout", DEFAULT_INFERENCE_TIMEOUT_SECONDS),
                max_tokens=spec.get("max_tokens", 2000),
                api_key_env=spec.get("api_key_env"),
                allowed_models=spec.get("allowed_models"),
            )
        if stype == "tool":
            module = spec.get("module")
            if spec.get("script"):
                module = _load_script_module(spec["script"], name)
            return ToolStation(
                name=name,
                module=module,
                function=spec["function"],
                timeout=spec.get("timeout", 30),
            )
        if stype == "input_validation":
            return InputGuardStation(name=name, validators=spec.get("validators"))
        if stype == "output_validation":
            return OutputGuardStation(name=name, validators=spec.get("validators"))
        if stype == "convergence":
            return ConvergenceGuardStation(name=name, stable_turns=spec.get("stable_turns", 2))
        if stype == "rsi":
            return RSIStation(
                name=name,
                endpoint=spec.get("endpoint"),
                model=spec.get("model"),
                mutation_strategies=spec.get("mutation_strategies"),
                max_mutations=spec.get("max_mutations_per_task", 5),
                api_key_env=spec.get("api_key_env"),
            )
    except StationBuildError:
        raise
    except Exception as exc:
        raise StationBuildError(f"could not build '{name}': {exc}") from exc

    raise StationBuildError(f"unknown station type '{stype}'")
