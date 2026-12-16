import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agentpm import cli
from agentpm.cli import app
from agentpm.models import RegistryEntry, SearchResponse

runner = CliRunner()


def test_cli_help_lists_validate_and_search_commands() -> None:
    result = runner.invoke(app, ["--help"])

    assert result.exit_code == 0
    assert "validate" in result.output
    assert "search" in result.output


def test_cli_validate_valid_plugin_exits_zero(tmp_path: Path) -> None:
    plugin_dir = tmp_path / "cli-valid"
    plugin_dir.mkdir()
    (plugin_dir / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agentplugins.dev/schemas/plugin.v1.json",
                "name": "cli-test-plugin",
            }
        ),
        encoding="utf-8",
    )

    result = runner.invoke(app, ["validate", str(plugin_dir)])

    assert result.exit_code == 0
    assert "cli-test-plugin" in result.output


def test_cli_validate_invalid_plugin_exits_nonzero(tmp_path: Path) -> None:
    plugin_dir = tmp_path / "cli-invalid"
    plugin_dir.mkdir()
    (plugin_dir / "plugin.json").write_text(
        json.dumps({"name": "missing-schema"}),
        encoding="utf-8",
    )

    result = runner.invoke(app, ["validate", str(plugin_dir)])

    assert result.exit_code == 1
    assert "$schema" in result.output


def test_cli_search_renders_results_table(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_response = SearchResponse(
        query="filesystem",
        results=[
            RegistryEntry(
                name="io.example/filesystem",
                item_type="MCP",
                transport="stdio",
                source="MCP Registry",
            ),
            RegistryEntry(
                name="acme/fs-skill",
                item_type="Skill",
                transport="n/a",
                source="GitHub",
            ),
        ],
    )

    def fake_search(query: str, limit: int = 20, bypass_cache: bool = False) -> SearchResponse:
        assert query == "filesystem"
        assert limit == 20
        assert bypass_cache is False
        return mock_response

    monkeypatch.setattr(cli, "search_registry", fake_search)

    result = runner.invoke(app, ["search", "filesystem"])

    assert result.exit_code == 0
    assert "io.example/filesystem" in result.output
    assert "MCP" in result.output
    assert "stdio" in result.output
    assert "MCP Registry" in result.output
    assert "acme/fs-skill" in result.output
    assert "Skill" in result.output
    assert "GitHub" in result.output


def test_cli_search_handles_empty_results(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        cli,
        "search_registry",
        lambda query, limit=20, bypass_cache=False: SearchResponse(query=query),
    )

    result = runner.invoke(app, ["search", "nonexistent-pkg"])

    assert result.exit_code == 0
    assert "No results found" in result.output
