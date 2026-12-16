from pathlib import Path

from agentpm.adapters.base import ClientAdapter


class CursorAdapter(ClientAdapter):
    client_name: str = "cursor"
    display_name: str = "Cursor"

    def resolve_default_config_path(self, platform_name: str, home_dir: Path) -> Path:
        _ = platform_name
        return home_dir / ".cursor" / "mcp.json"


__all__: list[str] = ["CursorAdapter"]
