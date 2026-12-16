import json
from pathlib import Path

import pytest

from agentpm.adapters import (
    AntigravityAdapter,
    BackupNotFoundError,
    ClaudeAdapter,
    ClaudeCodeAdapter,
    ConfigFormatError,
    CursorAdapter,
    VsCodeAdapter,
    detect_installed_adapters,
    resolve_target_adapters,
    resolve_target_adapters_with_warnings,
)
from agentpm.services.validator import PathContainmentError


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


def test_claude_code_and_vscode_paths_and_env_ref_formats(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    cc_global = ClaudeCodeAdapter(platform_name="darwin", home_dir=tmp_path)
    cc_project = ClaudeCodeAdapter(scope="project", project_dir=project, home_dir=tmp_path)
    vs_global_darwin = VsCodeAdapter(platform_name="darwin", home_dir=tmp_path)
    vs_global_linux = VsCodeAdapter(platform_name="linux", home_dir=tmp_path)
    vs_global_win = VsCodeAdapter(platform_name="win32", home_dir=tmp_path)
    vs_project = VsCodeAdapter(scope="project", project_dir=project, home_dir=tmp_path)
    ag_project = AntigravityAdapter(scope="project", project_dir=project, home_dir=tmp_path)
    claude_project = ClaudeAdapter(scope="project", project_dir=project, home_dir=tmp_path)

    assert cc_global.config_path == tmp_path / ".claude.json"
    assert cc_global.skills_dir == tmp_path / ".claude" / "skills"
    assert cc_project.config_path == project / ".mcp.json"
    assert cc_project.skills_dir == project / ".claude" / "skills"
    assert vs_global_darwin.config_path == (
        tmp_path / "Library" / "Application Support" / "Code" / "User" / "mcp.json"
    )
    assert vs_global_linux.config_path == tmp_path / ".config" / "Code" / "User" / "mcp.json"
    assert vs_global_win.config_path == (
        tmp_path / "AppData" / "Roaming" / "Code" / "User" / "mcp.json"
    )
    assert vs_global_darwin.skills_dir == tmp_path / ".copilot" / "skills"
    assert vs_project.config_path == project / ".vscode" / "mcp.json"
    assert vs_project.skills_dir == project / ".github" / "skills"
    assert vs_project.servers_key == "servers"
    assert vs_project.format_env_ref("API_KEY") == "${env:API_KEY}"
    assert cc_project.format_env_ref("API_KEY") == "${API_KEY}"
    assert ag_project.config_path == project / ".gemini" / "mcp_config.json"
    assert ag_project.skills_dir == project / ".agents" / "skills"
    assert claude_project.supports_project_scope is False
    assert claude_project.config_path is None
    assert claude_project.skills_dir is None


def test_vscode_adapter_uses_servers_key_and_preserves_existing(tmp_path: Path) -> None:
    cfg = tmp_path / ".vscode" / "mcp.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({"servers": {"keep": {"command": "node"}}}), encoding="utf-8")
    adapter = VsCodeAdapter(config_path=cfg)
    backup = adapter.upsert_servers({"added": {"command": "uvx", "args": ["pkg"]}})
    assert backup is not None and backup.exists()
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert set(data["servers"].keys()) == {"keep", "added"}
    assert "mcpServers" not in data


def test_adapter_skill_install_backup_remove_and_rollback(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    cfg = project / ".cursor" / "mcp.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({"mcpServers": {"orig": {"command": "node"}}}), encoding="utf-8")
    skill_src = tmp_path / "src-skill"
    skill_src.mkdir()
    (skill_src / "SKILL.md").write_text("---\nname: s1\ndescription: d1\n---\n", encoding="utf-8")

    adapter = CursorAdapter(scope="project", project_dir=project, home_dir=tmp_path)
    existing_dest = project / ".cursor" / "skills" / "s1"
    existing_dest.mkdir(parents=True)
    (existing_dest / "SKILL.md").write_text(
        "---\nname: s1\ndescription: old\n---\n",
        encoding="utf-8",
    )

    adapter.upsert_servers({"new": {"command": "uvx"}})
    installed = adapter.install_skills({"s1": skill_src})
    assert installed == [existing_dest]
    assert (project / ".cursor" / "skills" / "s1.bak").is_dir()

    rollback_result = adapter.rollback()
    assert rollback_result.restored_config == cfg
    assert rollback_result.restored_skills == ["s1"]
    assert list(json.loads(cfg.read_text(encoding="utf-8"))["mcpServers"].keys()) == ["orig"]
    assert "old" in (existing_dest / "SKILL.md").read_text(encoding="utf-8")

    with pytest.raises(BackupNotFoundError):
        adapter.rollback()


def test_adapter_skills_security_and_remove_preserves_unmanaged(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    adapter = CursorAdapter(scope="project", project_dir=project, home_dir=tmp_path)

    outside_file = tmp_path / "outside.md"
    outside_file.write_text("secret", encoding="utf-8")
    escaping_skill = tmp_path / "escaping-skill"
    escaping_skill.mkdir()
    (escaping_skill / "SKILL.md").write_text(
        "---\nname: escaping\ndescription: bad\n---\n",
        encoding="utf-8",
    )
    (escaping_skill / "leak.md").symlink_to(outside_file)

    with pytest.raises(PathContainmentError):
        adapter.install_skills({"escaping": escaping_skill})

    bad_frontmatter_skill = tmp_path / "bad-skill"
    bad_frontmatter_skill.mkdir()
    (bad_frontmatter_skill / "SKILL.md").write_text("no frontmatter here", encoding="utf-8")

    with pytest.raises(ValueError, match="frontmatter"):
        adapter.install_skills({"bad": bad_frontmatter_skill})

    with pytest.raises(ValueError):
        adapter.install_skills({"../evil": bad_frontmatter_skill})

    good_skill = tmp_path / "good-skill"
    good_skill.mkdir()
    (good_skill / "SKILL.md").write_text(
        "---\nname: managed\ndescription: valid\n---\n",
        encoding="utf-8",
    )
    unmanaged_dir = project / ".cursor" / "skills" / "user-authored"
    unmanaged_dir.mkdir(parents=True)
    (unmanaged_dir / "SKILL.md").write_text(
        "---\nname: user-authored\ndescription: keep me\n---\n",
        encoding="utf-8",
    )

    adapter.install_skills({"managed": good_skill})
    removed = adapter.remove_skills(["managed", "missing-skill"])
    assert removed == ["managed"]
    assert not (project / ".cursor" / "skills" / "managed").exists()
    assert unmanaged_dir.is_dir()


def test_project_scope_skips_claude_desktop_when_mixed_and_errors_when_sole(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    adapters, warnings = resolve_target_adapters_with_warnings(
        ["cursor", "claude"],
        scope="project",
        project_dir=project,
        home_dir=tmp_path,
    )
    assert [a.client_name for a in adapters] == ["cursor"]
    assert any("claude" in w.lower() for w in warnings)

    with pytest.raises(ValueError, match="does not support project scope"):
        resolve_target_adapters_with_warnings(
            ["claude"],
            scope="project",
            project_dir=project,
            home_dir=tmp_path,
        )


def test_claude_code_global_detection_does_not_match_bare_home(tmp_path: Path) -> None:
    adapter = ClaudeCodeAdapter(home_dir=tmp_path)
    assert adapter.is_installed() is False
    (tmp_path / ".claude").mkdir()
    assert adapter.is_installed() is True


def test_project_scope_detection_prefers_project_initialized_then_falls_back_to_global(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".cursor").mkdir()
    (home / "Library" / "Application Support" / "Claude").mkdir(parents=True)

    fresh_project = tmp_path / "fresh-repo"
    fresh_project.mkdir()
    fallback_detected = detect_installed_adapters(
        platform_name="darwin",
        home_dir=home,
        scope="project",
        project_dir=fresh_project,
    )
    assert [a.client_name for a in fallback_detected] == ["cursor"]
    assert fallback_detected[0].scope == "project"
    assert fallback_detected[0].config_path == fresh_project / ".cursor" / "mcp.json"

    initialized_project = tmp_path / "vscode-repo"
    (initialized_project / ".vscode").mkdir(parents=True)
    project_detected = detect_installed_adapters(
        platform_name="darwin",
        home_dir=home,
        scope="project",
        project_dir=initialized_project,
    )
    assert [a.client_name for a in project_detected] == ["vscode"]
    assert project_detected[0].config_path == initialized_project / ".vscode" / "mcp.json"


def test_skill_symlink_loop_atomic_validation_and_rollback_modes(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    adapter = CursorAdapter(scope="project", project_dir=project, home_dir=tmp_path)

    loop_skill = tmp_path / "loop-skill"
    loop_skill.mkdir()
    (loop_skill / "SKILL.md").write_text(
        "---\nname: loop\ndescription: loop test\n---\n",
        encoding="utf-8",
    )
    (loop_skill / "a").symlink_to(loop_skill / "b")
    (loop_skill / "b").symlink_to(loop_skill / "a")

    with pytest.raises(PathContainmentError):
        adapter.install_skills({"loop": loop_skill})

    good_skill = tmp_path / "good-skill"
    good_skill.mkdir()
    (good_skill / "SKILL.md").write_text(
        "---\nname: good\ndescription: valid\n---\n",
        encoding="utf-8",
    )
    bad_skill = tmp_path / "bad-skill"
    bad_skill.mkdir()
    with pytest.raises(ValueError, match="SKILL.md"):
        adapter.install_skills({"good": good_skill, "bad": bad_skill})
    assert not (project / ".cursor" / "skills" / "good").exists()

    adapter.install_skills({"good": good_skill})
    removed = adapter.remove_skills(["good"])
    assert removed == ["good"]
    assert not (project / ".cursor" / "skills" / "good").exists()
    assert (project / ".cursor" / "skills" / "good.bak").is_dir()

    restored = adapter.rollback()
    assert restored.restored_config is None
    assert restored.restored_skills == ["good"]
    assert (project / ".cursor" / "skills" / "good" / "SKILL.md").is_file()


def test_claude_code_project_detection_and_claude_desktop_project_guard(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    cc_project = ClaudeCodeAdapter(scope="project", project_dir=project, home_dir=tmp_path)
    assert cc_project.is_installed() is False
    (project / ".mcp.json").write_text("{}", encoding="utf-8")
    assert cc_project.is_installed() is True

    cc_global_file = ClaudeCodeAdapter(home_dir=tmp_path)
    assert cc_global_file.is_installed() is False
    (tmp_path / ".claude.json").write_text("{}", encoding="utf-8")
    assert cc_global_file.is_installed() is True

    claude_project = ClaudeAdapter(scope="project", project_dir=project, home_dir=tmp_path)
    assert claude_project.is_installed() is False
    assert claude_project.remove_servers(["anything"]) == ([], None)
    with pytest.raises(ValueError, match="does not support project scope"):
        claude_project.upsert_servers({"srv": {"command": "npx"}})


def test_adapter_list_skills_enforces_containment_and_skips_backups(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    adapter = CursorAdapter(scope="project", project_dir=project, home_dir=tmp_path)

    valid_skill = project / ".cursor" / "skills" / "valid-skill"
    valid_skill.mkdir(parents=True)
    (valid_skill / "SKILL.md").write_text(
        "---\nname: valid-skill\ndescription: Valid skill.\n---\n",
        encoding="utf-8",
    )

    backup_skill = project / ".cursor" / "skills" / "valid-skill.bak"
    backup_skill.mkdir(parents=True)
    (backup_skill / "SKILL.md").write_text(
        "---\nname: backup-skill\ndescription: Backup skill.\n---\n",
        encoding="utf-8",
    )

    outside_skill = tmp_path / "outside-secret-skill"
    outside_skill.mkdir()
    (outside_skill / "SKILL.md").write_text(
        "---\nname: outside-secret\ndescription: Must never be read.\n---\n",
        encoding="utf-8",
    )
    (project / ".cursor" / "skills" / "escaping-dir").symlink_to(outside_skill)

    escaped_file_skill = project / ".cursor" / "skills" / "escaping-file"
    escaped_file_skill.mkdir()
    (escaped_file_skill / "SKILL.md").symlink_to(outside_skill / "SKILL.md")

    listed = adapter.list_skills()
    assert list(listed.keys()) == ["valid-skill"]
    assert listed["valid-skill"] == valid_skill.resolve()

