import inspect
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.timer import Timer
from textual.widgets import (
    Button,
    Checkbox,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    ListItem,
    ListView,
    Static,
    TabbedContent,
    TabPane,
)
from textual.worker import get_current_worker

from agentpm.adapters import detect_installed_adapters
from agentpm.models import (
    BundleInstallResult,
    BundleLock,
    BundleLockEntry,
    BundleManifest,
    BundleSwitchResult,
    CuratedBundle,
    DoctorReport,
    InstalledPluginRecord,
    InstallResult,
    InstallScope,
    RegistryEntry,
    SearchItemFilter,
    SearchResponse,
    UninstallResult,
)
from agentpm.services.bundles import (
    activate_bundle,
    install_bundle,
    list_bundles,
    load_curated_bundles,
)
from agentpm.services.doctor import run_doctor
from agentpm.services.installer import (
    SecretPrompt,
    install_plugin,
    list_installed,
    uninstall_plugin,
)
from agentpm.services.registry import fetch_entry_readme, search_registry

SearchCallable = Callable[..., SearchResponse]
PreviewCallable = Callable[[RegistryEntry], str]
DoctorCallable = Callable[[], DoctorReport]
LoadBundlesCallable = Callable[[], tuple[list[CuratedBundle], list[str]]]
InstallCallable = Callable[..., InstallResult]
InstallBundleCallable = Callable[..., BundleInstallResult]
DetectedClientsCallable = Callable[..., list[str]]
ListInstalledCallable = Callable[..., list[InstalledPluginRecord]]
ListBundlesCallable = Callable[..., BundleLock]
UninstallCallable = Callable[..., UninstallResult]
ActivateBundleCallable = Callable[..., BundleSwitchResult]

SUPPORTED_CLIENTS: tuple[tuple[str, str], ...] = (
    ("cursor", "Cursor"),
    ("claude", "Claude Desktop"),
    ("claude-code", "Claude Code"),
    ("vscode", "VS Code"),
    ("antigravity", "Antigravity"),
)

TYPE_FILTERS: tuple[tuple[SearchItemFilter, str], ...] = (
    ("all", "All"),
    ("mcp", "MCP"),
    ("skill", "Skill"),
    ("plugin", "Plugin"),
    ("bundle", "Bundle"),
)

DEBOUNCE_SECONDS: float = 0.3


@dataclass
class InstallSelection:
    clients: list[str]
    secrets: dict[str, str]
    scope: InstallScope = "global"
    write_secrets: bool = False


@dataclass
class _InstalledEntry:
    kind: Literal["plugin", "bundle"]
    name: str
    scope: InstallScope
    plugin: InstalledPluginRecord | None = None
    bundle: BundleLockEntry | None = None


def _accepts_kwarg(fn: Callable[..., object], kwarg: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return kwarg in params or any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
    )


def _call_with_optional_scope[ResultT](
    fn: Callable[..., ResultT],
    name: str,
    scope: InstallScope,
) -> ResultT:
    if _accepts_kwarg(fn, "scope"):
        return fn(name, scope=scope)
    return fn(name)


def _invoke_scoped_install[InstallT](
    fn: Callable[..., InstallT],
    source: str,
    selection: InstallSelection,
    *,
    unsupported_scope_message: str,
) -> InstallT:
    def prompt_secret(_: str, key: str) -> str:
        return selection.secrets.get(key, "")

    effective_write_secrets: bool | None = (
        True if selection.write_secrets else (False if selection.scope == "project" else None)
    )
    if _accepts_kwarg(fn, "scope"):
        if _accepts_kwarg(fn, "write_secrets"):
            return fn(
                source,
                selection.clients,
                prompt_secret,
                scope=selection.scope,
                write_secrets=effective_write_secrets,
            )
        return fn(
            source,
            selection.clients,
            prompt_secret,
            scope=selection.scope,
        )
    if selection.scope == "project":
        raise RuntimeError(unsupported_scope_message)
    return fn(source, selection.clients, prompt_secret)


def _default_detected_clients(scope: InstallScope = "global") -> list[str]:
    return [adapter.client_name for adapter in detect_installed_adapters(scope=scope)]


def _default_install_bundle(
    source: str,
    target_clients: list[str] | None = None,
    secret_prompt: SecretPrompt | None = None,
    scope: InstallScope = "global",
    write_secrets: bool | None = None,
) -> BundleInstallResult:
    return install_bundle(
        source,
        target_clients=target_clients,
        confirm=lambda _: True,
        secret_prompt=secret_prompt,
        scope=scope,
        write_secrets=write_secrets,
    )


def _format_entry_preview(entry: RegistryEntry, readme_text: str) -> str:
    tools_text = ", ".join(entry.tools) if entry.tools else "not advertised"
    env_text = ", ".join(entry.required_env) if entry.required_env else "none"
    version_text = entry.version or "latest"
    url_text = entry.url or "n/a"
    sections = [
        f"Name: {entry.name}",
        f"Type: {entry.item_type} | Source: {entry.source} | Version: {version_text}",
        f"Transport: {entry.transport}",
        f"Repository: {url_text}",
        f"Tools: {tools_text}",
        f"Required Env: {env_text}",
        "",
        "README / Description",
        "--------------------",
        readme_text or entry.description or "No description available.",
    ]
    return "\n".join(sections)


