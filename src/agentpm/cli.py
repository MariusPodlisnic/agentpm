import inspect
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Literal

import typer
from rich.console import Console
from rich.table import Table

from agentpm.adapters import (
    BackupNotFoundError,
    ConfigFormatError,
    resolve_target_adapters,
    resolve_target_adapters_with_warnings,
)
from agentpm.models import (
    BundleManifest,
    DoctorReport,
    InstallScope,
    RollbackClientResult,
    SearchItemFilter,
)
from agentpm.services.bundles import (
    DEFAULT_BUNDLE_FILENAME,
    BundleError,
    activate_bundle,
    export_bundle,
    install_bundle,
    is_curated_bundle_name,
    list_bundles,
)
from agentpm.services.doctor import DEFAULT_HANDSHAKE_TIMEOUT_SECONDS, run_doctor
from agentpm.services.installer import (
    InstallError,
    install_plugin,
    list_installed,
    uninstall_plugin,
)
from agentpm.services.registry import search_registry
from agentpm.services.validator import validate_plugin
from agentpm.ui.app import launch_tui

app = typer.Typer(
    name="agentpm",
    help="Package manager and validator for Agent Plugins and MCP servers.",
    invoke_without_command=True,
)
bundle_app = typer.Typer(
    name="bundle",
    help="Export, install, and switch shareable Agent Plugin bundles.",
    no_args_is_help=True,
)
app.add_typer(bundle_app, name="bundle")
console = Console()


def _parse_client_list(raw_clients: str | None) -> list[str] | None:
    if raw_clients is None:
        return None
    clients = [client.strip() for client in raw_clients.split(",") if client.strip()]
    return clients if clients else None


def _prompt_secret_env(server_name: str, env_key: str) -> str:
    return str(
        typer.prompt(
            f"Enter secret value for {env_key} (server '{server_name}')",
            hide_input=True,
        )
    )


def _collect_bundle_skill_names(bundle: BundleManifest) -> list[str]:
    return list(dict.fromkeys([*bundle.skills, *(entry.name for entry in bundle.skill_sources)]))


def _preview_bundle(bundle: BundleManifest) -> None:
    table = Table(title=f"Bundle Preview: {bundle.name} (v{bundle.version})")
    table.add_column("MCP Server", style="cyan")
    table.add_column("Transport", style="magenta", no_wrap=True)
    table.add_column("Command / URL", style="green")
    table.add_column("Required Env", style="yellow")

    for server_name, server in bundle.mcp_servers.items():
        if server.transport == "stdio":
            target = " ".join(filter(None, [server.command, *server.args]))
        else:
            target = server.url or ""
        env_list = ", ".join(server.required_env) if server.required_env else "none"
        table.add_row(server_name, server.transport, target, env_list)

    if bundle.mcp_servers:
        console.print(table)
    else:
        console.print(f"[cyan]Bundle '{bundle.name}' contains no MCP servers.[/cyan]")

    if bundle.plugins:
        plugin_names = ", ".join(plugin.name for plugin in bundle.plugins)
        console.print(f"[cyan]Plugins:[/cyan] {plugin_names}")

    skill_names = _collect_bundle_skill_names(bundle)
    if skill_names:
        console.print(f"[cyan]Skills:[/cyan] {', '.join(skill_names)}")

    if bundle.prerequisites:
        prereqs = ", ".join(prereq.command for prereq in bundle.prerequisites)
        console.print(f"[cyan]Prerequisites:[/cyan] {prereqs}")

    if bundle.port_checks:
        ports = ", ".join(f"{chk.name} ({chk.host}:{chk.port})" for chk in bundle.port_checks)
        console.print(f"[cyan]Port Checks:[/cyan] {ports}")

    if bundle.required_env:
        console.print(f"[yellow]Required env vars:[/yellow] {', '.join(bundle.required_env)}")


def _confirm_bundle_install(bundle: BundleManifest) -> bool:
    return bool(
        typer.confirm(
            f"Install bundle '{bundle.name}' and write MCP servers to client configs?",
            default=False,
        )
    )


