import json
from pathlib import Path

import httpx
import pytest

from agentpm.adapters import (
    AntigravityAdapter,
    ClaudeAdapter,
    ClaudeCodeAdapter,
    CursorAdapter,
    VsCodeAdapter,
)
from agentpm.models import (
    BundleLock,
    BundleLockEntry,
    McpConfig,
    McpRegistryEnvVar,
    McpRegistryPackage,
    McpRegistryRemote,
    McpRegistryServerDetail,
)
from agentpm.services import installer as installer_module
from agentpm.services.installer import (
    InstallError,
    MissingEnvSecretError,
    PluginInstaller,
    PluginNotInstalledError,
    expand_mcp_variables,
    install_plugin,
    list_installed,
    resolve_mcp_env_secrets,
    sanitize_registry_install_name,
    synthesize_mcp_config,
    uninstall_plugin,
)
from agentpm.services.registry import RegistryService
from agentpm.services.validator import validate_plugin


def create_sample_plugin(
    root: Path,
    name: str = "demo-plugin",
    env: dict[str, str] | None = None,
) -> Path:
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
    skill_dir = root / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: Demo skill.\n---\n\nDetails.\n",
        encoding="utf-8",
    )
    mcp_payload = {
        "mcpServers": {
            "demo-server": {
                "transport": "stdio",
                "command": "python",
                "args": ["${PLUGIN_ROOT}/server.py", "--data", "${PLUGIN_DATA}"],
                "cwd": "${PLUGIN_ROOT}",
                "env": env
                if env is not None
                else {
                    "DATA_DIR": "${PLUGIN_DATA}",
                    "API_TOKEN": "${API_TOKEN}",
                },
            },
            "remote-demo": {
                "transport": "streamable-http",
                "url": "https://example.com/mcp",
                "headers": {"X-Root": "${PLUGIN_ROOT}"},
            },
        }
    }
    (root / "mcp.json").write_text(json.dumps(mcp_payload), encoding="utf-8")
    (root / "server.py").write_text("print('ok')\n", encoding="utf-8")
    return root


