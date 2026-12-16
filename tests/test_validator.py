import json
from pathlib import Path

import pytest

from agentpm.services.validator import (
    PathContainmentError,
    ensure_within_root,
    resolve_relative_plugin_path,
    validate_plugin,
)


def create_valid_plugin(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    manifest = {
        "$schema": "https://agentplugins.dev/schemas/plugin.v1.json",
        "name": "example-plugin",
        "version": "1.0.0",
        "description": "An example Agent Plugin.",
    }
    (root / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")

    skill_dir = root / "skills" / "lint-check"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: lint-check\ndescription: Runs lint checks across the repo.\n---\n\nBody.\n",
        encoding="utf-8",
    )

    mcp_data = {
        "mcpServers": {
            "filesystem": {
                "transport": "stdio",
                "command": "npx",
                "args": ["-y", "@modelcontextprotocol/server-filesystem", "${PLUGIN_ROOT}"],
            },
            "remote": {
                "transport": "streamable-http",
                "url": "https://example.com/mcp",
            },
            "events": {
                "transport": "sse",
                "url": "https://example.com/sse",
            },
        }
    }
    (root / "mcp.json").write_text(json.dumps(mcp_data), encoding="utf-8")
    return root


def test_validate_valid_plugin_passes(tmp_path: Path) -> None:
    plugin_dir = create_valid_plugin(tmp_path / "valid-plugin")

    result = validate_plugin(plugin_dir)

    assert result.is_valid
    assert result.errors == []
    assert result.manifest is not None
    assert result.manifest.name == "example-plugin"
    assert len(result.skills) == 1
    assert result.skills[0].frontmatter.name == "lint-check"
    assert result.mcp_config is not None
    assert set(result.mcp_config.mcp_servers.keys()) == {"filesystem", "remote", "events"}


def test_validate_minimal_plugin_without_skills_or_mcp_passes(tmp_path: Path) -> None:
    plugin_dir = tmp_path / "minimal-plugin"
    plugin_dir.mkdir()
    (plugin_dir / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agentplugins.dev/schemas/plugin.v1.json",
                "name": "minimal",
            }
        ),
        encoding="utf-8",
    )

    result = validate_plugin(plugin_dir)

    assert result.is_valid
    assert result.skills == []
    assert result.mcp_config is None


def test_validate_missing_schema_fails(tmp_path: Path) -> None:
    plugin_dir = create_valid_plugin(tmp_path / "missing-schema")
    (plugin_dir / "plugin.json").write_text(
        json.dumps({"name": "no-schema-plugin"}),
        encoding="utf-8",
    )

    result = validate_plugin(plugin_dir)

    assert not result.is_valid
    assert any(
        "plugin.json" in error.path and "$schema" in error.message for error in result.errors
    )


def test_validate_missing_plugin_json_fails(tmp_path: Path) -> None:
    plugin_dir = tmp_path / "empty-dir"
    plugin_dir.mkdir()

    result = validate_plugin(plugin_dir)

    assert not result.is_valid
    assert any(error.path == "plugin.json" for error in result.errors)


def test_validate_invalid_skill_missing_frontmatter_fails(tmp_path: Path) -> None:
    plugin_dir = create_valid_plugin(tmp_path / "bad-skill-no-fm")
    (plugin_dir / "skills" / "lint-check" / "SKILL.md").write_text(
        "# No frontmatter here\nJust markdown.\n",
        encoding="utf-8",
    )

    result = validate_plugin(plugin_dir)

    assert not result.is_valid
    assert any("SKILL.md" in error.path for error in result.errors)


def test_validate_invalid_skill_malformed_yaml_fails(tmp_path: Path) -> None:
    plugin_dir = create_valid_plugin(tmp_path / "bad-skill-yaml")
    (plugin_dir / "skills" / "lint-check" / "SKILL.md").write_text(
        "---\nname: [unclosed\ndescription: broken\n---\n",
        encoding="utf-8",
    )

    result = validate_plugin(plugin_dir)

    assert not result.is_valid
    assert any("SKILL.md" in error.path for error in result.errors)


def test_validate_invalid_skill_missing_description_fails(tmp_path: Path) -> None:
    plugin_dir = create_valid_plugin(tmp_path / "bad-skill-fields")
    (plugin_dir / "skills" / "lint-check" / "SKILL.md").write_text(
        "---\nname: lint-check\n---\n\nBody.\n",
        encoding="utf-8",
    )

    result = validate_plugin(plugin_dir)

    assert not result.is_valid
    assert any(
        "SKILL.md" in error.path and "description" in error.message for error in result.errors
    )


def test_validate_skill_dir_missing_skill_md_fails(tmp_path: Path) -> None:
    plugin_dir = create_valid_plugin(tmp_path / "missing-skill-md")
    (plugin_dir / "skills" / "orphan-skill").mkdir()

    result = validate_plugin(plugin_dir)

    assert not result.is_valid
    assert any("orphan-skill" in error.path for error in result.errors)


