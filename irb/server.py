"""HTTP control plane for a running Inference Ring Bus.

Without this the bus is unreachable: `irb run` binds no port, so no task can
be injected into the long-lived process and no state can be observed. This
module serves the JSON API, the dashboard, and the Prometheus endpoint on a
single port.

It is deliberately built on asyncio's stdlib server rather than a web
framework, to keep IRB's "self-contained, minimal dependencies" property.
Connections are answered one request at a time and closed (`Connection:
close`), which is appropriate for a control plane and avoids hand-rolling
keep-alive semantics.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import structlog

from .factory import STATION_TYPES, StationBuildError, validate_spec
from .manager import RingPersistenceError
from .task import RingTask, TaskPayload
from .ui import DASHBOARD_HTML

logger = structlog.get_logger("irb.server")

MAX_HEADER_BYTES = 64 * 1024
MAX_BODY_BYTES = 4 * 1024 * 1024

_STATUS_TEXT = {
    200: "OK",
    201: "Created",
    202: "Accepted",
    400: "Bad Request",
    401: "Unauthorized",
    404: "Not Found",
    405: "Method Not Allowed",
    413: "Payload Too Large",
    500: "Internal Server Error",
    503: "Service Unavailable",
}


class Response:
    """A complete HTTP response."""

    def __init__(
        self,
        status: int = 200,
        body: bytes | str = b"",
        content_type: str = "application/json",
    ) -> None:
        self.status = status
        self.body = body.encode("utf-8") if isinstance(body, str) else body
        self.content_type = content_type

    @classmethod
    def json(cls, payload: Any, status: int = 200) -> Response:
        return cls(status, json.dumps(payload, default=str), "application/json")

    @classmethod
    def error(cls, message: str, status: int = 400) -> Response:
        return cls.json({"error": message}, status)

    def render(self) -> bytes:
        reason = _STATUS_TEXT.get(self.status, "OK")
        head = (
            f"HTTP/1.1 {self.status} {reason}\r\n"
            f"Content-Type: {self.content_type}\r\n"
            f"Content-Length: {len(self.body)}\r\n"
            "Access-Control-Allow-Origin: *\r\n"
            "Access-Control-Allow-Headers: Content-Type, Authorization\r\n"
            "Access-Control-Allow-Methods: GET, POST, DELETE, OPTIONS\r\n"
            "Cache-Control: no-store\r\n"
            "Connection: close\r\n"
            "\r\n"
        )
        return head.encode("utf-8") + self.body


class ControlServer:
    """Serves the IRB API, dashboard, and metrics for a running bus."""

    def __init__(self, bus: Any, host: str = "127.0.0.1", port: int = 9090,
                 metrics_path: str = "/metrics", manager: Any = None,
                 api_token: str | None = None,
                 allowed_endpoints: set[str] | None = None) -> None:
        self.bus = bus
        self.host = host
        self.port = port
        self.metrics_path = metrics_path
        # When a manager is present the server hosts many rings; `bus` stays
        # the default one so existing routes and clients keep working.
        self.manager = manager
        # A token makes /api require `Authorization: Bearer <token>`. When it is
        # absent the server may only listen on loopback (enforced in start()).
        self.api_token = api_token or os.environ.get("IRB_API_TOKEN") or None
        # Endpoint hosts an HTTP caller may point a station at. Empty means no
        # caller-supplied endpoint is accepted, which is the safe default.
        if allowed_endpoints is None:
            raw = os.environ.get("IRB_ALLOWED_ENDPOINTS", "")
            allowed_endpoints = {item.strip().lower() for item in raw.split(",") if item.strip()}
        self.allowed_endpoints = allowed_endpoints
        self._server: asyncio.AbstractServer | None = None

    def _ring(self, ring_id: str) -> Any:
        """Resolve a ring by id, falling back to the default bus."""
        if self.manager is None:
            if ring_id in ("default", self.bus.ring_id):
                return self.bus
            raise LookupError(f"unknown ring '{ring_id}'")
        return self.manager.get(ring_id)

    @staticmethod
    def _is_loopback(host: str) -> bool:
        return host in ("127.0.0.1", "::1", "localhost")

    def _authorized(self, path: str, headers: dict[str, str]) -> bool:
        """True when the request may touch the API.

        Only /api is protected: the dashboard, health check and metrics stay
        reachable so a probe or browser can discover that a token is required.
        """
        if not self.api_token or not path.startswith("/api/"):
            return True
        provided = headers.get("authorization", "")
        return hmac.compare_digest(provided, f"Bearer {self.api_token}")

    def _spec_violations(self, spec: Any) -> list[str]:
        """Reject spec fields that would let an HTTP caller run code or reach the network."""
        if not isinstance(spec, dict):
            return ["station spec must be a JSON object"]
        problems: list[str] = []
        for key in ("script", "module"):
            if spec.get(key):
                problems.append(
                    f"'{key}' is not accepted over HTTP; declare the station in the config file"
                )
        endpoint = spec.get("endpoint")
        if endpoint:
            parsed = urlparse(str(endpoint))
            host = (parsed.hostname or "").lower()
            if parsed.scheme not in ("http", "https") or not host:
                problems.append("'endpoint' must be an http(s) URL")
            elif host not in self.allowed_endpoints:
                problems.append(
                    f"endpoint host '{host}' is not allowlisted (set IRB_ALLOWED_ENDPOINTS)"
                )
        return problems

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def start(self) -> asyncio.AbstractServer:
        if not self._is_loopback(self.host) and not self.api_token:
            raise RuntimeError(
                f"refusing to bind {self.host}:{self.port} without authentication; "
                "set IRB_API_TOKEN (or bind 127.0.0.1)"
            )
        self._server = await asyncio.start_server(self._handle_client, self.host, self.port)
        logger.info("control_server_started", host=self.host, port=self.port,
                    auth=bool(self.api_token))
        return self._server

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
            logger.info("control_server_stopped")

    async def serve_forever(self) -> None:
        server = self._server or await self.start()
        async with server:
            await server.serve_forever()

    # ------------------------------------------------------------------
    # Request handling
    # ------------------------------------------------------------------
    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            response = await self._read_and_route(reader)
        except asyncio.IncompleteReadError:
            return
        except Exception as exc:  # never let a bad request kill the listener
            logger.exception("request_failed", error=str(exc))
            response = Response.error("internal error", 500)
        try:
            writer.write(response.render())
            await writer.drain()
        except (ConnectionResetError, BrokenPipeError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):
                pass

    async def _read_and_route(self, reader: asyncio.StreamReader) -> Response:
        head = await reader.readuntil(b"\r\n\r\n")
        if len(head) > MAX_HEADER_BYTES:
            return Response.error("headers too large", 413)

        lines = head.decode("latin-1").split("\r\n")
        parts = lines[0].split()
        if len(parts) < 2:
            return Response.error("malformed request line", 400)
        method, raw_target = parts[0].upper(), parts[1]

        headers = {}
        for line in lines[1:]:
            if not line or ":" not in line:
                continue
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()

        body = b""
        length = int(headers.get("content-length") or 0)
        if length > MAX_BODY_BYTES:
            return Response.error("body too large", 413)
        if length:
            body = await reader.readexactly(length)

        parsed = urlparse(raw_target)
        path = unquote(parsed.path)
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        if method == "OPTIONS":
            return Response(200, b"", "text/plain")
        if not self._authorized(path, headers):
            return Response.json({"error": "missing or invalid bearer token"}, 401)
        return await self._route(method, path, body, query)

    async def _route(self, method: str, path: str, body: bytes,
                     query: dict[str, str] | None = None) -> Response:
        path = path.rstrip("/") or "/"

        # Ring-scoped routes delegate to the same handlers as the default ring,
        # so there is one implementation of each operation.
        if path.startswith("/api/rings/"):
            rest = path[len("/api/rings/"):]
            ring_id, _, tail = rest.partition("/")
            try:
                ring = self._ring(ring_id)
            except LookupError as exc:
                return Response.error(str(exc), 404)
            if not tail and method == "DELETE":
                return await self._decommission_ring(ring_id)
            if not tail and method == "GET":
                return Response.json(self._ring_detail(ring))
            return await self._ring_route(ring, method, "/" + tail, body, query)

        if path == "/api/rings" and method == "GET":
            if self.manager is None:
                return Response.json({"rings": [self._ring_summary(self.bus)]})
            return Response.json({"rings": self.manager.list_rings()})
        if path == "/api/rings" and method == "POST":
            return await self._create_ring(body)
        if path == "/api/station-types" and method == "GET":
            return Response.json({"types": STATION_TYPES})

        if path == "/" and method == "GET":
            return Response(200, DASHBOARD_HTML, "text/html; charset=utf-8")
        if path == "/healthz" and method == "GET":
            return Response.json({"ok": True, "running": self.bus.running})
        if path == self.metrics_path.rstrip("/") and method == "GET":
            return Response(200, self._prometheus_text(), "text/plain; version=0.0.4")
        if path == "/llms.txt" and method == "GET":
            return Response(200, self._agent_instructions(), "text/plain; charset=utf-8")
        if path == "/api/spec" and method == "GET":
            return Response.json(self._agent_spec())
        if path == "/.well-known/ai-plugin.json" and method == "GET":
            return Response.json(self._plugin_manifest())
        # Everything else is ring-scoped; unprefixed paths mean the default ring.
        return await self._ring_route(self.bus, method, path, body, query)

    async def _ring_route(self, ring: Any, method: str, path: str, body: bytes,
                          query: dict[str, str] | None = None) -> Response:
        """Handle an operation against one ring, prefixed or not."""
        path = path.rstrip("/") or "/"
        since = int((query or {}).get("since") or 0)

        if path == "/api/stations" and method == "GET":
            return Response.json({"stations": ring.describe_stations()})
        if path == "/api/stations" and method == "POST":
            return await self._add_station(ring, body)
        if path == "/api/status" and method == "GET":
            return Response.json(ring.status())
        if path == "/api/metrics" and method == "GET":
            return Response.json(ring.metrics.get_snapshot())
        if path == "/api/tasks" and method == "GET":
            return Response.json({"tasks": ring.list_tasks()})
        if path == "/api/inject" and method == "POST":
            return await self._inject(ring, body)

        if path.startswith("/api/stations/"):
            rest = path[len("/api/stations/"):]
            if rest.endswith("/models") and method == "GET":
                return await self._station_models(ring, rest[: -len("/models")])
            if rest and method == "POST":
                return await self._set_station_model(ring, rest, body)
            if rest and method == "DELETE":
                return await self._remove_station(ring, rest)

        if path.startswith("/api/tasks/"):
            rest = path[len("/api/tasks/"):]
            if rest.endswith("/snapshot") and method == "POST":
                return await self._snapshot(ring, rest[: -len("/snapshot")])
            if rest.endswith("/output") and method == "GET":
                return await self._task_output(ring, rest[: -len("/output")])
            if rest.endswith("/trace") and method == "GET":
                return self._task_trace(ring, rest[: -len("/trace")], since)
            if method == "GET":
                detail = ring.get_task(rest)
                if detail is None:
                    return Response.error("task not found", 404)
                return Response.json(detail)

        return Response.error("not found", 404)

    # ------------------------------------------------------------------
    # Endpoints
    # ------------------------------------------------------------------
    async def _inject(self, bus: Any, body: bytes) -> Response:
        try:
            payload = json.loads(body or b"{}")
        except json.JSONDecodeError:
            return Response.error("invalid JSON body", 400)
        if not isinstance(payload, dict):
            return Response.error("body must be a JSON object", 400)

        content = payload.get("content")
        if not isinstance(content, str) or not content.strip():
            return Response.error("'content' must be a non-empty string", 400)

        metadata = payload.get("metadata") or {}
        if not isinstance(metadata, dict):
            return Response.error("'metadata' must be a JSON object", 400)

        overrides = payload.get("overrides", {})
        if overrides is None:
            overrides = {}
        problems = bus.validate_overrides(overrides)
        if problems:
            return Response.json(
                {"error": "invalid overrides", "problems": problems}, 400
            )

        station = payload.get("station") or (
            bus.ring_order[0] if bus.ring_order else None
        )
        if station is None:
            return Response.error("bus has no stations configured", 400)
        if station not in bus.stations:
            return Response.error(
                f"unknown station '{station}'; ring has {', '.join(bus.ring_order)}", 400
            )

        task = RingTask(
            payload=TaskPayload(content=content, metadata=metadata),
            next_station=station,
            overrides=overrides,
        )
        await bus.inject_task(task)
        return Response.json({"task_id": str(task.task_id), "next_station": task.next_station}, 202)

    async def _station_models(self, bus: Any, name: str) -> Response:
        """What this station's endpoint can run, for the dashboard's picker."""
        try:
            models = await bus.station_models(name)
        except LookupError as exc:
            return Response.error(str(exc), 404)
        except Exception as exc:
            # The endpoint being down should not read as "no models exist".
            return Response.json(
                {"station": name, "models": [], "error": f"endpoint unreachable: {exc}"}, 200
            )
        station = bus.stations.get(name)
        return Response.json({
            "station": name,
            "models": models,
            "current": getattr(station, "model", None),
            "allowed_models": getattr(station, "allowed_models", None),
        })

    async def _set_station_model(self, bus: Any, name: str, body: bytes) -> Response:
        try:
            payload = json.loads(body or b"{}")
        except json.JSONDecodeError:
            return Response.error("invalid JSON body", 400)
        if not isinstance(payload, dict) or "model" not in payload:
            return Response.error("body must be {\"model\": \"<model-id>\"}", 400)

        model = payload["model"]
        if not isinstance(model, str) or not model.strip():
            return Response.error("model must be a non-empty string", 400)

        station = bus.stations.get(name)
        if station is None:
            return Response.error(f"unknown station '{name}'", 404)
        if getattr(station, "set_model", None) is None:
            return Response.error(f"station '{name}' runs no inference", 400)

        allowed = getattr(station, "allowed_models", None)
        if allowed and model not in allowed:
            return Response.error(
                f"model '{model}' is not permitted at '{name}'; "
                f"allowed: {', '.join(allowed)}",
                400,
            )
        try:
            available = await bus.station_models(name)
        except Exception as exc:
            return Response.error(f"could not query models for '{name}': {exc}", 503)
        if model not in available:
            return Response.error(
                f"model '{model}' is not currently served by station '{name}'",
                400,
            )

        try:
            previous = bus.set_station_model(name, model)
        except LookupError as exc:
            return Response.error(str(exc), 404)
        except ValueError as exc:
            return Response.error(str(exc), 400)
        return Response.json({
            "station": name,
            "model": model,
            "previous": previous,
            "scope": "runtime only; irb.yaml is restored on restart",
        })

    # ------------------------------------------------------------------
    # Rings
    # ------------------------------------------------------------------
    def _ring_summary(self, ring: Any) -> dict[str, Any]:
        status = ring.status()
        return {
            "ring_id": ring.ring_id,
            "name": ring.name,
            "running": ring.running,
            "is_default": ring.ring_id == "default",
            "created_at": ring.created_at,
            "uptime_seconds": status["uptime_seconds"],
            "station_count": len(ring.ring_order),
            "ring_order": ring.ring_order,
            "station_types": [
                (ring.config.stations.get(n) or {}).get("type", "unknown") for n in ring.ring_order
            ],
            "queue_depth": status["queue_depth"],
            "in_flight": status["in_flight"],
            "total_tasks_ever": status["total_tasks_ever"],
            "tasks_by_status": status["tasks_by_status"],
        }

    def _ring_detail(self, ring: Any) -> dict[str, Any]:
        detail = self._ring_summary(ring)
        detail["stations"] = ring.describe_stations()
        detail["max_turns"] = ring.bus_config.max_turns
        return detail

    async def _create_ring(self, body: bytes) -> Response:
        if self.manager is None:
            return Response.error("this runtime hosts a single ring", 400)
        try:
            payload = json.loads(body or b"{}")
        except json.JSONDecodeError:
            return Response.error("invalid JSON body", 400)
        if not isinstance(payload, dict):
            return Response.error("body must be a JSON object", 400)

        name = payload.get("name")
        stations = payload.get("stations")
        ring_order = payload.get("ring_order")
        if not isinstance(name, str) or not name.strip():
            return Response.error("'name' must be a non-empty string", 400)
        if not isinstance(stations, dict) or not stations:
            return Response.error("'stations' must be a non-empty object", 400)
        if not isinstance(ring_order, list) or len(ring_order) < 2:
            return Response.error("'ring_order' must list at least two stations", 400)

        problems: list[str] = []
        for station_name, spec in stations.items():
            found = validate_spec(spec) + self._spec_violations(spec)
            problems += [f"{station_name}: {p}" for p in found]
        if problems:
            return Response.json({"error": "invalid stations", "problems": problems}, 400)

        try:
            ring = await self.manager.create(
                name=name.strip(),
                stations=stations,
                ring_order=ring_order,
                bus=payload.get("bus"),
                ring_id=payload.get("ring_id"),
            )
        except StationBuildError as exc:
            return Response.error(str(exc), 400)
        except RingPersistenceError as exc:
            # The ring was rolled back; the state file is the source of truth.
            return Response.error(str(exc), 500)
        except Exception as exc:
            logger.exception("ring_create_failed", error=str(exc))
            return Response.error(f"could not create ring: {exc}", 500)
        return Response.json(self._ring_detail(ring), 201)

    async def _decommission_ring(self, ring_id: str) -> Response:
        if self.manager is None:
            return Response.error("this runtime hosts a single ring", 400)
        try:
            await self.manager.decommission(ring_id)
        except LookupError as exc:
            return Response.error(str(exc), 404)
        except ValueError as exc:
            return Response.error(str(exc), 400)
        except RingPersistenceError as exc:
            # Nothing was stopped: the ring stays running and visible.
            return Response.error(str(exc), 500)
        return Response.json({"ring_id": ring_id, "decommissioned": True})

    async def _add_station(self, ring: Any, body: bytes) -> Response:
        """Add a process to a ring — the dashboard's + button."""
        try:
            payload = json.loads(body or b"{}")
        except json.JSONDecodeError:
            return Response.error("invalid JSON body", 400)
        if not isinstance(payload, dict):
            return Response.error("body must be a JSON object", 400)

        name = payload.get("name")
        spec = payload.get("spec") or {
            k: v for k, v in payload.items() if k not in ("name", "position")
        }
        if not isinstance(name, str) or not name.strip():
            return Response.error("'name' must be a non-empty string", 400)

        problems = validate_spec(spec) + self._spec_violations(spec)
        if problems:
            return Response.json({"error": "invalid station", "problems": problems}, 400)

        position = payload.get("position")
        if position is not None and not isinstance(position, int):
            return Response.error("'position' must be an integer index", 400)

        station_name = name.strip()
        old_order = list(ring.ring_order)
        old_specs = {key: dict(value) for key, value in ring.config.stations.items()}
        added = False
        try:
            index = ring.add_station(station_name, spec, position)
            added = True
            if self.manager is not None:
                self.manager.save()
        except StationBuildError as exc:
            return Response.error(str(exc), 400)
        except RingPersistenceError as exc:
            if added:
                ring.ring_order[:] = old_order
                ring.config.stations.clear()
                ring.config.stations.update(old_specs)
                ring.unregister_station(station_name)
            return Response.error(str(exc), 500)
        except Exception as exc:
            logger.exception("station_add_failed", error=str(exc))
            return Response.error(f"could not add station: {exc}", 400)

        return Response.json(
            {"station": station_name, "position": index, "ring_order": ring.ring_order}, 201
        )

    async def _remove_station(self, ring: Any, name: str) -> Response:
        old_order = list(ring.ring_order)
        old_specs = {key: dict(value) for key, value in ring.config.stations.items()}
        old_station = ring.stations.get(name)
        old_task_routes = {
            str(task.task_id): task.next_station for task in ring._task_registry.values()
        }
        try:
            ring.remove_station(name)
            if self.manager is not None:
                self.manager.save()
        except LookupError as exc:
            return Response.error(str(exc), 404)
        except StationBuildError as exc:
            return Response.error(str(exc), 400)
        except RingPersistenceError as exc:
            ring.ring_order[:] = old_order
            ring.config.stations.clear()
            ring.config.stations.update(old_specs)
            if old_station is not None:
                ring.register_station(old_station)
            for task in ring._task_registry.values():
                original = old_task_routes.get(str(task.task_id))
                if original is not None:
                    task.next_station = original
            return Response.error(str(exc), 500)
        return Response.json({"station": name, "removed": True, "ring_order": ring.ring_order})

    def _task_trace(self, bus: Any, task_id: str, since: int = 0) -> Response:
        """Events for one task, for the dashboard's terminal view."""
        trace = bus.get_trace(task_id, since=since)
        if trace is None:
            return Response.error("task not found", 404)
        return Response.json(trace)

    async def _task_output(self, bus: Any, task_id: str) -> Response:
        """Serve the document a task produced when it left the ring."""
        detail = bus.get_task(task_id)
        if detail is None:
            return Response.error("task not found", 404)
        path_str = detail.get("output_path")
        if not path_str:
            return Response.error(
                "this task has no output yet; it is written when the task off-ramps", 404
            )

        path = Path(path_str)
        try:
            body = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return Response.error(f"output file is missing: {path}", 404)
        except OSError as exc:
            return Response.error(f"could not read output: {exc}", 500)

        content_type = {
            ".md": "text/markdown; charset=utf-8",
            ".json": "application/json",
        }.get(path.suffix, "text/plain; charset=utf-8")
        return Response(200, body, content_type)

    async def _snapshot(self, bus: Any, task_id: str) -> Response:
        task = await bus.snapshot_task(task_id)
        if task is None:
            return Response.error("task not found", 404)
        return Response.json({"task_id": task_id, "status": task.status.value})

    # ------------------------------------------------------------------
    # Agent interface
    # ------------------------------------------------------------------
    def _agent_instructions(self) -> str:
        """Plain-text operating instructions for an agent, at /llms.txt.

        Generated from the live ring rather than written by hand, so the
        station names, models, and override rules an agent reads are the ones
        the bus is actually running.
        """
        stations = self.bus.describe_stations()
        status = self.bus.status()

        lines = [
            "# Inference Ring Bus",
            "",
            "An always-on runtime. You inject a task; it circulates through the",
            "stations below, lap after lap, and only leaves when a checkpoint",
            "validator says it is done or it hits the turn limit.",
            "",
            "## Before you inject: two things that surprise people",
            "",
            "1. An LLM station REPLACES the task payload with its own reply. Your",
            "   injected text is consumed on its first pass. On the next lap the",
            "   model receives its own previous output, not your request. Put any",
            "   instruction that must survive into a `system_prompt` override.",
            "2. The ring refines an artifact until it stops changing. Frame work as",
            "   'here is a draft, improve it', not 'answer this question'.",
            "",
            "## Inject",
            "",
            "  POST /api/inject",
            "  Content-Type: application/json",
            "",
            "  {",
            '    "content":  "<the task text, or a whole spec document>",',
            '    "station":  "<optional entry station; defaults to the first>",',
            '    "metadata": {"any": "json object, echoed back on the task"},',
            '    "overrides": {"<station>": {"<setting>": <value>}}',
            "  }",
            "",
            "  → 202 {\"task_id\": \"...\", \"next_station\": \"...\"}",
            "  → 400 {\"error\": \"...\", \"problems\": [...]} if anything is wrong",
            "",
            "Overrides are validated at injection, so a bad model name fails here",
            "rather than several stations into the ring.",
            "",
            "## Stations in this ring",
            "",
        ]

        for entry in stations:
            lines.append(f"### {entry['name']} ({entry['type']})")
            lines.append(f"{entry['role']}")
            if entry.get("model"):
                lines.append(f"Model: {entry['model']}")
            if entry.get("allowed_models"):
                lines.append(f"Model override restricted to: {', '.join(entry['allowed_models'])}")
            if entry.get("overridable"):
                lines.append(f"Overridable per task: {', '.join(entry['overridable'])}")
            else:
                lines.append("Takes no inference overrides.")
            lines.append("")

        first_llm = next(
            (e for e in stations if e.get("overridable") and "system_prompt" in e["overridable"]),
            None,
        )
        if first_llm:
            lines += [
                "## Worked example",
                "",
                "Circulate a spec, run this lap on a specific model, and keep the",
                "instruction alive across laps:",
                "",
                "  curl -X POST $BASE/api/inject -H 'Content-Type: application/json' -d '{",
                '    "content": "# Spec: URL shortener\\n- 7-char base62 codes\\n...",',
                '    "metadata": {"source": "agent", "ticket": "IRB-42"},',
                '    "overrides": {',
                f'      "{first_llm["name"]}": {{',
                f'        "model": "{first_llm.get("model", "<model>")}",',
                '        "system_prompt": "Refine this spec. Return only the spec."',
                "      }",
                "    }",
                "  }'",
                "",
            ]

        lines += [
            "## Read back",
            "",
            "  GET /api/spec            this contract, as JSON",
            "  GET /api/stations        the ring, with per-station override rules",
            "  GET /api/stations/{name}/models   what that station's endpoint serves",
            "  POST /api/stations/{name}         {\"model\": \"...\"} retargets it for",
            "                                    every following task (until restart)",
            "  GET /api/status          queue depth, in-flight, uptime, task counts",
            "  GET /api/tasks           recent tasks, newest first",
            "  GET /api/tasks/{id}      one task with full checkpoint history",
            "  POST /api/tasks/{id}/snapshot   pull a task out for human review",
            "  GET /metrics             Prometheus text",
            "",
            "## Limits",
            "",
            f"  max_turns          {status['max_turns']} laps before a task is forced off the ring",
            f"  tick_interval_ms   {status['tick_interval_ms']}",
            f"  request body       {MAX_BODY_BYTES // (1024 * 1024)}MB",
            "",
            "Poll GET /api/tasks/{id}; a task is finished when status is",
            "'off_ramped' (converged or hit the turn limit) or 'human_review'.",
            "",
        ]
        return "\n".join(lines)

    def _agent_spec(self) -> dict[str, Any]:
        """Machine-readable contract at /api/spec."""
        status = self.bus.status()
        return {
            "name": "Inference Ring Bus",
            "description": (
                "Always-on runtime where tasks circulate through model and validator "
                "stations until a checkpoint validator releases them."
            ),
            "instructions_url": "/llms.txt",
            "semantics": {
                "payload_is_consumed": (
                    "An LLM station replaces task.payload.content with its reply, so "
                    "injected text survives only its first pass. Use a system_prompt "
                    "override for instructions that must persist across laps."
                ),
                "exit_conditions": ["convergence", "max_turns", "human_review"],
            },
            "ring_order": self.bus.ring_order,
            "stations": self.bus.describe_stations(),
            "limits": {
                "max_turns": status["max_turns"],
                "tick_interval_ms": status["tick_interval_ms"],
                "max_request_bytes": MAX_BODY_BYTES,
            },
            "endpoints": [
                {"method": "POST", "path": "/api/inject",
                 "body": {
                     "content": "string, required",
                     "station": "string, optional entry station",
                     "metadata": "object, optional",
                     "overrides": "object, optional: {station: {setting: value}}",
                 },
                 "returns": "202 {task_id, next_station}"},
                {"method": "GET", "path": "/api/stations", "returns": "{stations: [...]}"},
                {"method": "GET", "path": "/api/stations/{name}/models",
                 "returns": "{station, models, current, allowed_models}"},
                {"method": "POST", "path": "/api/stations/{name}",
                 "body": {"model": "string, required"},
                 "returns": "{station, model, previous, scope}",
                 "note": "Changes the station default for every following task, "
                         "runtime only. For one task, use overrides on /api/inject."},
                {"method": "GET", "path": "/api/status", "returns": "bus status"},
                {"method": "GET", "path": "/api/tasks", "returns": "{tasks: [...]}"},
                {"method": "GET", "path": "/api/tasks/{id}", "returns": "task with history"},
                {"method": "POST", "path": "/api/tasks/{id}/snapshot",
                 "returns": "{task_id, status}"},
                {"method": "GET", "path": "/metrics", "returns": "Prometheus text"},
            ],
        }

    def _plugin_manifest(self) -> dict[str, Any]:
        """Plugin-style discovery manifest pointing at the real contract."""
        return {
            "schema_version": "v1",
            "name_for_model": "inference_ring_bus",
            "name_for_human": "Inference Ring Bus",
            "description_for_model": (
                "Inject tasks onto an always-on ring runtime and poll them to "
                "completion. Read /llms.txt first: an LLM station overwrites the "
                "task payload with its own output, so instructions belong in a "
                "system_prompt override."
            ),
            "description_for_human": "Circulate tasks through model and validator stations.",
            "api": {"type": "json", "url": "/api/spec"},
            "instructions": {"type": "text", "url": "/llms.txt"},
        }

    # ------------------------------------------------------------------
    # Metrics rendering
    # ------------------------------------------------------------------
    def _prometheus_text(self) -> str:
        snapshot = self.bus.metrics.get_snapshot()
        lines: list[str] = []
        for name, series in snapshot.get("counters", {}).items():
            lines.append(f"# TYPE {name} counter")
            for tag_tuple, value in series.items():
                lines.append(f"{name}{_render_labels(tag_tuple)} {value}")
        for name, value in snapshot.get("gauges", {}).items():
            lines.append(f"# TYPE {name} gauge")
            lines.append(f"{name} {value}")

        status = self.bus.status()
        lines.append("# TYPE irb_queue_depth_current gauge")
        lines.append(f"irb_queue_depth_current {status['queue_depth']}")
        lines.append("# TYPE irb_in_flight gauge")
        lines.append(f"irb_in_flight {status['in_flight']}")
        lines.append("# TYPE irb_uptime_seconds gauge")
        lines.append(f"irb_uptime_seconds {status['uptime_seconds']:.1f}")
        return "\n".join(lines) + "\n"


def _render_labels(tag_tuple: Any) -> str:
    """Render a sorted tag tuple as Prometheus labels."""
    if not tag_tuple:
        return ""
    pairs = ",".join(f'{k}="{_escape(str(v))}"' for k, v in tag_tuple)
    return "{" + pairs + "}"


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