def test_expand_mcp_variables_replaces_plugin_root_and_data(tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugins" / "demo"
    plugin_data = tmp_path / "data" / "demo"
    plugin_root.mkdir(parents=True)
    plugin_data.mkdir(parents=True)

    config = McpConfig.model_validate(
        {
            "mcpServers": {
                "fs": {
                    "transport": "stdio",
                    "command": "${PLUGIN_ROOT}/bin/run",
                    "args": ["--root", "${PLUGIN_ROOT}", "--state", "${PLUGIN_DATA}/db"],
                    "cwd": "${PLUGIN_ROOT}",
                    "env": {"STATE_PATH": "${PLUGIN_DATA}/state.json"},
                }
            }
        }
    )

    expanded = expand_mcp_variables(config, plugin_root, plugin_data)
    server = expanded.mcp_servers["fs"]

    assert server.command == f"{plugin_root.resolve()}/bin/run"
    assert server.args == [
        "--root",
        str(plugin_root.resolve()),
        "--state",
        f"{plugin_data.resolve()}/db",
    ]
    assert server.cwd == str(plugin_root.resolve())
    assert server.env["STATE_PATH"] == f"{plugin_data.resolve()}/state.json"


def test_install_and_uninstall_local_plugin_end_to_end(tmp_path: Path) -> None:
    source_plugin = create_sample_plugin(tmp_path / "source-plugin")
    agentpm_home = tmp_path / "agentpm-home"

    cursor_cfg = tmp_path / "clients" / "cursor" / "mcp.json"
    claude_cfg = tmp_path / "clients" / "claude" / "claude_desktop_config.json"
    antigravity_cfg = tmp_path / "clients" / "antigravity" / "mcp_config.json"

    for cfg in (cursor_cfg, claude_cfg, antigravity_cfg):
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "existing-user-server": {
                            "command": "uvx",
                            "args": ["mcp-existing"],
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

    adapters = [
        CursorAdapter(config_path=cursor_cfg),
        ClaudeAdapter(config_path=claude_cfg),
        AntigravityAdapter(config_path=antigravity_cfg),
    ]
    prompted_keys: list[tuple[str, str]] = []

    def secret_prompt(server_name: str, env_key: str) -> str:
        prompted_keys.append((server_name, env_key))
        return "super-secret-value"

    installer = PluginInstaller(base_dir=agentpm_home)
    install_result = installer.install(
        str(source_plugin),
        adapters=adapters,
        secret_prompt=secret_prompt,
    )

    assert install_result.name == "demo-plugin"
    assert install_result.install_path == agentpm_home / "plugins" / "demo-plugin"
    assert (install_result.install_path / "plugin.json").is_file()
    assert install_result.data_path.is_dir()
    assert prompted_keys == [("demo-server", "API_TOKEN")]
    assert set(install_result.synced_clients) == {"cursor", "claude", "antigravity"}
    assert set(install_result.synced_servers) == {"demo-server", "remote-demo"}

    for client_name, cfg in (
        ("cursor", cursor_cfg),
        ("claude", claude_cfg),
        ("antigravity", antigravity_cfg),
    ):
        backup = install_result.backups[client_name]
        assert backup.exists()
        assert backup.name.endswith(".bak")

        merged = json.loads(cfg.read_text(encoding="utf-8"))
        assert "existing-user-server" in merged["mcpServers"]
        demo = merged["mcpServers"]["demo-server"]
        assert demo["args"] == [
            f"{install_result.install_path.resolve()}/server.py",
            "--data",
            str(install_result.data_path.resolve()),
        ]
        assert demo["env"]["DATA_DIR"] == str(install_result.data_path.resolve())
        assert demo["env"]["API_TOKEN"] == "super-secret-value"
        assert merged["mcpServers"]["remote-demo"]["type"] == "streamable-http"

    uninstall_result = installer.uninstall("demo-plugin", adapters=adapters)

    assert uninstall_result.removed_files is True
    assert not install_result.install_path.exists()
    for cfg in (cursor_cfg, claude_cfg, antigravity_cfg):
        after = json.loads(cfg.read_text(encoding="utf-8"))
        assert list(after["mcpServers"].keys()) == ["existing-user-server"]


def test_install_rejects_invalid_plugin_with_escaping_symlink(tmp_path: Path) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text("---\nname: bad\ndescription: bad\n---\n", encoding="utf-8")
    source_plugin = create_sample_plugin(tmp_path / "evil-plugin")
    (source_plugin / "skills" / "demo-skill" / "escaped.md").symlink_to(outside)

    installer = PluginInstaller(base_dir=tmp_path / "agentpm-home")

    with pytest.raises(InstallError, match="validation failed"):
        installer.install(str(source_plugin), adapters=[])


def test_install_rejects_path_traversal_plugin_name(tmp_path: Path) -> None:
    source_plugin = create_sample_plugin(tmp_path / "traversal-name", name="../escape")
    installer = PluginInstaller(base_dir=tmp_path / "agentpm-home")

    with pytest.raises(InstallError, match="Unsafe plugin name"):
        installer.install(str(source_plugin), adapters=[])


def test_install_raises_when_missing_secret_and_no_prompt(tmp_path: Path) -> None:
    source_plugin = create_sample_plugin(
        tmp_path / "needs-secret",
        env={"MISSING_SECRET_XYZ": ""},
    )
    installer = PluginInstaller(base_dir=tmp_path / "agentpm-home")
    cursor_cfg = tmp_path / "cursor" / "mcp.json"

    with pytest.raises(MissingEnvSecretError, match="MISSING_SECRET_XYZ"):
        installer.install(
            str(source_plugin),
            adapters=[CursorAdapter(config_path=cursor_cfg)],
            secret_prompt=None,
        )


def test_uninstall_missing_plugin_raises(tmp_path: Path) -> None:
    installer = PluginInstaller(base_dir=tmp_path / "agentpm-home")

    with pytest.raises(PluginNotInstalledError):
        installer.uninstall("not-installed", adapters=[])


def test_synthesize_mcp_config_handles_npm_pypi_oci_and_remote() -> None:
    npm_cfg = synthesize_mcp_config(
        McpRegistryServerDetail(
            name="com.example/npm-srv",
            packages=[
                McpRegistryPackage(
                    registry_type="npm",
                    identifier="@example/srv",
                    environment_variables=[McpRegistryEnvVar(name="API_KEY", is_required=True)],
                )
            ],
        )
    )
    assert npm_cfg.mcp_servers["npm-srv"].command == "npx"
    assert npm_cfg.mcp_servers["npm-srv"].args == ["-y", "@example/srv"]
    assert npm_cfg.mcp_servers["npm-srv"].env == {"API_KEY": "${API_KEY}"}

    pypi_cfg = synthesize_mcp_config(
        McpRegistryServerDetail(
            name="com.example/py-srv",
            packages=[McpRegistryPackage(registry_type="pypi", identifier="blender-mcp")],
        )
    )
    assert pypi_cfg.mcp_servers["py-srv"].command == "uvx"
    assert pypi_cfg.mcp_servers["py-srv"].args == ["blender-mcp"]

    oci_cfg = synthesize_mcp_config(
        McpRegistryServerDetail(
            name="com.example/docker-srv",
            packages=[McpRegistryPackage(registry_type="oci", identifier="ghcr.io/acme/mcp:1")],
        )
    )
    assert oci_cfg.mcp_servers["docker-srv"].command == "docker"
    assert oci_cfg.mcp_servers["docker-srv"].args == ["run", "-i", "--rm", "ghcr.io/acme/mcp:1"]

    remote_cfg = synthesize_mcp_config(
        McpRegistryServerDetail(
            name="com.example/http-srv",
            remotes=[McpRegistryRemote(transport="streamable-http", url="https://api.example.com/mcp")],
        )
    )
    assert remote_cfg.mcp_servers["http-srv"].transport == "streamable-http"
    assert remote_cfg.mcp_servers["http-srv"].url == "https://api.example.com/mcp"


def test_synthesize_mcp_config_respects_hints_args_and_env_filtering() -> None:
    npm_with_y = synthesize_mcp_config(
        McpRegistryServerDetail(
            name="com.example/already-y",
            packages=[
                McpRegistryPackage(
                    registry_type="npm",
                    identifier="@example/srv",
                    runtime_hint="npx",
                    runtime_arguments=["-y", "--quiet"],
                    package_arguments=["--port", "3000"],
                    environment_variables=[
                        McpRegistryEnvVar(name="REQ_KEY", is_required=True),
                        McpRegistryEnvVar(name="SECRET_KEY", is_secret=True),
                        McpRegistryEnvVar(name="OPT_KEY", is_required=False, is_secret=False),
                    ],
                )
            ],
        )
    )
    srv = npm_with_y.mcp_servers["already-y"]
    assert srv.command == "npx"
    assert srv.args == ["-y", "--quiet", "@example/srv", "--port", "3000"]
    assert srv.env == {"REQ_KEY": "${REQ_KEY}", "SECRET_KEY": "${SECRET_KEY}"}

    bunx_cfg = synthesize_mcp_config(
        McpRegistryServerDetail(
            name="com.example/bunx-srv",
            packages=[
                McpRegistryPackage(
                    registry_type="npm",
                    identifier="@example/bun",
                    runtime_hint="bunx",
                    runtime_arguments=["--bun"],
                    package_arguments=["serve"],
                )
            ],
        )
    )
    assert bunx_cfg.mcp_servers["bunx-srv"].command == "bunx"
    assert bunx_cfg.mcp_servers["bunx-srv"].args == ["--bun", "@example/bun", "serve"]

    pypi_cfg = synthesize_mcp_config(
        McpRegistryServerDetail(
            name="com.example/custom-py",
            packages=[
                McpRegistryPackage(
                    registry_type="pypi",
                    identifier="my-mcp",
                    runtime_hint="pipx",
                    runtime_arguments=["run"],
                    package_arguments=["--stdio"],
                )
            ],
        )
    )
    assert pypi_cfg.mcp_servers["custom-py"].command == "pipx"
    assert pypi_cfg.mcp_servers["custom-py"].args == ["run", "my-mcp", "--stdio"]

    oci_cfg = synthesize_mcp_config(
        McpRegistryServerDetail(
            name="com.example/custom-oci",
            packages=[
                McpRegistryPackage(
                    registry_type="oci",
                    identifier="ghcr.io/acme/mcp:2",
                    runtime_arguments=["-e", "FOO=bar"],
                    package_arguments=["--readonly"],
                )
            ],
        )
    )
    assert oci_cfg.mcp_servers["custom-oci"].command == "docker"
    assert oci_cfg.mcp_servers["custom-oci"].args == [
        "run",
        "-i",
        "--rm",
        "-e",
        "FOO=bar",
        "ghcr.io/acme/mcp:2",
        "--readonly",
    ]


def test_synthesize_mcp_config_selection_priority_and_unsupported_error() -> None:
    package_over_remote = synthesize_mcp_config(
        McpRegistryServerDetail(
            name="com.example/both",
            packages=[
                McpRegistryPackage(registry_type="nuget", identifier="Unsupported.Mcp"),
                McpRegistryPackage(registry_type="pypi", identifier="supported-mcp"),
            ],
            remotes=[
                McpRegistryRemote(
                    transport="sse",
                    url="https://api.example.com/sse",
                    headers={"Authorization": "Bearer ${TOKEN}"},
                )
            ],
        )
    )
    assert package_over_remote.mcp_servers["both"].command == "uvx"
    assert package_over_remote.mcp_servers["both"].args == ["supported-mcp"]

    sse_fallback = synthesize_mcp_config(
        McpRegistryServerDetail(
            name="com.example/sse-only",
            packages=[McpRegistryPackage(registry_type="nuget", identifier="Unsupported.Mcp")],
            remotes=[
                McpRegistryRemote(
                    transport="sse",
                    url="https://api.example.com/sse",
                    headers={"Authorization": "Bearer ${TOKEN}"},
                )
            ],
        )
    )
    assert sse_fallback.mcp_servers["sse-only"].transport == "sse"
    assert sse_fallback.mcp_servers["sse-only"].url == "https://api.example.com/sse"
    assert sse_fallback.mcp_servers["sse-only"].headers == {"Authorization": "Bearer ${TOKEN}"}

    with pytest.raises(InstallError, match="No supported package or remote"):
        synthesize_mcp_config(McpRegistryServerDetail(name="com.example/empty"))


def test_sanitize_registry_install_name_handles_slashes_and_rejects_unsafe() -> None:
    assert (
        sanitize_registry_install_name("io.github.domdomegg/filesystem")
        == "io.github.domdomegg--filesystem"
    )
    assert sanitize_registry_install_name("simple-plugin") == "simple-plugin"

    for bad_name in (
        "",
        "   ",
        "../evil",
        "foo/../bar",
        "foo\\bar",
        ".hidden",
        "org/.hidden",
        "/leading/slash",
        "trailing/slash/",
        "double//slash",
    ):
        with pytest.raises(InstallError, match="Unsafe plugin name"):
            sanitize_registry_install_name(bad_name)


def test_install_from_mcp_registry_synthesizes_plugin_and_handles_slash_name(
    tmp_path: Path,
) -> None:
    payload = {
        "servers": [
            {
                "server": {
                    "name": "io.github.domdomegg/filesystem",
                    "description": "FS MCP",
                    "version": "1.0.0",
                    "packages": [
                        {
                            "registryType": "npm",
                            "identifier": "@modelcontextprotocol/server-filesystem",
                            "transport": {"type": "stdio"},
                        }
                    ],
                },
                "_meta": {
                    "io.modelcontextprotocol.registry/official": {
                        "status": "active",
                        "isLatest": True,
                    }
                },
            }
        ]
    }
    client = httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
    )
    registry = RegistryService(client=client, cache_dir=tmp_path / "cache")
    cursor_cfg = tmp_path / "cursor" / "mcp.json"
    installer = PluginInstaller(base_dir=tmp_path / "agentpm", registry_service=registry)

    res = installer.install(
        "io.github.domdomegg/filesystem",
        adapters=[CursorAdapter(config_path=cursor_cfg)],
    )
    assert res.name == "io.github.domdomegg--filesystem"
    assert res.synced_servers == ["filesystem"]
    assert (res.install_path / "plugin.json").is_file()
    assert (res.install_path / "mcp.json").is_file()
    assert validate_plugin(res.install_path).is_valid
    merged = json.loads(cursor_cfg.read_text(encoding="utf-8"))
    assert merged["mcpServers"]["filesystem"]["command"] == "npx"

    uninstalled = installer.uninstall(
        "io.github.domdomegg/filesystem",
        adapters=[CursorAdapter(config_path=cursor_cfg)],
    )
    assert uninstalled.removed_files is True
    assert uninstalled.removed_servers == {"cursor": ["filesystem"]}

    with pytest.raises(InstallError, match="Unsafe plugin name"):
        installer.install("../evil", adapters=[])
    with pytest.raises(InstallError, match="Unsafe plugin name"):
        installer.uninstall("../evil", adapters=[])


def test_install_project_scope_writes_env_refs_relative_paths_and_wires_skills(
    tmp_path: Path,
) -> None:
    project = tmp_path / "my-app"
    project.mkdir()
    source_plugin = create_sample_plugin(tmp_path / "src-plugin", name="web-pack")
    vs_adapter = VsCodeAdapter(scope="project", project_dir=project, home_dir=tmp_path)
    cc_adapter = ClaudeCodeAdapter(scope="project", project_dir=project, home_dir=tmp_path)

    installer = PluginInstaller(scope="project", project_dir=project)
    res = installer.install(
        str(source_plugin),
        adapters=[vs_adapter, cc_adapter],
        secret_prompt=None,
    )

    assert res.scope == "project"
    assert res.install_path == project / ".agentpm" / "plugins" / "web-pack"
    assert res.data_path == project / ".agentpm" / "data" / "web-pack"
    assert res.synced_skills == ["demo-skill"]
    assert any(".gitignore" in w for w in res.warnings)
    assert (project / ".claude" / "skills" / "demo-skill" / "SKILL.md").is_file()
    assert (project / ".github" / "skills" / "demo-skill" / "SKILL.md").is_file()

    vs_data = json.loads((project / ".vscode" / "mcp.json").read_text(encoding="utf-8"))
    cc_data = json.loads((project / ".mcp.json").read_text(encoding="utf-8"))
    assert vs_data["servers"]["demo-server"]["env"]["API_TOKEN"] == "${env:API_TOKEN}"
    assert cc_data["mcpServers"]["demo-server"]["env"]["API_TOKEN"] == "${API_TOKEN}"
    assert vs_data["servers"]["demo-server"]["env"]["DATA_DIR"] == ".agentpm/data/web-pack"
    assert cc_data["mcpServers"]["demo-server"]["cwd"] == ".agentpm/plugins/web-pack"
    assert str(tmp_path) not in json.dumps(cc_data)
    assert str(tmp_path) not in json.dumps(vs_data)

    (project / ".gitignore").write_text(".agentpm/\n", encoding="utf-8")
    res_ignored = installer.install(
        str(source_plugin),
        adapters=[vs_adapter],
        secret_prompt=None,
    )
    assert not any(".gitignore" in w for w in res_ignored.warnings)

    res_literal = installer.install(
        str(source_plugin),
        adapters=[vs_adapter],
        secret_prompt=lambda _, key: f"literal-{key}",
        write_secrets=True,
    )
    assert res_literal.synced_servers == ["demo-server", "remote-demo"]
    vs_literal = json.loads((project / ".vscode" / "mcp.json").read_text(encoding="utf-8"))
    assert vs_literal["servers"]["demo-server"]["env"]["API_TOKEN"] == "literal-API_TOKEN"
    assert vs_literal["servers"]["demo-server"]["cwd"] == ".agentpm/plugins/web-pack"

    uninstalled = installer.uninstall("web-pack", adapters=[vs_adapter, cc_adapter])
    assert uninstalled.removed_files is True
    assert not (project / ".claude" / "skills" / "demo-skill").exists()
    assert not (project / ".github" / "skills" / "demo-skill").exists()


def test_install_standalone_skill_directory_wires_skill_without_plugin_json(
    tmp_path: Path,
) -> None:
    skill_dir = tmp_path / "my-skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\nname: shader-helper\ndescription: Helps debug shaders.\n---\n",
        encoding="utf-8",
    )
    project = tmp_path / "game"
    project.mkdir()
    cursor = CursorAdapter(scope="project", project_dir=project, home_dir=tmp_path)
    installer = PluginInstaller(scope="project", project_dir=project)

    res = installer.install(str(skill_dir), adapters=[cursor])
    assert res.name == "shader-helper"
    assert res.synced_skills == ["shader-helper"]
    assert res.synced_clients == ["cursor"]
    assert (project / ".cursor" / "skills" / "shader-helper" / "SKILL.md").is_file()
    assert (project / ".agentpm" / "plugins" / "shader-helper" / "plugin.json").is_file()
    assert (
        project
        / ".agentpm"
        / "plugins"
        / "shader-helper"
        / "skills"
        / "shader-helper"
        / "SKILL.md"
    ).is_file()


