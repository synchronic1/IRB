"""Tests for `irb inject` input resolution.

These cover the validation that runs before any config load or network call,
so they need neither a config file nor a running bus.
"""

from __future__ import annotations

from typer.testing import CliRunner

from irb.cli import app

runner = CliRunner()


def test_rejects_both_argument_and_file(tmp_path) -> None:
    spec = tmp_path / "spec.md"
    spec.write_text("# spec\n")
    result = runner.invoke(app, ["inject", "some task", "--file", str(spec)])
    assert result.exit_code == 1
    assert "not both" in result.output


def test_rejects_missing_file() -> None:
    result = runner.invoke(app, ["inject", "--file", "/nonexistent/spec.md"])
    assert result.exit_code == 1
    assert "No such file" in result.output


def test_rejects_oversized_file(tmp_path) -> None:
    big = tmp_path / "big.md"
    big.write_text("x" * (1024 * 1024 + 1))
    result = runner.invoke(app, ["inject", "--file", str(big)])
    assert result.exit_code == 1
    assert "limit is" in result.output


def test_rejects_non_utf8_file(tmp_path) -> None:
    binary = tmp_path / "blob.bin"
    binary.write_bytes(b"\xff\xfe\x00\x01")
    result = runner.invoke(app, ["inject", "--file", str(binary)])
    assert result.exit_code == 1
    assert "not UTF-8" in result.output


def test_rejects_empty_file(tmp_path) -> None:
    empty = tmp_path / "empty.md"
    empty.write_text("   \n")
    result = runner.invoke(app, ["inject", "--file", str(empty)])
    assert result.exit_code == 1
    assert "empty" in result.output


def test_rejects_invalid_metadata_json(tmp_path) -> None:
    spec = tmp_path / "spec.md"
    spec.write_text("# spec\n")
    result = runner.invoke(app, ["inject", "--file", str(spec), "--metadata", "{not json"])
    assert result.exit_code == 1
    assert "not valid JSON" in result.output


def test_rejects_non_object_metadata(tmp_path) -> None:
    spec = tmp_path / "spec.md"
    spec.write_text("# spec\n")
    result = runner.invoke(app, ["inject", "--file", str(spec), "--metadata", '["a"]'])
    assert result.exit_code == 1
    assert "must be a JSON object" in result.output
