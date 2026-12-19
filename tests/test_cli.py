import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agentpm import cli
from agentpm.adapters import CursorAdapter
from agentpm.cli import app
from agentpm.models import (
    BundleInstallResult,
    BundleLock,
    BundleLockEntry,
    BundleManifest,
    BundlePluginEntry,
    BundleSkillEntry,
    BundleSwitchResult,
    DiagnosticCheck,
    DoctorReport,
    InstalledPluginRecord,
    InstallResult,
    RegistryEntry,
    SearchResponse,
    UninstallResult,
)

runner = CliRunner()


def test_cli_help_lists_core_commands() -> None:
    result = runner.invoke(app, ["--help"])

    assert result.exit_code == 0
    assert "validate" in result.output
    assert "search" in result.output
    assert "install" in result.output
    assert "uninstall" in result.output
    assert "list" in result.output
    assert "bundle" in result.output
    assert "doctor" in result.output
    assert "rollback" in result.output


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

    def fake_search(
        query: str,
        limit: int = 20,
        bypass_cache: bool = False,
        item_type: str = "all",
    ) -> SearchResponse:
        assert query == "filesystem"
        assert limit == 20
        assert bypass_cache is False
        assert item_type == "all"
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
        lambda query, limit=20, bypass_cache=False, item_type="all": SearchResponse(query=query),
    )

    result = runner.invoke(app, ["search", "nonexistent-pkg"])

    assert result.exit_code == 0
    assert "No results found" in result.output


def test_cli_search_forwards_type_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_types: list[str] = []

    def fake_search(
        query: str,
        limit: int = 20,
        bypass_cache: bool = False,
        item_type: str = "all",
    ) -> SearchResponse:
        _ = (limit, bypass_cache)
        captured_types.append(item_type)
        if item_type == "skill":
            return SearchResponse(
                query=query,
                results=[
                    RegistryEntry(
                        name="acme/dev-skills:shader-debug",
                        item_type="Skill",
                        transport="n/a",
                        source="GitHub",
                        skill_path="skills/shader-debug/SKILL.md",
                    )
                ],
            )
        return SearchResponse(
            query=query,
            results=[
                RegistryEntry(
                    name="starter-mcp",
                    item_type="Bundle",
                    transport="n/a",
                    source="Curated Bundles",
                )
            ],
        )

    monkeypatch.setattr(cli, "search_registry", fake_search)

    skill_res = runner.invoke(app, ["search", "shader", "--type", "skill"])
    assert skill_res.exit_code == 0
    assert "acme/dev-skills:shader-debug" in skill_res.output
    assert "Skill" in skill_res.output

    bundle_res = runner.invoke(app, ["search", "starter", "--type", "bundle"])
    assert bundle_res.exit_code == 0
    assert "starter-mcp" in bundle_res.output
    assert "Bundle" in bundle_res.output

    assert captured_types == ["skill", "bundle"]

    invalid_res = runner.invoke(app, ["search", "shader", "--type", "invalid"])
    assert invalid_res.exit_code != 0


def test_cli_install_parses_to_clients_and_renders_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_targets: list[str] = []

    def fake_install(
        source: str,
        target_clients: list[str] | None = None,
        secret_prompt: object = None,
        scope: str = "global",
        write_secrets: bool | None = None,
    ) -> InstallResult:
        assert source == "/tmp/my-plugin"
        assert target_clients is not None
        assert scope == "global"
        assert write_secrets is None
        captured_targets.extend(target_clients)
        assert callable(secret_prompt)
        return InstallResult(
            name="my-plugin",
            install_path=tmp_path / "plugins" / "my-plugin",
            data_path=tmp_path / "data" / "my-plugin",
            synced_servers=["srv"],
            synced_clients=target_clients,
            backups={"cursor": tmp_path / "mcp.json.bak"},
        )

    monkeypatch.setattr(cli, "install_plugin", fake_install)

    result = runner.invoke(
        app,
        ["install", "/tmp/my-plugin", "--to", "cursor,claude,antigravity"],
    )

    assert result.exit_code == 0
    assert captured_targets == ["cursor", "claude", "antigravity"]
    assert "my-plugin" in result.output
    assert "cursor" in result.output


