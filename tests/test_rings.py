"""Tests for multi-ring hosting and runtime composition."""

from __future__ import annotations

import asyncio

import pytest

from irb.core import RingBus
from irb.factory import build_station
from irb.manager import RingManager, RingPersistenceError
from irb.server import ControlServer
from tests.test_server import FakePassStation, _request


@pytest.fixture
async def hosted(ring_config, tmp_path):
    """A manager hosting the default ring, served over the control plane."""
    bus = RingBus(ring_config)
    bus.register_station(FakePassStation("station_a"))
    bus.register_station(FakePassStation("station_b"))
    bus.register_station(FakePassStation("station_c"))
    manager = RingManager(state_path=tmp_path / "rings.json")
    await manager.register(bus, start=True)

    server = ControlServer(bus, host="127.0.0.1", port=0, manager=manager)
    await server.start()
    port = server._server.sockets[0].getsockname()[1]
    await asyncio.sleep(0.05)
    try:
        yield manager, port, tmp_path
    finally:
        await server.stop()
        await manager.shutdown()


def _guard_ring(name="second"):
    return {
        "name": name,
        "ring_order": ["in", "conv", "out"],
        "stations": {
            "in": {"type": "input_validation"},
            "conv": {"type": "convergence", "stable_turns": 2},
            "out": {"type": "output_validation"},
        },
    }


@pytest.mark.asyncio
async def test_create_list_and_decommission_ring(hosted) -> None:
    manager, port, _tmp = hosted

    status, body = await _request(port, "GET", "/api/rings")
    assert status == 200
    assert [r["ring_id"] for r in body["rings"]] == ["default"]

    status, created = await _request(port, "POST", "/api/rings", _guard_ring())
    assert status == 201
    assert created["ring_id"] == "second"
    assert created["station_count"] == 3

    status, body = await _request(port, "GET", "/api/rings")
    assert sorted(r["ring_id"] for r in body["rings"]) == ["default", "second"]

    # Rings are independent: injecting into one leaves the other empty.
    status, _ = await _request(port, "POST", "/api/rings/second/api/inject", {"content": "hi"})
    assert status == 202
    await asyncio.sleep(0.2)
    _s, second = await _request(port, "GET", "/api/rings/second/api/tasks")
    _s, default = await _request(port, "GET", "/api/rings/default/api/tasks")
    assert len(second["tasks"]) == 1
    assert len(default["tasks"]) == 0

    status, body = await _request(port, "DELETE", "/api/rings/second")
    assert status == 200
    assert not manager.exists("second")


@pytest.mark.asyncio
async def test_ring_order_rejects_duplicate_stations(hosted) -> None:
    _manager, port, _tmp = hosted
    payload = _guard_ring("duplicate")
    payload["ring_order"] = ["in", "conv", "in"]

    status, body = await _request(port, "POST", "/api/rings", payload)
    assert status == 400
    assert "unique" in body["error"]


@pytest.mark.asyncio
async def test_ring_create_rolls_back_when_state_cannot_be_written(tmp_path) -> None:
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("blocked")
    manager = RingManager(state_path=blocker / "rings.json")

    with pytest.raises(RingPersistenceError):
        await manager.create(**_guard_ring("not-durable"))

    assert not manager.exists("not-durable")
    await manager.shutdown()


@pytest.mark.asyncio
async def test_station_change_rolls_back_when_state_cannot_be_written(hosted) -> None:
    manager, port, tmp_path = hosted
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("blocked")
    manager._state_path = blocker / "rings.json"

    status, body = await _request(port, "POST", "/api/rings/default/api/stations", {
        "name": "not-durable",
        "spec": {"type": "output_validation"},
    })
    assert status == 500
    assert "not-durable" not in manager.get("default").stations


@pytest.mark.asyncio
async def test_decommission_stays_live_when_state_cannot_be_written(hosted) -> None:
    manager, port, tmp_path = hosted
    status, _body = await _request(port, "POST", "/api/rings", _guard_ring("second"))
    assert status == 201

    blocker = tmp_path / "not-a-directory"
    blocker.write_text("blocked")
    manager._state_path = blocker / "rings.json"

    status, body = await _request(port, "DELETE", "/api/rings/second")
    assert status == 500
    assert "could not write ring state" in body["error"]
    assert manager.exists("second")
    assert manager.get("second").running is True