def _render_doctor_report(report: DoctorReport) -> None:
    if not report.checks:
        console.print("[yellow]No configured MCP servers or installed skills found.[/yellow]")
        return

    table = Table(title="AgentPM Doctor Diagnostics")
    table.add_column("Status", no_wrap=True)
    table.add_column("Category", style="cyan", no_wrap=True)
    table.add_column("Target", style="magenta")
    table.add_column("Details")

    for check in report.checks:
        if check.status == "pass":
            status_cell = "[green]PASS[/green]"
        elif check.status == "warn":
            status_cell = "[yellow]WARN[/yellow]"
        else:
            status_cell = "[red]FAIL[/red]"
        table.add_row(status_cell, check.category, check.target, check.detail)

    console.print(table)
    console.print(
        f"Summary: [green]{report.passed_count} passed[/green], "
        f"[red]{report.failed_count} failed[/red]"
    )

    if report.has_failures:
        raise typer.Exit(code=1)


def _accepts_kwarg(fn: Callable[..., object], kwarg: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return kwarg in params or any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
    )


def _run_verify(
    synced_clients: list[str],
    target_clients: list[str] | None,
    scope: Literal["global", "project", "all"] = "all",
) -> None:
    clients_arg = synced_clients or target_clients
    try:
        if scope != "all" and _accepts_kwarg(run_doctor, "scope"):
            report = run_doctor(target_clients=clients_arg, scope=scope)
        else:
            report = run_doctor(target_clients=clients_arg)
    except ValueError as exc:
        console.print(f"[red]Doctor verification failed: {exc}[/red]")
        raise typer.Exit(code=1) from exc
    _render_doctor_report(report)


def _run_bundle_install(
    source: str,
    target_clients: list[str] | None,
    *,
    scope: InstallScope = "global",
    write_secrets: bool = False,
    verify: bool = False,
) -> None:
    effective_write_secrets: bool | None = (
        True if write_secrets else (False if scope == "project" else None)
    )
    try:
        if scope == "global" and not write_secrets:
            result = install_bundle(
                source,
                target_clients=target_clients,
                preview=_preview_bundle,
                confirm=_confirm_bundle_install,
                secret_prompt=_prompt_secret_env,
            )
        else:
            result = install_bundle(
                source,
                target_clients=target_clients,
                preview=_preview_bundle,
                confirm=_confirm_bundle_install,
                secret_prompt=_prompt_secret_env,
                scope=scope,
                write_secrets=effective_write_secrets,
            )
    except (BundleError, InstallError, ConfigFormatError, ValueError) as exc:
        console.print(f"[red]Bundle install failed: {exc}[/red]")
        raise typer.Exit(code=1) from exc

    if result.cancelled:
        console.print(f"[yellow]Cancelled installation of bundle '{result.name}'.[/yellow]")
        return

    summary = Table(title=f"Installed Bundle: {result.name}")
    summary.add_column("Field", style="cyan", no_wrap=True)
    summary.add_column("Value", style="green")
    summary.add_row("Scope", result.scope)
    summary.add_row(
        "MCP Servers",
        ", ".join(result.synced_servers) if result.synced_servers else "none",
    )
    summary.add_row(
        "Skills",
        ", ".join(result.synced_skills) if result.synced_skills else "none",
    )
    summary.add_row(
        "Synced Clients",
        ", ".join(result.synced_clients) if result.synced_clients else "none",
    )
    if result.backups:
        summary.add_row(
            "Backups",
            ", ".join(str(path) for path in result.backups.values()),
        )
    console.print(summary)

    for warning in result.warnings:
        console.print(f"[yellow]Warning: {warning}[/yellow]")

    if result.post_install_notes:
        console.print("[cyan]Post-install notes:[/cyan]")
        for note in result.post_install_notes:
            console.print(f"  - {note}")

    if verify:
        _run_verify(result.synced_clients, target_clients, scope=scope)


@app.callback()
def main(ctx: typer.Context) -> None:
    if ctx.invoked_subcommand is None:
        launch_tui()