def test_cli_uninstall_renders_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_uninstall(
        name: str,
        target_clients: list[str] | None = None,
        scope: str = "global",
    ) -> UninstallResult:
        assert name == "my-plugin"
        assert target_clients is None
        assert scope == "global"
        return UninstallResult(
            name="my-plugin",
            removed_files=True,
            removed_servers={"cursor": ["srv"]},
            backups={},
        )

    monkeypatch.setattr(cli, "uninstall_plugin", fake_uninstall)

    result = runner.invoke(app, ["uninstall", "my-plugin"])

    assert result.exit_code == 0
    assert "my-plugin" in result.output


def test_cli_bundle_subcommands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    help_res = runner.invoke(app, ["bundle", "--help"])
    assert help_res.exit_code == 0
    for subcommand in ("export", "install", "use", "list"):
        assert subcommand in help_res.output

    output_file = tmp_path / "agentpm-bundle.json"

    def fake_export(
        clients: object,
        name: str,
        output_path: Path,
    ) -> BundleManifest:
        assert name == "team-pack"
        assert output_path == output_file
        return BundleManifest(name=name, required_env=["API_KEY"])

    monkeypatch.setattr(cli, "export_bundle", fake_export)
    monkeypatch.setattr(cli, "resolve_target_adapters", lambda _: [])

    export_res = runner.invoke(
        app,
        ["bundle", "export", "--name", "team-pack", "--output", str(output_file)],
    )
    assert export_res.exit_code == 0
    assert "team-pack" in export_res.output

    def fake_install_bundle(
        source: str,
        target_clients: list[str] | None = None,
        preview: object = None,
        confirm: object = None,
        secret_prompt: object = None,
    ) -> BundleInstallResult:
        assert source == "gh:acme/team-pack"
        assert target_clients == ["cursor", "claude", "antigravity"]
        assert callable(preview)
        assert callable(confirm)
        assert callable(secret_prompt)
        return BundleInstallResult(
            name="team-pack",
            synced_servers=["fs"],
            synced_clients=target_clients,
        )

    monkeypatch.setattr(cli, "install_bundle", fake_install_bundle)

    install_res = runner.invoke(
        app,
        [
            "bundle",
            "install",
            "gh:acme/team-pack",
            "--to",
            "cursor,claude,antigravity",
        ],
    )
    assert install_res.exit_code == 0
    assert "team-pack" in install_res.output

    monkeypatch.setattr(
        cli,
        "activate_bundle",
        lambda name: BundleSwitchResult(
            active_bundle=name,
            deactivated_bundles=["old-pack"],
            updated_clients=["cursor"],
        ),
    )
    use_res = runner.invoke(app, ["bundle", "use", "team-pack"])
    assert use_res.exit_code == 0
    assert "team-pack" in use_res.output

    monkeypatch.setattr(
        cli,
        "list_bundles",
        lambda: BundleLock(
            active_bundle="team-pack",
            bundles={
                "team-pack": BundleLockEntry(
                    name="team-pack",
                    source="gh:acme/team-pack",
                    active=True,
                    clients=["cursor"],
                    server_names=["fs"],
                )
            },
        ),
    )
    list_res = runner.invoke(app, ["bundle", "list"])
    assert list_res.exit_code == 0
    assert "team-pack" in list_res.output
    assert "active" in list_res.output


def test_cli_doctor_exits_zero_when_healthy_and_nonzero_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        cli,
        "run_doctor",
        lambda target_clients=None, handshake_timeout=5.0: DoctorReport(
            checks=[
                DiagnosticCheck(
                    category="MCP Server",
                    target="cursor / fs",
                    status="pass",
                    detail="stdio initialize handshake succeeded",
                )
            ]
        ),
    )

    ok_res = runner.invoke(app, ["doctor"])
    assert ok_res.exit_code == 0
    assert "PASS" in ok_res.output
    assert "cursor / fs" in ok_res.output

    monkeypatch.setattr(
        cli,
        "run_doctor",
        lambda target_clients=None, handshake_timeout=5.0: DoctorReport(
            checks=[
                DiagnosticCheck(
                    category="MCP Server",
                    target="cursor / broken-srv",
                    status="fail",
                    detail="Executable 'bad-bin' not found on PATH",
                )
            ]
        ),
    )

    fail_res = runner.invoke(app, ["doctor"])
    assert fail_res.exit_code == 1
    assert "FAIL" in fail_res.output
    assert "broken-srv" in fail_res.output


