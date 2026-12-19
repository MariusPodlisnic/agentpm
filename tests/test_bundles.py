import json
from pathlib import Path

import httpx
import pytest

from agentpm.adapters import ClaudeAdapter, CursorAdapter, VsCodeAdapter
from agentpm.models import BundleManifest
from agentpm.services.bundles import (
    BundleError,
    BundleNotFoundError,
    activate_bundle,
    deactivate_bundle,
    export_bundle,
    fetch_bundle,
    install_bundle,
    is_curated_bundle_name,
    is_secret_env_key,
    list_bundles,
    load_curated_bundles,
)
from agentpm.services.installer import PluginInstaller


def create_local_plugin(root: Path, name: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agentplugins.dev/schemas/plugin.v1.json",
                "name": name,
                "version": "1.0.0",
            }
        ),
        encoding="utf-8",
    )
    skill_dir = root / "skills" / f"{name}-skill"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}-skill\ndescription: Skill for {name}.\n---\n\nDetails.\n",
        encoding="utf-8",
    )
    return root


def test_is_secret_env_key_detects_all_secret_patterns() -> None:
    assert is_secret_env_key("OPENAI_API_KEY")
    assert is_secret_env_key("github_token")
    assert is_secret_env_key("AWS_SECRET_ACCESS")
    assert is_secret_env_key("DB_PASSWORD")
    assert is_secret_env_key("X_AUTH_HEADER")
    assert not is_secret_env_key("NODE_ENV")


def test_export_bundle_scrubs_all_env_values_and_local_paths(tmp_path: Path) -> None:
    cursor_cfg = tmp_path / "cursor" / "mcp.json"
    cursor_cfg.parent.mkdir(parents=True)
    cursor_cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "macos-server": {
                        "command": "/Users/alice/.local/bin/mcp-server",
                        "args": [
                            "--workspace",
                            "/Users/alice/projects/demo",
                            "--win",
                            r"C:\Users\carol\tools\run.exe",
                            "--linux",
                            "/home/bob/data",
                        ],
                        "cwd": "/Users/alice/work",
                        "env": {
                            "OPENAI_API_KEY": "sk-live-secret-12345",
                            "GITHUB_TOKEN": "ghp_supersecret999",
                            "DB_PASSWORD": "hunter2-password",
                            "CUSTOM_SETTING": "plain-env-value-must-scrub",
                        },
                    },
                    "remote-server": {
                        "type": "streamable-http",
                        "url": "https://example.com/mcp",
                        "headers": {
                            "Authorization": "Bearer secret-bearer-xyz",
                            "X-Custom-Header": "public-value",
                        },
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    output_file = tmp_path / "agentpm-bundle.json"
    bundle = export_bundle(
        clients=[CursorAdapter(config_path=cursor_cfg)],
        name="dev-pack",
        output_path=output_file,
        base_dir=tmp_path / "agentpm-home",
    )

    assert output_file.is_file()
    raw_exported = output_file.read_text(encoding="utf-8")

    for forbidden in (
        "sk-live-secret-12345",
        "ghp_supersecret999",
        "hunter2-password",
        "plain-env-value-must-scrub",
        "secret-bearer-xyz",
        "/Users/alice",
        "/home/bob",
        r"C:\Users\carol",
    ):
        assert forbidden not in raw_exported

    assert bundle.name == "dev-pack"
    assert set(bundle.required_env) == {
        "Authorization",
        "CUSTOM_SETTING",
        "DB_PASSWORD",
        "GITHUB_TOKEN",
        "OPENAI_API_KEY",
    }
    assert bundle.mcp_servers["macos-server"].command == "${HOME}/.local/bin/mcp-server"
    assert bundle.mcp_servers["remote-server"].headers == {"X-Custom-Header": "public-value"}


def test_fetch_bundle_resolves_local_gh_shorthand_and_gist_url(tmp_path: Path) -> None:
    sample_bundle = {
        "$schema": "https://agentplugins.dev/schemas/bundle.v1.json",
        "name": "starter-pack",
        "version": "1.0.0",
        "mcp_servers": {
            "fs": {
                "name": "fs",
                "transport": "stdio",
                "command": "npx",
                "args": ["-y", "@modelcontextprotocol/server-filesystem"],
                "required_env": [],
            }
        },
        "required_env": [],
    }

    local_file = tmp_path / "agentpm-bundle.json"
    local_file.write_text(json.dumps(sample_bundle), encoding="utf-8")
    loaded_local = fetch_bundle(str(local_file))
    assert loaded_local.name == "starter-pack"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://raw.githubusercontent.com/acme/packs/main/agentpm-bundle.json":
            return httpx.Response(200, json=sample_bundle)
        if url == "https://api.github.com/gists/abc123def":
            return httpx.Response(
                200,
                json={
                    "files": {
                        "agentpm-bundle.json": {
                            "content": json.dumps(sample_bundle),
                        }
                    }
                },
            )
        return httpx.Response(404)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))

    loaded_gh = fetch_bundle("gh:acme/packs", client=http_client)
    loaded_gist = fetch_bundle(
        "https://gist.github.com/alice/abc123def",
        client=http_client,
    )

    assert loaded_gh.name == "starter-pack"
    assert loaded_gist.name == "starter-pack"


