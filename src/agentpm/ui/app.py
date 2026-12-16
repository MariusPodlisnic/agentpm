from collections.abc import Callable
from dataclasses import dataclass

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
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

from agentpm.adapters import detect_installed_adapters
from agentpm.models import (
    BundleInstallResult,
    CuratedBundle,
    DoctorReport,
    InstallResult,
    RegistryEntry,
    SearchResponse,
)
from agentpm.services.bundles import install_bundle, load_curated_bundles
from agentpm.services.doctor import run_doctor
from agentpm.services.installer import SecretPrompt, install_plugin
from agentpm.services.registry import fetch_entry_readme, search_registry

SearchCallable = Callable[[str, int, bool], SearchResponse]
PreviewCallable = Callable[[RegistryEntry], str]
DoctorCallable = Callable[[], DoctorReport]
LoadBundlesCallable = Callable[[], tuple[list[CuratedBundle], list[str]]]
InstallCallable = Callable[[str, list[str] | None, SecretPrompt | None], InstallResult]
InstallBundleCallable = Callable[
    [str, list[str] | None, SecretPrompt | None],
    BundleInstallResult,
]
DetectedClientsCallable = Callable[[], list[str]]

SUPPORTED_CLIENTS: tuple[tuple[str, str], ...] = (
    ("cursor", "Cursor"),
    ("claude", "Claude Desktop"),
    ("antigravity", "Antigravity"),
)


@dataclass
class InstallSelection:
    clients: list[str]
    secrets: dict[str, str]


def _default_detected_clients() -> list[str]:
    return [adapter.client_name for adapter in detect_installed_adapters()]


