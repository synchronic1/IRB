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
import json
from typing import Any
from urllib.parse import unquote, urlparse

import structlog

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
    404: "Not Found",
    405: "Method Not Allowed",
    413: "Payload Too Large",
    500: "Internal Server Error",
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
            "Access-Control-Allow-Headers: Content-Type\r\n"
            "Access-Control-Allow-Methods: GET, POST, OPTIONS\r\n"
            "Cache-Control: no-store\r\n"
            "Connection: close\r\n"
            "\r\n"
        )
        return head.encode("utf-8") + self.body


class ControlServer:
    """Serves the IRB API, dashboard, and metrics for a running bus."""

    def __init__(self, bus: Any, host: str = "0.0.0.0", port: int = 9090,
                 metrics_path: str = "/metrics") -> None:
        self.bus = bus
        self.host = host
        self.port = port
        self.metrics_path = metrics_path
        self._server: asyncio.AbstractServer | None = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def start(self) -> asyncio.AbstractServer:
        self._server = await asyncio.start_server(self._handle_client, self.host, self.port)
        logger.info("control_server_started", host=self.host, port=self.port)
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

        path = unquote(urlparse(raw_target).path)
        if method == "OPTIONS":
            return Response(200, b"", "text/plain")
        return await self._route(method, path, body)

    async def _route(self, method: str, path: str, body: bytes) -> Response:
        path = path.rstrip("/") or "/"

        if path == "/" and method == "GET":
            return Response(200, DASHBOARD_HTML, "text/html; charset=utf-8")
        if path == "/healthz" and method == "GET":
            return Response.json({"ok": True, "running": self.bus.running})
        if path == self.metrics_path.rstrip("/") and method == "GET":
            return Response(200, self._prometheus_text(), "text/plain; version=0.0.4")
        if path == "/api/status" and method == "GET":
            return Response.json(self.bus.status())
        if path == "/api/metrics" and method == "GET":
            return Response.json(self.bus.metrics.get_snapshot())
        if path == "/api/tasks" and method == "GET":
            return Response.json({"tasks": self.bus.list_tasks()})
        if path == "/api/inject" and method == "POST":
            return await self._inject(body)

        if path.startswith("/api/tasks/"):
            rest = path[len("/api/tasks/"):]
            if rest.endswith("/snapshot") and method == "POST":
                return await self._snapshot(rest[: -len("/snapshot")])
            if method == "GET":
                detail = self.bus.get_task(rest)
                if detail is None:
                    return Response.error("task not found", 404)
                return Response.json(detail)

        return Response.error("not found", 404)

    # ------------------------------------------------------------------
    # Endpoints
    # ------------------------------------------------------------------
    async def _inject(self, body: bytes) -> Response:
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

        station = payload.get("station") or (
            self.bus.ring_order[0] if self.bus.ring_order else None
        )
        if station is None:
            return Response.error("bus has no stations configured", 400)

        task = RingTask(
            payload=TaskPayload(content=content, metadata=metadata),
            next_station=station,
        )
        await self.bus.inject_task(task)
        return Response.json({"task_id": str(task.task_id), "next_station": task.next_station}, 202)

    async def _snapshot(self, task_id: str) -> Response:
        task = await self.bus.snapshot_task(task_id)
        if task is None:
            return Response.error("task not found", 404)
        return Response.json({"task_id": task_id, "status": task.status.value})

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