def test_install_bundle_aborts_without_modifying_configs_when_not_confirmed(
    tmp_path: Path,
) -> None:
    bundle_file = tmp_path / "agentpm-bundle.json"
    bundle_file.write_text(
        json.dumps(
            {
                "name": "declined-pack",
                "mcp_servers": {
                    "srv": {
                        "name": "srv",
                        "transport": "stdio",
                        "command": "npx",
                        "args": ["-y", "example"],
                        "required_env": ["API_KEY"],
                    }
                },
                "required_env": ["API_KEY"],
            }
        ),
        encoding="utf-8",
    )

    cursor_cfg = tmp_path / "cursor" / "mcp.json"
    cursor_cfg.parent.mkdir(parents=True)
    original = {"mcpServers": {"user-owned": {"command": "node", "args": ["app.js"]}}}
    cursor_cfg.write_text(json.dumps(original), encoding="utf-8")

    previewed: list[BundleManifest] = []
    result = install_bundle(
        str(bundle_file),
        adapters=[CursorAdapter(config_path=cursor_cfg)],
        preview=previewed.append,
        confirm=lambda _: False,
        base_dir=tmp_path / "agentpm-home",
    )

    assert result.cancelled is True
    assert len(previewed) == 1
    assert previewed[0].name == "declined-pack"
    assert json.loads(cursor_cfg.read_text(encoding="utf-8")) == original


