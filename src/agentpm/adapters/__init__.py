from pathlib import Path

from agentpm.adapters.antigravity import AntigravityAdapter
from agentpm.adapters.base import ClientAdapter, ConfigFormatError
from agentpm.adapters.claude import ClaudeAdapter
from agentpm.adapters.cursor import CursorAdapter

ADAPTER_CLASSES: dict[str, type[ClientAdapter]] = {
    "cursor": CursorAdapter,
    "claude": ClaudeAdapter,
    "antigravity": AntigravityAdapter,
}


def get_adapter(
    client_name: str,
    platform_name: str | None = None,
    home_dir: Path | None = None,
) -> ClientAdapter:
    normalized = client_name.strip().lower()
    adapter_cls = ADAPTER_CLASSES.get(normalized)
    if adapter_cls is None:
        supported = ", ".join(sorted(ADAPTER_CLASSES.keys()))
        raise ValueError(f"Unknown client '{client_name}'. Supported clients: {supported}")
    return adapter_cls(platform_name=platform_name, home_dir=home_dir)


def get_all_adapters(
    platform_name: str | None = None,
    home_dir: Path | None = None,
) -> list[ClientAdapter]:
    return [
        adapter_cls(platform_name=platform_name, home_dir=home_dir)
        for adapter_cls in ADAPTER_CLASSES.values()
    ]


def detect_installed_adapters(
    platform_name: str | None = None,
    home_dir: Path | None = None,
) -> list[ClientAdapter]:
    return [
        adapter
        for adapter in get_all_adapters(platform_name=platform_name, home_dir=home_dir)
        if adapter.is_installed()
    ]


def resolve_target_adapters(
    target_clients: list[str] | None,
    platform_name: str | None = None,
    home_dir: Path | None = None,
) -> list[ClientAdapter]:
    if target_clients is None:
        return detect_installed_adapters(platform_name=platform_name, home_dir=home_dir)
    resolved: list[ClientAdapter] = []
    seen: set[str] = set()
    for client_name in target_clients:
        adapter = get_adapter(client_name, platform_name=platform_name, home_dir=home_dir)
        if adapter.client_name not in seen:
            seen.add(adapter.client_name)
            resolved.append(adapter)
    return resolved


__all__: list[str] = [
    "ADAPTER_CLASSES",
    "AntigravityAdapter",
    "ClaudeAdapter",
    "ClientAdapter",
    "ConfigFormatError",
    "CursorAdapter",
    "detect_installed_adapters",
    "get_adapter",
    "get_all_adapters",
    "resolve_target_adapters",
]
