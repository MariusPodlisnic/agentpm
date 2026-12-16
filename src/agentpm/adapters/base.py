import json
import os
import shutil
import sys
import tempfile
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from agentpm.models import InstallScope, RollbackClientResult
from agentpm.services.validator import (
    PathContainmentError,
    ensure_within_root,
    parse_skill_frontmatter,
)


class ConfigFormatError(ValueError):
    pass


class BackupNotFoundError(FileNotFoundError):
    pass


def _validate_skill_name(skill_name: str) -> str:
    stripped = skill_name.strip()
    if (
        not stripped
        or stripped != skill_name
        or stripped in {".", ".."}
        or stripped.startswith(".")
        or stripped.endswith(".bak")
        or "/" in stripped
        or "\\" in stripped
        or ".." in Path(stripped).parts
        or Path(stripped).is_absolute()
    ):
        raise ValueError(f"Unsafe skill name: '{skill_name}'")
    return stripped


def _validate_skill_source_dir(source_dir: Path) -> None:
    ensure_within_root(source_dir, source_dir)
    if not source_dir.exists() or not source_dir.is_dir():
        raise ValueError(f"Skill source path is not a directory: {source_dir}")

    pending_dirs: list[Path] = [source_dir]
    while pending_dirs:
        current_dir = pending_dirs.pop()
        for entry in sorted(current_dir.iterdir()):
            ensure_within_root(source_dir, entry)
            if not entry.is_symlink() and entry.is_dir():
                pending_dirs.append(entry)

    skill_md = source_dir / "SKILL.md"
    ensure_within_root(source_dir, skill_md)
    if not skill_md.is_file():
        raise ValueError(f"Skill directory is missing SKILL.md: {source_dir}")

    try:
        content = skill_md.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"Unable to read skill manifest {skill_md}: {exc}") from exc

    parse_skill_frontmatter(content)


def _remove_path(target: Path) -> None:
    if target.is_symlink() or target.is_file():
        target.unlink()
    elif target.exists():
        shutil.rmtree(target)


def _atomic_write_bytes(dest_path: Path, payload: bytes) -> None:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=dest_path.parent,
            suffix=".tmp",
            delete=False,
        ) as handle:
            temp_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        temp_path.replace(dest_path)
    except Exception:
        if temp_path is not None and temp_path.exists():
            temp_path.unlink(missing_ok=True)
        raise