def test_cli_bare_invocation_launches_tui(monkeypatch: pytest.MonkeyPatch) -> None:
    launched = False

    def fake_launch() -> None:
        nonlocal launched
        launched = True

    monkeypatch.setattr(cli, "launch_tui", fake_launch)

    result = runner.invoke(app, [])

    assert result.exit_code == 0
    assert launched is True


def test_cli_rollback_restores_client_backups(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = tmp_path / "mcp.json"
    cfg.write_text(json.dumps({"mcpServers": {"new": {"command": "uvx"}}}), encoding="utf-8")
    cfg.with_name("mcp.json.bak").write_text(
        json.dumps({"mcpServers": {"old": {"command": "node"}}}),
        encoding="utf-8",
    )
    adapter = CursorAdapter(config_path=cfg)
    monkeypatch.setattr(
        cli,
        "resolve_target_adapters_with_warnings",
        lambda *args, **kwargs: ([adapter], []),
    )

    res = runner.invoke(app, ["rollback", "--clients", "cursor", "--yes"])
    assert res.exit_code == 0
    assert "cursor" in res.output
    assert list(json.loads(cfg.read_text(encoding="utf-8"))["mcpServers"].keys()) == ["old"]


def test_cli_rollback_declines_confirmation_without_yes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = tmp_path / "mcp.json"
    cfg.write_text(json.dumps({"mcpServers": {"new": {"command": "uvx"}}}), encoding="utf-8")
    backup = cfg.with_name("mcp.json.bak")
    backup.write_text(
        json.dumps({"mcpServers": {"old": {"command": "node"}}}),
        encoding="utf-8",
    )
    adapter = CursorAdapter(config_path=cfg)
    monkeypatch.setattr(
        cli,
        "resolve_target_adapters_with_warnings",
        lambda *args, **kwargs: ([adapter], []),
    )

    res = runner.invoke(app, ["rollback", "--clients", "cursor"], input="n\n")
    assert res.exit_code == 0
    assert "cancelled" in res.output.lower()
    assert list(json.loads(cfg.read_text(encoding="utf-8"))["mcpServers"].keys()) == ["new"]
    assert backup.exists()


def test_cli_rollback_exits_nonzero_when_no_backups_found(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = tmp_path / "mcp.json"
    cfg.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    adapter = CursorAdapter(config_path=cfg)
    monkeypatch.setattr(
        cli,
        "resolve_target_adapters_with_warnings",
        lambda *args, **kwargs: ([adapter], []),
    )

    res = runner.invoke(app, ["rollback", "--clients", "cursor", "--yes"])
    assert res.exit_code == 1


def test_cli_rollback_restores_skills_prints_warnings_and_passes_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = tmp_path / "mcp.json"
    skills_dir = tmp_path / "skills"
    current_skill = skills_dir / "my-skill"
    current_skill.mkdir(parents=True)
    (current_skill / "SKILL.md").write_text(
        "---\nname: my-skill\ndescription: new\n---\n",
        encoding="utf-8",
    )
    backup_skill = skills_dir / "my-skill.bak"
    backup_skill.mkdir(parents=True)
    (backup_skill / "SKILL.md").write_text(
        "---\nname: my-skill\ndescription: old\n---\n",
        encoding="utf-8",
    )

    adapter = CursorAdapter(config_path=cfg, skills_dir=skills_dir)
    captured: dict[str, object] = {}

    def fake_resolve(
        target_clients: list[str] | None,
        scope: str = "global",
    ) -> tuple[list[CursorAdapter], list[str]]:
        captured["target_clients"] = target_clients
        captured["scope"] = scope
        return (
            [adapter],
            ["Skipping Claude Desktop (claude): does not support project scope"],
        )

    monkeypatch.setattr(cli, "resolve_target_adapters_with_warnings", fake_resolve)

    res = runner.invoke(
        app,
        ["rollback", "--clients", "cursor,claude", "--scope", "project", "--yes"],
    )
    assert res.exit_code == 0
    assert captured["target_clients"] == ["cursor", "claude"]
    assert captured["scope"] == "project"
    assert "Skipping Claude Desktop" in res.output
    assert "my-skill" in res.output
    assert "description: old" in (current_skill / "SKILL.md").read_text(encoding="utf-8")
    assert not backup_skill.exists()


def test_cli_rollback_partial_backups_warns_and_exits_zero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_cursor = tmp_path / "cursor.json"
    cfg_cursor.write_text(json.dumps({"mcpServers": {"new": {"command": "uvx"}}}), encoding="utf-8")
    cfg_cursor.with_name("cursor.json.bak").write_text(
        json.dumps({"mcpServers": {"old": {"command": "node"}}}),
        encoding="utf-8",
    )
    cfg_missing = tmp_path / "missing.json"
    cfg_missing.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")

    cursor_adapter = CursorAdapter(config_path=cfg_cursor)
    missing_adapter = CursorAdapter(config_path=cfg_missing)
    monkeypatch.setattr(
        cli,
        "resolve_target_adapters_with_warnings",
        lambda *args, **kwargs: ([cursor_adapter, missing_adapter], []),
    )

    res = runner.invoke(app, ["rollback", "--yes"])
    assert res.exit_code == 0
    assert "cursor" in res.output
    assert "No config or skill backups found" in res.output
    assert list(json.loads(cfg_cursor.read_text(encoding="utf-8"))["mcpServers"].keys()) == ["old"]


def test_cli_rollback_exits_nonzero_on_invalid_client_or_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_resolve(*args: object, **kwargs: object) -> tuple[list[CursorAdapter], list[str]]:
        raise ValueError("Claude Desktop does not support project scope")

    monkeypatch.setattr(cli, "resolve_target_adapters_with_warnings", fake_resolve)

    res = runner.invoke(app, ["rollback", "--clients", "claude", "--scope", "project", "--yes"])
    assert res.exit_code == 1
    assert "Rollback failed" in res.output


def test_cli_list_shows_installed_plugins_and_bundles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        cli,
        "list_installed",
        lambda scope="all": [
            InstalledPluginRecord(
                name="demo-plugin",
                source="local",
                install_path=tmp_path / "demo",
                data_path=tmp_path / "data",
                server_names=["demo-srv"],
                skill_names=["demo-skill"],
                clients=["cursor"],
                scope="project",
            )
        ],
    )
    res = runner.invoke(app, ["list", "--scope", "project"])
    assert res.exit_code == 0
    assert "demo-plugin" in res.output
    assert "demo-srv" in res.output
    assert "demo-skill" in res.output
    assert "project" in res.output
    assert "cursor" in res.output


def test_cli_list_handles_empty_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "list_installed", lambda scope="all": [])

    res = runner.invoke(app, ["list"])
    assert res.exit_code == 0
    assert "No plugins installed" in res.output