@app.command()
def validate(
    path: Annotated[
        Path,
        typer.Argument(help="Path to a local Agent Plugin directory."),
    ],
) -> None:
    result = validate_plugin(path)

    if not result.is_valid:
        table = Table(title=f"Validation Failed: {result.plugin_root}")
        table.add_column("Path", style="cyan", no_wrap=True)
        table.add_column("Error", style="red")
        for issue in result.errors:
            table.add_row(issue.path, issue.message)
        console.print(table)
        raise typer.Exit(code=1)

    plugin_name = result.manifest.name if result.manifest is not None else result.plugin_root.name
    mcp_count = len(result.mcp_config.mcp_servers) if result.mcp_config is not None else 0

    summary = Table(title=f"Valid Plugin: {plugin_name}")
    summary.add_column("Component", style="cyan", no_wrap=True)
    summary.add_column("Details", style="green")
    summary.add_row("Manifest", "plugin.json")
    summary.add_row("Skills", str(len(result.skills)))
    summary.add_row("MCP Servers", str(mcp_count))
    console.print(summary)


@app.command()
def search(
    query: Annotated[
        str,
        typer.Argument(help="Search query for MCP servers, skills, plugins, and bundles."),
    ],
    limit: Annotated[
        int,
        typer.Option("--limit", "-n", min=1, max=100, help="Maximum results per source."),
    ] = 20,
    no_cache: Annotated[
        bool,
        typer.Option("--no-cache", help="Bypass the local GitHub search cache."),
    ] = False,
    item_type: Annotated[
        SearchItemFilter,
        typer.Option(
            "--type",
            help="Filter results by type (all, mcp, skill, plugin, bundle).",
        ),
    ] = "all",
) -> None:
    response = search_registry(
        query,
        limit=limit,
        bypass_cache=no_cache,
        item_type=item_type,
    )

    if response.results:
        table = Table(title=f"Search Results: {response.query}")
        table.add_column("Name", style="cyan")
        table.add_column("Type", style="magenta", no_wrap=True)
        table.add_column("Transport", style="green", no_wrap=True)
        table.add_column("Source", style="yellow", no_wrap=True)
        for entry in response.results:
            table.add_row(entry.name, entry.item_type, entry.transport, entry.source)
        console.print(table)
    else:
        console.print(f"[yellow]No results found for '{response.query}'.[/yellow]")

    for warning in response.warnings:
        console.print(f"[yellow]Warning: {warning}[/yellow]")

    if not response.results and response.warnings:
        raise typer.Exit(code=1)


@app.command()
def install(
    name: Annotated[
        str,
        typer.Argument(help="Local plugin path, Git URL, gh:owner/repo, or registry name."),
    ],
    to: Annotated[
        str | None,
        typer.Option(
            "--to",
            help="Comma-separated target clients (e.g. cursor,claude,antigravity).",
        ),
    ] = None,
    scope: Annotated[
        InstallScope,
        typer.Option("--scope", help="Install scope (global or project)."),
    ] = "global",
    write_secrets: Annotated[
        bool,
        typer.Option(
            "--write-secrets",
            help="Write resolved env secrets directly into client configs.",
        ),
    ] = False,
    verify: Annotated[
        bool,
        typer.Option(
            "--verify",
            help="Run agentpm doctor verification after install.",
        ),
    ] = False,
) -> None:
    target_clients = _parse_client_list(to)
    if not Path(name).expanduser().exists() and is_curated_bundle_name(name):
        _run_bundle_install(
            name,
            target_clients=target_clients,
            scope=scope,
            write_secrets=write_secrets,
            verify=verify,
        )
        return

    effective_write_secrets: bool | None = (
        True if write_secrets else (False if scope == "project" else None)
    )
    try:
        result = install_plugin(
            name,
            target_clients=target_clients,
            secret_prompt=_prompt_secret_env,
            scope=scope,
            write_secrets=effective_write_secrets,
        )
    except (InstallError, ConfigFormatError, ValueError) as exc:
        console.print(f"[red]Install failed: {exc}[/red]")
        raise typer.Exit(code=1) from exc

    summary = Table(title=f"Installed Plugin: {result.name}")
    summary.add_column("Field", style="cyan", no_wrap=True)
    summary.add_column("Value", style="green")
    summary.add_row("Scope", result.scope)
    summary.add_row("Plugin Root", str(result.install_path))
    summary.add_row("Plugin Data", str(result.data_path))
    summary.add_row(
        "MCP Servers",
        ", ".join(result.synced_servers) if result.synced_servers else "none",
    )
    summary.add_row(
        "Skills",
        ", ".join(result.synced_skills) if result.synced_skills else "none",
    )
    summary.add_row(
        "Synced Clients",
        ", ".join(result.synced_clients) if result.synced_clients else "none",
    )
    if result.backups:
        summary.add_row(
            "Backups",
            ", ".join(str(path) for path in result.backups.values()),
        )
    console.print(summary)

    for warning in result.warnings:
        console.print(f"[yellow]Warning: {warning}[/yellow]")

    if verify:
        _run_verify(result.synced_clients, target_clients, scope=scope)