def test_install_skill_only_git_repo_and_single_skill_syntax(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_clone(clone_url: str, destination: Path) -> None:
        assert clone_url == "https://github.com/acme/dev-skills.git"
        (destination / "skills" / "shader-debug").mkdir(parents=True)
        (destination / "skills" / "shader-debug" / "SKILL.md").write_text(
            "---\nname: shader-debug\ndescription: Debugs shaders.\n---\n",
            encoding="utf-8",
        )
        (destination / "skills" / "profiler").mkdir(parents=True)
        (destination / "skills" / "profiler" / "SKILL.md").write_text(
            "---\nname: profiler\ndescription: Profiles frames.\n---\n",
            encoding="utf-8",
        )

    monkeypatch.setattr(installer_module, "_clone_repository", fake_clone)

    project = tmp_path / "app"
    project.mkdir()
    cursor = CursorAdapter(scope="project", project_dir=project, home_dir=tmp_path)
    installer = PluginInstaller(scope="project", project_dir=project)

    single_res = installer.install("acme/dev-skills:shader-debug", adapters=[cursor])
    assert single_res.name == "shader-debug"
    assert single_res.synced_skills == ["shader-debug"]
    assert (project / ".cursor" / "skills" / "shader-debug" / "SKILL.md").is_file()
    assert not (project / ".cursor" / "skills" / "profiler").exists()

    repo_res = installer.install("gh:acme/dev-skills", adapters=[cursor])
    assert repo_res.name == "acme--dev-skills"
    assert set(repo_res.synced_skills) == {"shader-debug", "profiler"}
    assert (project / ".cursor" / "skills" / "profiler" / "SKILL.md").is_file()

    installer.uninstall("acme/dev-skills:shader-debug", adapters=[cursor])
    assert (project / ".cursor" / "skills" / "shader-debug" / "SKILL.md").is_file()

    installer.uninstall("acme--dev-skills", adapters=[cursor])
    assert not (project / ".cursor" / "skills" / "shader-debug").exists()
    assert not (project / ".cursor" / "skills" / "profiler").exists()


def test_list_installed_and_scoped_plugin_helpers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    global_base = tmp_path / "global-agentpm"
    project = tmp_path / "project-repo"
    project.mkdir()

    global_plugin = create_sample_plugin(tmp_path / "global-src", name="global-pack", env={})
    project_skill = tmp_path / "project-skill"
    project_skill.mkdir()
    (project_skill / "SKILL.md").write_text(
        "---\nname: repo-skill\ndescription: Repo helper.\n---\n",
        encoding="utf-8",
    )

    cursor_global = CursorAdapter(
        config_path=tmp_path / "global-cursor" / "mcp.json",
        skills_dir=tmp_path / "global-cursor" / "skills",
    )
    cursor_project = CursorAdapter(scope="project", project_dir=project, home_dir=tmp_path)

    PluginInstaller(base_dir=global_base, scope="global").install(
        str(global_plugin),
        adapters=[cursor_global],
    )
    PluginInstaller(scope="project", project_dir=project).install(
        str(project_skill),
        adapters=[cursor_project],
    )

    global_records = list_installed(scope="global", base_dir=global_base)
    assert len(global_records) == 1
    assert global_records[0].name == "global-pack"
    assert global_records[0].scope == "global"
    assert global_records[0].skill_names == ["demo-skill"]

    project_records = list_installed(scope="project", project_dir=project)
    assert len(project_records) == 1
    assert project_records[0].name == "repo-skill"
    assert project_records[0].scope == "project"
    assert project_records[0].skill_names == ["repo-skill"]

    all_records = list_installed(scope="all", base_dir=global_base, project_dir=project)
    assert {(r.name, r.scope) for r in all_records} == {
        ("global-pack", "global"),
        ("repo-skill", "project"),
    }

    monkeypatch.setattr(
        installer_module,
        "resolve_target_adapters_with_warnings",
        lambda targets, scope="global", project_dir=None: (
            [cursor_project],
            ["Skipping Claude Desktop (claude): does not support project scope"],
        ),
    )
    helper_res = install_plugin(
        str(global_plugin),
        target_clients=["cursor", "claude"],
        scope="project",
        project_dir=project,
    )
    assert helper_res.scope == "project"
    assert any("Claude Desktop" in w for w in helper_res.warnings)

    helper_uninstalled = uninstall_plugin(
        "global-pack",
        target_clients=["cursor"],
        scope="project",
        project_dir=project,
    )
    assert helper_uninstalled.removed_files is True


def test_install_rejects_unsafe_standalone_skill_and_slash_in_plugin_json(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")

    escaping_skill = tmp_path / "escaping-skill"
    escaping_skill.mkdir()
    (escaping_skill / "SKILL.md").write_text(
        "---\nname: escaping-skill\ndescription: Bad skill.\n---\n",
        encoding="utf-8",
    )
    (escaping_skill / "leak.txt").symlink_to(outside)

    bad_frontmatter_skill = tmp_path / "bad-fm-skill"
    bad_frontmatter_skill.mkdir()
    (bad_frontmatter_skill / "SKILL.md").write_text("not yaml frontmatter", encoding="utf-8")

    slash_manifest_plugin = create_sample_plugin(tmp_path / "slash-manifest", name="org/bad")

    installer = PluginInstaller(base_dir=tmp_path / "agentpm-home")

    with pytest.raises(InstallError, match="Skill validation failed"):
        installer.install(str(escaping_skill), adapters=[])

    with pytest.raises(InstallError, match="Skill validation failed"):
        installer.install(str(bad_frontmatter_skill), adapters=[])

    with pytest.raises(InstallError, match="Unsafe plugin name"):
        installer.install(str(slash_manifest_plugin), adapters=[])


def test_install_remote_registry_server_in_project_scope_and_github_shorthand_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "servers": [
            {
                "server": {
                    "name": "com.acme/cloud-mcp",
                    "description": "Cloud remote MCP",
                    "version": "2.0.0",
                    "remotes": [
                        {
                            "type": "streamable-http",
                            "url": "https://mcp.acme.example/v1",
                            "headers": [{"name": "Authorization", "isSecret": True}],
                        }
                    ],
                },
                "_meta": {
                    "io.modelcontextprotocol.registry/official": {
                        "status": "active",
                        "isLatest": True,
                    }
                },
            }
        ]
    }
    client = httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
    )
    registry = RegistryService(client=client, cache_dir=tmp_path / "cache")

    project = tmp_path / "proj"
    project.mkdir()
    vs_adapter = VsCodeAdapter(scope="project", project_dir=project, home_dir=tmp_path)
    installer = PluginInstaller(registry_service=registry, scope="project", project_dir=project)

    remote_res = installer.install("com.acme/cloud-mcp", adapters=[vs_adapter])
    assert remote_res.name == "com.acme--cloud-mcp"
    assert remote_res.synced_servers == ["cloud-mcp"]
    vs_remote_data = json.loads((project / ".vscode" / "mcp.json").read_text(encoding="utf-8"))
    assert (
        vs_remote_data["servers"]["cloud-mcp"]["headers"]["Authorization"]
        == "${env:Authorization}"
    )

    def fake_clone(clone_url: str, destination: Path) -> None:
        assert clone_url == "https://github.com/acme/plugin-repo.git"
        create_sample_plugin(destination, name="plugin-repo", env={"TOKEN": "${TOKEN}"})

    monkeypatch.setattr(installer_module, "_clone_repository", fake_clone)
    gh_res = installer.install("acme/plugin-repo", adapters=[vs_adapter])
    assert gh_res.name == "plugin-repo"
    assert gh_res.synced_skills == ["demo-skill"]
    vs_data = json.loads((project / ".vscode" / "mcp.json").read_text(encoding="utf-8"))
    assert vs_data["servers"]["demo-server"]["env"]["TOKEN"] == "${env:TOKEN}"

    uninstalled = installer.uninstall("plugin-repo", adapters=[vs_adapter])
    assert uninstalled.removed_skills == {"vscode": ["demo-skill"]}
    assert not (project / ".github" / "skills" / "demo-skill").exists()