def test_switching_between_two_bundles_preserves_unmanaged_user_servers(
    tmp_path: Path,
) -> None:
    agentpm_home = tmp_path / "agentpm-home"
    plugin_a = create_local_plugin(tmp_path / "plugin-a", "alpha-plugin")

    bundle_a_file = tmp_path / "bundle-a.json"
    bundle_a_file.write_text(
        json.dumps(
            {
                "name": "frontend-bundle",
                "plugins": [{"name": "alpha-plugin", "source": str(plugin_a)}],
                "mcp_servers": {
                    "figma-mcp": {
                        "name": "figma-mcp",
                        "transport": "stdio",
                        "command": "npx",
                        "args": ["-y", "figma-mcp"],
                        "required_env": ["FIGMA_TOKEN"],
                    }
                },
                "required_env": ["FIGMA_TOKEN"],
            }
        ),
        encoding="utf-8",
    )

    bundle_b_file = tmp_path / "bundle-b.json"
    bundle_b_file.write_text(
        json.dumps(
            {
                "name": "backend-bundle",
                "mcp_servers": {
                    "postgres-mcp": {
                        "name": "postgres-mcp",
                        "transport": "stdio",
                        "command": "uvx",
                        "args": ["mcp-postgres"],
                        "required_env": ["DATABASE_URL"],
                    }
                },
                "required_env": ["DATABASE_URL"],
            }
        ),
        encoding="utf-8",
    )

    cursor_cfg = tmp_path / "cursor" / "mcp.json"
    claude_cfg = tmp_path / "claude" / "claude_desktop_config.json"
    for cfg in (cursor_cfg, claude_cfg):
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "unmanaged-user-server": {
                            "command": "python",
                            "args": ["custom.py"],
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

    adapters = [
        CursorAdapter(config_path=cursor_cfg),
        ClaudeAdapter(config_path=claude_cfg),
    ]

    install_a = install_bundle(
        str(bundle_a_file),
        adapters=adapters,
        confirm=lambda _: True,
        secret_prompt=lambda _, key: f"val-{key}",
        base_dir=agentpm_home,
    )
    assert not install_a.cancelled
    assert install_a.installed_plugins == ["alpha-plugin"]
    assert install_a.synced_servers == ["figma-mcp"]

    for cfg in (cursor_cfg, claude_cfg):
        data = json.loads(cfg.read_text(encoding="utf-8"))
        assert set(data["mcpServers"].keys()) == {"unmanaged-user-server", "figma-mcp"}
        assert data["mcpServers"]["figma-mcp"]["env"]["FIGMA_TOKEN"] == "val-FIGMA_TOKEN"

    install_b = install_bundle(
        str(bundle_b_file),
        adapters=adapters,
        confirm=lambda _: True,
        secret_prompt=lambda _, key: f"val-{key}",
        base_dir=agentpm_home,
    )
    assert not install_b.cancelled

    for cfg in (cursor_cfg, claude_cfg):
        data = json.loads(cfg.read_text(encoding="utf-8"))
        assert set(data["mcpServers"].keys()) == {"unmanaged-user-server", "postgres-mcp"}

    switch_to_a = activate_bundle(
        "frontend-bundle",
        adapters=adapters,
        base_dir=agentpm_home,
    )
    assert switch_to_a.active_bundle == "frontend-bundle"
    assert switch_to_a.deactivated_bundles == ["backend-bundle"]
    for cfg in (cursor_cfg, claude_cfg):
        data = json.loads(cfg.read_text(encoding="utf-8"))
        assert set(data["mcpServers"].keys()) == {"unmanaged-user-server", "figma-mcp"}

    lock = list_bundles(base_dir=agentpm_home)
    assert lock.active_bundle == "frontend-bundle"
    assert lock.bundles["frontend-bundle"].active is True
    assert lock.bundles["backend-bundle"].active is False

    deactivated = deactivate_bundle(
        "frontend-bundle",
        adapters=adapters,
        base_dir=agentpm_home,
    )
    assert deactivated.active_bundle is None
    for cfg in (cursor_cfg, claude_cfg):
        data = json.loads(cfg.read_text(encoding="utf-8"))
        assert set(data["mcpServers"].keys()) == {"unmanaged-user-server"}
        assert cfg.with_name(f"{cfg.name}.bak").exists()


def test_activate_unknown_bundle_raises(tmp_path: Path) -> None:
    with pytest.raises(BundleNotFoundError):
        activate_bundle("missing-bundle", adapters=[], base_dir=tmp_path / "agentpm-home")


def test_fetch_bundle_resolves_packaged_curated_short_name_offline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    bundle = fetch_bundle("starter-mcp")
    assert bundle.name == "starter-mcp"
    assert "filesystem" in bundle.mcp_servers

    fullstack = fetch_bundle("fullstack-dev")
    assert fullstack.name == "fullstack-dev"
    assert "github" in fullstack.mcp_servers


def test_load_curated_bundles_falls_back_to_packaged_when_offline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    bundles, warnings = load_curated_bundles()
    names = {item.manifest.name for item in bundles}
    assert {"starter-mcp", "fullstack-dev"}.issubset(names)
    assert warnings == []

    def offline_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    offline_client = httpx.Client(transport=httpx.MockTransport(offline_handler))
    fallback_bundles, fallback_warnings = load_curated_bundles(
        local_bundles_dir=tmp_path / "nonexistent",
        client=offline_client,
    )
    fallback_names = {item.manifest.name for item in fallback_bundles}
    assert {"starter-mcp", "fullstack-dev"}.issubset(fallback_names)
    assert len(fallback_warnings) == 1


def test_is_curated_bundle_name_handles_packaged_local_and_rejects_paths_and_urls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    assert is_curated_bundle_name("starter-mcp") is True
    assert is_curated_bundle_name("fullstack-dev") is True
    assert is_curated_bundle_name("missing-bundle") is False
    assert is_curated_bundle_name("bundles/starter-mcp") is False
    assert is_curated_bundle_name("bundles\\starter-mcp") is False
    assert is_curated_bundle_name("https://example.com/starter-mcp.json") is False
    assert is_curated_bundle_name("gh:owner/starter-mcp") is False

    local_bundles = tmp_path / "bundles"
    local_bundles.mkdir()
    (local_bundles / "local-pack.json").write_text(
        json.dumps({"name": "local-pack", "mcp_servers": {}, "required_env": []}),
        encoding="utf-8",
    )
    assert is_curated_bundle_name("local-pack") is True
    assert fetch_bundle("local-pack").name == "local-pack"


def test_bundle_switch_swaps_skills_and_preserves_shared_standalone_skills(
    tmp_path: Path,
) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    skill_a = tmp_path / "skill-a"
    skill_shared = tmp_path / "skill-shared"
    for folder, sname in ((skill_a, "skill-a"), (skill_shared, "skill-shared")):
        folder.mkdir()
        (folder / "SKILL.md").write_text(
            f"---\nname: {sname}\ndescription: Desc for {sname}.\n---\n",
            encoding="utf-8",
        )

    cursor = CursorAdapter(scope="project", project_dir=project, home_dir=tmp_path)
    installer = PluginInstaller(scope="project", project_dir=project)
    installer.install(str(skill_shared), adapters=[cursor])

    bundle_a = tmp_path / "a.json"
    bundle_a.write_text(
        json.dumps(
            {
                "name": "pack-a",
                "skill_sources": [
                    {"name": "skill-a", "source": str(skill_a)},
                    {"name": "skill-shared", "source": str(skill_shared)},
                ],
                "post_install_notes": ["Enable local bridge in settings."],
            }
        ),
        encoding="utf-8",
    )
    bundle_b = tmp_path / "b.json"
    bundle_b.write_text(json.dumps({"name": "pack-b"}), encoding="utf-8")

    res_a = install_bundle(
        str(bundle_a),
        adapters=[cursor],
        confirm=lambda _: True,
        scope="project",
        project_dir=project,
    )
    assert res_a.scope == "project"
    assert set(res_a.synced_skills) == {"skill-a", "skill-shared"}
    assert res_a.post_install_notes == ["Enable local bridge in settings."]
    assert (project / ".cursor" / "skills" / "skill-a" / "SKILL.md").is_file()
    assert (project / ".cursor" / "skills" / "skill-shared" / "SKILL.md").is_file()
    assert list(installer.read_state().plugins.keys()) == ["skill-shared"]

    lock_a = list_bundles(scope="project", project_dir=project)
    assert lock_a.active_bundle == "pack-a"
    entry_a = lock_a.bundles["pack-a"]
    assert entry_a.scope == "project"
    assert set(entry_a.skill_names) == {"skill-a", "skill-shared"}
    assert entry_a.skill_paths["skill-a"].is_dir()
    assert (project / ".agentpm" / "plugins") in entry_a.skill_paths["skill-a"].parents

    install_bundle(
        str(bundle_b),
        adapters=[cursor],
        confirm=lambda _: True,
        scope="project",
        project_dir=project,
    )
    assert not (project / ".cursor" / "skills" / "skill-a").exists()
    assert (project / ".cursor" / "skills" / "skill-shared" / "SKILL.md").is_file()

    activate_bundle("pack-a", adapters=[cursor], scope="project", project_dir=project)
    assert (project / ".cursor" / "skills" / "skill-a" / "SKILL.md").is_file()
    assert (project / ".cursor" / "skills" / "skill-shared" / "SKILL.md").is_file()

    deactivate_bundle("pack-a", adapters=[cursor], scope="project", project_dir=project)
    assert not (project / ".cursor" / "skills" / "skill-a").exists()
    assert (project / ".cursor" / "skills" / "skill-shared" / "SKILL.md").is_file()


def test_install_bundle_project_scope_uses_env_refs_without_prompting(
    tmp_path: Path,
) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    skill_dir = tmp_path / "shader-skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\nname: shader-skill\ndescription: Shader debug skill.\n---\n",
        encoding="utf-8",
    )

    bundle_file = tmp_path / "stack.json"
    bundle_file.write_text(
        json.dumps(
            {
                "name": "unity-stack",
                "skill_sources": [{"name": "shader-skill", "source": str(skill_dir)}],
                "mcp_servers": {
                    "unity-bridge": {
                        "name": "unity-bridge",
                        "transport": "stdio",
                        "command": "uvx",
                        "args": ["unity-mcp"],
                        "required_env": ["UNITY_TOKEN"],
                    },
                    "remote-docs": {
                        "name": "remote-docs",
                        "transport": "streamable-http",
                        "url": "https://docs.example.com/mcp",
                        "headers": {"Authorization": "Bearer ${DOCS_KEY}"},
                        "required_env": ["DOCS_KEY"],
                    },
                },
                "required_env": ["UNITY_TOKEN", "DOCS_KEY"],
            }
        ),
        encoding="utf-8",
    )
    empty_bundle = tmp_path / "empty.json"
    empty_bundle.write_text(json.dumps({"name": "idle-stack"}), encoding="utf-8")

    cursor = CursorAdapter(scope="project", project_dir=project, home_dir=tmp_path)
    vscode = VsCodeAdapter(scope="project", project_dir=project, home_dir=tmp_path)

    def fail_if_prompted(_: str, key: str) -> str:
        raise AssertionError(f"Should not prompt for secret {key} in project env-ref mode")

    result = install_bundle(
        str(bundle_file),
        adapters=[cursor, vscode],
        confirm=lambda _: True,
        secret_prompt=fail_if_prompted,
        scope="project",
        project_dir=project,
    )
    assert result.scope == "project"
    assert set(result.synced_clients) == {"cursor", "vscode"}

    cursor_cfg = json.loads((project / ".cursor" / "mcp.json").read_text(encoding="utf-8"))
    assert cursor_cfg["mcpServers"]["unity-bridge"]["env"] == {"UNITY_TOKEN": "${UNITY_TOKEN}"}
    assert cursor_cfg["mcpServers"]["remote-docs"]["headers"] == {
        "Authorization": "Bearer ${DOCS_KEY}"
    }

    vscode_cfg = json.loads((project / ".vscode" / "mcp.json").read_text(encoding="utf-8"))
    assert vscode_cfg["servers"]["unity-bridge"]["env"] == {"UNITY_TOKEN": "${env:UNITY_TOKEN}"}
    assert vscode_cfg["servers"]["remote-docs"]["headers"] == {
        "Authorization": "Bearer ${env:DOCS_KEY}"
    }

    install_bundle(
        str(empty_bundle),
        adapters=[cursor, vscode],
        confirm=lambda _: True,
        scope="project",
        project_dir=project,
    )
    activate_bundle("unity-stack", adapters=[cursor, vscode], scope="project", project_dir=project)

    cursor_after = json.loads((project / ".cursor" / "mcp.json").read_text(encoding="utf-8"))
    vscode_after = json.loads((project / ".vscode" / "mcp.json").read_text(encoding="utf-8"))
    assert cursor_after["mcpServers"]["unity-bridge"]["env"] == {"UNITY_TOKEN": "${UNITY_TOKEN}"}
    assert vscode_after["servers"]["unity-bridge"]["env"] == {"UNITY_TOKEN": "${env:UNITY_TOKEN}"}

    secret_result = install_bundle(
        str(bundle_file),
        adapters=[cursor],
        confirm=lambda _: True,
        secret_prompt=lambda _, key: f"secret-{key}",
        scope="project",
        project_dir=project,
        write_secrets=True,
    )
    assert not secret_result.cancelled
    cursor_literal = json.loads((project / ".cursor" / "mcp.json").read_text(encoding="utf-8"))
    assert cursor_literal["mcpServers"]["unity-bridge"]["env"] == {
        "UNITY_TOKEN": "secret-UNITY_TOKEN"
    }