@app.command()
def uninstall(
    name: Annotated[
        str,
        typer.Argument(help="Installed plugin name to remove."),
    ],
    from_clients: Annotated[
        str | None,
        typer.Option(
            "--from",
            help="Comma-separated target clients to remove MCP servers from.",
        ),
    ] = None,
    scope: Annotated[
        InstallScope,
        typer.Option("--scope", help="Install scope (global or project)."),
    ] = "global",
) -> None:
    target_clients = _parse_client_list(from_clients)
    try:
        result = uninstall_plugin(name, target_clients=target_clients, scope=scope)
    except (InstallError, ConfigFormatError, ValueError) as exc:
        console.print(f"[red]Uninstall failed: {exc}[/red]")
        raise typer.Exit(code=1) from exc

    summary = Table(title=f"Uninstalled Plugin: {result.name}")
    summary.add_column("Field", style="cyan", no_wrap=True)
    summary.add_column("Value", style="green")
    summary.add_row("Files Removed", "yes" if result.removed_files else "no")
    if result.removed_servers:
        removed_desc = ", ".join(
            f"{client}: {', '.join(servers)}"
            for client, servers in result.removed_servers.items()
        )
        summary.add_row("Removed Servers", removed_desc)
    else:
        summary.add_row("Removed Servers", "none")
    if result.removed_skills:
        skills_desc = ", ".join(
            f"{client}: {', '.join(skills)}"
            for client, skills in result.removed_skills.items()
        )
        summary.add_row("Removed Skills", skills_desc)
    else:
        summary.add_row("Removed Skills", "none")
    if result.backups:
        summary.add_row(
            "Backups",
            ", ".join(str(path) for path in result.backups.values()),
        )
    console.print(summary)


@app.command("list")
def list_installed_cmd(
    scope: Annotated[
        Literal["global", "project", "all"],
        typer.Option(
            "--scope",
            help="Filter installed plugins by scope (global, project, or all).",
        ),
    ] = "all",
) -> None:
    try:
        records = list_installed(scope=scope)
    except ValueError as exc:
        console.print(f"[red]List failed: {exc}[/red]")
        raise typer.Exit(code=1) from exc

    if not records:
        console.print("[yellow]No plugins installed.[/yellow]")
        return

    table = Table(title="Installed Plugins")
    table.add_column("Name", style="cyan")
    table.add_column("Scope", style="magenta", no_wrap=True)
    table.add_column("Servers", style="green")
    table.add_column("Skills", style="blue")
    table.add_column("Clients", style="yellow")
    for record in records:
        servers = ", ".join(record.server_names) if record.server_names else "none"
        skills = ", ".join(record.skill_names) if record.skill_names else "none"
        clients = ", ".join(record.clients) if record.clients else "none"
        table.add_row(record.name, record.scope, servers, skills, clients)
    console.print(table)


