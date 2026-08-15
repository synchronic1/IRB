"""Tests for the HTTP control plane."""

from __future__ import annotations

import asyncio
import json

import pytest

from irb.core import RingBus
from irb.server import ControlServer
from irb.station import AbstractStation
from irb.task import Checkpoint, RingTask, TaskPayload


class FakePassStation(AbstractStation):
    async def process(self, task: RingTask) -> Checkpoint:
        return self._pass(reason="ok")


async def _request(port: int, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    """Issue one HTTP request against the control plane and parse the response."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    raw = json.dumps(body).encode() if body is not None else b""
    head = f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n"
    if raw:
        head += f"Content-Type: application/json\r\nContent-Length: {len(raw)}\r\n"
    writer.write(head.encode() + b"\r\n" + raw)
    await writer.drain()
    payload = await reader.read()
    writer.close()
    await writer.wait_closed()

    head_bytes, _, body_bytes = payload.partition(b"\r\n\r\n")
    status = int(head_bytes.split(b"\r\n")[0].split()[1])
    try:
        return status, json.loads(body_bytes)
    except json.JSONDecodeError:
        return status, {"_raw": body_bytes.decode("utf-8", "replace")}


@pytest.fixture
async def running_bus(ring_config):
    """A bus with its control plane bound to an ephemeral port."""
    bus = RingBus(ring_config)
    for name in ("station_a", "station_b", "station_c"):
        bus.register_station(FakePassStation(name))
    server = ControlServer(bus, host="127.0.0.1", port=0)
    await server.start()
    port = server._server.sockets[0].getsockname()[1]
    bus_task = asyncio.create_task(bus.run())
    await asyncio.sleep(0.05)
    try:
        yield bus, port
    finally:
        bus.running = False
        bus._shutdown_event.set()
        bus_task.cancel()
        await asyncio.gather(bus_task, return_exceptions=True)
        await server.stop()
        await bus.checkpoint_manager.close()


@pytest.mark.asyncio
async def test_healthz_and_status(running_bus) -> None:
    _bus, port = running_bus

    status, body = await _request(port, "GET", "/healthz")
    assert status == 200
    assert body["ok"] is True

    status, body = await _request(port, "GET", "/api/status")
    assert status == 200
    assert body["running"] is True
    assert body["ring_order"] == ["station_a", "station_b", "station_c"]


@pytest.mark.asyncio
async def test_inject_reaches_the_running_bus(running_bus) -> None:
    """The regression that mattered: injection must land on the live bus."""
    bus, port = running_bus

    status, body = await _request(port, "POST", "/api/inject", {"content": "hello ring"})
    assert status == 202
    task_id = body["task_id"]

    # The running loop — not a throwaway bus — must pick the task up.
    await asyncio.sleep(0.3)
    assert task_id in bus._task_registry

    status, listing = await _request(port, "GET", "/api/tasks")
    assert status == 200
    assert any(t["task_id"] == task_id for t in listing["tasks"])

    status, detail = await _request(port, "GET", f"/api/tasks/{task_id}")
    assert status == 200
    assert detail["content"] == "hello ring"
    # It circulated: stations recorded checkpoints against it.
    assert detail["checkpoints"] > 0


@pytest.mark.asyncio
async def test_inject_rejects_empty_content(running_bus) -> None:
    _bus, port = running_bus
    status, body = await _request(port, "POST", "/api/inject", {"content": "   "})
    assert status == 400
    assert "content" in body["error"]


@pytest.mark.asyncio
async def test_inject_carries_metadata(running_bus) -> None:
    _bus, port = running_bus
    status, body = await _request(
        port, "POST", "/api/inject", {"content": "tagged", "metadata": {"source": "test"}}
    )
    assert status == 202

    _status, detail = await _request(port, "GET", f"/api/tasks/{body['task_id']}")
    assert detail["metadata"] == {"source": "test"}


@pytest.mark.asyncio
async def test_inject_rejects_non_object_metadata(running_bus) -> None:
    _bus, port = running_bus
    status, body = await _request(
        port, "POST", "/api/inject", {"content": "x", "metadata": ["not", "an", "object"]}
    )
    assert status == 400
    assert "metadata" in body["error"]


@pytest.mark.asyncio
async def test_unknown_task_and_route_404(running_bus) -> None:
    _bus, port = running_bus
    status, _ = await _request(port, "GET", "/api/tasks/does-not-exist")
    assert status == 404
    status, _ = await _request(port, "GET", "/nope")
    assert status == 404


@pytest.mark.asyncio
async def test_metrics_endpoint_is_prometheus_text(running_bus) -> None:
    _bus, port = running_bus
    await _request(port, "POST", "/api/inject", {"content": "metric me"})
    status, body = await _request(port, "GET", "/metrics")
    assert status == 200
    text = body["_raw"]
    assert "# TYPE irb_tasks_injected counter" in text
    assert "irb_uptime_seconds" in text


@pytest.mark.asyncio
async def test_dashboard_is_served(running_bus) -> None:
    _bus, port = running_bus
    status, body = await _request(port, "GET", "/")
    assert status == 200
    assert "Inference Ring Bus" in body["_raw"]