def test_install_bundle_persists_prerequisites_port_checks_and_post_install_notes(
    tmp_path: Path,
) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    bundle_file = tmp_path / "blender.json"
    bundle_file.write_text(
        json.dumps(
            {
                "name": "blender-stack",
                "prerequisites": [
                    {
                        "command": "uvx",
                        "install_hint": "Install uv via astral.sh",
                        "required": True,
                    },
                    {
                        "command": "blender",
                        "install_hint": "Install Blender 4.x",
                        "required": False,
                    },
                ],
                "port_checks": [
                    {
                        "name": "Blender MCP Bridge",
                        "host": "127.0.0.1",
                        "port": 9876,
                        "hint": "Enable the BlenderMCP addon in Preferences",
                    }
                ],
                "post_install_notes": [
                    "Start Blender and enable the MCP server addon on port 9876."
                ],
            }
        ),
        encoding="utf-8",
    )

    cursor = CursorAdapter(scope="project", project_dir=project, home_dir=tmp_path)
    res = install_bundle(
        str(bundle_file),
        adapters=[cursor],
        confirm=lambda _: True,
        scope="project",
        project_dir=project,
    )
    assert res.post_install_notes == [
        "Start Blender and enable the MCP server addon on port 9876."
    ]

    lock = list_bundles(scope="project", project_dir=project)
    entry = lock.bundles["blender-stack"]
    assert len(entry.prerequisites) == 2
    assert entry.prerequisites[0].command == "uvx"
    assert entry.prerequisites[0].install_hint == "Install uv via astral.sh"
    assert entry.prerequisites[1].required is False
    assert len(entry.port_checks) == 1
    assert entry.port_checks[0].port == 9876
    assert entry.port_checks[0].hint == "Enable the BlenderMCP addon in Preferences"