@bundle_app.command("export")
def bundle_export(
    name: Annotated[
        str,
        typer.Option("--name", "-n", help="Name for the exported bundle."),
    ],
    output: Annotated[
        Path,
        typer.Option("--output", "-o", help="Output path for agentpm-bundle.json."),
    ] = Path(DEFAULT_BUNDLE_FILENAME),
    clients: Annotated[
        str | None,
        typer.Option("--clients", help="Comma-separated clients to export from."),
    ] = None,
    scope: Annotated[
        InstallScope,
        typer.Option("--scope", help="Install scope (global or project)."),
    ] = "global",
) -> None:
    parsed_clients = _parse_client_list(clients)
    try:
        if scope == "global":
            adapters = resolve_target_adapters(parsed_clients)
            bundle = export_bundle(adapters, name, output)
        else:
            adapters, warnings = resolve_target_adapters_with_warnings(
                parsed_clients,
                scope=scope,
            )
            for warning in warnings:
                console.print(f"[yellow]Warning: {warning}[/yellow]")
            bundle = export_bundle(adapters, name, output, scope=scope)
    except (BundleError, ConfigFormatError, ValueError) as exc:
        console.print(f"[red]Bundle export failed: {exc}[/red]")
        raise typer.Exit(code=1) from exc

    summary = Table(title=f"Exported Bundle: {bundle.name}")
    summary.add_column("Field", style="cyan", no_wrap=True)
    summary.add_column("Value", style="green")
    summary.add_row("Scope", scope)
    summary.add_row("Output File", str(output))
    summary.add_row("MCP Servers", str(len(bundle.mcp_servers)))
    summary.add_row("Plugins", str(len(bundle.plugins)))
    summary.add_row("Skills", str(len(_collect_bundle_skill_names(bundle))))
    summary.add_row(
        "Required Env",
        ", ".join(bundle.required_env) if bundle.required_env else "none",
    )
    console.print(summary)


@bundle_app.command("install")
def bundle_install(
    source: Annotated[
        str,
        typer.Argument(help="Local bundle path, gh:owner/repo, or GitHub Gist URL."),
    ],
    to: Annotated[
        str | None,
        typer.Option(
            "--to",
            help="Comma-separated target clients (e.g. cursor,claude,antigravity).",
        ),
    ] = None,
    scope: Annotated[
        InstallScope,
        typer.Option("--scope", help="Install scope (global or project)."),
    ] = "global",
    write_secrets: Annotated[
        bool,
        typer.Option(
            "--write-secrets",
            help="Write resolved env secrets directly into client configs.",
        ),
    ] = False,
    verify: Annotated[
        bool,
        typer.Option(
            "--verify",
            help="Run agentpm doctor verification after install.",
        ),
    ] = False,
) -> None:
    _run_bundle_install(
        source,
        target_clients=_parse_client_list(to),
        scope=scope,
        write_secrets=write_secrets,
        verify=verify,
    )


@bundle_app.command("use")
def bundle_use(
    name: Annotated[
        str,
        typer.Argument(help="Installed bundle name to activate."),
    ],
    scope: Annotated[
        InstallScope,
        typer.Option("--scope", help="Install scope (global or project)."),
    ] = "global",
) -> None:
    try:
        result = activate_bundle(name) if scope == "global" else activate_bundle(name, scope=scope)
    except (BundleError, ConfigFormatError, ValueError) as exc:
        console.print(f"[red]Bundle switch failed: {exc}[/red]")
        raise typer.Exit(code=1) from exc

    summary = Table(title=f"Active Bundle: {result.active_bundle}")
    summary.add_column("Field", style="cyan", no_wrap=True)
    summary.add_column("Value", style="green")
    summary.add_row("Scope", scope)
    summary.add_row(
        "Deactivated",
        ", ".join(result.deactivated_bundles) if result.deactivated_bundles else "none",
    )
    summary.add_row(
        "Updated Clients",
        ", ".join(result.updated_clients) if result.updated_clients else "none",
    )
    console.print(summary)


@bundle_app.command("list")
def bundle_list(
    scope: Annotated[
        InstallScope,
        typer.Option("--scope", help="Install scope (global or project)."),
    ] = "global",
) -> None:
    try:
        lock = list_bundles() if scope == "global" else list_bundles(scope=scope)
    except ValueError as exc:
        console.print(f"[red]Bundle list failed: {exc}[/red]")
        raise typer.Exit(code=1) from exc

    if not lock.bundles:
        console.print("[yellow]No bundles installed.[/yellow]")
        return

    table = Table(title="Installed Bundles")
    table.add_column("Name", style="cyan")
    table.add_column("Scope", style="blue", no_wrap=True)
    table.add_column("Status", style="magenta", no_wrap=True)
    table.add_column("Servers", style="green")
    table.add_column("Skills", style="cyan")
    table.add_column("Clients", style="yellow")
    for entry in lock.bundles.values():
        status = "active" if entry.active else "inactive"
        servers = ", ".join(entry.server_names) if entry.server_names else "none"
        skills = ", ".join(entry.skill_names) if entry.skill_names else "none"
        clients = ", ".join(entry.clients) if entry.clients else "none"
        table.add_row(entry.name, entry.scope, status, servers, skills, clients)
    console.print(table)


