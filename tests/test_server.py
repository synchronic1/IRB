"""Tests for the HTTP control plane."""

from __future__ import annotations

import asyncio
import json

import pytest

from irb.core import RingBus
from irb.server import ControlServer
from irb.station import AbstractStation, ModelBackedStation
from irb.task import Checkpoint, RingTask


class FakePassStation(ModelBackedStation):
    """Stands in for an inference station: always passes, accepts overrides."""

    OVERRIDABLE = ("model", "temperature", "system_prompt")

    def __init__(
        self,
        name: str,
        allowed_models: list[str] | None = None,
        live_models: list[str] | None = None,
    ) -> None:
        super().__init__(name)
        self.model = "default-model"
        self.endpoint = "http://fake.test/v1"
        self.allowed_models = allowed_models
        self.live_models = live_models or ["muse", "muse-glimmer", "triage"]

    async def available_models(self) -> list[str]:
        return list(self.live_models)

    async def process(self, task: RingTask) -> Checkpoint:
        return self._pass(reason="ok")


class FakeGuardStation(AbstractStation):
    """A non-inference station: takes no overrides at all."""

    async def process(self, task: RingTask) -> Checkpoint:
        return self._pass(reason="guarded")


async def _request(
    port: int,
    method: str,
    path: str,
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    """Issue one HTTP request against the control plane and parse the response."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    raw = json.dumps(body).encode() if body is not None else b""
    head = f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n"
    for name, value in (headers or {}).items():
        head += f"{name}: {value}\r\n"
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
    bus.register_station(FakePassStation("station_a"))
    bus.register_station(FakePassStation("station_b", allowed_models=["muse", "muse-glimmer"]))
    bus.register_station(FakeGuardStation("station_c"))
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


@pytest.mark.asyncio
async def test_overrides_are_carried_and_rejected(running_bus) -> None:
    """A caller can retarget inference per station, and bad requests fail fast."""
    bus, port = running_bus

    status, body = await _request(port, "POST", "/api/inject", {
        "content": "spec",
        "overrides": {"station_a": {"model": "muse-glimmer", "system_prompt": "Refine."}},
    })
    assert status == 202
    _s, detail = await _request(port, "GET", f"/api/tasks/{body['task_id']}")
    assert detail["overrides"]["station_a"]["model"] == "muse-glimmer"

    # Unknown station
    status, body = await _request(port, "POST", "/api/inject", {
        "content": "x", "overrides": {"nope": {"model": "m"}},
    })
    assert status == 400
    assert any("unknown station" in p for p in body["problems"])

    # A setting the station does not expose — endpoint stays server-controlled.
    status, body = await _request(port, "POST", "/api/inject", {
        "content": "x", "overrides": {"station_a": {"endpoint": "http://evil"}},
    })
    assert status == 400
    assert any("not overridable" in p for p in body["problems"])

    # A model outside the station's allowlist.
    status, body = await _request(port, "POST", "/api/inject", {
        "content": "x", "overrides": {"station_b": {"model": "some-other-model"}},
    })
    assert status == 400
    assert any("not permitted" in p for p in body["problems"])

    # An allowlisted model is accepted.
    status, _body = await _request(port, "POST", "/api/inject", {
        "content": "x", "overrides": {"station_b": {"model": "muse"}},
    })
    assert status == 202

    # A guard station takes no overrides at all.
    status, body = await _request(port, "POST", "/api/inject", {
        "content": "x", "overrides": {"station_c": {"model": "muse"}},
    })
    assert status == 400
    assert any("no inference overrides" in p for p in body["problems"])

    # Type and range validation prevents malformed judge/LLM settings from
    # reaching a plugin several stations later.
    bus.stations["station_a"].OVERRIDABLE = (
        "model", "temperature", "max_tokens", "criteria", "threshold", "system_prompt"
    )
    status, body = await _request(port, "POST", "/api/inject", {
        "content": "x", "overrides": {"station_a": {"temperature": "hot"}},
    })
    assert status == 400
    assert any("temperature" in p for p in body["problems"])

    status, body = await _request(port, "POST", "/api/inject", {
        "content": "x", "overrides": {"station_a": {"max_tokens": 0}},
    })
    assert status == 400
    assert any("max_tokens" in p for p in body["problems"])

    status, body = await _request(port, "POST", "/api/inject", {
        "content": "x", "overrides": {"station_a": {"criteria": []}},
    })
    assert status == 400
    assert any("criteria" in p for p in body["problems"])

    status, body = await _request(port, "POST", "/api/inject", {
        "content": "x", "overrides": {"station_a": {"threshold": -0.1}},
    })
    assert status == 400
    assert any("threshold" in p for p in body["problems"])

    # False-y non-object values must not bypass validation by becoming `{}`.
    status, body = await _request(port, "POST", "/api/inject", {
        "content": "x", "overrides": [],
    })
    assert status == 400
    assert "JSON object" in body["problems"][0]


@pytest.mark.asyncio
async def test_unknown_entry_station_is_rejected(running_bus) -> None:
    _bus, port = running_bus
    status, body = await _request(port, "POST", "/api/inject",
                                  {"content": "x", "station": "ghost"})
    assert status == 400
    assert "unknown station" in body["error"]


@pytest.mark.asyncio
async def test_agent_contract_is_served(running_bus) -> None:
    _bus, port = running_bus

    status, body = await _request(port, "GET", "/llms.txt")
    assert status == 200
    text = body["_raw"]
    # The contract must warn about the payload being consumed.
    assert "REPLACES the task payload" in text
    assert "POST /api/inject" in text
    assert "station_a" in text

    status, spec = await _request(port, "GET", "/api/spec")
    assert status == 200
    assert spec["ring_order"] == ["station_a", "station_b", "station_c"]
    assert spec["limits"]["max_turns"] == 10

    status, manifest = await _request(port, "GET", "/.well-known/ai-plugin.json")
    assert status == 200
    assert manifest["api"]["url"] == "/api/spec"


@pytest.mark.asyncio
async def test_stations_index_describes_the_ring(running_bus) -> None:
    _bus, port = running_bus
    status, body = await _request(port, "GET", "/api/stations")
    assert status == 200
    names = [s["name"] for s in body["stations"]]
    assert names == ["station_a", "station_b", "station_c"]
    assert all(s["role"] for s in body["stations"])


@pytest.mark.asyncio
async def test_station_model_listing_and_retarget(running_bus) -> None:
    """Clicking a station in the UI hits these: list what it can run, then set it."""
    bus, port = running_bus

    status, body = await _request(port, "GET", "/api/stations/station_a/models")
    assert status == 200
    assert body["current"] == "default-model"
    assert "muse" in body["models"]

    status, body = await _request(port, "POST", "/api/stations/station_a", {"model": "muse"})
    assert status == 200
    assert body["model"] == "muse"
    assert body["previous"] == "default-model"
    assert bus.stations["station_a"].model == "muse"

    # The allowlist is enforced on retarget, not just on per-task overrides.
    status, body = await _request(port, "POST", "/api/stations/station_b", {"model": "forbidden"})
    assert status == 400
    assert "not permitted" in body["error"]

    # A guard station runs no inference.
    status, body = await _request(port, "POST", "/api/stations/station_c", {"model": "muse"})
    assert status == 400
    assert "no inference" in body["error"]

    status, body = await _request(port, "POST", "/api/stations/ghost", {"model": "muse"})
    assert status == 404

    status, body = await _request(port, "POST", "/api/stations/station_a", {"nope": 1})
    assert status == 400


@pytest.mark.asyncio
async def test_model_picker_uses_live_endpoint_inventory(running_bus) -> None:
    """An allowlist cannot make a model appear after the endpoint stops serving it."""
    bus, port = running_bus
    bus.stations["station_b"].live_models = ["muse"]

    status, body = await _request(port, "GET", "/api/stations/station_b/models")
    assert status == 200
    assert body["models"] == ["muse"]

    status, body = await _request(
        port, "POST", "/api/stations/station_b", {"model": "muse-glimmer"}
    )
    assert status == 400
    assert "not currently served" in body["error"]
    assert bus.stations["station_b"].model == "default-model"


@pytest.fixture
async def authenticated_bus(ring_config):
    """A control plane that requires a bearer token."""
    bus = RingBus(ring_config)
    bus.register_station(FakePassStation("station_a"))
    bus.register_station(FakePassStation("station_b"))
    bus.register_station(FakeGuardStation("station_c"))
    server = ControlServer(bus, host="127.0.0.1", port=0, api_token="s3cret")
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
async def test_api_requires_the_configured_bearer_token(authenticated_bus) -> None:
    _bus, port = authenticated_bus

    status, _body = await _request(port, "GET", "/api/stations")
    assert status == 401

    status, _body = await _request(
        port, "GET", "/api/stations", headers={"Authorization": "Bearer wrong"}
    )
    assert status == 401

    status, body = await _request(
        port, "GET", "/api/stations", headers={"Authorization": "Bearer s3cret"}
    )
    assert status == 200
    assert [s["name"] for s in body["stations"]] == ["station_a", "station_b", "station_c"]

    # Probes and the dashboard stay reachable so a client can discover the token.
    status, _body = await _request(port, "GET", "/healthz")
    assert status == 200


@pytest.mark.asyncio
async def test_non_loopback_bind_without_a_token_is_refused(ring_config, monkeypatch) -> None:
    """Fail closed rather than expose an unauthenticated control plane."""
    monkeypatch.delenv("IRB_API_TOKEN", raising=False)
    bus = RingBus(ring_config)
    server = ControlServer(bus, host="0.0.0.0", port=0)
    with pytest.raises(RuntimeError, match="IRB_API_TOKEN"):
        await server.start()


@pytest.mark.asyncio
async def test_http_cannot_set_an_untrusted_endpoint(running_bus) -> None:
    """A caller may not point a station at an arbitrary host (SSRF)."""
    _bus, port = running_bus
    status, body = await _request(port, "POST", "/api/stations", {
        "name": "remote",
        "spec": {"type": "llm", "endpoint": "http://169.254.169.254/v1"},
    })
    assert status == 400
    assert any("not allowlisted" in p for p in body["problems"])