def test_export_bundle_project_scope_exports_servers_and_standalone_skill_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    project = tmp_path / "repo"
    project.mkdir()

    standalone_skill = fake_home / "skills" / "shader-helper"
    standalone_skill.mkdir(parents=True)
    (standalone_skill / "SKILL.md").write_text(
        "---\nname: shader-helper\ndescription: Helps debug shaders.\n---\n",
        encoding="utf-8",
    )

    cursor = CursorAdapter(scope="project", project_dir=project, home_dir=fake_home)
    vscode = VsCodeAdapter(scope="project", project_dir=project, home_dir=fake_home)
    PluginInstaller(scope="project", project_dir=project).install(
        str(standalone_skill),
        adapters=[cursor, vscode],
    )

    cursor.upsert_servers(
        {
            "studio-mcp": {
                "command": str(fake_home / ".local" / "bin" / "studio-mcp"),
                "args": ["--root", "/Users/alice/work"],
                "env": {"STUDIO_API_KEY": "super-secret-value"},
            }
        }
    )
    vscode.upsert_servers(
        {
            "studio-remote": {
                "type": "streamable-http",
                "url": "https://studio.example.com/mcp",
                "headers": {"Authorization": "${env:STUDIO_TOKEN}"},
            }
        }
    )

    output_file = tmp_path / "exported-project-bundle.json"
    exported = export_bundle(
        clients=[cursor, vscode],
        name="studio-pack",
        output_path=output_file,
        scope="project",
        project_dir=project,
    )

    raw_text = output_file.read_text(encoding="utf-8")
    assert "super-secret-value" not in raw_text
    assert "/Users/alice" not in raw_text
    assert str(fake_home) not in raw_text

    assert "studio-mcp" in exported.mcp_servers
    assert "studio-remote" in exported.mcp_servers
    assert exported.mcp_servers["studio-mcp"].command == "${HOME}/.local/bin/studio-mcp"
    assert set(exported.required_env) == {"STUDIO_TOKEN", "STUDIO_API_KEY"}
    assert exported.mcp_servers["studio-remote"].headers == {"Authorization": "${STUDIO_TOKEN}"}
    assert "shader-helper" in exported.skills
    assert any(
        entry.name == "shader-helper" and entry.source == "${HOME}/skills/shader-helper"
        for entry in exported.skill_sources
    )


def test_reinstall_active_bundle_reconciles_dropped_skills_and_project_warnings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    project = tmp_path / "repo"
    project.mkdir()
    (project / ".cursor").mkdir()

    skill_old = tmp_path / "skill-old"
    skill_new = tmp_path / "skill-new"
    for folder, sname in ((skill_old, "skill-old"), (skill_new, "skill-new")):
        folder.mkdir()
        (folder / "SKILL.md").write_text(
            f"---\nname: {sname}\ndescription: Desc for {sname}.\n---\n",
            encoding="utf-8",
        )

    bundle_file = tmp_path / "pack.json"
    bundle_file.write_text(
        json.dumps(
            {
                "name": "evo-pack",
                "skill_sources": [{"name": "skill-old", "source": str(skill_old)}],
            }
        ),
        encoding="utf-8",
    )

    first = install_bundle(
        str(bundle_file),
        target_clients=["cursor", "claude"],
        confirm=lambda _: True,
        scope="project",
        project_dir=project,
    )
    assert first.synced_clients == ["cursor"]
    assert (project / ".cursor" / "skills" / "skill-old" / "SKILL.md").is_file()
    assert any("Claude Desktop" in w for w in first.warnings)
    assert any(".agentpm/" in w for w in first.warnings)

    bundle_file.write_text(
        json.dumps(
            {
                "name": "evo-pack",
                "skill_sources": [{"name": "skill-new", "source": str(skill_new)}],
            }
        ),
        encoding="utf-8",
    )
    second = install_bundle(
        str(bundle_file),
        target_clients=["cursor"],
        confirm=lambda _: True,
        scope="project",
        project_dir=project,
    )
    assert second.synced_skills == ["skill-new"]
    assert not (project / ".cursor" / "skills" / "skill-old").exists()
    assert (project / ".cursor" / "skills" / "skill-new" / "SKILL.md").is_file()
    assert not (project / ".agentpm" / "plugins" / "bundle--evo-pack--skill-old").exists()