def _collect_bundle_required_env(manifest: BundleManifest) -> list[str]:
    return list(
        dict.fromkeys(
            [
                *manifest.required_env,
                *(
                    key
                    for server in manifest.mcp_servers.values()
                    for key in server.required_env
                ),
            ]
        )
    )


def _format_bundle_preview(curated: CuratedBundle) -> str:
    manifest = curated.manifest
    lines = [
        f"Bundle: {manifest.name} (v{manifest.version})",
        f"Source: {curated.source}",
        f"Description: {manifest.description or 'No description available.'}",
        "",
        "MCP Servers:",
    ]
    if manifest.mcp_servers:
        for server_name, server in manifest.mcp_servers.items():
            if server.transport == "stdio":
                command_line = " ".join(filter(None, [server.command, *server.args]))
            else:
                command_line = server.url or ""
            lines.append(f"  - {server_name} ({server.transport}): {command_line}")
    else:
        lines.append("  - none")

    if manifest.plugins:
        plugin_names = ", ".join(plugin.name for plugin in manifest.plugins)
        lines.append(f"\nPlugins: {plugin_names}")

    skills = list(
        dict.fromkeys([*manifest.skills, *(entry.name for entry in manifest.skill_sources)])
    )
    if skills:
        lines.append(f"\nSkills: {', '.join(skills)}")

    env_text = ", ".join(manifest.required_env) if manifest.required_env else "none"
    lines.append(f"\nRequired Env: {env_text}")
    return "\n".join(lines)


def _format_installed_plugin_preview(record: InstalledPluginRecord) -> str:
    servers = ", ".join(record.server_names) if record.server_names else "none"
    skills = ", ".join(record.skill_names) if record.skill_names else "none"
    clients = ", ".join(record.clients) if record.clients else "none"
    return "\n".join(
        [
            f"Name: {record.name}",
            "Type: Plugin",
            f"Scope: {record.scope}",
            f"Source: {record.source}",
            f"Install Path: {record.install_path}",
            f"Data Path: {record.data_path}",
            f"MCP Servers: {servers}",
            f"Skills: {skills}",
            f"Clients: {clients}",
            "",
            "Press 'u' to uninstall this plugin or 'd' to run doctor.",
        ]
    )


def _format_installed_bundle_preview(entry: BundleLockEntry) -> str:
    status = "active" if entry.active else "inactive"
    servers = ", ".join(entry.server_names) if entry.server_names else "none"
    plugins = ", ".join(entry.plugin_names) if entry.plugin_names else "none"
    skills = ", ".join(entry.skill_names) if entry.skill_names else "none"
    clients = ", ".join(entry.clients) if entry.clients else "none"
    return "\n".join(
        [
            f"Name: {entry.name}",
            "Type: Bundle",
            f"Status: {status}",
            f"Scope: {entry.scope}",
            f"Source: {entry.source}",
            f"MCP Servers: {servers}",
            f"Plugins: {plugins}",
            f"Skills: {skills}",
            f"Clients: {clients}",
            "",
            "Press 'a' to activate/switch to this bundle or 'd' to run doctor.",
        ]
    )


def _format_installed_item_preview(item: _InstalledEntry) -> str:
    if item.kind == "plugin" and item.plugin is not None:
        return _format_installed_plugin_preview(item.plugin)
    if item.kind == "bundle" and item.bundle is not None:
        return _format_installed_bundle_preview(item.bundle)
    return "No item selected."


def _resolve_entry_source(entry: RegistryEntry) -> str:
    if entry.item_type == "Skill" and entry.skill_path is not None:
        return entry.name
    if entry.item_type == "MCP" and entry.source == "MCP Registry":
        return entry.name
    return entry.url or entry.name


def _entry_matches_needle(entry: RegistryEntry, needle: str) -> bool:
    if not needle:
        return True
    return (
        needle in entry.name.lower()
        or needle in entry.description.lower()
        or needle in entry.transport.lower()
        or needle in entry.item_type.lower()
        or needle in entry.source.lower()
    )


