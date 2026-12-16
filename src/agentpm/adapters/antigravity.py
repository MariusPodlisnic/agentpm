from pathlib import Path

from agentpm.adapters.base import ClientAdapter


class AntigravityAdapter(ClientAdapter):
    client_name: str = "antigravity"
    display_name: str = "Antigravity"

    def resolve_default_config_path(self, platform_name: str, home_dir: Path) -> Path:
        _ = platform_name
        return home_dir / ".gemini" / "antigravity" / "mcp_config.json"


__all__: list[str] = ["AntigravityAdapter"]