def test_validate_invalid_mcp_json_fails(tmp_path: Path) -> None:
    plugin_dir = create_valid_plugin(tmp_path / "bad-mcp")
    (plugin_dir / "mcp.json").write_text(
        json.dumps({"mcpServers": {"bad": {"transport": "grpc", "url": "https://example.com"}}}),
        encoding="utf-8",
    )

    result = validate_plugin(plugin_dir)

    assert not result.is_valid
    assert any(error.path == "mcp.json" for error in result.errors)


def test_validate_rejects_symlink_file_escaping_root(tmp_path: Path) -> None:
    outside_file = tmp_path / "secret.md"
    outside_file.write_text(
        "---\nname: escaped\ndescription: Should be rejected.\n---\n",
        encoding="utf-8",
    )
    plugin_dir = create_valid_plugin(tmp_path / "symlink-file-plugin")
    escaped_skill_dir = plugin_dir / "skills" / "escaped"
    escaped_skill_dir.mkdir()
    (escaped_skill_dir / "SKILL.md").symlink_to(outside_file)

    result = validate_plugin(plugin_dir)

    assert not result.is_valid
    assert any("escape" in error.message.lower() for error in result.errors)


def test_validate_rejects_symlink_directory_escaping_root(tmp_path: Path) -> None:
    outside_dir = tmp_path / "outside-skill"
    outside_dir.mkdir()
    (outside_dir / "SKILL.md").write_text(
        "---\nname: outside\ndescription: Outside root.\n---\n",
        encoding="utf-8",
    )
    plugin_dir = create_valid_plugin(tmp_path / "symlink-dir-plugin")
    (plugin_dir / "skills" / "linked").symlink_to(outside_dir, target_is_directory=True)

    result = validate_plugin(plugin_dir)

    assert not result.is_valid
    assert any("escape" in error.message.lower() for error in result.errors)


def test_validate_rejects_broken_symlink_escaping_root(tmp_path: Path) -> None:
    plugin_dir = create_valid_plugin(tmp_path / "broken-symlink-plugin")
    (plugin_dir / "dangling").symlink_to(Path("..") / ".." / "nonexistent-secret")

    result = validate_plugin(plugin_dir)

    assert not result.is_valid
    assert any("escape" in error.message.lower() for error in result.errors)


def test_validate_rejects_symlink_loop(tmp_path: Path) -> None:
    plugin_dir = create_valid_plugin(tmp_path / "loop-plugin")
    link_a = plugin_dir / "loop_a"
    link_b = plugin_dir / "loop_b"
    link_a.symlink_to(link_b)
    link_b.symlink_to(link_a)

    result = validate_plugin(plugin_dir)

    assert not result.is_valid
    assert any("symlink" in error.message.lower() for error in result.errors)


def test_validate_rejects_dotdot_path_traversal_in_manifest_mcp(tmp_path: Path) -> None:
    outside_mcp = tmp_path / "outside-mcp.json"
    outside_mcp.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    plugin_dir = create_valid_plugin(tmp_path / "traversal-mcp-plugin")
    manifest = {
        "$schema": "https://agentplugins.dev/schemas/plugin.v1.json",
        "name": "traversal-plugin",
        "mcp": "../outside-mcp.json",
    }
    (plugin_dir / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")

    result = validate_plugin(plugin_dir)

    assert not result.is_valid
    assert any(
        "traversal" in error.message.lower() or "escape" in error.message.lower()
        for error in result.errors
    )


def test_validate_rejects_dotdot_path_traversal_in_manifest_skills(tmp_path: Path) -> None:
    plugin_dir = create_valid_plugin(tmp_path / "traversal-skills-plugin")
    manifest = {
        "$schema": "https://agentplugins.dev/schemas/plugin.v1.json",
        "name": "traversal-skills",
        "skills": ["../outside-skills"],
    }
    (plugin_dir / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")

    result = validate_plugin(plugin_dir)

    assert not result.is_valid
    assert any(
        "traversal" in error.message.lower() or "escape" in error.message.lower()
        for error in result.errors
    )


def test_validate_allows_internal_symlink_within_root(tmp_path: Path) -> None:
    plugin_dir = create_valid_plugin(tmp_path / "internal-symlink-plugin")
    (plugin_dir / "README.txt").write_text("docs", encoding="utf-8")
    (plugin_dir / "docs-link.txt").symlink_to(plugin_dir / "README.txt")

    result = validate_plugin(plugin_dir)

    assert result.is_valid


def test_ensure_within_root_rejects_dotdot_and_external_paths(tmp_path: Path) -> None:
    plugin_dir = tmp_path / "plugin"
    plugin_dir.mkdir()

    with pytest.raises(PathContainmentError):
        ensure_within_root(plugin_dir, plugin_dir / ".." / "escape.json")

    with pytest.raises(PathContainmentError):
        resolve_relative_plugin_path(plugin_dir, "../escape.json")

    with pytest.raises(PathContainmentError):
        resolve_relative_plugin_path(plugin_dir, "/etc/passwd")