@app.command()
def doctor(
    clients: Annotated[
        str | None,
        typer.Option("--clients", help="Comma-separated clients to diagnose."),
    ] = None,
    scope: Annotated[
        Literal["global", "project", "all"],
        typer.Option("--scope", help="Diagnostic scope (global, project, or all)."),
    ] = "all",
    timeout: Annotated[
        float,
        typer.Option(
            "--timeout",
            min=0.5,
            max=30.0,
            help="Timeout in seconds for stdio JSON-RPC initialize handshakes.",
        ),
    ] = DEFAULT_HANDSHAKE_TIMEOUT_SECONDS,
) -> None:
    parsed_clients = _parse_client_list(clients)
    try:
        if scope == "all":
            report = run_doctor(
                target_clients=parsed_clients,
                handshake_timeout=timeout,
            )
        else:
            report = run_doctor(
                target_clients=parsed_clients,
                scope=scope,
                handshake_timeout=timeout,
            )
    except ValueError as exc:
        console.print(f"[red]Doctor failed: {exc}[/red]")
        raise typer.Exit(code=1) from exc

    _render_doctor_report(report)


@app.command()
def rollback(
    clients: Annotated[
        str | None,
        typer.Option("--clients", help="Comma-separated clients to roll back."),
    ] = None,
    scope: Annotated[
        InstallScope,
        typer.Option("--scope", help="Config scope to roll back (global or project)."),
    ] = "global",
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Confirm rollback without prompting."),
    ] = False,
) -> None:
    target_clients = _parse_client_list(clients)
    try:
        adapters, warnings = resolve_target_adapters_with_warnings(
            target_clients,
            scope=scope,
        )
    except ValueError as exc:
        console.print(f"[red]Rollback failed: {exc}[/red]")
        raise typer.Exit(code=1) from exc

    for warning in warnings:
        console.print(f"[yellow]Warning: {warning}[/yellow]")

    if not adapters:
        console.print("[red]No matching clients found to roll back.[/red]")
        raise typer.Exit(code=1)

    if not yes:
        client_names = ", ".join(adapter.client_name for adapter in adapters)
        confirmed = typer.confirm(
            f"Restore .bak config and skill backups for {client_names} ({scope} scope)?",
            default=False,
        )
        if not confirmed:
            console.print("[yellow]Rollback cancelled.[/yellow]")
            return

    results: list[RollbackClientResult] = []
    missing_messages: list[str] = []
    for adapter in adapters:
        try:
            results.append(adapter.rollback())
        except BackupNotFoundError as exc:
            missing_messages.append(str(exc))
        except (ConfigFormatError, OSError, ValueError) as exc:
            console.print(f"[red]Rollback failed: {exc}[/red]")
            raise typer.Exit(code=1) from exc

    if not results:
        for message in missing_messages:
            console.print(f"[red]{message}[/red]")
        if not missing_messages:
            console.print("[red]No config or skill backups found.[/red]")
        raise typer.Exit(code=1)

    for message in missing_messages:
        console.print(f"[yellow]{message}[/yellow]")

    table = Table(title=f"Rollback Summary ({scope})")
    table.add_column("Client", style="cyan", no_wrap=True)
    table.add_column("Restored Config", style="green")
    table.add_column("Restored Skills", style="yellow")
    for item in results:
        config_cell = str(item.restored_config) if item.restored_config is not None else "none"
        skills_cell = ", ".join(item.restored_skills) if item.restored_skills else "none"
        table.add_row(item.client, config_cell, skills_cell)
    console.print(table)


__all__: list[str] = [
    "app",
    "bundle_app",
    "bundle_export",
    "bundle_install",
    "bundle_list",
    "bundle_use",
    "doctor",
    "install",
    "list_installed_cmd",
    "main",
    "rollback",
    "search",
    "uninstall",
    "validate",
]