@pytest.mark.asyncio
async def test_manager_shutdown_request_stops_every_ring(hosted) -> None:
    manager, _port, _tmp = hosted
    await manager.create(**_guard_ring("second"))

    manager.request_shutdown()
    await asyncio.sleep(0.03)

    assert all(not ring.running for ring in manager._rings.values())


@pytest.mark.asyncio
async def test_default_ring_cannot_be_decommissioned(hosted) -> None:
    _manager, port, _tmp = hosted
    status, body = await _request(port, "DELETE", "/api/rings/default")
    assert status == 400
    assert "irb.yaml" in body["error"]


@pytest.mark.asyncio
async def test_add_and_remove_a_station_at_runtime(hosted) -> None:
    """The + button: add a process to a live ring."""
    manager, port, _tmp = hosted

    status, body = await _request(port, "POST", "/api/rings/default/api/stations", {
        "name": "extra_guard",
        "spec": {"type": "output_validation"},
        "position": 1,
    })
    assert status == 201
    assert body["ring_order"] == ["station_a", "extra_guard", "station_b", "station_c"]
    assert "extra_guard" in manager.get("default").stations

    # It shows up in the index the dashboard and agents read.
    _s, stations = await _request(port, "GET", "/api/rings/default/api/stations")
    assert [s["name"] for s in stations["stations"]][1] == "extra_guard"

    status, body = await _request(port, "DELETE", "/api/rings/default/api/stations/extra_guard")
    assert status == 200
    assert body["ring_order"] == ["station_a", "station_b", "station_c"]


@pytest.mark.asyncio
async def test_add_station_rejects_bad_specs(hosted) -> None:
    _manager, port, _tmp = hosted

    status, body = await _request(port, "POST", "/api/rings/default/api/stations",
                                  {"name": "x", "spec": {"type": "nonsense"}})
    assert status == 400
    assert any("unknown station type" in p for p in body["problems"])

    # An llm station needs an endpoint and model.
    status, body = await _request(port, "POST", "/api/rings/default/api/stations",
                                  {"name": "m", "spec": {"type": "llm"}})
    assert status == 400
    assert any("required" in p for p in body["problems"])

    # Duplicate name.
    status, body = await _request(port, "POST", "/api/rings/default/api/stations",
                                  {"name": "station_a", "spec": {"type": "convergence"}})
    assert status == 400
    assert "already exists" in body["error"]


@pytest.mark.asyncio
async def test_a_ring_keeps_at_least_two_stations(hosted) -> None:
    manager, port, _tmp = hosted
    await _request(port, "DELETE", "/api/rings/default/api/stations/station_c")
    status, body = await _request(port, "DELETE", "/api/rings/default/api/stations/station_b")
    assert status == 400
    assert "at least two" in body["error"]


@pytest.mark.asyncio
async def test_python_script_station_is_refused_over_http(hosted, tmp_path) -> None:
    """A caller may not point the server at a local .py file to execute."""
    _manager, port, _t = hosted
    script = tmp_path / "step.py"
    script.write_text(
        "def run(task):\n"
        "    task.payload.content = task.payload.content.upper()\n"
        "    return {'ok': True}\n"
    )
    status, body = await _request(port, "POST", "/api/rings/default/api/stations", {
        "name": "shout",
        "spec": {"type": "tool", "script": str(script), "function": "run"},
    })
    assert status == 400
    assert any("not accepted over HTTP" in p for p in body["problems"])


def test_python_script_station_still_builds_from_config(tmp_path) -> None:
    """The trusted config/CLI path keeps the capability."""
    script = tmp_path / "step.py"
    script.write_text("def run(task):\n    return {'ok': True}\n")
    station = build_station(
        "shout", {"type": "tool", "script": str(script), "function": "run"}
    )
    assert station.name == "shout"


@pytest.mark.asyncio
async def test_rings_are_restored_after_restart(hosted, tmp_path) -> None:
    """Reusable until decommissioned: a ring survives the process going away."""
    manager, port, state_dir = hosted
    await _request(port, "POST", "/api/rings", _guard_ring("persisted"))
    assert (state_dir / "rings.json").is_file()

    fresh = RingManager(state_path=state_dir / "rings.json")
    restored = await fresh.restore()
    try:
        assert restored == 1
        assert fresh.exists("persisted")
        assert fresh.get("persisted").ring_order == ["in", "conv", "out"]
    finally:
        await fresh.shutdown()
