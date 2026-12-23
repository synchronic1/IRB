"""Tests for control-plane authentication in the CLI.

`_call` is the single path every HTTP command uses. These tests pin the two
behaviours the follow-up requires: a configured IRB_API_TOKEN is sent as a
bearer token, and a token-less loopback deployment still works unchanged.
They also pin that the token is withheld from third-party model endpoints.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest
import typer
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

    def fake_open(self, request, data=None, timeout=None):
        captured["request"] = request
        captured["timeout"] = timeout
        return _FakeResponse()

    monkeypatch.setattr("irb.cli.urllib.request.OpenerDirector.open", fake_open)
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


def test_surrounding_whitespace_in_the_token_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IRB_API_TOKEN", "s3cret-token\n")
    captured = _capture_request(monkeypatch)

    cli._call("http://127.0.0.1:9090/api/status")

    assert captured["request"].get_header("Authorization") == "Bearer s3cret-token"


@contextmanager
def _server(redirect_to: str | None = None) -> Iterator[tuple[str, list]]:
    """Loopback server that redirects /api/status, or answers {}, and logs requests."""
    seen: list = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append((self.path, self.headers.get("Authorization")))
            redirect = redirect_to is not None and self.path == "/api/status"
            self.send_response(302 if redirect else 200)
            if redirect:
                self.send_header("Location", redirect_to)
            self.send_header("Content-Length", "0" if redirect else "2")
            self.end_headers()
            if not redirect:
                self.wfile.write(b"{}")

        def log_message(self, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", seen
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_token_does_not_follow_a_redirect_to_another_origin(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("IRB_API_TOKEN", "s3cret-token")
    with _server() as (other, other_seen), _server(f"{other}/login") as (bus, bus_seen):
        with pytest.raises(typer.Exit):
            cli._call(f"{bus}/api/status")

    assert bus_seen == [("/api/status", "Bearer s3cret-token")]
    assert other_seen == []
    assert "another origin" in capsys.readouterr().err


def test_token_follows_a_redirect_within_the_same_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IRB_API_TOKEN", "s3cret-token")
    with _server("/api/status/") as (bus, seen):
        assert cli._call(f"{bus}/api/status") == {}

    assert seen[-1] == ("/api/status/", "Bearer s3cret-token")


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
