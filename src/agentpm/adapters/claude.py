import os
from pathlib import Path

from agentpm.adapters.base import ClientAdapter
from agentpm.models import InstallScope


class ClaudeAdapter(ClientAdapter):
    client_name: str = "claude"
    display_name: str = "Claude Desktop"
    supports_project_scope: bool = False

    def resolve_config_path(
        self,
        scope: InstallScope,
        platform_name: str,
        home_dir: Path,
        project_dir: Path | None = None,
    ) -> Path | None:
        _ = project_dir
        if scope == "project":
            return None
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

    def resolve_skills_dir(
        self,
        scope: InstallScope,
        platform_name: str,
        home_dir: Path,
        project_dir: Path | None = None,
    ) -> Path | None:
        _ = (scope, platform_name, home_dir, project_dir)
        return None


__all__: list[str] = ["ClaudeAdapter"]
