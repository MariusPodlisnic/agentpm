import asyncio
import json
import threading
from pathlib import Path

import httpx
from textual.widgets import Checkbox, DataTable, Input, ListView, Static, TabbedContent

from agentpm.models import (
    BundleInstallResult,
    BundleLock,
    BundleLockEntry,
    BundleManifest,
    BundleMcpServer,
    BundlePluginEntry,
    BundleSkillEntry,
    BundleSwitchResult,
    CuratedBundle,
    DiagnosticCheck,
    DoctorReport,
    InstalledPluginRecord,
    InstallResult,
    InstallScope,
    RegistryEntry,
    SearchItemFilter,
    SearchResponse,
    UninstallResult,
)
from agentpm.services.bundles import load_curated_bundles
from agentpm.ui.app import AgentPmApp, DoctorModal, InstallModal, _format_bundle_preview


def test_tui_renders_search_results_and_preview_pane() -> None:
    entry = RegistryEntry(
        name="io.example/filesystem",
        item_type="MCP",
        transport="stdio",
        source="MCP Registry",
        description="Local filesystem server.",
        url="https://github.com/example/filesystem",
        tools=["read_file", "write_file"],
        required_env=["ALLOWED_DIR"],
        readme="# Filesystem MCP\nProvides safe file access.",
    )

    def fake_search(query: str, limit: int = 20, bypass_cache: bool = False) -> SearchResponse:
        _ = (limit, bypass_cache)
        if "file" in query.lower() or not query:
            return SearchResponse(query=query, results=[entry])
        return SearchResponse(query=query, results=[])

    async def run() -> None:
        app = AgentPmApp(
            search_fn=fake_search,
            preview_fn=lambda item: item.readme or item.description,
            load_bundles_fn=lambda: ([], []),
            detected_clients_fn=lambda: ["cursor"],
        )
        async with app.run_test() as pilot:
            search_input = app.query_one("#search-input", Input)
            search_input.value = "filesystem"
            await pilot.press("enter")
            await pilot.pause()

            results_list = app.query_one("#results-list", ListView)
            assert len(results_list.children) == 1

            preview_text = str(app.query_one("#preview-content", Static).render())
            assert "io.example/filesystem" in preview_text
            assert "stdio" in preview_text
            assert "ALLOWED_DIR" in preview_text
            assert "read_file" in preview_text
            assert "Filesystem MCP" in preview_text

    asyncio.run(run())


def test_tui_handles_offline_and_rate_limit_without_crashing() -> None:
    def offline_search(query: str, limit: int = 20, bypass_cache: bool = False) -> SearchResponse:
        _ = (limit, bypass_cache)
        return SearchResponse(
            query=query,
            results=[],
            warnings=["GitHub search query failed: HTTP 403 rate limit exceeded"],
        )

    async def run() -> None:
        app = AgentPmApp(
            search_fn=offline_search,
            preview_fn=lambda item: item.description,
            load_bundles_fn=lambda: ([], ["Offline: unable to fetch curated bundles"]),
            detected_clients_fn=lambda: [],
        )
        async with app.run_test() as pilot:
            search_input = app.query_one("#search-input", Input)
            search_input.value = "postgres"
            await pilot.press("enter")
            await pilot.pause()

            status_text = str(app.query_one("#status-bar", Static).render())
            assert "rate limit" in status_text.lower() or "warning" in status_text.lower()

    asyncio.run(run())


