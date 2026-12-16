from pathlib import Path

from agentpm.adapters.base import ClientAdapter
from agentpm.models import InstallScope


class CursorAdapter(ClientAdapter):
    client_name: str = "cursor"
    display_name: str = "Cursor"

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
            return base / ".cursor" / "mcp.json"
        return home_dir / ".cursor" / "mcp.json"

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
            return base / ".cursor" / "skills"
        return home_dir / ".cursor" / "skills"


__all__: list[str] = ["CursorAdapter"]