def test_cli_install_scope_project_write_secrets_and_verify(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, object]] = []

    def fake_install(
        source: str,
        target_clients: list[str] | None = None,
        secret_prompt: object = None,
        scope: str = "global",
        write_secrets: bool | None = None,
    ) -> InstallResult:
        captured.append(
            {
                "source": source,
                "target_clients": target_clients,
                "scope": scope,
                "write_secrets": write_secrets,
            }
        )
        return InstallResult(
            name="demo-plugin",
            install_path=tmp_path / ".agentpm" / "plugins" / "demo-plugin",
            data_path=tmp_path / ".agentpm" / "data" / "demo-plugin",
            scope="project",
            synced_servers=["demo-srv"],
            synced_skills=["demo-skill"],
            synced_clients=["cursor"],
            warnings=["Add '.agentpm/' to .gitignore"],
        )

    monkeypatch.setattr(cli, "install_plugin", fake_install)

    res_default_project = runner.invoke(
        app,
        ["install", "/tmp/demo-plugin", "--scope", "project"],
    )
    assert res_default_project.exit_code == 0
    assert captured[-1]["scope"] == "project"
    assert captured[-1]["write_secrets"] is False
    assert "demo-skill" in res_default_project.output
    assert "Add '.agentpm/' to .gitignore" in res_default_project.output

    doctor_calls: list[list[str] | None] = []

    def fake_doctor_ok(target_clients: list[str] | None = None) -> DoctorReport:
        doctor_calls.append(target_clients)
        return DoctorReport(
            checks=[
                DiagnosticCheck(
                    category="MCP Server",
                    target="cursor / demo-srv",
                    status="pass",
                    detail="stdio initialize handshake succeeded",
                )
            ]
        )

    monkeypatch.setattr(cli, "run_doctor", fake_doctor_ok)

    res_verify_ok = runner.invoke(
        app,
        ["install", "/tmp/demo-plugin", "--scope", "project", "--write-secrets", "--verify"],
    )
    assert res_verify_ok.exit_code == 0
    assert captured[-1]["write_secrets"] is True
    assert doctor_calls == [["cursor"]]
    assert "PASS" in res_verify_ok.output

    monkeypatch.setattr(
        cli,
        "run_doctor",
        lambda target_clients=None: DoctorReport(
            checks=[
                DiagnosticCheck(
                    category="MCP Server",
                    target="cursor / demo-srv",
                    status="fail",
                    detail="Executable not found",
                )
            ]
        ),
    )

    res_verify_fail = runner.invoke(
        app,
        ["install", "/tmp/demo-plugin", "--scope", "project", "--verify"],
    )
    assert res_verify_fail.exit_code == 1
    assert "FAIL" in res_verify_fail.output


