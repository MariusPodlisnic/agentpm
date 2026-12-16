import json
from pathlib import Path

import pytest

from agentpm.adapters import AntigravityAdapter, ClaudeAdapter, CursorAdapter
from agentpm.models import (
    McpConfig,
    McpRegistryEnvVar,
    McpRegistryPackage,
    McpRegistryRemote,
    McpRegistryServerDetail,
)
from agentpm.services.installer import (
    InstallError,
    MissingEnvSecretError,
    PluginInstaller,
    PluginNotInstalledError,
    expand_mcp_variables,
    synthesize_mcp_config,
)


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