def test_tui_install_doctor_and_refresh_keybindings(tmp_path: Path) -> None:
    search_calls: list[tuple[str, bool]] = []
    install_calls: list[tuple[str, list[str]]] = []

    entry = RegistryEntry(
        name="acme/demo-plugin",
        item_type="Plugin",
        transport="stdio",
        source="GitHub",
        description="Demo plugin.",
        url="https://github.com/acme/demo-plugin",
    )

    def fake_search(query: str, limit: int = 20, bypass_cache: bool = False) -> SearchResponse:
        _ = limit
        search_calls.append((query, bypass_cache))
        return SearchResponse(query=query, results=[entry])

    def fake_install(
        source: str,
        target_clients: list[str] | None = None,
        secret_prompt: object = None,
    ) -> InstallResult:
        _ = secret_prompt
        clients = target_clients or []
        install_calls.append((source, clients))
        return InstallResult(
            name="demo-plugin",
            install_path=tmp_path / "plugins" / "demo-plugin",
            data_path=tmp_path / "data" / "demo-plugin",
            synced_servers=["demo"],
            synced_clients=clients,
        )

    def fake_doctor() -> DoctorReport:
        return DoctorReport(
            checks=[
                DiagnosticCheck(
                    category="MCP Server",
                    target="cursor / demo",
                    status="pass",
                    detail="stdio initialize handshake succeeded",
                )
            ]
        )

    async def run() -> None:
        app = AgentPmApp(
            search_fn=fake_search,
            preview_fn=lambda item: item.description,
            doctor_fn=fake_doctor,
            load_bundles_fn=lambda: ([], []),
            install_fn=fake_install,
            detected_clients_fn=lambda: ["cursor", "antigravity"],
        )
        async with app.run_test() as pilot:
            await pilot.pause()
            app.query_one("#results-list", ListView).focus()
            await pilot.pause()

            await pilot.press("r")
            await pilot.pause()
            assert any(bypass for _, bypass in search_calls)

            await pilot.press("d")
            await pilot.pause()
            assert isinstance(app.screen, DoctorModal)
            table = app.screen.query_one("#doctor-table", DataTable)
            assert table.row_count == 1
            await pilot.press("escape")
            await pilot.pause()

            await pilot.press("i")
            await pilot.pause()
            assert isinstance(app.screen, InstallModal)
            assert app.screen.query_one("#client-cursor", Checkbox).value is True
            assert app.screen.query_one("#client-claude", Checkbox).value is False
            assert app.screen.query_one("#client-antigravity", Checkbox).value is True

            await pilot.click("#confirm-install")
            await pilot.pause()
            assert install_calls == [
                ("https://github.com/acme/demo-plugin", ["cursor", "antigravity"])
            ]

    asyncio.run(run())


def test_tui_bundles_tab_displays_curated_bundles_and_installs_with_i() -> None:
    installed_bundles: list[tuple[str, list[str]]] = []
    curated = CuratedBundle(
        source="bundles/starter-mcp.json",
        manifest=BundleManifest(
            name="starter-mcp",
            version="1.0.0",
            description="Curated starter bundle.",
            mcp_servers={
                "filesystem": BundleMcpServer(
                    name="filesystem",
                    transport="stdio",
                    command="npx",
                    args=["-y", "@modelcontextprotocol/server-filesystem"],
                    required_env=["WORKSPACE_TOKEN"],
                )
            },
            required_env=["WORKSPACE_TOKEN"],
        ),
    )

    def fake_install_bundle(
        source: str,
        target_clients: list[str] | None = None,
        secret_prompt: object = None,
    ) -> BundleInstallResult:
        _ = secret_prompt
        clients = target_clients or []
        installed_bundles.append((source, clients))
        return BundleInstallResult(
            name="starter-mcp",
            synced_servers=["filesystem"],
            synced_clients=clients,
        )

    def empty_search(query: str, limit: int = 20, bypass_cache: bool = False) -> SearchResponse:
        _ = (limit, bypass_cache)
        return SearchResponse(query=query)

    async def run() -> None:
        app = AgentPmApp(
            search_fn=empty_search,
            load_bundles_fn=lambda: ([curated], []),
            install_bundle_fn=fake_install_bundle,
            detected_clients_fn=lambda: ["cursor"],
        )
        async with app.run_test() as pilot:
            await pilot.pause()
            tabs = app.query_one("#main-tabs", TabbedContent)
            tabs.active = "bundles-tab"
            await pilot.pause()

            bundles_list = app.query_one("#bundles-list", ListView)
            assert len(bundles_list.children) == 1
            bundles_list.focus()
            await pilot.pause()

            preview = str(app.query_one("#bundle-preview-content", Static).render())
            assert "starter-mcp" in preview
            assert "WORKSPACE_TOKEN" in preview

            await pilot.press("i")
            await pilot.pause()
            assert isinstance(app.screen, InstallModal)
            secret_input = app.screen.query_one("#env-WORKSPACE_TOKEN", Input)
            secret_input.value = "test-secret"
            await pilot.click("#confirm-install")
            await pilot.pause()

            assert installed_bundles == [("bundles/starter-mcp.json", ["cursor"])]

    asyncio.run(run())