def test_cli_uninstall_passes_scope_project(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_uninstall(
        name: str,
        target_clients: list[str] | None = None,
        scope: str = "global",
    ) -> UninstallResult:
        captured["name"] = name
        captured["target_clients"] = target_clients
        captured["scope"] = scope
        return UninstallResult(
            name=name,
            removed_files=True,
            removed_servers={"cursor": ["demo-srv"]},
            removed_skills={"cursor": ["demo-skill"]},
        )

    monkeypatch.setattr(cli, "uninstall_plugin", fake_uninstall)

    res = runner.invoke(
        app,
        ["uninstall", "demo-plugin", "--from", "cursor", "--scope", "project"],
    )
    assert res.exit_code == 0
    assert captured == {
        "name": "demo-plugin",
        "target_clients": ["cursor"],
        "scope": "project",
    }
    assert "demo-skill" in res.output


def test_cli_install_curated_bundle_short_name_routes_through_preview_and_confirm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))

    doctor_calls: list[list[str] | None] = []

    def fake_doctor(target_clients: list[str] | None = None) -> DoctorReport:
        doctor_calls.append(target_clients)
        return DoctorReport(
            checks=[
                DiagnosticCheck(
                    category="MCP Server",
                    target="cursor / filesystem",
                    status="pass",
                    detail="ok",
                )
            ]
        )

    monkeypatch.setattr(cli, "run_doctor", fake_doctor)

    cursor_cfg = tmp_path / ".cursor" / "mcp.json"
    cursor_cfg.parent.mkdir(parents=True)
    cursor_cfg.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")

    monkeypatch.setattr(
        "agentpm.services.bundles.resolve_target_adapters",
        lambda target_clients=None: [CursorAdapter(config_path=cursor_cfg)],
    )

    cancelled_res = runner.invoke(
        app,
        ["install", "starter-mcp", "--to", "cursor", "--verify"],
        input="n\n",
    )
    assert cancelled_res.exit_code == 0
    assert "Bundle Preview: starter-mcp" in cancelled_res.output
    assert "filesystem" in cancelled_res.output
    assert "Cancelled installation of bundle 'starter-mcp'" in cancelled_res.output
    assert doctor_calls == []
    assert json.loads(cursor_cfg.read_text(encoding="utf-8")) == {"mcpServers": {}}

    confirmed_res = runner.invoke(
        app,
        ["install", "starter-mcp", "--to", "cursor", "--verify"],
        input="y\n",
    )
    assert confirmed_res.exit_code == 0
    assert "Bundle Preview: starter-mcp" in confirmed_res.output
    assert "Installed Bundle: starter-mcp" in confirmed_res.output
    assert "filesystem" in confirmed_res.output
    assert "cursor" in confirmed_res.output
    assert doctor_calls == [["cursor"]]
    assert "PASS" in confirmed_res.output
    installed_data = json.loads(cursor_cfg.read_text(encoding="utf-8"))
    assert "filesystem" in installed_data["mcpServers"]
    assert "memory" in installed_data["mcpServers"]


