"""CLI entry point for the Inference Ring Bus."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from uuid import UUID

import structlog
import typer

from .config import RingConfig, load_config
from .core import RingBus
from .task import RingTask, TaskPayload

app = typer.Typer(help="Inference Ring Bus (IRB) — always-on AI runtime")
logger = structlog.get_logger("irb.cli")


def _configure_logging(config: RingConfig) -> None:
    """Set up structured logging based on config."""
    import logging

    level = getattr(logging, config.logging.level.upper(), logging.INFO)
    if config.logging.format == "json":
        structlog.configure(
            processors=[
                structlog.stdlib.filter_by_level,
                structlog.stdlib.add_logger_name,
                structlog.stdlib.add_log_level,
                structlog.stdlib.PositionalArgumentsFormatter(),
                structlog.processors.TimeStamper(fmt="iso"),
                structlog.processors.StackInfoRenderer(),
                structlog.processors.format_exc_info,
                structlog.processors.JSONRenderer(),
            ],
            context_class=dict,
            logger_factory=structlog.stdlib.LoggerFactory(),
            wrapper_class=structlog.stdlib.BoundLogger,
            cache_logger_on_first_use=True,
        )
    else:
        structlog.configure(
            processors=[
                structlog.stdlib.filter_by_level,
                structlog.stdlib.add_log_level,
                structlog.stdlib.PositionalArgumentsFormatter(),
                structlog.processors.TimeStamper(fmt="iso"),
                structlog.processors.StackInfoRenderer(),
                structlog.processors.format_exc_info,
                structlog.dev.ConsoleRenderer(),
            ],
            context_class=dict,
            logger_factory=structlog.stdlib.LoggerFactory(),
            wrapper_class=structlog.stdlib.BoundLogger,
            cache_logger_on_first_use=True,
        )
    logging.basicConfig(
        format="%(message)s",
        stream=sys.stdout,
        level=level,
    )


def _build_stations(bus: RingBus, config: RingConfig) -> None:
    """Instantiate and register all stations from config."""
    from .plugins.guards import (
        ConvergenceGuardStation,
        InputGuardStation,
        OutputGuardStation,
    )
    from .plugins.judge import JudgeStation
    from .plugins.llm import LLMStation
    from .plugins.tool import ToolStation
    from .rsi import RSIStation

    for station_name in config.ring_topology:
        raw = config.get_station_config(station_name)
        if raw is None:
            logger.warning("station_config_missing", name=station_name)
            continue

        stype = raw.get("type")
        try:
            if stype == "llm":
                bus.register_station(
                    LLMStation(
                        name=station_name,
                        endpoint=raw["endpoint"],
                        model=raw["model"],
                        temperature=raw.get("temperature", 0.7),
                        max_tokens=raw.get("max_tokens", 2048),
                        timeout=raw.get("timeout", 60),
                        api_key_env=raw.get("api_key_env"),
                    )
                )
            elif stype == "judge":
                bus.register_station(
                    JudgeStation(
                        name=station_name,
                        endpoint=raw["endpoint"],
                        model=raw["model"],
                        criteria=raw.get("criteria"),
                        timeout=raw.get("timeout", 45),
                        api_key_env=raw.get("api_key_env"),
                    )
                )
            elif stype == "tool":
                bus.register_station(
                    ToolStation(
                        name=station_name,
                        module=raw["module"],
                        function=raw["function"],
                        timeout=raw.get("timeout", 30),
                    )
                )
            elif stype == "input_validation":
                bus.register_station(
                    InputGuardStation(
                        name=station_name,
                        validators=raw.get("validators"),
                    )
                )
            elif stype == "output_validation":
                bus.register_station(
                    OutputGuardStation(
                        name=station_name,
                        validators=raw.get("validators"),
                    )
                )
            elif stype == "convergence":
                bus.register_station(
                    ConvergenceGuardStation(
                        name=station_name,
                        stable_turns=raw.get("stable_turns", 2),
                    )
                )
            elif stype == "rsi":
                bus.register_station(
                    RSIStation(
                        name=station_name,
                        endpoint=raw.get("endpoint"),
                        model=raw.get("model"),
                        mutation_strategies=raw.get("mutation_strategies"),
                        max_mutations=raw.get("max_mutations_per_task", 5),
                        api_key_env=raw.get("api_key_env"),
                    )
                )
            else:
                logger.warning("unknown_station_type", name=station_name, type=stype)
        except Exception as exc:
            logger.error("station_registration_failed", name=station_name, error=str(exc))
            raise typer.Exit(1) from exc


@app.command()
def run(
    config: Path = typer.Option(
        Path("irb.yaml"),
        "--config",
        "-c",
        help="Path to IRB configuration YAML",
    ),
) -> None:
    """Start the Inference Ring Bus runtime."""
    cfg = load_config(config)
    _configure_logging(cfg)

    bus = RingBus(cfg)
    _build_stations(bus, cfg)

    logger.info("irb_starting", config=str(config))
    asyncio.run(bus.run())


@app.command()
def inject(
    task: str = typer.Argument(..., help="Task content to inject onto the bus"),
    config: Path = typer.Option(Path("irb.yaml"), "--config", "-c"),
    next_station: str | None = typer.Option(None, "--station", "-s", help="Initial station"),
) -> None:
    """Inject a task onto a running (or new) ring bus."""
    cfg = load_config(config)
    _configure_logging(cfg)

    bus = RingBus(cfg)
    _build_stations(bus, cfg)

    payload = TaskPayload(content=task)
    ring_task = RingTask(
        payload=payload,
        next_station=next_station or cfg.ring_topology[0],
    )

    # In a real deployment this would use an IPC mechanism (socket, HTTP, etc.)
    # For the PoC, we run the bus briefly and inject.
    async def _inject_once() -> None:
        await bus.inject_task(ring_task)
        # Let the bus process for a short time
        await asyncio.sleep(5.0)
        bus.running = False

    asyncio.run(_inject_once())
    typer.echo(f"Task injected: {ring_task.task_id}")


@app.command()
def status(
    config: Path = typer.Option(Path("irb.yaml"), "--config", "-c"),
) -> None:
    """Show current bus status (static info from config)."""
    cfg = load_config(config)
    info = {
        "config": str(config),
        "stations": cfg.ring_topology,
        "max_turns": cfg.bus.max_turns,
        "tick_interval_ms": cfg.bus.tick_interval_ms,
    }
    typer.echo(json.dumps(info, indent=2))


@app.command()
def snapshot(
    task_id: str = typer.Argument(..., help="Task UUID to snapshot for human review"),
    config: Path = typer.Option(Path("irb.yaml"), "--config", "-c"),
) -> None:
    """Request a snapshot of a circulating task for human review."""
    # This is a stub — in production, this would signal the running bus
    # via IPC (Unix socket, HTTP POST, etc.)
    try:
        UUID(task_id)
    except ValueError:
        typer.echo(f"Invalid UUID: {task_id}", err=True)
        raise typer.Exit(1)
    typer.echo(f"Snapshot requested for task {task_id} (not yet implemented in PoC)")


if __name__ == "__main__":
    app()
