import json
from pathlib import Path

import httpx
import pytest

from agentpm.adapters import ClaudeAdapter, CursorAdapter
from agentpm.models import BundleManifest
from agentpm.services.bundles import (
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