class ClientAdapter(ABC):
    client_name: str
    display_name: str
    servers_key: str = "mcpServers"
    supports_project_scope: bool = True

    def __init__(
        self,
        config_path: Path | None = None,
        platform_name: str | None = None,
        home_dir: Path | None = None,
        scope: InstallScope = "global",
        project_dir: Path | None = None,
        skills_dir: Path | None = None,
    ) -> None:
        if scope not in ("global", "project"):
            raise ValueError(f"Unsupported install scope: '{scope}'")
        self._platform_name = platform_name if platform_name is not None else sys.platform
        self._home_dir = home_dir if home_dir is not None else Path.home()
        self._custom_home = home_dir is not None
        self._scope: InstallScope = scope
        self._project_dir: Path | None = (
            (project_dir if project_dir is not None else Path.cwd())
            if scope == "project"
            else project_dir
        )
        self._custom_config_path = config_path is not None
        self._config_path: Path | None = (
            config_path
            if config_path is not None
            else self.resolve_config_path(
                self._scope,
                self._platform_name,
                self._home_dir,
                self._project_dir,
            )
        )
        self._skills_dir: Path | None = (
            skills_dir
            if skills_dir is not None
            else (
                None
                if config_path is not None and home_dir is None and project_dir is None
                else self.resolve_skills_dir(
                    self._scope,
                    self._platform_name,
                    self._home_dir,
                    self._project_dir,
                )
            )
        )

    @abstractmethod
    def resolve_config_path(
        self,
        scope: InstallScope,
        platform_name: str,
        home_dir: Path,
        project_dir: Path | None = None,
    ) -> Path | None:
        raise NotImplementedError

    @abstractmethod
    def resolve_skills_dir(
        self,
        scope: InstallScope,
        platform_name: str,
        home_dir: Path,
        project_dir: Path | None = None,
    ) -> Path | None:
        raise NotImplementedError

    def resolve_default_config_path(self, platform_name: str, home_dir: Path) -> Path | None:
        return self.resolve_config_path("global", platform_name, home_dir, None)

    @property
    def config_path(self) -> Path | None:
        return self._config_path

    @property
    def skills_dir(self) -> Path | None:
        return self._skills_dir

    @property
    def scope(self) -> InstallScope:
        return self._scope

    @property
    def project_dir(self) -> Path | None:
        return self._project_dir

    def format_env_ref(self, env_key: str) -> str:
        return f"${{{env_key}}}"

    def is_installed(self) -> bool:
        if self._scope == "project" and not self.supports_project_scope:
            return False
        if self._config_path is None:
            return False
        return self._config_path.exists() or self._config_path.parent.exists()

    def _require_config_path(self) -> Path:
        if self._config_path is None:
            raise ValueError(f"{self.display_name} does not support {self._scope} scope")
        return self._config_path

    def read_config(self) -> dict[str, Any]:
        config_path = self._require_config_path()
        if not config_path.exists():
            return {self.servers_key: {}}
        try:
            raw_text = config_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigFormatError(f"Unable to read config {config_path}: {exc}") from exc

        try:
            parsed: object = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ConfigFormatError(
                f"Invalid JSON in {config_path}: {exc.msg}"
            ) from exc

        if not isinstance(parsed, dict):
            raise ConfigFormatError(f"Config root must be a JSON object: {config_path}")

        servers = parsed.get(self.servers_key)
        if servers is None:
            parsed[self.servers_key] = {}
        elif not isinstance(servers, dict):
            raise ConfigFormatError(
                f"'{self.servers_key}' must be a JSON object in {config_path}"
            )
        return parsed

    def _create_backup(self) -> Path | None:
        config_path = self._require_config_path()
        if not config_path.exists():
            return None
        backup_path = config_path.with_name(f"{config_path.name}.bak")
        shutil.copy2(config_path, backup_path)
        return backup_path

    def _atomic_write(self, data: dict[str, Any]) -> None:
        config_path = self._require_config_path()
        serialized = (json.dumps(data, indent=2) + "\n").encode("utf-8")
        _atomic_write_bytes(config_path, serialized)

    def write_config(self, data: dict[str, Any]) -> Path | None:
        backup_path = self._create_backup()
        self._atomic_write(data)
        return backup_path

    def list_servers(self) -> dict[str, dict[str, Any]]:
        config = self.read_config()
        raw_servers = config.get(self.servers_key, {})
        if not isinstance(raw_servers, dict):
            return {}
        return {
            name: dict(server)
            for name, server in raw_servers.items()
            if isinstance(name, str) and isinstance(server, dict)
        }

    def list_skills(self) -> dict[str, Path]:
        if self._skills_dir is None or not self._skills_dir.exists():
            return {}
        try:
            ensure_within_root(self._skills_dir, self._skills_dir)
        except PathContainmentError:
            return {}
        if not self._skills_dir.is_dir():
            return {}

        discovered: dict[str, Path] = {}
        for entry in sorted(self._skills_dir.iterdir()):
            if entry.name.startswith(".") or entry.name.endswith(".bak"):
                continue
            try:
                resolved_entry = ensure_within_root(self._skills_dir, entry)
                if not resolved_entry.is_dir():
                    continue
                skill_file = resolved_entry / "SKILL.md"
                ensure_within_root(self._skills_dir, skill_file)
                _validate_skill_source_dir(resolved_entry)
                frontmatter = parse_skill_frontmatter(
                    skill_file.read_text(encoding="utf-8-sig")
                )
                safe_name = _validate_skill_name(frontmatter.name)
            except (PathContainmentError, ValueError, OSError, UnicodeDecodeError):
                continue
            discovered[safe_name] = resolved_entry
        return discovered

    def upsert_servers(self, servers: dict[str, dict[str, Any]]) -> Path | None:
        config = self.read_config()
        existing = config[self.servers_key]
        for name, entry in servers.items():
            existing[name] = entry
        return self.write_config(config)

    def remove_servers(self, server_names: list[str]) -> tuple[list[str], Path | None]:
        if self._config_path is None or not self._config_path.exists():
            return [], None
        config = self.read_config()
        existing = config[self.servers_key]
        removed: list[str] = []
        for name in server_names:
            if name in existing:
                del existing[name]
                removed.append(name)
        if not removed:
            return [], None
        backup_path = self.write_config(config)
        return removed, backup_path

    def install_skills(self, skills: dict[str, Path]) -> list[Path]:
        if self._skills_dir is None or not skills:
            return []

        ensure_within_root(self._skills_dir, self._skills_dir)
        validated_pairs: list[tuple[str, Path]] = []
        for skill_name, source_dir in skills.items():
            safe_name = _validate_skill_name(skill_name)
            ensure_within_root(self._skills_dir, self._skills_dir / safe_name)
            ensure_within_root(self._skills_dir, self._skills_dir / f"{safe_name}.bak")
            _validate_skill_source_dir(source_dir)
            validated_pairs.append((safe_name, source_dir))

        self._skills_dir.mkdir(parents=True, exist_ok=True)
        installed: list[Path] = []
        for skill_name, source_dir in validated_pairs:
            dest = self._skills_dir / skill_name
            backup = self._skills_dir / f"{skill_name}.bak"
            staged_dir = Path(
                tempfile.mkdtemp(dir=self._skills_dir, prefix=f".{skill_name}-")
            )
            try:
                shutil.copytree(
                    source_dir,
                    staged_dir,
                    symlinks=True,
                    dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns(".git"),
                )
                if dest.exists() or dest.is_symlink():
                    if backup.exists() or backup.is_symlink():
                        _remove_path(backup)
                    dest.rename(backup)
                staged_dir.rename(dest)
            except Exception:
                if staged_dir.exists():
                    shutil.rmtree(staged_dir, ignore_errors=True)
                raise
            installed.append(dest)
        return installed

    def remove_skills(self, skill_names: list[str]) -> list[str]:
        if self._skills_dir is None or not self._skills_dir.exists() or not skill_names:
            return []

        ensure_within_root(self._skills_dir, self._skills_dir)
        validated_names: list[str] = []
        for skill_name in skill_names:
            safe_name = _validate_skill_name(skill_name)
            ensure_within_root(self._skills_dir, self._skills_dir / safe_name)
            ensure_within_root(self._skills_dir, self._skills_dir / f"{safe_name}.bak")
            validated_names.append(safe_name)

        removed: list[str] = []
        for skill_name in validated_names:
            dest = self._skills_dir / skill_name
            if not dest.exists() and not dest.is_symlink():
                continue
            backup = self._skills_dir / f"{skill_name}.bak"
            if backup.exists() or backup.is_symlink():
                _remove_path(backup)
            dest.rename(backup)
            removed.append(skill_name)
        return removed

    def rollback(self) -> RollbackClientResult:
        restored_config: Path | None = None
        if self._config_path is not None:
            config_backup = self._config_path.with_name(f"{self._config_path.name}.bak")
            ensure_within_root(self._config_path.parent, config_backup)
            if config_backup.is_file():
                payload = config_backup.read_bytes()
                _atomic_write_bytes(self._config_path, payload)
                config_backup.unlink()
                restored_config = self._config_path

        restored_skills: list[str] = []
        if self._skills_dir is not None and self._skills_dir.is_dir():
            ensure_within_root(self._skills_dir, self._skills_dir)
            for entry in sorted(self._skills_dir.iterdir()):
                if not entry.name.endswith(".bak"):
                    continue
                ensure_within_root(self._skills_dir, entry)
                if not entry.is_dir():
                    continue
                skill_name = entry.name[:-4]
                if not skill_name:
                    continue
                _validate_skill_name(skill_name)
                dest = self._skills_dir / skill_name
                ensure_within_root(self._skills_dir, dest)
                if dest.exists() or dest.is_symlink():
                    _remove_path(dest)
                entry.rename(dest)
                restored_skills.append(skill_name)

        if restored_config is None and not restored_skills:
            raise BackupNotFoundError(
                f"No config or skill backups found for {self.display_name}"
            )

        return RollbackClientResult(
            client=self.client_name,
            restored_config=restored_config,
            restored_skills=restored_skills,
        )


__all__: list[str] = ["BackupNotFoundError", "ClientAdapter", "ConfigFormatError"]