def test_cli_bundle_commands_support_scope_write_secrets_verify_and_notes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_install: list[dict[str, object]] = []

    def fake_install_bundle(
        source: str,
        target_clients: list[str] | None = None,
        preview: object = None,
        confirm: object = None,
        secret_prompt: object = None,
        scope: str = "global",
        write_secrets: bool | None = None,
    ) -> BundleInstallResult:
        _ = (preview, confirm, secret_prompt)
        captured_install.append(
            {
                "source": source,
                "target_clients": target_clients,
                "scope": scope,
                "write_secrets": write_secrets,
            }
        )
        return BundleInstallResult(
            name="unity-stack",
            scope="project",
            synced_servers=["unity-bridge"],
            synced_skills=["shader-debug"],
            synced_clients=["cursor"],
            post_install_notes=["Enable Unity MCP Bridge in Preferences."],
            warnings=["Add '.agentpm/' to .gitignore"],
        )

    monkeypatch.setattr(cli, "install_bundle", fake_install_bundle)
    doctor_calls: list[list[str] | None] = []

    def fake_doctor(target_clients: list[str] | None = None) -> DoctorReport:
        doctor_calls.append(target_clients)
        return DoctorReport(
            checks=[
                DiagnosticCheck(
                    category="MCP Server",
                    target="cursor / unity-bridge",
                    status="pass",
                    detail="ok",
                )
            ]
        )

    monkeypatch.setattr(cli, "run_doctor", fake_doctor)

    bundle_res = runner.invoke(
        app,
        [
            "bundle",
            "install",
            "unity-stack.json",
            "--to",
            "cursor",
            "--scope",
            "project",
            "--verify",
        ],
    )
    assert bundle_res.exit_code == 0
    assert captured_install[-1] == {
        "source": "unity-stack.json",
        "target_clients": ["cursor"],
        "scope": "project",
        "write_secrets": False,
    }
    assert "shader-debug" in bundle_res.output
    assert "Enable Unity MCP Bridge in Preferences." in bundle_res.output
    assert "Add '.agentpm/' to .gitignore" in bundle_res.output
    assert doctor_calls == [["cursor"]]

    curated_res = runner.invoke(
        app,
        ["install", "starter-mcp", "--to", "cursor", "--scope", "project", "--write-secrets"],
    )
    assert curated_res.exit_code == 0
    assert captured_install[-1] == {
        "source": "starter-mcp",
        "target_clients": ["cursor"],
        "scope": "project",
        "write_secrets": True,
    }

    export_calls: list[dict[str, object]] = []
    output_file = tmp_path / "project-bundle.json"

    def fake_resolve_with_warnings(
        target_clients: list[str] | None,
        scope: str = "global",
    ) -> tuple[list[CursorAdapter], list[str]]:
        assert scope == "project"
        return [], ["Skipping Claude Desktop (claude): does not support project scope"]

    def fake_export(
        clients: object,
        name: str,
        output_path: Path,
        scope: str = "global",
    ) -> BundleManifest:
        _ = clients
        export_calls.append({"name": name, "output_path": output_path, "scope": scope})
        return BundleManifest(name=name)

    monkeypatch.setattr(cli, "resolve_target_adapters_with_warnings", fake_resolve_with_warnings)
    monkeypatch.setattr(cli, "export_bundle", fake_export)
    export_res = runner.invoke(
        app,
        [
            "bundle",
            "export",
            "--name",
            "proj-pack",
            "--output",
            str(output_file),
            "--scope",
            "project",
        ],
    )
    assert export_res.exit_code == 0
    assert "Skipping Claude Desktop" in export_res.output
    assert export_calls == [{"name": "proj-pack", "output_path": output_file, "scope": "project"}]

    use_calls: list[tuple[str, str]] = []

    def fake_activate(name: str, scope: str = "global") -> BundleSwitchResult:
        use_calls.append((name, scope))
        return BundleSwitchResult(
            active_bundle=name,
            deactivated_bundles=[],
            updated_clients=["cursor"],
        )

    monkeypatch.setattr(cli, "activate_bundle", fake_activate)
    use_res = runner.invoke(app, ["bundle", "use", "unity-stack", "--scope", "project"])
    assert use_res.exit_code == 0
    assert use_calls == [("unity-stack", "project")]

    list_calls: list[str] = []

    def fake_list_bundles(scope: str = "global") -> BundleLock:
        list_calls.append(scope)
        return BundleLock(
            active_bundle="unity-stack",
            bundles={
                "unity-stack": BundleLockEntry(
                    name="unity-stack",
                    source="unity.json",
                    active=True,
                    scope="project",
                    clients=["cursor"],
                    server_names=["unity-bridge"],
                    skill_names=["shader-debug"],
                )
            },
        )

    monkeypatch.setattr(cli, "list_bundles", fake_list_bundles)
    list_res = runner.invoke(app, ["bundle", "list", "--scope", "project"])
    assert list_res.exit_code == 0
    assert list_calls == ["project"]
    assert "unity-stack" in list_res.output
    assert "project" in list_res.output


