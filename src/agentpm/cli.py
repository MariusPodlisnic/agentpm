from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from agentpm.services.registry import search_registry
from agentpm.services.validator import validate_plugin

app = typer.Typer(
    name="agentpm",
    help="Package manager and validator for Agent Plugins and MCP servers.",
    no_args_is_help=True,
)
console = Console()


@app.callback()
def main() -> None:
    pass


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
        typer.Argument(help="Search query for MCP servers, skills, and plugins."),
    ],
    limit: Annotated[
        int,
        typer.Option("--limit", "-n", min=1, max=100, help="Maximum results per source."),
    ] = 20,
    no_cache: Annotated[
        bool,
        typer.Option("--no-cache", help="Bypass the local GitHub search cache."),
    ] = False,
) -> None:
    response = search_registry(query, limit=limit, bypass_cache=no_cache)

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


__all__: list[str] = ["app", "main", "search", "validate"]
