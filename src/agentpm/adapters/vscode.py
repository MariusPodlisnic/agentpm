import os
from pathlib import Path

from agentpm.adapters.base import ClientAdapter
from agentpm.models import InstallScope


class VsCodeAdapter(ClientAdapter):
    client_name: str = "vscode"
    display_name: str = "VS Code"
    servers_key: str = "servers"

    def format_env_ref(self, env_key: str) -> str:
        return f"${{env:{env_key}}}"

    def resolve_config_path(
        self,
        scope: InstallScope,
        platform_name: str,
        home_dir: Path,
        project_dir: Path | None = None,
    ) -> Path:
        if scope == "project":
            base = project_dir if project_dir is not None else Path.cwd()
            return base / ".vscode" / "mcp.json"
        if platform_name == "darwin":
            return (
                home_dir
                / "Library"
                / "Application Support"
                / "Code"
                / "User"
                / "mcp.json"
            )
        if platform_name == "win32":
            appdata = os.environ.get("APPDATA") if not self._custom_home else None
            base = Path(appdata) if appdata else home_dir / "AppData" / "Roaming"
            return base / "Code" / "User" / "mcp.json"
        return home_dir / ".config" / "Code" / "User" / "mcp.json"

    def resolve_skills_dir(
        self,
        scope: InstallScope,
        platform_name: str,
        home_dir: Path,
        project_dir: Path | None = None,
    ) -> Path:
        _ = platform_name
        if scope == "project":
            base = project_dir if project_dir is not None else Path.cwd()
            return base / ".github" / "skills"
        return home_dir / ".copilot" / "skills"

    def is_installed(self) -> bool:
        if self._custom_config_path and self._config_path is not None:
            return self._config_path.exists() or self._config_path.parent.exists()
        if self._scope == "project":
            base = self._project_dir if self._project_dir is not None else Path.cwd()
            return (
                (base / ".vscode" / "mcp.json").exists()
                or (base / ".vscode").exists()
                or (base / ".github" / "skills").exists()
            )
        return (
            self._config_path is not None
            and (self._config_path.exists() or self._config_path.parent.exists())
        ) or (self._home_dir / ".copilot" / "skills").exists()


__all__: list[str] = ["VsCodeAdapter"]
