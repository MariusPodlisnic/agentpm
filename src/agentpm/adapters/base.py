import json
import os
import shutil
import sys
import tempfile
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any


class ConfigFormatError(ValueError):
    pass


class ClientAdapter(ABC):
    client_name: str
    display_name: str

    def __init__(
        self,
        config_path: Path | None = None,
        platform_name: str | None = None,
        home_dir: Path | None = None,
    ) -> None:
        self._platform_name = platform_name if platform_name is not None else sys.platform
        self._home_dir = home_dir if home_dir is not None else Path.home()
        self._custom_home = home_dir is not None
        self._config_path = (
            config_path
            if config_path is not None
            else self.resolve_default_config_path(self._platform_name, self._home_dir)
        )

    @abstractmethod
    def resolve_default_config_path(self, platform_name: str, home_dir: Path) -> Path:
        raise NotImplementedError

    @property
    def config_path(self) -> Path:
        return self._config_path

    def is_installed(self) -> bool:
        return self._config_path.exists() or self._config_path.parent.exists()

    def read_config(self) -> dict[str, Any]:
        if not self._config_path.exists():
            return {"mcpServers": {}}
        try:
            raw_text = self._config_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigFormatError(f"Unable to read config {self._config_path}: {exc}") from exc

        try:
            parsed: object = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ConfigFormatError(
                f"Invalid JSON in {self._config_path}: {exc.msg}"
            ) from exc

        if not isinstance(parsed, dict):
            raise ConfigFormatError(f"Config root must be a JSON object: {self._config_path}")

        servers = parsed.get("mcpServers")
        if servers is None:
            parsed["mcpServers"] = {}
        elif not isinstance(servers, dict):
            raise ConfigFormatError(
                f"'mcpServers' must be a JSON object in {self._config_path}"
            )
        return parsed

    def _create_backup(self) -> Path | None:
        if not self._config_path.exists():
            return None
        backup_path = self._config_path.with_name(f"{self._config_path.name}.bak")
        shutil.copy2(self._config_path, backup_path)
        return backup_path

    def _atomic_write(self, data: dict[str, Any]) -> None:
        self._config_path.parent.mkdir(parents=True, exist_ok=True)
        serialized = json.dumps(data, indent=2) + "\n"
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self._config_path.parent,
                suffix=".tmp",
                delete=False,
            ) as handle:
                temp_path = Path(handle.name)
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            temp_path.replace(self._config_path)
        except Exception:
            if temp_path is not None and temp_path.exists():
                temp_path.unlink(missing_ok=True)
            raise

    def write_config(self, data: dict[str, Any]) -> Path | None:
        backup_path = self._create_backup()
        self._atomic_write(data)
        return backup_path

    def list_servers(self) -> dict[str, dict[str, Any]]:
        config = self.read_config()
        raw_servers = config.get("mcpServers", {})
        if not isinstance(raw_servers, dict):
            return {}
        return {
            name: dict(server)
            for name, server in raw_servers.items()
            if isinstance(name, str) and isinstance(server, dict)
        }

    def upsert_servers(self, servers: dict[str, dict[str, Any]]) -> Path | None:
        config = self.read_config()
        existing = config["mcpServers"]
        for name, entry in servers.items():
            existing[name] = entry
        return self.write_config(config)

    def remove_servers(self, server_names: list[str]) -> tuple[list[str], Path | None]:
        if not self._config_path.exists():
            return [], None
        config = self.read_config()
        existing = config["mcpServers"]
        removed: list[str] = []
        for name in server_names:
            if name in existing:
                del existing[name]
                removed.append(name)
        if not removed:
            return [], None
        backup_path = self.write_config(config)
        return removed, backup_path


__all__: list[str] = ["ClientAdapter", "ConfigFormatError"]
