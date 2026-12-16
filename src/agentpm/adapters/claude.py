import os
from pathlib import Path

from agentpm.adapters.base import ClientAdapter


class ClaudeAdapter(ClientAdapter):
    client_name: str = "claude"
    display_name: str = "Claude Desktop"

    def resolve_default_config_path(self, platform_name: str, home_dir: Path) -> Path:
        if platform_name == "darwin":
            return (
                home_dir
                / "Library"
                / "Application Support"
                / "Claude"
                / "claude_desktop_config.json"
            )
        if platform_name == "win32":
            appdata = os.environ.get("APPDATA") if not self._custom_home else None
            base = Path(appdata) if appdata else home_dir / "AppData" / "Roaming"
            return base / "Claude" / "claude_desktop_config.json"
        return home_dir / ".config" / "Claude" / "claude_desktop_config.json"


__all__: list[str] = ["ClaudeAdapter"]
