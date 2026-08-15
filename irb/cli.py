"""CLI entry point for the Inference Ring Bus."""

from __future__ import annotations

import asyncio
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from uuid import UUID

import structlog
import typer

from .config import RingConfig, load_config
from .core import RingBus
from .server import ControlServer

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
                        # The payload is overwritten every lap, so the system
                        # prompt is the only instruction that survives more
                        # than one pass through the ring.
                        system_prompt=raw.get("system_prompt"),
                        allowed_models=raw.get("allowed_models"),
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
                        allowed_models=raw.get("allowed_models"),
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

    async def _serve() -> None:
        # The bus loop and the control plane share one event loop. Without the
        # server the bus is unreachable — nothing can inject into it.
        bus_task = asyncio.create_task(bus.run(), name="ring_bus")
        server: ControlServer | None = None
        if cfg.server.enabled:
            server = ControlServer(
                bus,
                host=cfg.server.host,
                port=cfg.server.port,
                metrics_path=cfg.metrics.path,
            )
            await server.start()
        try:
            await bus_task
        finally:
            if server is not None:
                await server.stop()
            await bus.checkpoint_manager.close()

    asyncio.run(_serve())


def _base_url(cfg: RingConfig, override: str | None) -> str:
    """Control-plane URL for a running bus."""
    if override:
        return override.rstrip("/")
    host = cfg.server.host
    # 0.0.0.0 is a bind address, not a destination.
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    return f"http://{host}:{cfg.server.port}"


def _call(url: str, method: str = "GET", payload: dict | None = None, timeout: float = 10.0) -> Any:
    """Make a JSON request to the control plane, or exit with a clear error."""
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data else {},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            message = json.loads(body).get("error", body)
        except json.JSONDecodeError:
            message = body
        typer.echo(f"Bus returned {exc.code}: {message}", err=True)
        raise typer.Exit(1) from exc
    except urllib.error.URLError as exc:
        typer.echo(
            f"Cannot reach the ring bus at {url}: {exc.reason}\n"
            "Is `irb run` active, and is server.enabled true in the config?",
            err=True,
        )
        raise typer.Exit(1) from exc


MAX_INJECT_FILE_BYTES = 1024 * 1024


@app.command()
def inject(
    task: str | None = typer.Argument(None, help="Task content to inject onto the bus"),
    file: Path | None = typer.Option(
        None, "--file", "-f", help="Read task content from a file (e.g. a Markdown spec)"
    ),
    config: Path = typer.Option(Path("irb.yaml"), "--config", "-c"),
    next_station: str | None = typer.Option(None, "--station", "-s", help="Initial station"),
    metadata: str | None = typer.Option(None, "--metadata", "-m", help="JSON object of metadata"),
    url: str | None = typer.Option(None, "--url", help="Control-plane URL override"),
) -> None:
    """Inject a task onto the running ring bus.

    Content comes from the argument, from --file, or from stdin when piped.
    """
    extra: dict[str, Any] = {}

    if file is not None:
        if task is not None:
            typer.echo("Give either a task argument or --file, not both.", err=True)
            raise typer.Exit(1)
        if not file.is_file():
            typer.echo(f"No such file: {file}", err=True)
            raise typer.Exit(1)
        size = file.stat().st_size
        if size > MAX_INJECT_FILE_BYTES:
            typer.echo(
                f"{file} is {size // 1024}KB; limit is {MAX_INJECT_FILE_BYTES // 1024}KB.",
                err=True,
            )
            raise typer.Exit(1)
        try:
            content = file.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            typer.echo(f"{file} is not UTF-8 text.", err=True)
            raise typer.Exit(1) from None
        extra = {"source": "file", "filename": file.name, "bytes": size}
    elif task is not None:
        content = task
    elif not sys.stdin.isatty():
        content = sys.stdin.read()
        extra = {"source": "stdin"}
    else:
        typer.echo("Provide task content as an argument, via --file, or on stdin.", err=True)
        raise typer.Exit(1)

    if not content.strip():
        typer.echo("Task content is empty.", err=True)
        raise typer.Exit(1)

    if metadata:
        try:
            supplied = json.loads(metadata)
        except json.JSONDecodeError as exc:
            typer.echo(f"--metadata is not valid JSON: {exc}", err=True)
            raise typer.Exit(1) from exc
        if not isinstance(supplied, dict):
            typer.echo("--metadata must be a JSON object.", err=True)
            raise typer.Exit(1)
        extra = {**extra, **supplied}

    cfg = load_config(config)
    result = _call(
        f"{_base_url(cfg, url)}/api/inject",
        method="POST",
        payload={"content": content, "station": next_station, "metadata": extra},
    )
    typer.echo(f"Task injected: {result['task_id']} → {result['next_station']}")


