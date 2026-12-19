from pathlib import Path

from agentpm.adapters.base import ClientAdapter
from agentpm.models import InstallScope


class AntigravityAdapter(ClientAdapter):
    client_name: str = "antigravity"
    display_name: str = "Antigravity"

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
            return base / ".gemini" / "mcp_config.json"
        return home_dir / ".gemini" / "antigravity" / "mcp_config.json"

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
            return base / ".agents" / "skills"
        return home_dir / ".gemini" / "antigravity" / "skills"

    def is_installed(self) -> bool:
        if self._custom_config_path and self._config_path is not None:
            return self._config_path.exists() or self._config_path.parent.exists()
        if self._scope == "project":
            base = self._project_dir if self._project_dir is not None else Path.cwd()
            return (
                (base / ".gemini" / "mcp_config.json").exists()
                or (base / ".gemini").exists()
                or (base / ".agents").exists()
            )
        return self._config_path is not None and (
            self._config_path.exists() or self._config_path.parent.exists()
        )


__all__: list[str] = ["AntigravityAdapter"]