def test_install_resolves_and_formats_env_and_embedded_header_placeholders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin_root = tmp_path / "header-env-plugin"
    plugin_root.mkdir()
    (plugin_root / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agentplugins.dev/schemas/plugin.v1.json",
                "name": "header-env-plugin",
                "version": "1.0.0",
            }
        ),
        encoding="utf-8",
    )
    (plugin_root / "mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "app-srv": {
                        "transport": "stdio",
                        "command": "npx",
                        "args": ["-y", "@acme/app"],
                        "env": {
                            "ORG_TOKEN": "${MY_ORG_TOKEN}",
                            "BLANK_KEY": "",
                            "STATIC_VAL": "keep",
                        },
                    },
                    "docs-srv": {
                        "transport": "streamable-http",
                        "url": "https://docs.acme.example/mcp",
                        "headers": {
                            "Authorization": "Bearer ${DOCS_KEY}",
                            "X-Bare": "${BARE_TOKEN}",
                            "X-Static": "v1",
                        },
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    project = tmp_path / "proj"
    project.mkdir()
    vs_adapter = VsCodeAdapter(scope="project", project_dir=project, home_dir=tmp_path)
    cursor_adapter = CursorAdapter(scope="project", project_dir=project, home_dir=tmp_path)
    project_installer = PluginInstaller(scope="project", project_dir=project)

    project_installer.install(str(plugin_root), adapters=[vs_adapter, cursor_adapter])
    vs_project_data = json.loads((project / ".vscode" / "mcp.json").read_text(encoding="utf-8"))
    cursor_project_data = json.loads((project / ".cursor" / "mcp.json").read_text(encoding="utf-8"))

    assert vs_project_data["servers"]["app-srv"]["env"] == {
        "ORG_TOKEN": "${env:MY_ORG_TOKEN}",
        "BLANK_KEY": "${env:BLANK_KEY}",
        "STATIC_VAL": "keep",
    }
    assert vs_project_data["servers"]["docs-srv"]["headers"] == {
        "Authorization": "Bearer ${env:DOCS_KEY}",
        "X-Bare": "${env:BARE_TOKEN}",
        "X-Static": "v1",
    }
    assert cursor_project_data["mcpServers"]["app-srv"]["env"] == {
        "ORG_TOKEN": "${MY_ORG_TOKEN}",
        "BLANK_KEY": "${BLANK_KEY}",
        "STATIC_VAL": "keep",
    }
    assert cursor_project_data["mcpServers"]["docs-srv"]["headers"] == {
        "Authorization": "Bearer ${DOCS_KEY}",
        "X-Bare": "${BARE_TOKEN}",
        "X-Static": "v1",
    }

    global_base = tmp_path / "global-agentpm"
    global_cursor_cfg = tmp_path / "global-cursor" / "mcp.json"
    global_cursor = CursorAdapter(config_path=global_cursor_cfg)
    global_installer = PluginInstaller(base_dir=global_base, scope="global")

    prompted: list[tuple[str, str]] = []

    def secret_prompt(server_name: str, env_key: str) -> str:
        prompted.append((server_name, env_key))
        return f"secret-{env_key}"

    global_installer.install(
        str(plugin_root),
        adapters=[global_cursor],
        secret_prompt=secret_prompt,
    )
    assert prompted == [
        ("app-srv", "MY_ORG_TOKEN"),
        ("app-srv", "BLANK_KEY"),
        ("docs-srv", "DOCS_KEY"),
        ("docs-srv", "BARE_TOKEN"),
    ]
    global_data = json.loads(global_cursor_cfg.read_text(encoding="utf-8"))
    assert global_data["mcpServers"]["app-srv"]["env"] == {
        "ORG_TOKEN": "secret-MY_ORG_TOKEN",
        "BLANK_KEY": "secret-BLANK_KEY",
        "STATIC_VAL": "keep",
    }
    assert global_data["mcpServers"]["docs-srv"]["headers"] == {
        "Authorization": "Bearer secret-DOCS_KEY",
        "X-Bare": "secret-BARE_TOKEN",
        "X-Static": "v1",
    }

    with pytest.raises(MissingEnvSecretError, match="DOCS_KEY"):
        resolve_mcp_env_secrets(
            McpConfig.model_validate(
                {
                    "mcpServers": {
                        "remote": {
                            "transport": "streamable-http",
                            "url": "https://example.com/mcp",
                            "headers": {"Authorization": "Bearer ${DOCS_KEY}"},
                        }
                    }
                }
            ),
            secret_prompt=None,
        )

    monkeypatch.setenv("DOCS_KEY", "env-docs-token")
    monkeypatch.setenv("Authorization", "Bearer env-auth-token")
    resolved_from_env = resolve_mcp_env_secrets(
        McpConfig.model_validate(
            {
                "mcpServers": {
                    "embedded": {
                        "transport": "streamable-http",
                        "url": "https://example.com/a",
                        "headers": {"Authorization": "Bearer ${DOCS_KEY}"},
                    },
                    "bare": {
                        "transport": "sse",
                        "url": "https://example.com/b",
                        "headers": {"Authorization": "${Authorization}"},
                    },
                }
            }
        ),
        secret_prompt=None,
    )
    assert resolved_from_env.mcp_servers["embedded"].headers == {
        "Authorization": "Bearer env-docs-token"
    }
    assert resolved_from_env.mcp_servers["bare"].headers == {
        "Authorization": "Bearer env-auth-token"
    }


def test_uninstall_standalone_plugin_preserves_skills_owned_by_active_bundle(
    tmp_path: Path,
) -> None:
    base_dir = tmp_path / "agentpm-home"
    cursor_cfg = tmp_path / "cursor" / "mcp.json"
    cursor_skills = tmp_path / "cursor" / "skills"
    cursor = CursorAdapter(config_path=cursor_cfg, skills_dir=cursor_skills)
    installer = PluginInstaller(base_dir=base_dir, scope="global")

    active_skill_src = tmp_path / "src-shared-skill"
    active_skill_src.mkdir()
    (active_skill_src / "SKILL.md").write_text(
        "---\nname: shared-skill\ndescription: Shared with active bundle.\n---\n",
        encoding="utf-8",
    )
    inactive_skill_src = tmp_path / "src-inactive-skill"
    inactive_skill_src.mkdir()
    (inactive_skill_src / "SKILL.md").write_text(
        "---\nname: inactive-only-skill\ndescription: Only in inactive bundle.\n---\n",
        encoding="utf-8",
    )

    installer.install(str(active_skill_src), adapters=[cursor])
    installer.install(str(inactive_skill_src), adapters=[cursor])
    assert (cursor_skills / "shared-skill" / "SKILL.md").is_file()
    assert (cursor_skills / "inactive-only-skill" / "SKILL.md").is_file()

    lock = BundleLock(
        active_bundle="active-pack",
        bundles={
            "active-pack": BundleLockEntry(
                name="active-pack",
                source="local",
                active=True,
                skill_names=["shared-skill"],
            ),
            "inactive-pack": BundleLockEntry(
                name="inactive-pack",
                source="local",
                active=False,
                skill_names=["inactive-only-skill"],
            ),
        },
    )
    (base_dir / "bundle-lock.json").write_text(lock.model_dump_json(), encoding="utf-8")

    shared_uninstall = installer.uninstall("shared-skill", adapters=[cursor])
    assert shared_uninstall.removed_files is True
    assert shared_uninstall.removed_skills == {}
    assert (cursor_skills / "shared-skill" / "SKILL.md").is_file()

    inactive_uninstall = installer.uninstall("inactive-only-skill", adapters=[cursor])
    assert inactive_uninstall.removed_skills == {"cursor": ["inactive-only-skill"]}
    assert not (cursor_skills / "inactive-only-skill").exists()