@app.command()
def status(
    config: Path = typer.Option(Path("irb.yaml"), "--config", "-c"),
    url: str | None = typer.Option(None, "--url", help="Control-plane URL override"),
    static: bool = typer.Option(False, "--static", help="Show config only, without querying the bus"),
) -> None:
    """Show live bus status from the running runtime."""
    cfg = load_config(config)
    if static:
        typer.echo(json.dumps({
            "config": str(config),
            "stations": cfg.ring_topology,
            "max_turns": cfg.bus.max_turns,
            "tick_interval_ms": cfg.bus.tick_interval_ms,
        }, indent=2))
        return
    typer.echo(json.dumps(_call(f"{_base_url(cfg, url)}/api/status"), indent=2))


@app.command()
def tasks(
    config: Path = typer.Option(Path("irb.yaml"), "--config", "-c"),
    url: str | None = typer.Option(None, "--url", help="Control-plane URL override"),
) -> None:
    """List tasks known to the running bus."""
    cfg = load_config(config)
    typer.echo(json.dumps(_call(f"{_base_url(cfg, url)}/api/tasks"), indent=2))


@app.command()
def models(
    config: Path = typer.Option(Path("irb.yaml"), "--config", "-c"),
) -> None:
    """List models each configured endpoint actually serves.

    Stations name a model that the endpoint must advertise (LiteLLM, Ollama,
    vLLM, NVIDIA NIM — anything OpenAI-compatible). This asks each endpoint
    what it has, and flags stations pointing at a model that is not there.
    """
    cfg = load_config(config)

    # station name → (endpoint, model), for every station that calls out
    endpoints: dict[str, list[tuple[str, str]]] = {}
    for station_name in cfg.ring_topology:
        raw = cfg.get_station_config(station_name) or {}
        endpoint, model = raw.get("endpoint"), raw.get("model")
        if endpoint and model:
            endpoints.setdefault(endpoint, []).append((station_name, model))

    if not endpoints:
        typer.echo("No stations declare an endpoint and model.")
        return

    problems = 0
    for endpoint, stations in endpoints.items():
        typer.echo(f"\n{endpoint}")
        try:
            listing = _call(f"{endpoint.rstrip('/')}/models", timeout=10.0)
            available = sorted(
                m["id"] if isinstance(m, dict) else str(m)
                for m in (listing.get("data") or listing.get("models") or [])
            )
        except typer.Exit:
            typer.echo("  unreachable — cannot verify station models", err=True)
            problems += 1
            continue

        typer.echo(f"  serves {len(available)}: {', '.join(available) or '(none)'}")
        for station_name, model in stations:
            # LiteLLM accepts a provider-prefixed alias (openai/foo) for a
            # model it lists as bare (foo), so compare on the suffix too.
            bare = model.split("/", 1)[-1]
            ok = model in available or bare in available
            if not ok:
                problems += 1
            mark = "ok" if ok else "NOT SERVED"
            typer.echo(f"  {station_name}: {model} [{mark}]")

    if problems:
        typer.echo(f"\n{problems} station(s) or endpoint(s) need attention.", err=True)
        raise typer.Exit(1)


@app.command()
def snapshot(
    task_id: str = typer.Argument(..., help="Task UUID to snapshot for human review"),
    config: Path = typer.Option(Path("irb.yaml"), "--config", "-c"),
    url: str | None = typer.Option(None, "--url", help="Control-plane URL override"),
) -> None:
    """Request a snapshot of a circulating task for human review."""
    try:
        UUID(task_id)
    except ValueError:
        typer.echo(f"Invalid UUID: {task_id}", err=True)
        raise typer.Exit(1) from None
    cfg = load_config(config)
    result = _call(f"{_base_url(cfg, url)}/api/tasks/{task_id}/snapshot", method="POST")
    typer.echo(f"Snapshot requested for {result['task_id']} (status: {result['status']})")


if __name__ == "__main__":
    app()
