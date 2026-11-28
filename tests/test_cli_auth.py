"""Tests for control-plane authentication in the CLI.

`_call` is the single path every HTTP command uses. These tests pin the two
behaviours the follow-up requires: a configured IRB_API_TOKEN is sent as a
bearer token, and a token-less loopback deployment still works unchanged.
They also pin that the token is withheld from third-party model endpoints.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from irb import cli
from irb.cli import app

runner = CliRunner()


class _FakeResponse:
    def __init__(self, body: bytes = b"{}") -> None:
        self.body = body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def read(self) -> bytes:
        return self.body


def _capture_request(monkeypatch: pytest.MonkeyPatch) -> dict:
    captured: dict = {}

    def fake_urlopen(request, timeout=None):
        captured["request"] = request
        captured["timeout"] = timeout
        return _FakeResponse()

    monkeypatch.setattr("irb.cli.urllib.request.urlopen", fake_urlopen)
    return captured


def test_call_sends_bearer_when_token_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IRB_API_TOKEN", "s3cret-token")
    captured = _capture_request(monkeypatch)

    assert cli._call("http://127.0.0.1:9090/api/status") == {}

    assert captured["request"].get_header("Authorization") == "Bearer s3cret-token"


def test_call_stays_unauthenticated_without_a_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IRB_API_TOKEN", raising=False)
    captured = _capture_request(monkeypatch)

    cli._call("http://127.0.0.1:9090/api/status")

    assert captured["request"].get_header("Authorization") is None


def test_post_keeps_json_content_type_and_bearer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IRB_API_TOKEN", "s3cret-token")
    captured = _capture_request(monkeypatch)

    cli._call("http://127.0.0.1:9090/api/inject", method="POST", payload={"content": "x"})

    request = captured["request"]
    assert request.get_header("Authorization") == "Bearer s3cret-token"
    assert request.get_header("Content-type") == "application/json"


def test_call_can_withhold_the_token_from_a_third_party(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IRB_API_TOKEN", "s3cret-token")
    captured = _capture_request(monkeypatch)

    cli._call("https://models.example/v1/models", send_token=False)

    assert captured["request"].get_header("Authorization") is None


def test_models_command_never_sends_the_control_plane_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`models` talks to station endpoints, which must not see IRB_API_TOKEN."""
    cfg = SimpleNamespace(
        ring_topology=["station_a"],
        get_station_config=lambda name: {
            "endpoint": "https://models.example/v1",
            "model": "model-a",
        },
    )
    monkeypatch.setattr(cli, "load_config", lambda path: cfg)

    seen: dict = {}

    def fake_call(url: str, **kwargs: object) -> dict:
        seen["url"] = url
        seen["send_token"] = kwargs.get("send_token")
        return {"data": [{"id": "model-a"}]}

    monkeypatch.setattr(cli, "_call", fake_call)

    result = runner.invoke(app, ["models"])

    assert result.exit_code == 0, result.output
    assert seen["url"] == "https://models.example/v1/models"
    assert seen["send_token"] is False
