import json
from pathlib import Path

import pytest

from agentpm.adapters import (
    AntigravityAdapter,
    ClaudeAdapter,
    ConfigFormatError,
    CursorAdapter,
    detect_installed_adapters,
    resolve_target_adapters,
)


def test_claude_adapter_resolves_paths_across_platforms(tmp_path: Path) -> None:
    darwin = ClaudeAdapter(platform_name="darwin", home_dir=tmp_path)
    linux = ClaudeAdapter(platform_name="linux", home_dir=tmp_path)
    windows = ClaudeAdapter(platform_name="win32", home_dir=tmp_path)

    assert darwin.config_path == (
        tmp_path / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    )
    assert linux.config_path == tmp_path / ".config" / "Claude" / "claude_desktop_config.json"
    assert windows.config_path == (
        tmp_path / "AppData" / "Roaming" / "Claude" / "claude_desktop_config.json"
    )


def test_cursor_and_antigravity_adapter_paths(tmp_path: Path) -> None:
    cursor = CursorAdapter(platform_name="darwin", home_dir=tmp_path)
    antigravity = AntigravityAdapter(platform_name="linux", home_dir=tmp_path)

    assert cursor.config_path == tmp_path / ".cursor" / "mcp.json"
    assert antigravity.config_path == tmp_path / ".gemini" / "antigravity" / "mcp_config.json"


def test_adapter_upsert_preserves_existing_servers_and_creates_bak_backup(tmp_path: Path) -> None:
    config_file = tmp_path / ".cursor" / "mcp.json"
    config_file.parent.mkdir(parents=True)
    original_content = {
        "theme": "dark",
        "mcpServers": {
            "user-existing": {
                "command": "node",
                "args": ["existing.js"],
            }
        },
    }
    config_file.write_text(json.dumps(original_content, indent=2), encoding="utf-8")

    adapter = CursorAdapter(config_path=config_file)
    backup_path = adapter.upsert_servers(
        {
            "new-plugin-server": {
                "command": "npx",
                "args": ["-y", "example-server"],
            }
        }
    )

    assert backup_path is not None
    assert backup_path.name == "mcp.json.bak"
    assert backup_path.exists()
    assert json.loads(backup_path.read_text(encoding="utf-8")) == original_content

    updated = json.loads(config_file.read_text(encoding="utf-8"))
    assert updated["theme"] == "dark"
    assert "user-existing" in updated["mcpServers"]
    assert "new-plugin-server" in updated["mcpServers"]


def test_adapter_remove_servers_preserves_unmanaged_entries_and_creates_bak(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "mcp_config.json"
    original_content = {
        "mcpServers": {
            "keep-me": {"command": "python", "args": ["keep.py"]},
            "remove-me": {"command": "npx", "args": ["remove"]},
        }
    }
    config_file.write_text(json.dumps(original_content), encoding="utf-8")

    adapter = AntigravityAdapter(config_path=config_file)
    removed, backup_path = adapter.remove_servers(["remove-me", "nonexistent"])

    assert removed == ["remove-me"]
    assert backup_path is not None
    assert backup_path.exists()
    assert json.loads(backup_path.read_text(encoding="utf-8")) == original_content

    updated = json.loads(config_file.read_text(encoding="utf-8"))
    assert list(updated["mcpServers"].keys()) == ["keep-me"]


def test_adapter_raises_on_corrupt_json_without_overwriting(tmp_path: Path) -> None:
    config_file = tmp_path / "claude_desktop_config.json"
    config_file.write_text("{not valid json", encoding="utf-8")

    adapter = ClaudeAdapter(config_path=config_file)

    with pytest.raises(ConfigFormatError):
        adapter.read_config()


def test_detect_installed_adapters_and_resolve_targets(tmp_path: Path) -> None:
    (tmp_path / ".cursor").mkdir()
    (tmp_path / ".gemini" / "antigravity").mkdir(parents=True)

    detected = detect_installed_adapters(platform_name="darwin", home_dir=tmp_path)
    assert [adapter.client_name for adapter in detected] == ["cursor", "antigravity"]

    selected = resolve_target_adapters(
        ["claude", "cursor"],
        platform_name="darwin",
        home_dir=tmp_path,
    )
    assert [adapter.client_name for adapter in selected] == ["claude", "cursor"]

    with pytest.raises(ValueError, match="Unknown client"):
        resolve_target_adapters(["unknown-client"], platform_name="darwin", home_dir=tmp_path)