def test_load_curated_bundles_local_and_github_fallback(tmp_path: Path) -> None:
    bundles_dir = tmp_path / "bundles"
    bundles_dir.mkdir()
    sample = {
        "name": "local-starter",
        "version": "1.0.0",
        "description": "Local curated bundle.",
        "mcp_servers": {},
        "required_env": [],
    }
    (bundles_dir / "local-starter.json").write_text(json.dumps(sample), encoding="utf-8")

    local_bundles, local_warnings = load_curated_bundles(local_bundles_dir=bundles_dir)
    assert len(local_bundles) == 1
    assert local_bundles[0].manifest.name == "local-starter"
    assert local_warnings == []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/contents/bundles"):
            return httpx.Response(
                200,
                json=[
                    {
                        "name": "starter.json",
                        "download_url": "https://raw.githubusercontent.com/acme/repo/main/bundles/starter.json",
                    }
                ],
            )
        if url.endswith("/bundles/starter.json"):
            return httpx.Response(200, json=sample)
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    remote_bundles, remote_warnings = load_curated_bundles(
        repo="acme/repo",
        local_bundles_dir=tmp_path / "nonexistent",
        client=client,
    )
    assert len(remote_bundles) == 1
    assert remote_bundles[0].manifest.name == "local-starter"
    assert remote_warnings == []


def test_tui_type_filter_and_install_modal_project_scope_disables_claude_desktop() -> None:
    entries = [
        RegistryEntry(name="mcp-a", item_type="MCP", transport="stdio", source="MCP Registry"),
        RegistryEntry(name="skill-b", item_type="Skill", transport="n/a", source="GitHub"),
    ]

    def fake_search(q: str, limit: int = 20, bypass_cache: bool = False) -> SearchResponse:
        _ = (limit, bypass_cache)
        return SearchResponse(query=q, results=entries)

    async def run() -> None:
        app = AgentPmApp(
            search_fn=fake_search,
            load_bundles_fn=lambda: ([], []),
            detected_clients_fn=lambda: ["cursor", "claude", "claude-code", "vscode"],
        )
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await pilot.click("#filter-skill")
            await pilot.pause()
            results = app.query_one("#results-list", ListView)
            assert len(results.children) == 1

            results.focus()
            await pilot.press("i")
            await pilot.pause()
            assert isinstance(app.screen, InstallModal)
            await pilot.click("#scope-project")
            await pilot.pause()
            claude_cb = app.screen.query_one("#client-claude", Checkbox)
            assert claude_cb.disabled is True
            assert claude_cb.value is False

    asyncio.run(run())


def test_tui_installed_tab_lists_and_uninstalls_item(tmp_path: Path) -> None:
    uninstalled: list[tuple[str, str]] = []

    def fake_search(q: str, limit: int = 20, bypass_cache: bool = False) -> SearchResponse:
        _ = (limit, bypass_cache)
        return SearchResponse(query=q)

    def fake_uninstall(name: str, scope: InstallScope = "global") -> UninstallResult:
        uninstalled.append((name, scope))
        return UninstallResult(name=name, removed_files=True)

    async def run() -> None:
        app = AgentPmApp(
            search_fn=fake_search,
            load_bundles_fn=lambda: ([], []),
            list_installed_fn=lambda: [
                InstalledPluginRecord(
                    name="demo-plugin",
                    source="local",
                    install_path=tmp_path / "demo",
                    data_path=tmp_path / "data",
                    clients=["cursor"],
                    scope="project",
                )
            ],
            list_bundles_fn=lambda: BundleLock(),
            uninstall_fn=fake_uninstall,
        )
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.query_one("#main-tabs", TabbedContent).active = "installed-tab"
            await pilot.pause()
            installed_list = app.query_one("#installed-list", ListView)
            assert len(installed_list.children) == 1
            installed_list.focus()
            await pilot.press("u")
            await pilot.pause()
            assert uninstalled == [("demo-plugin", "project")]

    asyncio.run(run())