class InstallModal(ModalScreen[InstallSelection | None]):
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    DEFAULT_CSS = """
    InstallModal {
        align: center middle;
    }
    #install-dialog {
        width: 74;
        height: 22;
        border: round $accent;
        background: $surface;
        padding: 1 2;
    }
    #install-title {
        text-style: bold;
        margin-bottom: 1;
    }
    #scope-row {
        height: auto;
        margin-bottom: 1;
    }
    #scope-label {
        margin-right: 1;
    }
    #scope-row Button {
        min-width: 10;
        margin-right: 1;
    }
    #install-body {
        height: 1fr;
    }
    #write-secrets {
        margin-top: 1;
    }
    #env-label {
        margin-top: 1;
    }
    #install-summary {
        margin-top: 1;
    }
    #install-buttons {
        height: auto;
        margin-top: 1;
    }
    #install-buttons Button {
        margin-right: 1;
    }
    """

    def __init__(
        self,
        title: str,
        summary_text: str,
        detected_clients: list[str],
        required_env: list[str],
        project_detected_clients: list[str] | None = None,
    ) -> None:
        super().__init__()
        self._title = title
        self._summary_text = summary_text
        self._detected_clients = set(detected_clients)
        self._required_env = required_env
        self._project_detected_clients = (
            set(project_detected_clients) if project_detected_clients is not None else None
        )
        self._scope: InstallScope = "global"
        self._global_client_snapshot: dict[str, bool] = {}

    def compose(self) -> ComposeResult:
        with Vertical(id="install-dialog"):
            yield Label(self._title, id="install-title")
            with Horizontal(id="scope-row"):
                yield Label("Scope:", id="scope-label")
                yield Button("Global", variant="primary", id="scope-global", compact=True)
                yield Button("Project", variant="default", id="scope-project", compact=True)
            with VerticalScroll(id="install-body"):
                yield Label("Select target AI clients:", id="clients-label")
                for client_id, client_label in SUPPORTED_CLIENTS:
                    yield Checkbox(
                        client_label,
                        value=client_id in self._detected_clients,
                        id=f"client-{client_id}",
                        compact=True,
                    )
                yield Checkbox(
                    "Write literal secrets into project config",
                    value=False,
                    id="write-secrets",
                    disabled=True,
                    compact=True,
                )
                if self._required_env:
                    yield Label("Required environment variables:", id="env-label")
                    for env_key in self._required_env:
                        yield Label(env_key, id=f"env-label-{env_key}")
                        yield Input(
                            placeholder=f"Enter value for {env_key}",
                            password=True,
                            id=f"env-{env_key}",
                        )
                yield Static(self._summary_text, id="install-summary")
            with Horizontal(id="install-buttons"):
                yield Button("Confirm & Install", variant="primary", id="confirm-install")
                yield Button("Cancel", id="cancel-install")

    def on_mount(self) -> None:
        self._apply_scope_state()

    def _sync_env_inputs(self) -> None:
        if not self._required_env:
            return
        show_env = (
            self._scope == "global"
            or self.query_one("#write-secrets", Checkbox).value
        )
        self.query_one("#env-label", Label).display = show_env
        for env_key in self._required_env:
            key_label = self.query_one(f"#env-label-{env_key}", Label)
            env_input = self.query_one(f"#env-{env_key}", Input)
            key_label.display = show_env
            env_input.display = show_env
            env_input.disabled = not show_env

    def _apply_scope_state(self) -> None:
        global_btn = self.query_one("#scope-global", Button)
        project_btn = self.query_one("#scope-project", Button)
        claude_cb = self.query_one("#client-claude", Checkbox)
        write_cb = self.query_one("#write-secrets", Checkbox)

        if self._scope == "project":
            global_btn.variant = "default"
            project_btn.variant = "primary"
            claude_cb.value = False
            claude_cb.disabled = True
            write_cb.display = True
            write_cb.disabled = False
        else:
            global_btn.variant = "primary"
            project_btn.variant = "default"
            claude_cb.disabled = False
            write_cb.value = False
            write_cb.disabled = True
            write_cb.display = False

        self._sync_env_inputs()

    def _switch_scope(self, new_scope: InstallScope) -> None:
        if new_scope == self._scope:
            return
        if new_scope == "project":
            self._global_client_snapshot = {
                client_id: self.query_one(f"#client-{client_id}", Checkbox).value
                for client_id, _ in SUPPORTED_CLIENTS
            }
            if self._project_detected_clients is not None:
                for client_id, _ in SUPPORTED_CLIENTS:
                    if client_id == "claude":
                        continue
                    self.query_one(f"#client-{client_id}", Checkbox).value = (
                        client_id in self._project_detected_clients
                    )
        else:
            for client_id, saved_value in self._global_client_snapshot.items():
                self.query_one(f"#client-{client_id}", Checkbox).value = saved_value
        self._scope = new_scope
        self._apply_scope_state()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        if event.checkbox.id == "write-secrets":
            self._sync_env_inputs()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id
        if button_id == "scope-global":
            self._switch_scope("global")
            return
        if button_id == "scope-project":
            self._switch_scope("project")
            return
        if button_id == "cancel-install":
            self.dismiss(None)
            return
        if button_id == "confirm-install":
            selected_clients = [
                client_id
                for client_id, _ in SUPPORTED_CLIENTS
                if not (cb := self.query_one(f"#client-{client_id}", Checkbox)).disabled
                and cb.value
            ]
            write_secrets = (
                bool(self.query_one("#write-secrets", Checkbox).value)
                if self._scope == "project"
                else False
            )
            collect_secrets = self._scope == "global" or write_secrets
            secrets = (
                {
                    env_key: self.query_one(f"#env-{env_key}", Input).value
                    for env_key in self._required_env
                }
                if collect_secrets
                else {}
            )
            self.dismiss(
                InstallSelection(
                    clients=selected_clients,
                    secrets=secrets,
                    scope=self._scope,
                    write_secrets=write_secrets,
                )
            )