def _default_install_bundle(
    source: str,
    target_clients: list[str] | None = None,
    secret_prompt: SecretPrompt | None = None,
) -> BundleInstallResult:
    return install_bundle(
        source,
        target_clients=target_clients,
        confirm=lambda _: True,
        secret_prompt=secret_prompt,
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

    env_text = ", ".join(manifest.required_env) if manifest.required_env else "none"
    lines.append(f"\nRequired Env: {env_text}")
    return "\n".join(lines)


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
    #install-body {
        height: 1fr;
    }
    #install-summary {
        margin-bottom: 1;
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
    ) -> None:
        super().__init__()
        self._title = title
        self._summary_text = summary_text
        self._detected_clients = set(detected_clients)
        self._required_env = required_env

    def compose(self) -> ComposeResult:
        with Vertical(id="install-dialog"):
            yield Label(self._title, id="install-title")
            with VerticalScroll(id="install-body"):
                yield Static(self._summary_text, id="install-summary")
                yield Label("Select target AI clients:")
                for client_id, client_label in SUPPORTED_CLIENTS:
                    yield Checkbox(
                        client_label,
                        value=client_id in self._detected_clients,
                        id=f"client-{client_id}",
                    )
                if self._required_env:
                    yield Label("Required environment variables:")
                    for env_key in self._required_env:
                        yield Label(env_key)
                        yield Input(
                            placeholder=f"Enter value for {env_key}",
                            password=True,
                            id=f"env-{env_key}",
                        )
            with Horizontal(id="install-buttons"):
                yield Button("Confirm & Install", variant="primary", id="confirm-install")
                yield Button("Cancel", id="cancel-install")

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel-install":
            self.dismiss(None)
            return
        if event.button.id == "confirm-install":
            selected_clients = [
                client_id
                for client_id, _ in SUPPORTED_CLIENTS
                if self.query_one(f"#client-{client_id}", Checkbox).value
            ]
            secrets = {
                env_key: self.query_one(f"#env-{env_key}", Input).value
                for env_key in self._required_env
            }
            self.dismiss(InstallSelection(clients=selected_clients, secrets=secrets))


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
        Binding("d", "run_doctor", "Doctor"),
        Binding("r", "refresh_cache", "Refresh"),
        Binding("q", "quit", "Quit"),
    ]

    DEFAULT_CSS = """
    #search-input {
        margin: 1 1 0 1;
    }
    #discover-split, #bundles-split {
        height: 1fr;
        margin: 1;
    }
    #results-list, #bundles-list {
        width: 45%;
        border: round $primary;
        margin-right: 1;
    }
    #preview-pane, #bundle-preview-pane {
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
            detected_clients_fn if detected_clients_fn is not None else _default_detected_clients
        )
        self._initial_query = initial_query
        self._all_entries: list[RegistryEntry] = []
        self._visible_entries: list[RegistryEntry] = []
        self._curated_bundles: list[CuratedBundle] = []
        self._readme_cache: dict[str, str] = {}

    def compose(self) -> ComposeResult:
        yield Header()
        with TabbedContent(id="main-tabs"):
            with TabPane("Discover", id="discover-tab"):
                yield Input(
                    placeholder="Search MCP servers, plugins, and skills (press Enter to query)...",
                    id="search-input",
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
        yield Static("Ready.", id="status-bar")
        yield Footer()

    def on_mount(self) -> None:
        self._execute_search(self._initial_query, bypass_cache=False)
        self._load_curated_bundles()
        self.query_one("#search-input", Input).focus()

    def _set_status(self, message: str) -> None:
        self.query_one("#status-bar", Static).update(message)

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
        readme_text = self._readme_cache.get(entry.name)
        if readme_text is None:
            try:
                readme_text = self._preview_fn(entry)
            except Exception:
                readme_text = entry.description or "Preview unavailable."
            self._readme_cache[entry.name] = readme_text
        self.query_one("#preview-content", Static).update(
            _format_entry_preview(entry, readme_text)
        )

    def _execute_search(self, query: str, bypass_cache: bool) -> None:
        effective_query = query.strip() or self._initial_query
        try:
            response = self._search_fn(effective_query, 20, bypass_cache)
        except Exception as exc:
            self._all_entries = []
            self._render_results([])
            self._set_status(f"Warning: search failed ({exc})")
            return

        self._all_entries = response.results
        self._render_results(response.results)

        if response.warnings:
            warning_summary = " | ".join(response.warnings)
            self._set_status(
                f"Loaded {len(response.results)} results with warnings: {warning_summary}"
            )
        else:
            self._set_status(
                f"Loaded {len(response.results)} results for '{effective_query}'."
            )

    def _load_curated_bundles(self) -> None:
        try:
            bundles, warnings = self._load_bundles_fn()
        except Exception as exc:
            self._curated_bundles = []
            self._set_status(f"Warning: unable to load curated bundles ({exc})")
            return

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

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id != "search-input":
            return
        needle = event.value.strip().lower()
        if not needle:
            self._render_results(self._all_entries)
            return
        filtered = [
            entry
            for entry in self._all_entries
            if needle in entry.name.lower()
            or needle in entry.description.lower()
            or needle in entry.transport.lower()
            or needle in entry.item_type.lower()
        ]
        self._render_results(filtered)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "search-input":
            return
        self._execute_search(event.value, bypass_cache=False)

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

    def action_install_selected(self) -> None:
        active_tab = self.query_one("#main-tabs", TabbedContent).active
        detected = self._detected_clients_fn()

        if active_tab == "bundles-tab":
            curated = self._selected_bundle()
            if curated is None:
                self._set_status("Select a curated bundle first.")
                return
            summary = _format_bundle_preview(curated)

            def on_bundle_confirm(selection: InstallSelection | None) -> None:
                if selection is None:
                    self._set_status(f"Cancelled install of bundle '{curated.manifest.name}'.")
                    return
                if not selection.clients:
                    self._set_status("No target clients selected.")
                    return

                def prompt_secret(_: str, key: str) -> str:
                    return selection.secrets.get(key, "")

                try:
                    result = self._install_bundle_fn(
                        curated.source,
                        selection.clients,
                        prompt_secret,
                    )
                    self._set_status(
                        f"Installed bundle '{result.name}' to {', '.join(result.synced_clients)}."
                    )
                except Exception as exc:
                    self._set_status(f"Bundle install failed: {exc}")

            self.push_screen(
                InstallModal(
                    title=f"Install Bundle: {curated.manifest.name}",
                    summary_text=summary,
                    detected_clients=detected,
                    required_env=curated.manifest.required_env,
                ),
                callback=on_bundle_confirm,
            )
            return

        entry = self._selected_entry()
        if entry is None:
            self._set_status("Select a search result first.")
            return

        source = entry.url or entry.name
        summary = (
            f"Name: {entry.name}\n"
            f"Type: {entry.item_type} | Transport: {entry.transport}\n"
            f"Source: {source}"
        )

        def on_entry_confirm(selection: InstallSelection | None) -> None:
            if selection is None:
                self._set_status(f"Cancelled install of '{entry.name}'.")
                return
            if not selection.clients:
                self._set_status("No target clients selected.")
                return

            def prompt_secret(_: str, key: str) -> str:
                return selection.secrets.get(key, "")

            try:
                result = self._install_fn(source, selection.clients, prompt_secret)
                self._set_status(
                    f"Installed '{result.name}' to {', '.join(result.synced_clients)}."
                )
            except Exception as exc:
                self._set_status(f"Install failed: {exc}")

        self.push_screen(
            InstallModal(
                title=f"Install {entry.item_type}: {entry.name}",
                summary_text=summary,
                detected_clients=detected,
                required_env=entry.required_env,
            ),
            callback=on_entry_confirm,
        )

    def action_run_doctor(self) -> None:
        try:
            report = self._doctor_fn()
        except Exception as exc:
            self._set_status(f"Doctor check failed: {exc}")
            return
        self.push_screen(DoctorModal(report))

    def action_refresh_cache(self) -> None:
        self._readme_cache.clear()
        current_query = self.query_one("#search-input", Input).value
        self._execute_search(current_query, bypass_cache=True)
        self._load_curated_bundles()


def launch_tui() -> None:
    AgentPmApp().run()


__all__: list[str] = [
    "AgentPmApp",
    "DoctorModal",
    "InstallModal",
    "InstallSelection",
    "launch_tui",
]