def test_cli_doctor_passes_scope_option(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, object]] = []

    def fake_doctor(
        target_clients: list[str] | None = None,
        scope: str = "all",
        handshake_timeout: float = 5.0,
    ) -> DoctorReport:
        captured.append(
            {
                "target_clients": target_clients,
                "scope": scope,
                "handshake_timeout": handshake_timeout,
            }
        )
        return DoctorReport(
            checks=[
                DiagnosticCheck(
                    category="MCP Server",
                    target="cursor / proj-srv",
                    status="pass",
                    detail="ok",
                )
            ]
        )

    monkeypatch.setattr(cli, "run_doctor", fake_doctor)

    res = runner.invoke(
        app,
        ["doctor", "--scope", "project", "--clients", "cursor", "--timeout", "2.5"],
    )
    assert res.exit_code == 0
    assert captured == [
        {
            "target_clients": ["cursor"],
            "scope": "project",
            "handshake_timeout": 2.5,
        }
    ]

    invalid_res = runner.invoke(app, ["doctor", "--scope", "invalid"])
    assert invalid_res.exit_code != 0


def test_cli_bundle_preview_and_export_combine_plugin_skills_and_skill_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle_file = tmp_path / "combined-bundle.json"
    bundle = BundleManifest(
        name="combined-bundle",
        version="1.0.0",
        plugins=[
            BundlePluginEntry(
                name="core-plugin",
                source="acme/core-plugin",
                skills=["plugin-only-skill", "shared-skill"],
            )
        ],
        skills=["plugin-only-skill", "shared-skill"],
        skill_sources=[
            BundleSkillEntry(name="shared-skill", source="./skills/shared"),
            BundleSkillEntry(name="standalone-skill", source="./skills/standalone"),
        ],
    )
    bundle_file.write_text(bundle.model_dump_json(by_alias=True), encoding="utf-8")

    preview_res = runner.invoke(
        app,
        ["bundle", "install", str(bundle_file), "--to", "cursor"],
        input="n\n",
    )
    assert preview_res.exit_code == 0
    assert "plugin-only-skill" in preview_res.output
    assert "shared-skill" in preview_res.output
    assert "standalone-skill" in preview_res.output

    exported_manifest = BundleManifest(
        name="exported-combined",
        plugins=[
            BundlePluginEntry(
                name="core-plugin",
                source="acme/core-plugin",
                skills=["plugin-only-skill"],
            )
        ],
        skills=["plugin-only-skill", "standalone-skill"],
        skill_sources=[
            BundleSkillEntry(name="standalone-skill", source="./skills/standalone"),
        ],
    )
    monkeypatch.setattr(cli, "resolve_target_adapters", lambda target_clients=None: [])
    monkeypatch.setattr(
        cli,
        "export_bundle",
        lambda adapters, name, output_path, scope="global": exported_manifest,
    )

    export_res = runner.invoke(
        app,
        ["bundle", "export", "--name", "exported-combined", "--output", str(tmp_path / "out.json")],
    )
    assert export_res.exit_code == 0
    assert "│ Skills" in export_res.output
    assert "│ 2" in export_res.output
