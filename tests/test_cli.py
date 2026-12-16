import json
from pathlib import Path

from typer.testing import CliRunner

from agentpm.cli import app

runner = CliRunner()


def test_cli_help_lists_validate_command() -> None:
    result = runner.invoke(app, ["--help"])

    assert result.exit_code == 0
    assert "validate" in result.output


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