def test_install_bundle_expands_home_and_resolves_project_relative_skill_sources_safely(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    other_cwd = tmp_path / "other-cwd"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)

    home_skill = fake_home / "home-skills" / "home-skill"
    home_skill.mkdir(parents=True)
    (home_skill / "SKILL.md").write_text(
        "---\nname: home-skill\ndescription: From home.\n---\n",
        encoding="utf-8",
    )

    project = tmp_path / "repo"
    rel_skill = project / "local-skills" / "rel-skill"
    rel_skill.mkdir(parents=True)
    (rel_skill / "SKILL.md").write_text(
        "---\nname: rel-skill\ndescription: From project relative path.\n---\n",
        encoding="utf-8",
    )

    outside_skill = tmp_path / "outside-skill"
    outside_skill.mkdir()
    (outside_skill / "SKILL.md").write_text(
        "---\nname: outside-skill\ndescription: Outside.\n---\n",
        encoding="utf-8",
    )

    cursor = CursorAdapter(scope="project", project_dir=project, home_dir=fake_home)
    bundle_file = tmp_path / "portable-skills.json"
    bundle_file.write_text(
        json.dumps(
            {
                "name": "portable-skills",
                "skill_sources": [
                    {"name": "home-skill", "source": "${HOME}/home-skills/home-skill"},
                    {"name": "rel-skill", "source": "local-skills/rel-skill"},
                ],
            }
        ),
        encoding="utf-8",
    )

    result = install_bundle(
        str(bundle_file),
        adapters=[cursor],
        confirm=lambda _: True,
        scope="project",
        project_dir=project,
    )
    assert set(result.synced_skills) == {"home-skill", "rel-skill"}
    assert (project / ".cursor" / "skills" / "home-skill" / "SKILL.md").is_file()
    assert (project / ".cursor" / "skills" / "rel-skill" / "SKILL.md").is_file()

    escape_bundle = tmp_path / "escape-skills.json"
    escape_bundle.write_text(
        json.dumps(
            {
                "name": "escape-skills",
                "skill_sources": [
                    {"name": "outside-skill", "source": "../outside-skill"},
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(BundleError):
        install_bundle(
            str(escape_bundle),
            adapters=[cursor],
            confirm=lambda _: True,
            scope="project",
            project_dir=project,
        )


def test_export_bundle_preserves_secret_header_env_refs_and_round_trips(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    project = tmp_path / "repo"
    project.mkdir()
    vscode = VsCodeAdapter(scope="project", project_dir=project, home_dir=fake_home)

    vscode.upsert_servers(
        {
            "bearer-ref-srv": {
                "type": "streamable-http",
                "url": "https://docs.example.com/mcp",
                "headers": {"Authorization": "Bearer ${env:DOCS_KEY}"},
            },
            "bare-ref-srv": {
                "type": "streamable-http",
                "url": "https://studio.example.com/mcp",
                "headers": {"Authorization": "${env:STUDIO_TOKEN}"},
            },
            "literal-secret-srv": {
                "type": "streamable-http",
                "url": "https://raw.example.com/mcp",
                "headers": {"Authorization": "Bearer raw-secret-token"},
            },
        }
    )

    exported_path = tmp_path / "roundtrip-bundle.json"
    exported = export_bundle(
        clients=[vscode],
        name="header-roundtrip",
        output_path=exported_path,
        scope="project",
        project_dir=project,
    )
    raw_exported = exported_path.read_text(encoding="utf-8")
    assert "raw-secret-token" not in raw_exported
    assert "${env:" not in raw_exported
    assert set(exported.required_env) == {"Authorization", "DOCS_KEY", "STUDIO_TOKEN"}
    assert exported.mcp_servers["bearer-ref-srv"].headers == {"Authorization": "Bearer ${DOCS_KEY}"}
    assert exported.mcp_servers["bare-ref-srv"].headers == {"Authorization": "${STUDIO_TOKEN}"}
    assert exported.mcp_servers["literal-secret-srv"].headers == {}

    project_two = tmp_path / "repo-two"
    project_two.mkdir()
    cursor_two = CursorAdapter(scope="project", project_dir=project_two, home_dir=fake_home)
    vscode_two = VsCodeAdapter(scope="project", project_dir=project_two, home_dir=fake_home)
    install_bundle(
        str(exported_path),
        adapters=[cursor_two, vscode_two],
        confirm=lambda _: True,
        scope="project",
        project_dir=project_two,
    )

    cursor_cfg = json.loads((project_two / ".cursor" / "mcp.json").read_text(encoding="utf-8"))
    vscode_cfg = json.loads((project_two / ".vscode" / "mcp.json").read_text(encoding="utf-8"))
    assert cursor_cfg["mcpServers"]["bearer-ref-srv"]["headers"] == {
        "Authorization": "Bearer ${DOCS_KEY}"
    }
    assert cursor_cfg["mcpServers"]["bare-ref-srv"]["headers"] == {
        "Authorization": "${STUDIO_TOKEN}"
    }
    assert vscode_cfg["servers"]["bearer-ref-srv"]["headers"] == {
        "Authorization": "Bearer ${env:DOCS_KEY}"
    }
    assert vscode_cfg["servers"]["bare-ref-srv"]["headers"] == {
        "Authorization": "${env:STUDIO_TOKEN}"
    }


def test_activate_bundle_rewrites_env_refs_for_global_bundle_with_write_secrets_false(
    tmp_path: Path,
) -> None:
    agentpm_home = tmp_path / "agentpm-home"
    cursor_cfg = tmp_path / "cursor" / "mcp.json"
    vscode_cfg = tmp_path / "vscode" / "mcp.json"
    cursor = CursorAdapter(config_path=cursor_cfg)
    vscode = VsCodeAdapter(config_path=vscode_cfg)

    ref_bundle = tmp_path / "global-ref.json"
    ref_bundle.write_text(
        json.dumps(
            {
                "name": "global-ref-pack",
                "mcp_servers": {
                    "cloud": {
                        "name": "cloud",
                        "transport": "stdio",
                        "command": "npx",
                        "args": ["-y", "cloud-mcp"],
                        "required_env": ["CLOUD_API_KEY"],
                    }
                },
                "required_env": ["CLOUD_API_KEY"],
            }
        ),
        encoding="utf-8",
    )
    other_bundle = tmp_path / "other.json"
    other_bundle.write_text(json.dumps({"name": "other-pack"}), encoding="utf-8")

    install_bundle(
        str(ref_bundle),
        adapters=[cursor, vscode],
        confirm=lambda _: True,
        secret_prompt=lambda _, key: (_ for _ in ()).throw(
            AssertionError(f"Should not prompt for {key}")
        ),
        base_dir=agentpm_home,
        scope="global",
        write_secrets=False,
    )
    lock = list_bundles(base_dir=agentpm_home, scope="global")
    assert lock.bundles["global-ref-pack"].write_secrets is False

    install_bundle(
        str(other_bundle),
        adapters=[cursor, vscode],
        confirm=lambda _: True,
        base_dir=agentpm_home,
        scope="global",
    )
    activate_bundle(
        "global-ref-pack",
        adapters=[cursor, vscode],
        base_dir=agentpm_home,
        scope="global",
    )

    cursor_data = json.loads(cursor_cfg.read_text(encoding="utf-8"))
    vscode_data = json.loads(vscode_cfg.read_text(encoding="utf-8"))
    assert cursor_data["mcpServers"]["cloud"]["env"] == {"CLOUD_API_KEY": "${CLOUD_API_KEY}"}
    assert vscode_data["servers"]["cloud"]["env"] == {"CLOUD_API_KEY": "${env:CLOUD_API_KEY}"}


def test_export_bundle_skips_active_bundle_skills_and_escaping_symlinks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    project = tmp_path / "repo"
    project.mkdir()

    bundle_skill = tmp_path / "bundle-only"
    bundle_skill.mkdir()
    (bundle_skill / "SKILL.md").write_text(
        "---\nname: bundle-only\ndescription: Owned by active bundle.\n---\n",
        encoding="utf-8",
    )

    standalone_skill = fake_home / "skills" / "standalone-one"
    standalone_skill.mkdir(parents=True)
    (standalone_skill / "SKILL.md").write_text(
        "---\nname: standalone-one\ndescription: Standalone.\n---\n",
        encoding="utf-8",
    )

    outside_skill = tmp_path / "outside-secret"
    outside_skill.mkdir()
    (outside_skill / "SKILL.md").write_text(
        "---\nname: secret-leak\ndescription: Must not read.\n---\n",
        encoding="utf-8",
    )

    cursor = CursorAdapter(scope="project", project_dir=project, home_dir=fake_home)
    PluginInstaller(scope="project", project_dir=project).install(
        str(standalone_skill),
        adapters=[cursor],
    )

    bundle_file = tmp_path / "active.json"
    bundle_file.write_text(
        json.dumps(
            {
                "name": "active-pack",
                "skill_sources": [{"name": "bundle-only", "source": str(bundle_skill)}],
            }
        ),
        encoding="utf-8",
    )
    install_bundle(
        str(bundle_file),
        adapters=[cursor],
        confirm=lambda _: True,
        scope="project",
        project_dir=project,
    )

    manual_skill = project / ".cursor" / "skills" / "manual-skill"
    manual_skill.mkdir(parents=True)
    (manual_skill / "SKILL.md").write_text(
        "---\nname: manual-skill\ndescription: User project skill.\n---\n",
        encoding="utf-8",
    )
    (project / ".cursor" / "skills" / "evil-link").symlink_to(outside_skill)

    exported = export_bundle(
        clients=[cursor],
        name="clean-export",
        output_path=tmp_path / "clean.json",
        scope="project",
        project_dir=project,
    )
    exported_skill_names = {entry.name for entry in exported.skill_sources}
    assert "bundle-only" not in exported_skill_names
    assert "secret-leak" not in exported_skill_names
    assert exported_skill_names == {"standalone-one", "manual-skill"}


def test_bundle_switch_and_reinstall_clean_previously_targeted_clients_when_narrowed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    project = tmp_path / "repo"
    (project / ".cursor").mkdir(parents=True)
    (project / ".vscode").mkdir(parents=True)

    skill_a = tmp_path / "skill-a"
    skill_a.mkdir()
    (skill_a / "SKILL.md").write_text(
        "---\nname: skill-a\ndescription: Skill A.\n---\n",
        encoding="utf-8",
    )

    pack_a = tmp_path / "pack-a.json"
    pack_a.write_text(
        json.dumps(
            {
                "name": "pack-a",
                "skill_sources": [{"name": "skill-a", "source": str(skill_a)}],
                "mcp_servers": {
                    "srv-a": {
                        "name": "srv-a",
                        "transport": "stdio",
                        "command": "npx",
                        "args": ["-y", "srv-a"],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    pack_b = tmp_path / "pack-b.json"
    pack_b.write_text(json.dumps({"name": "pack-b"}), encoding="utf-8")

    install_bundle(
        str(pack_a),
        target_clients=["cursor", "vscode"],
        confirm=lambda _: True,
        scope="project",
        project_dir=project,
    )
    assert (project / ".cursor" / "skills" / "skill-a" / "SKILL.md").is_file()
    assert (project / ".github" / "skills" / "skill-a" / "SKILL.md").is_file()
    assert "srv-a" in json.loads((project / ".vscode" / "mcp.json").read_text(encoding="utf-8"))[
        "servers"
    ]

    install_bundle(
        str(pack_b),
        target_clients=["cursor"],
        confirm=lambda _: True,
        scope="project",
        project_dir=project,
    )
    assert not (project / ".cursor" / "skills" / "skill-a").exists()
    assert not (project / ".github" / "skills" / "skill-a").exists()
    assert "srv-a" not in json.loads(
        (project / ".cursor" / "mcp.json").read_text(encoding="utf-8")
    )["mcpServers"]
    assert "srv-a" not in json.loads(
        (project / ".vscode" / "mcp.json").read_text(encoding="utf-8")
    )["servers"]

    install_bundle(
        str(pack_a),
        target_clients=["cursor", "vscode"],
        confirm=lambda _: True,
        scope="project",
        project_dir=project,
    )
    assert (project / ".github" / "skills" / "skill-a" / "SKILL.md").is_file()

    install_bundle(
        str(pack_a),
        target_clients=["cursor"],
        confirm=lambda _: True,
        scope="project",
        project_dir=project,
    )
    assert (project / ".cursor" / "skills" / "skill-a" / "SKILL.md").is_file()
    assert "srv-a" in json.loads(
        (project / ".cursor" / "mcp.json").read_text(encoding="utf-8")
    )["mcpServers"]
    assert not (project / ".github" / "skills" / "skill-a").exists()
    assert "srv-a" not in json.loads(
        (project / ".vscode" / "mcp.json").read_text(encoding="utf-8")
    )["servers"]


def test_install_bundle_raises_when_multi_skill_source_does_not_match_entry_name(
    tmp_path: Path,
) -> None:
    multi_skill_repo = tmp_path / "multi-skills"
    for skill_name in ("alpha", "beta"):
        skill_dir = multi_skill_repo / "skills" / skill_name
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            f"---\nname: {skill_name}\ndescription: Skill {skill_name}.\n---\n",
            encoding="utf-8",
        )

    project = tmp_path / "proj"
    project.mkdir()
    cursor = CursorAdapter(scope="project", project_dir=project, home_dir=tmp_path)

    bundle_path = tmp_path / "missing-skill-bundle.json"
    bundle_path.write_text(
        json.dumps(
            {
                "name": "bad-skill-bundle",
                "skill_sources": [
                    {"name": "nonexistent-skill", "source": str(multi_skill_repo)}
                ],
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(BundleError, match="Skill 'nonexistent-skill' not found"):
        install_bundle(
            str(bundle_path),
            adapters=[cursor],
            confirm=lambda _: True,
            scope="project",
            project_dir=project,
        )

    assert not (project / ".cursor" / "skills" / "alpha").exists()
    assert not (project / ".cursor" / "skills" / "beta").exists()
    staged_dir = project / ".agentpm" / "plugins" / "bundle--bad-skill-bundle--nonexistent-skill"
    assert not staged_dir.exists()
