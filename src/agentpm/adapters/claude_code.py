from pathlib import Path

from agentpm.adapters.base import ClientAdapter
from agentpm.models import InstallScope


class ClaudeCodeAdapter(ClientAdapter):
    client_name: str = "claude-code"
    display_name: str = "Claude Code"

    def resolve_config_path(
        self,
        scope: InstallScope,
        platform_name: str,
        home_dir: Path,
        project_dir: Path | None = None,
    ) -> Path:
        _ = platform_name
        if scope == "project":
            base = project_dir if project_dir is not None else Path.cwd()
            return base / ".mcp.json"
        return home_dir / ".claude.json"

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
            return base / ".claude" / "skills"
        return home_dir / ".claude" / "skills"

    def is_installed(self) -> bool:
        if self._custom_config_path and self._config_path is not None:
            return self._config_path.exists()
        if self._scope == "project":
            base = self._project_dir if self._project_dir is not None else Path.cwd()
            return (base / ".mcp.json").exists() or (base / ".claude").exists()
        return (self._home_dir / ".claude.json").exists() or (self._home_dir / ".claude").exists()


__all__: list[str] = ["ClaudeCodeAdapter"]