def test_tui_all_type_filters_debounced_search_and_non_blocking_workers() -> None:
    search_calls: list[tuple[str, SearchItemFilter]] = []
    release_search = threading.Event()
    search_started = threading.Event()

    all_entries = [
        RegistryEntry(name="mcp-srv", item_type="MCP", transport="stdio", source="MCP Registry"),
        RegistryEntry(
            name="org/repo:unity-skill",
            item_type="Skill",
            transport="n/a",
            source="GitHub",
            skill_path="skills/unity/SKILL.md",
        ),
        RegistryEntry(
            name="org/plug",
            item_type="Plugin",
            transport="stdio",
            source="GitHub",
            url="https://github.com/org/plug",
        ),
        RegistryEntry(
            name="starter-mcp",
            item_type="Bundle",
            transport="n/a",
            source="Curated Bundles",
        ),
    ]

    def gated_search(
        query: str,
        limit: int = 20,
        bypass_cache: bool = False,
        item_type: SearchItemFilter = "all",
    ) -> SearchResponse:
        _ = (limit, bypass_cache)
        search_calls.append((query, item_type))
        if query == "async-test":
            search_started.set()
            release_search.wait(timeout=2.0)
        if item_type == "all":
            matched = all_entries
        else:
            matched = [e for e in all_entries if e.item_type.lower() == item_type]
        return SearchResponse(query=query, results=matched)

    async def run() -> None:
        app = AgentPmApp(
            search_fn=gated_search,
            preview_fn=lambda item: item.description or item.name,
            load_bundles_fn=lambda: ([], []),
            list_installed_fn=lambda: [],
            list_bundles_fn=lambda: BundleLock(),
            detected_clients_fn=lambda: ["cursor"],
        )
        async with app.run_test(size=(80, 24)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()

            results = app.query_one("#results-list", ListView)
            assert len(results.children) == 4

            for button_id in ("#filter-mcp", "#filter-skill", "#filter-plugin", "#filter-bundle"):
                await pilot.click(button_id)
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert len(results.children) == 1

            await pilot.click("#filter-all")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert len(results.children) == 4

            search_input = app.query_one("#search-input", Input)
            search_input.focus()
            search_input.value = "async-test"
            await pilot.pause(0.4)
            assert search_started.is_set()

            tabs = app.query_one("#main-tabs", TabbedContent)
            tabs.active = "bundles-tab"
            await pilot.pause()
            assert tabs.active == "bundles-tab"

            release_search.set()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert any(q == "async-test" for q, _ in search_calls)

    asyncio.run(run())


def test_tui_install_modal_five_clients_and_project_write_secrets(tmp_path: Path) -> None:
    install_calls: list[tuple[str, list[str], InstallScope, bool | None, str]] = []
    entry = RegistryEntry(
        name="io.example/vault",
        item_type="MCP",
        transport="stdio",
        source="MCP Registry",
        description="Vault server.",
        required_env=["VAULT_TOKEN"],
    )

    def fake_search(q: str, limit: int = 20, bypass_cache: bool = False) -> SearchResponse:
        _ = (limit, bypass_cache)
        return SearchResponse(query=q, results=[entry])

    def fake_install(
        source: str,
        target_clients: list[str] | None = None,
        secret_prompt: object = None,
        scope: InstallScope = "global",
        write_secrets: bool | None = None,
    ) -> InstallResult:
        token_val = ""
        if callable(secret_prompt) and (write_secrets or scope == "global"):
            token_val = str(secret_prompt("vault", "VAULT_TOKEN"))
        clients = target_clients or []
        install_calls.append((source, clients, scope, write_secrets, token_val))
        return InstallResult(
            name="vault",
            install_path=tmp_path / "plugins" / "vault",
            data_path=tmp_path / "data" / "vault",
            scope=scope,
            synced_servers=["vault"],
            synced_clients=clients,
        )

    async def run() -> None:
        app = AgentPmApp(
            search_fn=fake_search,
            preview_fn=lambda item: item.description,
            load_bundles_fn=lambda: ([], []),
            list_installed_fn=lambda: [],
            list_bundles_fn=lambda: BundleLock(),
            install_fn=fake_install,
            detected_clients_fn=lambda: [
                "cursor",
                "claude",
                "claude-code",
                "vscode",
                "antigravity",
            ],
        )
        async with app.run_test(size=(80, 24)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()

            results = app.query_one("#results-list", ListView)
            results.focus()
            await pilot.press("i")
            await pilot.pause()
            assert isinstance(app.screen, InstallModal)

            for cid in ("cursor", "claude", "claude-code", "vscode", "antigravity"):
                cb = app.screen.query_one(f"#client-{cid}", Checkbox)
                assert cb.value is True

            write_secrets_cb = app.screen.query_one("#write-secrets", Checkbox)
            assert write_secrets_cb.disabled is True

            await pilot.click("#scope-project")
            await pilot.pause()
            assert app.screen.query_one("#client-claude", Checkbox).disabled is True
            assert app.screen.query_one("#client-claude", Checkbox).value is False
            assert write_secrets_cb.disabled is False
            assert write_secrets_cb.display is True
            assert write_secrets_cb.value is False

            await pilot.click("#confirm-install")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert install_calls[-1] == (
                "io.example/vault",
                ["cursor", "claude-code", "vscode", "antigravity"],
                "project",
                False,
                "",
            )

            await pilot.press("i")
            await pilot.pause()
            assert isinstance(app.screen, InstallModal)
            await pilot.click("#scope-project")
            await pilot.pause()
            await pilot.click("#write-secrets")
            await pilot.pause()
            assert app.screen.query_one("#write-secrets", Checkbox).value is True
            app.screen.query_one("#env-VAULT_TOKEN", Input).value = "s3cr3t"
            await pilot.click("#confirm-install")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert install_calls[-1] == (
                "io.example/vault",
                ["cursor", "claude-code", "vscode", "antigravity"],
                "project",
                True,
                "s3cr3t",
            )

    asyncio.run(run())


def test_tui_installed_tab_activates_bundle_and_runs_doctor(tmp_path: Path) -> None:
    activated: list[tuple[str, InstallScope]] = []
    doctor_called = False

    def fake_search(q: str, limit: int = 20, bypass_cache: bool = False) -> SearchResponse:
        _ = (limit, bypass_cache)
        return SearchResponse(query=q)

    def fake_activate_bundle(name: str, scope: InstallScope = "global") -> BundleSwitchResult:
        activated.append((name, scope))
        return BundleSwitchResult(
            active_bundle=name,
            deactivated_bundles=["active-stack"],
            updated_clients=["cursor"],
        )

    def fake_doctor() -> DoctorReport:
        nonlocal doctor_called
        doctor_called = True
        return DoctorReport(
            checks=[
                DiagnosticCheck(
                    category="Bundle Port",
                    target="unity-bridge",
                    status="pass",
                    detail="127.0.0.1:8080 reachable",
                )
            ]
        )

    async def run() -> None:
        app = AgentPmApp(
            search_fn=fake_search,
            load_bundles_fn=lambda: ([], []),
            list_installed_fn=lambda: [
                InstalledPluginRecord(
                    name="demo-mcp",
                    source="local",
                    install_path=tmp_path / "demo-mcp",
                    data_path=tmp_path / "data",
                    server_names=["demo"],
                    skill_names=["demo-skill"],
                    clients=["cursor"],
                    scope="global",
                )
            ],
            list_bundles_fn=lambda: BundleLock(
                active_bundle="active-stack",
                bundles={
                    "active-stack": BundleLockEntry(
                        name="active-stack",
                        source="starter-mcp",
                        active=True,
                        scope="global",
                        clients=["cursor"],
                        server_names=["fs"],
                    ),
                    "unity-stack": BundleLockEntry(
                        name="unity-stack",
                        source="unity-dev",
                        active=False,
                        scope="project",
                        clients=["cursor", "vscode"],
                        server_names=["unity"],
                        skill_names=["unity-editor"],
                    ),
                },
            ),
            activate_bundle_fn=fake_activate_bundle,
            doctor_fn=fake_doctor,
        )
        async with app.run_test(size=(80, 24)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            app.query_one("#main-tabs", TabbedContent).active = "installed-tab"
            await pilot.pause()

            installed_list = app.query_one("#installed-list", ListView)
            assert len(installed_list.children) == 3

            plugin_preview = str(app.query_one("#installed-preview-content", Static).render())
            assert "demo-mcp" in plugin_preview
            assert "demo-skill" in plugin_preview
            assert "global" in plugin_preview

            installed_list.focus()
            installed_list.index = 2
            await pilot.pause()

            bundle_preview = str(app.query_one("#installed-preview-content", Static).render())
            assert "unity-stack" in bundle_preview
            assert "inactive" in bundle_preview
            assert "project" in bundle_preview

            await pilot.press("a")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert activated == [("unity-stack", "project")]

            await pilot.press("d")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert doctor_called is True
            assert isinstance(app.screen, DoctorModal)

    asyncio.run(run())


def test_tui_bundle_preview_and_install_modal_include_plugin_skills_and_server_env() -> None:
    curated = CuratedBundle(
        source="unity-stack",
        manifest=BundleManifest(
            name="unity-stack",
            version="1.0.0",
            description="Combined bundle.",
            plugins=[
                BundlePluginEntry(
                    name="unity-plugin",
                    source="acme/unity-plugin",
                    skills=["plugin-skill", "shared-skill"],
                )
            ],
            skills=["plugin-skill", "shared-skill"],
            skill_sources=[
                BundleSkillEntry(name="shared-skill", source="acme/skills:shared-skill"),
                BundleSkillEntry(name="extra-skill", source="acme/skills:extra-skill"),
            ],
            mcp_servers={
                "cloud-docs": BundleMcpServer(
                    name="cloud-docs",
                    transport="streamable-http",
                    url="https://docs.example.com/mcp",
                    required_env=["TOP_KEY", "SERVER_ONLY_KEY"],
                )
            },
            required_env=["TOP_KEY"],
        ),
    )

    formatted = _format_bundle_preview(curated)
    assert "Skills: plugin-skill, shared-skill, extra-skill" in formatted

    discover_bundle_entry = RegistryEntry(
        name="unity-stack",
        item_type="Bundle",
        transport="n/a",
        source="Curated Bundles",
        description="Combined bundle.",
        required_env=["TOP_KEY"],
    )

    def fake_search(q: str, limit: int = 20, bypass_cache: bool = False) -> SearchResponse:
        _ = (limit, bypass_cache)
        return SearchResponse(query=q, results=[discover_bundle_entry])

    async def run() -> None:
        app = AgentPmApp(
            search_fn=fake_search,
            load_bundles_fn=lambda: ([curated], []),
            list_installed_fn=lambda: [],
            list_bundles_fn=lambda: BundleLock(),
            detected_clients_fn=lambda: ["cursor"],
        )
        async with app.run_test(size=(100, 30)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()

            results = app.query_one("#results-list", ListView)
            results.focus()
            await pilot.press("i")
            await pilot.pause()
            assert isinstance(app.screen, InstallModal)
            assert isinstance(app.screen.query_one("#env-TOP_KEY", Input), Input)
            assert isinstance(app.screen.query_one("#env-SERVER_ONLY_KEY", Input), Input)
            await pilot.press("escape")
            await pilot.pause()

            tabs = app.query_one("#main-tabs", TabbedContent)
            tabs.active = "bundles-tab"
            await pilot.pause()
            bundle_preview = str(app.query_one("#bundle-preview-content", Static).render())
            assert "plugin-skill, shared-skill, extra-skill" in bundle_preview

            bundles_list = app.query_one("#bundles-list", ListView)
            bundles_list.focus()
            await pilot.press("i")
            await pilot.pause()
            assert isinstance(app.screen, InstallModal)
            assert isinstance(app.screen.query_one("#env-TOP_KEY", Input), Input)
            assert isinstance(app.screen.query_one("#env-SERVER_ONLY_KEY", Input), Input)

    asyncio.run(run())