class DoctorModal(ModalScreen[None]):
    BINDINGS = [Binding("escape", "close_modal", "Close")]

    DEFAULT_CSS = """
    DoctorModal {
        align: center middle;
    }
    #doctor-dialog {
        width: 90%;
        height: 80%;
        border: round $accent;
        background: $surface;
        padding: 1 2;
    }
    #doctor-title {
        text-style: bold;
        margin-bottom: 1;
    }
    #doctor-table {
        height: 1fr;
    }
    #doctor-summary {
        margin-top: 1;
        margin-bottom: 1;
    }
    """

    def __init__(self, report: DoctorReport) -> None:
        super().__init__()
        self._report = report

    def compose(self) -> ComposeResult:
        with Vertical(id="doctor-dialog"):
            yield Label("AgentPM Doctor Diagnostics", id="doctor-title")
            yield DataTable(id="doctor-table")
            yield Static(
                f"Passed: {self._report.passed_count} | Failed: {self._report.failed_count}",
                id="doctor-summary",
            )
            yield Button("Close", variant="primary", id="close-doctor")

    def on_mount(self) -> None:
        table = self.query_one("#doctor-table", DataTable)
        table.add_columns("Status", "Category", "Target", "Details")
        for check in self._report.checks:
            table.add_row(check.status.upper(), check.category, check.target, check.detail)

    def action_close_modal(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "close-doctor":
            self.dismiss(None)


class AgentPmApp(App[None]):
    TITLE = "agentpm — Agent Plugin & MCP Browser"

    BINDINGS = [
        Binding("i", "install_selected", "Install"),
        Binding("u", "uninstall_selected", "Uninstall"),
        Binding("a", "activate_selected_bundle", "Activate Bundle"),
        Binding("d", "run_doctor", "Doctor"),
        Binding("r", "refresh_cache", "Refresh"),
        Binding("q", "quit", "Quit"),
    ]

    DEFAULT_CSS = """
    #search-input {
        margin: 1 1 0 1;
    }
    #type-filters {
        height: auto;
        margin: 1 1 0 1;
    }
    #type-filters Button {
        min-width: 8;
        margin-right: 1;
    }
    #discover-split, #bundles-split, #installed-split {
        height: 1fr;
        margin: 1;
    }
    #results-list, #bundles-list, #installed-list {
        width: 45%;
        border: round $primary;
        margin-right: 1;
    }
    #preview-pane, #bundle-preview-pane, #installed-preview-pane {
        width: 55%;
        border: round $secondary;
        padding: 1 2;
    }
    #status-bar {
        height: auto;
        padding: 0 2;
        color: $text-muted;
    }
    """

    def __init__(
        self,
        search_fn: SearchCallable | None = None,
        preview_fn: PreviewCallable | None = None,
        doctor_fn: DoctorCallable | None = None,
        load_bundles_fn: LoadBundlesCallable | None = None,
        install_fn: InstallCallable | None = None,
        install_bundle_fn: InstallBundleCallable | None = None,
        detected_clients_fn: DetectedClientsCallable | None = None,
        initial_query: str = "mcp",
        list_installed_fn: ListInstalledCallable | None = None,
        list_bundles_fn: ListBundlesCallable | None = None,
        uninstall_fn: UninstallCallable | None = None,
        activate_bundle_fn: ActivateBundleCallable | None = None,
    ) -> None:
        super().__init__()
        self._search_fn: SearchCallable = search_fn if search_fn is not None else search_registry
        self._preview_fn: PreviewCallable = (
            preview_fn if preview_fn is not None else fetch_entry_readme
        )
        self._doctor_fn: DoctorCallable = doctor_fn if doctor_fn is not None else run_doctor
        self._load_bundles_fn: LoadBundlesCallable = (
            load_bundles_fn if load_bundles_fn is not None else load_curated_bundles
        )
        self._install_fn: InstallCallable = (
            install_fn if install_fn is not None else install_plugin
        )
        self._install_bundle_fn: InstallBundleCallable = (
            install_bundle_fn if install_bundle_fn is not None else _default_install_bundle
        )
        self._detected_clients_fn: DetectedClientsCallable = (
            detected_clients_fn
            if detected_clients_fn is not None
            else _default_detected_clients
        )
        self._list_installed_fn: ListInstalledCallable = (
            list_installed_fn if list_installed_fn is not None else list_installed
        )
        self._list_bundles_fn: ListBundlesCallable = (
            list_bundles_fn if list_bundles_fn is not None else list_bundles
        )
        self._uninstall_fn: UninstallCallable = (
            uninstall_fn if uninstall_fn is not None else uninstall_plugin
        )
        self._activate_bundle_fn: ActivateBundleCallable = (
            activate_bundle_fn if activate_bundle_fn is not None else activate_bundle
        )
        self._initial_query = initial_query
        self._active_type_filter: SearchItemFilter = "all"
        self._all_entries: list[RegistryEntry] = []
        self._visible_entries: list[RegistryEntry] = []
        self._curated_bundles: list[CuratedBundle] = []
        self._installed_items: list[_InstalledEntry] = []
        self._readme_cache: dict[str, str] = {}
        self._search_timer: Timer | None = None

    def compose(self) -> ComposeResult:
        yield Header()
        with TabbedContent(id="main-tabs"):
            with TabPane("Discover", id="discover-tab"):
                yield Input(
                    placeholder="Search MCP servers, skills, plugins, and bundles...",
                    id="search-input",
                )
                with Horizontal(id="type-filters"):
                    for filter_key, label in TYPE_FILTERS:
                        yield Button(
                            label,
                            variant="primary" if filter_key == "all" else "default",
                            id=f"filter-{filter_key}",
                            compact=True,
                        )
                with Horizontal(id="discover-split"):
                    yield ListView(id="results-list")
                    with VerticalScroll(id="preview-pane"):
                        yield Static(
                            "Select a result to inspect README, tools, transport, and env vars.",
                            id="preview-content",
                        )
            with TabPane("Bundles", id="bundles-tab"), Horizontal(id="bundles-split"):
                yield ListView(id="bundles-list")
                with VerticalScroll(id="bundle-preview-pane"):
                    yield Static(
                        "Select a curated bundle and press 'i' to install.",
                        id="bundle-preview-content",
                    )
            with TabPane("Installed", id="installed-tab"), Horizontal(id="installed-split"):
                yield ListView(id="installed-list")
                with VerticalScroll(id="installed-preview-pane"):
                    yield Static(
                        "Select an installed plugin or bundle ('u' uninstall, 'a' activate).",
                        id="installed-preview-content",
                    )
        yield Static("Ready.", id="status-bar")
        yield Footer()

    def on_mount(self) -> None:
        self._start_search_worker(
            self._initial_query,
            bypass_cache=False,
            item_type=self._active_type_filter,
        )
        self._start_bundles_worker()
        self._start_installed_worker()
        self.query_one("#search-input", Input).focus()

    def _call_if_active[**P](
        self,
        callback: Callable[P, object],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> None:
        worker = get_current_worker()
        if worker.is_cancelled or not self.is_running:
            return
        try:
            self.call_from_thread(callback, *args, **kwargs)
        except RuntimeError:
            return

    def _set_status(self, message: str) -> None:
        self.query_one("#status-bar", Static).update(message)

    def _cancel_search_timer(self) -> None:
        if self._search_timer is not None:
            self._search_timer.stop()
            self._search_timer = None

    def _apply_filters(self, *, match_input_needle: bool = True) -> None:
        needle = (
            self.query_one("#search-input", Input).value.strip().lower()
            if match_input_needle
            else ""
        )
        filtered = [
            entry
            for entry in self._all_entries
            if (
                self._active_type_filter == "all"
                or entry.item_type.lower() == self._active_type_filter
            )
            and _entry_matches_needle(entry, needle)
        ]
        self._render_results(filtered)

    def _render_results(self, entries: list[RegistryEntry]) -> None:
        self._visible_entries = entries
        results_list = self.query_one("#results-list", ListView)
        results_list.clear()
        for entry in entries:
            label = f"{entry.name} [{entry.item_type}] ({entry.transport}) - {entry.source}"
            results_list.append(ListItem(Label(label)))

        if entries:
            results_list.index = 0
            self._show_entry_preview(entries[0])
        else:
            self.query_one("#preview-content", Static).update("No matching results.")

    def _show_entry_preview(self, entry: RegistryEntry) -> None:
        cached = self._readme_cache.get(entry.name)
        if cached is not None:
            self.query_one("#preview-content", Static).update(
                _format_entry_preview(entry, cached)
            )
            return
        self.query_one("#preview-content", Static).update(
            _format_entry_preview(entry, entry.description or "Loading preview...")
        )
        self._start_preview_worker(entry)

    @work(thread=True, exclusive=True, group="preview", exit_on_error=False)
    def _start_preview_worker(self, entry: RegistryEntry) -> None:
        try:
            readme_text = self._preview_fn(entry)
        except Exception:
            readme_text = entry.description or "Preview unavailable."
        self._call_if_active(self._apply_entry_preview, entry, readme_text)

    def _apply_entry_preview(self, entry: RegistryEntry, readme_text: str) -> None:
        self._readme_cache[entry.name] = readme_text
        current = self._selected_entry()
        if (
            current is not None
            and current.name == entry.name
            and current.skill_path == entry.skill_path
        ):
            self.query_one("#preview-content", Static).update(
                _format_entry_preview(entry, readme_text)
            )

    @work(thread=True, exclusive=True, group="search", exit_on_error=False)
    def _start_search_worker(
        self,
        query: str,
        bypass_cache: bool,
        item_type: SearchItemFilter,
    ) -> None:
        effective_query = query.strip() or self._initial_query
        try:
            if _accepts_kwarg(self._search_fn, "item_type"):
                response = self._search_fn(
                    effective_query,
                    20,
                    bypass_cache,
                    item_type=item_type,
                )
            else:
                response = self._search_fn(effective_query, 20, bypass_cache)
        except Exception as exc:
            self._call_if_active(self._apply_search_error, exc)
            return
        self._call_if_active(self._apply_search_result, query, effective_query, response)

    def _apply_search_error(self, exc: Exception) -> None:
        self._all_entries = []
        self._render_results([])
        self._set_status(f"Warning: search failed ({exc})")

    def _apply_search_result(
        self,
        raw_query: str,
        effective_query: str,
        response: SearchResponse,
    ) -> None:
        self._all_entries = response.results
        current_raw = self.query_one("#search-input", Input).value
        match_needle = current_raw.strip() != raw_query.strip()
        self._apply_filters(match_input_needle=match_needle)

        if response.warnings:
            warning_summary = " | ".join(response.warnings)
            self._set_status(
                f"Loaded {len(response.results)} results with warnings: {warning_summary}"
            )
        else:
            self._set_status(
                f"Loaded {len(response.results)} results for '{effective_query}'."
            )

    @work(thread=True, exclusive=True, group="bundles", exit_on_error=False)
    def _start_bundles_worker(self) -> None:
        try:
            bundles, warnings = self._load_bundles_fn()
        except Exception as exc:
            self._call_if_active(self._apply_bundles_error, exc)
            return
        self._call_if_active(self._apply_bundles_result, bundles, warnings)

    def _apply_bundles_error(self, exc: Exception) -> None:
        self._curated_bundles = []
        self._set_status(f"Warning: unable to load curated bundles ({exc})")

    def _apply_bundles_result(
        self,
        bundles: list[CuratedBundle],
        warnings: list[str],
    ) -> None:
        self._curated_bundles = bundles
        bundles_list = self.query_one("#bundles-list", ListView)
        bundles_list.clear()
        for curated in bundles:
            manifest = curated.manifest
            label = f"{manifest.name} (v{manifest.version}) - {len(manifest.mcp_servers)} MCPs"
            bundles_list.append(ListItem(Label(label)))

        if bundles:
            bundles_list.index = 0
            self.query_one("#bundle-preview-content", Static).update(
                _format_bundle_preview(bundles[0])
            )
        else:
            self.query_one("#bundle-preview-content", Static).update(
                "No curated bundles available."
            )

        if warnings:
            self._set_status("Warning: " + " | ".join(warnings))

    @work(thread=True, exclusive=True, group="installed", exit_on_error=False)
    def _start_installed_worker(self) -> None:
        try:
            plugins = (
                self._list_installed_fn(scope="all")
                if _accepts_kwarg(self._list_installed_fn, "scope")
                else self._list_installed_fn()
            )
            bundle_entries = self._load_all_bundle_entries()
        except Exception as exc:
            self._call_if_active(
                self._set_status,
                f"Warning: unable to load installed items ({exc})",
            )
            return

        items: list[_InstalledEntry] = [
            _InstalledEntry(
                kind="plugin",
                name=record.name,
                scope=record.scope,
                plugin=record,
            )
            for record in plugins
        ]
        for entry in bundle_entries:
            items.append(
                _InstalledEntry(
                    kind="bundle",
                    name=entry.name,
                    scope=entry.scope,
                    bundle=entry,
                )
            )
        self._call_if_active(self._apply_installed_items, items)

    def _load_all_bundle_entries(self) -> list[BundleLockEntry]:
        if not _accepts_kwarg(self._list_bundles_fn, "scope"):
            return list(self._list_bundles_fn().bundles.values())

        scopes: list[InstallScope] = ["global"]
        same_root = (
            self._list_bundles_fn is list_bundles
            and (Path.cwd() / ".agentpm").resolve() == (Path.home() / ".agentpm").resolve()
        )
        if not same_root:
            scopes.append("project")

        entries: list[BundleLockEntry] = []
        seen: set[tuple[str, InstallScope]] = set()
        for scope_name in scopes:
            lock = self._list_bundles_fn(scope=scope_name)
            for entry in lock.bundles.values():
                effective_scope: InstallScope = (
                    "project" if scope_name == "project" else entry.scope
                )
                normalized = (
                    entry
                    if entry.scope == effective_scope
                    else entry.model_copy(update={"scope": effective_scope})
                )
                key = (normalized.name, normalized.scope)
                if key not in seen:
                    seen.add(key)
                    entries.append(normalized)
        return entries

    def _apply_installed_items(self, items: list[_InstalledEntry]) -> None:
        self._installed_items = items
        installed_list = self.query_one("#installed-list", ListView)
        installed_list.clear()
        for item in items:
            if item.kind == "plugin" and item.plugin is not None:
                clients = ", ".join(item.plugin.clients) if item.plugin.clients else "none"
                label = f"[Plugin] {item.name} ({item.scope}) - {clients}"
            elif item.bundle is not None:
                status = "active" if item.bundle.active else "inactive"
                clients = ", ".join(item.bundle.clients) if item.bundle.clients else "none"
                label = f"[Bundle:{status}] {item.name} ({item.scope}) - {clients}"
            else:
                label = item.name
            installed_list.append(ListItem(Label(label)))

        if items:
            installed_list.index = 0
            self.query_one("#installed-preview-content", Static).update(
                _format_installed_item_preview(items[0])
            )
        else:
            self.query_one("#installed-preview-content", Static).update(
                "No plugins or bundles installed."
            )

    def _trigger_debounced_search(self, query: str) -> None:
        self._search_timer = None
        self._set_status("Searching...")
        self._start_search_worker(
            query,
            bypass_cache=False,
            item_type=self._active_type_filter,
        )

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id != "search-input":
            return
        self._apply_filters(match_input_needle=True)
        self._cancel_search_timer()
        query = event.value

        def fire() -> None:
            self._trigger_debounced_search(query)

        self._search_timer = self.set_timer(DEBOUNCE_SECONDS, fire)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "search-input":
            return
        self._cancel_search_timer()
        self._set_status("Searching...")
        self._start_search_worker(
            event.value,
            bypass_cache=False,
            item_type=self._active_type_filter,
        )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id
        if button_id is None or not button_id.startswith("filter-"):
            return
        selected_key = button_id.removeprefix("filter-")
        matched_filter: SearchItemFilter | None = None
        for filter_key, _ in TYPE_FILTERS:
            if filter_key == selected_key:
                matched_filter = filter_key
                break
        if matched_filter is None:
            return

        self._active_type_filter = matched_filter
        for filter_key, _ in TYPE_FILTERS:
            btn = self.query_one(f"#filter-{filter_key}", Button)
            btn.variant = "primary" if filter_key == matched_filter else "default"

        self._apply_filters(match_input_needle=True)
        if _accepts_kwarg(self._search_fn, "item_type"):
            self._cancel_search_timer()
            current_query = self.query_one("#search-input", Input).value
            self._start_search_worker(
                current_query,
                bypass_cache=False,
                item_type=self._active_type_filter,
            )

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        index = event.list_view.index
        if index is None:
            return
        if event.list_view.id == "results-list" and 0 <= index < len(self._visible_entries):
            self._show_entry_preview(self._visible_entries[index])
        elif event.list_view.id == "bundles-list" and 0 <= index < len(self._curated_bundles):
            self.query_one("#bundle-preview-content", Static).update(
                _format_bundle_preview(self._curated_bundles[index])
            )
        elif event.list_view.id == "installed-list" and 0 <= index < len(self._installed_items):
            self.query_one("#installed-preview-content", Static).update(
                _format_installed_item_preview(self._installed_items[index])
            )

    def _selected_entry(self) -> RegistryEntry | None:
        results_list = self.query_one("#results-list", ListView)
        index = results_list.index
        if index is not None and 0 <= index < len(self._visible_entries):
            return self._visible_entries[index]
        return None

    def _selected_bundle(self) -> CuratedBundle | None:
        bundles_list = self.query_one("#bundles-list", ListView)
        index = bundles_list.index
        if index is not None and 0 <= index < len(self._curated_bundles):
            return self._curated_bundles[index]
        return None

    def _selected_installed_item(self) -> _InstalledEntry | None:
        installed_list = self.query_one("#installed-list", ListView)
        index = installed_list.index
        if index is not None and 0 <= index < len(self._installed_items):
            return self._installed_items[index]
        return None

    def _detect_clients_for_modal(self) -> tuple[list[str], list[str] | None]:
        if _accepts_kwarg(self._detected_clients_fn, "scope"):
            return (
                self._detected_clients_fn(scope="global"),
                self._detected_clients_fn(scope="project"),
            )
        return self._detected_clients_fn(), None

    def _launch_bundle_install_modal(
        self,
        bundle_name: str,
        source: str,
        summary: str,
        required_env: list[str],
    ) -> None:
        global_clients, project_clients = self._detect_clients_for_modal()

        def on_bundle_confirm(selection: InstallSelection | None) -> None:
            if selection is None:
                self._set_status(f"Cancelled install of bundle '{bundle_name}'.")
                return
            if not selection.clients:
                self._set_status("No target clients selected.")
                return
            self._set_status(f"Installing bundle '{bundle_name}'...")
            self._start_install_bundle_worker(source, selection)

        self.push_screen(
            InstallModal(
                title=f"Install Bundle: {bundle_name}",
                summary_text=summary,
                detected_clients=global_clients,
                required_env=required_env,
                project_detected_clients=project_clients,
            ),
            callback=on_bundle_confirm,
        )

    @work(thread=True, exclusive=True, group="install", exit_on_error=False)
    def _start_install_bundle_worker(
        self,
        source: str,
        selection: InstallSelection,
    ) -> None:
        try:
            result = _invoke_scoped_install(
                self._install_bundle_fn,
                source,
                selection,
                unsupported_scope_message=(
                    "Configured bundle installer does not support project scope"
                ),
            )
        except Exception as exc:
            self._call_if_active(self._set_status, f"Bundle install failed: {exc}")
            return
        self._call_if_active(self._on_bundle_install_complete, result)

    def _on_bundle_install_complete(self, result: BundleInstallResult) -> None:
        message = (
            f"Installed bundle '{result.name}' ({result.scope}) to "
            f"{', '.join(result.synced_clients)}."
        )
        if result.warnings:
            message = f"{message} Warnings: {'; '.join(result.warnings)}"
        self._set_status(message)
        self._start_installed_worker()

    @work(thread=True, exclusive=True, group="install", exit_on_error=False)
    def _start_install_plugin_worker(
        self,
        source: str,
        selection: InstallSelection,
    ) -> None:
        try:
            result = _invoke_scoped_install(
                self._install_fn,
                source,
                selection,
                unsupported_scope_message="Configured installer does not support project scope",
            )
        except Exception as exc:
            self._call_if_active(self._set_status, f"Install failed: {exc}")
            return
        self._call_if_active(self._on_plugin_install_complete, result)

    def _on_plugin_install_complete(self, result: InstallResult) -> None:
        message = (
            f"Installed '{result.name}' ({result.scope}) to {', '.join(result.synced_clients)}."
        )
        if result.warnings:
            message = f"{message} Warnings: {'; '.join(result.warnings)}"
        self._set_status(message)
        self._start_installed_worker()

    def action_install_selected(self) -> None:
        active_tab = self.query_one("#main-tabs", TabbedContent).active
        if active_tab == "installed-tab":
            self._set_status("Switch to Discover or Bundles tab to install an item.")
            return

        if active_tab == "bundles-tab":
            curated = self._selected_bundle()
            if curated is None:
                self._set_status("Select a curated bundle first.")
                return
            self._launch_bundle_install_modal(
                curated.manifest.name,
                curated.source,
                _format_bundle_preview(curated),
                _collect_bundle_required_env(curated.manifest),
            )
            return

        entry = self._selected_entry()
        if entry is None:
            self._set_status("Select a search result first.")
            return

        if entry.item_type == "Bundle":
            matched = next(
                (item for item in self._curated_bundles if item.manifest.name == entry.name),
                None,
            )
            bundle_source = matched.source if matched is not None else entry.name
            summary = (
                _format_bundle_preview(matched)
                if matched is not None
                else _format_entry_preview(entry, entry.description)
            )
            required_env = (
                _collect_bundle_required_env(matched.manifest)
                if matched is not None
                else entry.required_env
            )
            self._launch_bundle_install_modal(
                entry.name,
                bundle_source,
                summary,
                required_env,
            )
            return

        source = _resolve_entry_source(entry)
        summary = (
            f"Name: {entry.name}\n"
            f"Type: {entry.item_type} | Transport: {entry.transport}\n"
            f"Source: {source}"
        )
        global_clients, project_clients = self._detect_clients_for_modal()

        def on_entry_confirm(selection: InstallSelection | None) -> None:
            if selection is None:
                self._set_status(f"Cancelled install of '{entry.name}'.")
                return
            if not selection.clients:
                self._set_status("No target clients selected.")
                return
            self._set_status(f"Installing '{entry.name}'...")
            self._start_install_plugin_worker(source, selection)

        self.push_screen(
            InstallModal(
                title=f"Install {entry.item_type}: {entry.name}",
                summary_text=summary,
                detected_clients=global_clients,
                required_env=entry.required_env,
                project_detected_clients=project_clients,
            ),
            callback=on_entry_confirm,
        )

    def action_uninstall_selected(self) -> None:
        active_tab = self.query_one("#main-tabs", TabbedContent).active
        if active_tab != "installed-tab":
            self._set_status("Switch to the Installed tab to uninstall a plugin.")
            return
        selected = self._selected_installed_item()
        if selected is None:
            self._set_status("Select an installed plugin first.")
            return
        if selected.kind != "plugin" or selected.plugin is None:
            self._set_status("Only plugins can be uninstalled with 'u'.")
            return
        self._set_status(f"Uninstalling '{selected.name}' ({selected.scope})...")
        self._start_uninstall_worker(selected.plugin)

    @work(thread=True, exclusive=True, group="uninstall", exit_on_error=False)
    def _start_uninstall_worker(self, record: InstalledPluginRecord) -> None:
        try:
            result = _call_with_optional_scope(self._uninstall_fn, record.name, record.scope)
        except Exception as exc:
            self._call_if_active(self._set_status, f"Uninstall failed: {exc}")
            return
        self._call_if_active(self._on_uninstall_complete, result)

    def _on_uninstall_complete(self, result: UninstallResult) -> None:
        self._set_status(f"Uninstalled '{result.name}'.")
        self._start_installed_worker()

    def action_activate_selected_bundle(self) -> None:
        active_tab = self.query_one("#main-tabs", TabbedContent).active
        if active_tab != "installed-tab":
            self._set_status("Switch to the Installed tab to activate a bundle.")
            return
        selected = self._selected_installed_item()
        if selected is None:
            self._set_status("Select an installed bundle first.")
            return
        if selected.kind != "bundle" or selected.bundle is None:
            self._set_status("Select an installed bundle to activate with 'a'.")
            return
        self._set_status(f"Activating bundle '{selected.name}' ({selected.scope})...")
        self._start_activate_bundle_worker(selected.bundle)

    @work(thread=True, exclusive=True, group="activate-bundle", exit_on_error=False)
    def _start_activate_bundle_worker(self, bundle: BundleLockEntry) -> None:
        try:
            result = _call_with_optional_scope(
                self._activate_bundle_fn,
                bundle.name,
                bundle.scope,
            )
        except Exception as exc:
            self._call_if_active(self._set_status, f"Bundle activation failed: {exc}")
            return
        self._call_if_active(self._on_activate_bundle_complete, result, bundle.scope)

    def _on_activate_bundle_complete(
        self,
        result: BundleSwitchResult,
        scope: InstallScope,
    ) -> None:
        self._set_status(f"Activated bundle '{result.active_bundle}' ({scope}).")
        self._start_installed_worker()

    def action_run_doctor(self) -> None:
        self._set_status("Running diagnostics...")
        self._start_doctor_worker()

    @work(thread=True, exclusive=True, group="doctor", exit_on_error=False)
    def _start_doctor_worker(self) -> None:
        try:
            report = self._doctor_fn()
        except Exception as exc:
            self._call_if_active(self._set_status, f"Doctor check failed: {exc}")
            return
        self._call_if_active(self._on_doctor_complete, report)

    def _on_doctor_complete(self, report: DoctorReport) -> None:
        self._set_status("Doctor diagnostics complete.")
        self.push_screen(DoctorModal(report))

    def action_refresh_cache(self) -> None:
        self._cancel_search_timer()
        self._readme_cache.clear()
        current_query = self.query_one("#search-input", Input).value
        self._set_status("Refreshing results...")
        self._start_search_worker(
            current_query,
            bypass_cache=True,
            item_type=self._active_type_filter,
        )
        self._start_bundles_worker()
        self._start_installed_worker()


def launch_tui() -> None:
    AgentPmApp().run()


__all__: list[str] = [
    "AgentPmApp",
    "DoctorModal",
    "InstallModal",
    "InstallSelection",
    "SUPPORTED_CLIENTS",
    "launch_tui",
]
