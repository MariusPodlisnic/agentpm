from pathlib import Path

from agentpm.adapters.antigravity import AntigravityAdapter
from agentpm.adapters.base import BackupNotFoundError, ClientAdapter, ConfigFormatError
from agentpm.adapters.claude import ClaudeAdapter
from agentpm.adapters.claude_code import ClaudeCodeAdapter
from agentpm.adapters.cursor import CursorAdapter
from agentpm.adapters.vscode import VsCodeAdapter
from agentpm.models import InstallScope

ADAPTER_CLASSES: dict[str, type[ClientAdapter]] = {
    "cursor": CursorAdapter,
    "claude": ClaudeAdapter,
    "claude-code": ClaudeCodeAdapter,
    "vscode": VsCodeAdapter,
    "antigravity": AntigravityAdapter,
}


def get_adapter(
    client_name: str,
    platform_name: str | None = None,
    home_dir: Path | None = None,
    scope: InstallScope = "global",
    project_dir: Path | None = None,
) -> ClientAdapter:
    normalized = client_name.strip().lower()
    adapter_cls = ADAPTER_CLASSES.get(normalized)
    if adapter_cls is None:
        supported = ", ".join(sorted(ADAPTER_CLASSES.keys()))
        raise ValueError(f"Unknown client '{client_name}'. Supported clients: {supported}")
    return adapter_cls(
        platform_name=platform_name,
        home_dir=home_dir,
        scope=scope,
        project_dir=project_dir,
    )


def get_all_adapters(
    platform_name: str | None = None,
    home_dir: Path | None = None,
    scope: InstallScope = "global",
    project_dir: Path | None = None,
) -> list[ClientAdapter]:
    return [
        adapter_cls(
            platform_name=platform_name,
            home_dir=home_dir,
            scope=scope,
            project_dir=project_dir,
        )
        for adapter_cls in ADAPTER_CLASSES.values()
    ]


def detect_installed_adapters(
    platform_name: str | None = None,
    home_dir: Path | None = None,
    scope: InstallScope = "global",
    project_dir: Path | None = None,
) -> list[ClientAdapter]:
    if scope == "global":
        return [
            adapter
            for adapter in get_all_adapters(
                platform_name=platform_name,
                home_dir=home_dir,
                scope="global",
                project_dir=project_dir,
            )
            if adapter.is_installed()
        ]

    project_adapters = [
        adapter
        for adapter in get_all_adapters(
            platform_name=platform_name,
            home_dir=home_dir,
            scope="project",
            project_dir=project_dir,
        )
        if adapter.supports_project_scope
    ]
    initialized = [adapter for adapter in project_adapters if adapter.is_installed()]
    if initialized:
        return initialized

    global_detected = {
        adapter.client_name
        for adapter in get_all_adapters(
            platform_name=platform_name,
            home_dir=home_dir,
            scope="global",
        )
        if adapter.supports_project_scope and adapter.is_installed()
    }
    return [adapter for adapter in project_adapters if adapter.client_name in global_detected]


def resolve_target_adapters_with_warnings(
    target_clients: list[str] | None,
    platform_name: str | None = None,
    home_dir: Path | None = None,
    scope: InstallScope = "global",
    project_dir: Path | None = None,
) -> tuple[list[ClientAdapter], list[str]]:
    if target_clients is None:
        return (
            detect_installed_adapters(
                platform_name=platform_name,
                home_dir=home_dir,
                scope=scope,
                project_dir=project_dir,
            ),
            [],
        )

    resolved: list[ClientAdapter] = []
    skipped: list[ClientAdapter] = []
    seen: set[str] = set()
    for client_name in target_clients:
        adapter = get_adapter(
            client_name,
            platform_name=platform_name,
            home_dir=home_dir,
            scope=scope,
            project_dir=project_dir,
        )
        if adapter.client_name in seen:
            continue
        seen.add(adapter.client_name)
        if scope == "project" and not adapter.supports_project_scope:
            skipped.append(adapter)
        else:
            resolved.append(adapter)

    if skipped and not resolved:
        names = ", ".join(adapter.display_name for adapter in skipped)
        raise ValueError(f"{names} does not support project scope")

    warnings = [
        f"Skipping {adapter.display_name} ({adapter.client_name}): does not support project scope"
        for adapter in skipped
    ]
    return resolved, warnings


def resolve_target_adapters(
    target_clients: list[str] | None,
    platform_name: str | None = None,
    home_dir: Path | None = None,
    scope: InstallScope = "global",
    project_dir: Path | None = None,
) -> list[ClientAdapter]:
    adapters, _ = resolve_target_adapters_with_warnings(
        target_clients,
        platform_name=platform_name,
        home_dir=home_dir,
        scope=scope,
        project_dir=project_dir,
    )
    return adapters


__all__: list[str] = [
    "ADAPTER_CLASSES",
    "AntigravityAdapter",
    "BackupNotFoundError",
    "ClaudeAdapter",
    "ClaudeCodeAdapter",
    "ClientAdapter",
    "ConfigFormatError",
    "CursorAdapter",
    "VsCodeAdapter",
    "detect_installed_adapters",
    "get_adapter",
    "get_all_adapters",
    "resolve_target_adapters",
    "resolve_target_adapters_with_warnings",
]
