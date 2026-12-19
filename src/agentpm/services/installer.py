import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import httpx
from pydantic import ValidationError

from agentpm.adapters import ClientAdapter, resolve_target_adapters_with_warnings
from agentpm.models import (
    BundleLock,
    InstalledPluginRecord,
    InstallResult,
    InstallScope,
    InstallState,
    McpConfig,
    McpRegistryPackage,
    McpRegistryRemote,
    McpRegistryServerDetail,
    McpServerConfig,
    SkillFrontmatter,
    TransportType,
    UninstallResult,
)
from agentpm.services.registry import RegistryService
from agentpm.services.validator import (
    PathContainmentError,
    ensure_within_root,
    parse_skill_frontmatter,
    validate_plugin,
)

SecretPrompt = Callable[[str, str], str]

_PLUGIN_SCHEMA_URL: str = "https://agentplugins.dev/schemas/plugin.v1.json"
_SAFE_PLUGIN_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_ENV_PLACEHOLDER_RE = re.compile(r"^\$\{(?:env:)?([A-Za-z_][A-Za-z0-9_]*)\}$")
_EMBEDDED_ENV_PLACEHOLDER_RE = re.compile(r"\$\{(?:env:)?([A-Za-z_][A-Za-z0-9_]*)\}")


class InstallError(RuntimeError):
    pass


class MissingEnvSecretError(InstallError):
    pass


class PluginNotInstalledError(InstallError):
    pass


def _default_base_dir() -> Path:
    return Path.home() / ".agentpm"


def _validate_plugin_name(name: str) -> str:
    stripped = name.strip()
    if (
        not stripped
        or ".." in stripped
        or "/" in stripped
        or "\\" in stripped
        or not _SAFE_PLUGIN_NAME_RE.match(stripped)
    ):
        raise InstallError(f"Unsafe plugin name: '{name}'")
    return stripped


def sanitize_registry_install_name(raw_name: str) -> str:
    stripped = raw_name.strip()
    if not stripped or ".." in stripped or "\\" in stripped:
        raise InstallError(f"Unsafe plugin name: '{raw_name}'")
    segments = stripped.split("/")
    if any(not segment or segment.startswith(".") for segment in segments):
        raise InstallError(f"Unsafe plugin name: '{raw_name}'")
    sanitized = stripped.replace("/", "--")
    if not _SAFE_PLUGIN_NAME_RE.match(sanitized):
        raise InstallError(f"Unsafe plugin name: '{raw_name}'")
    return sanitized


def _validate_skill_install_name(skill_name: str) -> str:
    stripped = skill_name.strip()
    if (
        not stripped
        or stripped != skill_name
        or stripped in {".", ".."}
        or stripped.startswith(".")
        or stripped.endswith(".bak")
        or "/" in stripped
        or "\\" in stripped
        or ":" in stripped
        or ".." in Path(stripped).parts
        or Path(stripped).is_absolute()
    ):
        raise InstallError(f"Unsafe skill name: '{skill_name}'")
    return stripped


def _derive_plugin_name_from_skill(skill_name: str) -> str:
    if _SAFE_PLUGIN_NAME_RE.match(skill_name):
        return skill_name
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", skill_name).strip(".-")
    if not cleaned:
        raise InstallError(f"Unsafe skill name: '{skill_name}'")
    return _validate_plugin_name(cleaned)


def _expand_string(value: str, plugin_root: str, plugin_data: str) -> str:
    return value.replace("${PLUGIN_ROOT}", plugin_root).replace("${PLUGIN_DATA}", plugin_data)


def _resolve_variable_roots(
    plugin_root: Path,
    plugin_data: Path,
    scope: InstallScope,
    project_dir: Path | None,
) -> tuple[str, str]:
    resolved_root = plugin_root.resolve()
    resolved_data = plugin_data.resolve()
    if scope == "global":
        return str(resolved_root), str(resolved_data)

    anchor = (project_dir if project_dir is not None else Path.cwd()).resolve()
    root_rel = (
        resolved_root.relative_to(anchor).as_posix()
        if resolved_root.is_relative_to(anchor)
        else Path(os.path.relpath(resolved_root, anchor)).as_posix()
    )
    data_rel = (
        resolved_data.relative_to(anchor).as_posix()
        if resolved_data.is_relative_to(anchor)
        else Path(os.path.relpath(resolved_data, anchor)).as_posix()
    )
    return root_rel, data_rel


def expand_mcp_variables(
    mcp_config: McpConfig,
    plugin_root: Path,
    plugin_data: Path,
    scope: InstallScope = "global",
    project_dir: Path | None = None,
) -> McpConfig:
    root_str, data_str = _resolve_variable_roots(plugin_root, plugin_data, scope, project_dir)
    expanded_servers: dict[str, McpServerConfig] = {}

    for server_name, server in mcp_config.mcp_servers.items():
        expanded_servers[server_name] = McpServerConfig(
            transport=server.transport,
            command=(
                _expand_string(server.command, root_str, data_str)
                if server.command is not None
                else None
            ),
            args=[_expand_string(arg, root_str, data_str) for arg in server.args],
            env={
                key: _expand_string(val, root_str, data_str)
                for key, val in server.env.items()
            },
            cwd=(
                _expand_string(server.cwd, root_str, data_str)
                if server.cwd is not None
                else None
            ),
            url=(
                _expand_string(server.url, root_str, data_str)
                if server.url is not None
                else None
            ),
            headers={
                key: _expand_string(val, root_str, data_str)
                for key, val in server.headers.items()
            },
        )

    return mcp_config.model_copy(update={"mcp_servers": expanded_servers})


def _needs_secret_value(value: str) -> bool:
    stripped = value.strip()
    return not stripped or bool(_ENV_PLACEHOLDER_RE.match(stripped))


def _extract_env_var_name(env_key: str, env_value: str) -> str:
    match = _ENV_PLACEHOLDER_RE.match(env_value.strip())
    return match.group(1) if match is not None else env_key


def _resolve_secret_value(
    server_name: str,
    var_name: str,
    secret_prompt: SecretPrompt | None,
) -> str:
    if secret_prompt is not None:
        entered = secret_prompt(server_name, var_name)
        if not entered.strip():
            raise MissingEnvSecretError(
                f"Missing required secret '{var_name}' for server '{server_name}'"
            )
        return entered
    if var_name in os.environ and os.environ[var_name].strip():
        return os.environ[var_name]
    raise MissingEnvSecretError(
        f"Missing required environment variable '{var_name}' for server '{server_name}'"
    )


def resolve_mcp_env_secrets(
    mcp_config: McpConfig,
    secret_prompt: SecretPrompt | None = None,
) -> McpConfig:
    resolved_servers: dict[str, McpServerConfig] = {}

    for server_name, server in mcp_config.mcp_servers.items():
        resolved_env: dict[str, str] = {}
        for env_key, env_value in server.env.items():
            if _needs_secret_value(env_value):
                var_name = _extract_env_var_name(env_key, env_value)
                resolved_env[env_key] = _resolve_secret_value(
                    server_name,
                    var_name,
                    secret_prompt,
                )
            else:
                resolved_env[env_key] = env_value

        def _replace_header_match(
            match: re.Match[str],
            *,
            current_server: str = server_name,
        ) -> str:
            return _resolve_secret_value(current_server, match.group(1), secret_prompt)

        resolved_headers = {
            header_key: _EMBEDDED_ENV_PLACEHOLDER_RE.sub(_replace_header_match, header_val)
            for header_key, header_val in server.headers.items()
        }

        resolved_servers[server_name] = server.model_copy(
            update={"env": resolved_env, "headers": resolved_headers}
        )

    return mcp_config.model_copy(update={"mcp_servers": resolved_servers})


def serialize_mcp_server(server: McpServerConfig) -> dict[str, Any]:
    if server.transport == "stdio":
        entry: dict[str, Any] = {"command": server.command, "args": list(server.args)}
        if server.env:
            entry["env"] = dict(server.env)
        if server.cwd is not None:
            entry["cwd"] = server.cwd
        return entry

    remote_entry: dict[str, Any] = {
        "type": server.transport,
        "url": server.url,
    }
    if server.headers:
        remote_entry["headers"] = dict(server.headers)
    return remote_entry


def _serialize_servers_for_adapter(
    mcp_config: McpConfig,
    adapter: ClientAdapter,
    *,
    write_secrets: bool,
    resolved_global: McpConfig | None,
) -> dict[str, dict[str, Any]]:
    if write_secrets and resolved_global is not None:
        return {
            server_name: serialize_mcp_server(server)
            for server_name, server in resolved_global.mcp_servers.items()
        }

    per_adapter: dict[str, dict[str, Any]] = {}
    for server_name, server in mcp_config.mcp_servers.items():
        formatted_env = {
            env_key: (
                adapter.format_env_ref(_extract_env_var_name(env_key, env_value))
                if _needs_secret_value(env_value)
                else env_value
            )
            for env_key, env_value in server.env.items()
        }
        formatted_headers = {
            header_key: _EMBEDDED_ENV_PLACEHOLDER_RE.sub(
                lambda match: adapter.format_env_ref(match.group(1)),
                header_val,
            )
            for header_key, header_val in server.headers.items()
        }
        updated_server = server.model_copy(
            update={"env": formatted_env, "headers": formatted_headers}
        )
        per_adapter[server_name] = serialize_mcp_server(updated_server)
    return per_adapter


def _derive_server_key(name: str) -> str:
    candidate = name.strip().strip("/").rsplit("/", 1)[-1].strip()
    if not candidate:
        raise InstallError(f"Cannot derive server key from MCP server name: '{name}'")
    return candidate


def _synthesize_package_server(package: McpRegistryPackage) -> McpServerConfig | None:
    registry_type = package.registry_type.strip().lower()
    if registry_type not in ("npm", "pypi", "oci"):
        return None
    identifier = package.identifier.strip()
    if not identifier:
        raise InstallError(f"Package '{package.registry_type}' is missing a valid identifier")

    hint = (
        package.runtime_hint.strip()
        if package.runtime_hint is not None and package.runtime_hint.strip()
        else None
    )
    runtime_args = list(package.runtime_arguments)
    package_args = list(package.package_arguments)

    if registry_type == "npm":
        command = hint or "npx"
        if command == "npx" and "-y" not in runtime_args and "--yes" not in runtime_args:
            runtime_args = ["-y", *runtime_args]
        args = [*runtime_args, identifier, *package_args]
    elif registry_type == "pypi":
        command = hint or "uvx"
        args = [*runtime_args, identifier, *package_args]
    else:
        command = hint or "docker"
        args = ["run", "-i", "--rm", *runtime_args, identifier, *package_args]

    env = {
        env_var.name.strip(): f"${{{env_var.name.strip()}}}"
        for env_var in package.environment_variables
        if env_var.name.strip() and (env_var.is_required or env_var.is_secret)
    }

    return McpServerConfig(
        transport="stdio",
        command=command,
        args=args,
        env=env,
    )


def _synthesize_remote_server(remote: McpRegistryRemote) -> McpServerConfig | None:
    transport = remote.transport.strip().lower()
    if transport not in ("streamable-http", "sse"):
        return None
    remote_transport: TransportType = (
        "streamable-http" if transport == "streamable-http" else "sse"
    )
    try:
        return McpServerConfig(
            transport=remote_transport,
            url=remote.url.strip(),
            headers=dict(remote.headers),
        )
    except ValidationError as exc:
        raise InstallError(f"Invalid remote MCP server configuration: {exc}") from exc


def synthesize_mcp_config(detail: McpRegistryServerDetail) -> McpConfig:
    server_key = _derive_server_key(detail.name)

    for package in detail.packages:
        server = _synthesize_package_server(package)
        if server is not None:
            return McpConfig(mcpServers={server_key: server})

    for remote in detail.remotes:
        server = _synthesize_remote_server(remote)
        if server is not None:
            return McpConfig(mcpServers={server_key: server})

    raise InstallError(
        f"No supported package or remote transport found for MCP server '{detail.name}'"
    )


def _assert_directory_contained(root: Path, *, ignore_git: bool = True) -> None:
    pending_dirs: list[Path] = [root]
    while pending_dirs:
        current_dir = pending_dirs.pop()
        for entry in sorted(current_dir.iterdir()):
            if ignore_git and entry.name == ".git":
                continue
            try:
                ensure_within_root(root, entry)
            except PathContainmentError as exc:
                raise InstallError(f"Skill validation failed: {exc}") from exc
            if not entry.is_symlink() and entry.is_dir():
                pending_dirs.append(entry)


def _validate_and_read_skill(root: Path, skill_dir: Path) -> SkillFrontmatter:
    skill_file = skill_dir / "SKILL.md"
    try:
        ensure_within_root(root, skill_dir)
        ensure_within_root(root, skill_file)
    except PathContainmentError as exc:
        raise InstallError(f"Skill validation failed: {exc}") from exc

    if not skill_file.exists() or not skill_file.is_file():
        raise InstallError(f"Skill validation failed: missing SKILL.md in '{skill_dir}'")

    try:
        content = skill_file.read_text(encoding="utf-8-sig")
        frontmatter = parse_skill_frontmatter(content)
    except (OSError, UnicodeDecodeError, ValidationError, ValueError) as exc:
        raise InstallError(f"Skill validation failed: {exc}") from exc

    _validate_skill_install_name(frontmatter.name)
    return frontmatter


def _discover_skills_in_tree(repo_root: Path) -> list[tuple[Path, SkillFrontmatter]]:
    _assert_directory_contained(repo_root, ignore_git=True)
    discovered: list[tuple[Path, SkillFrontmatter]] = []
    seen_names: set[str] = set()
    pending_dirs: list[Path] = [repo_root]

    while pending_dirs:
        current_dir = pending_dirs.pop(0)
        skill_file = current_dir / "SKILL.md"
        if skill_file.exists() or skill_file.is_symlink():
            frontmatter = _validate_and_read_skill(repo_root, current_dir)
            if frontmatter.name in seen_names:
                raise InstallError(
                    f"Duplicate skill name '{frontmatter.name}' in repository '{repo_root}'"
                )
            seen_names.add(frontmatter.name)
            discovered.append((current_dir, frontmatter))
            continue

        for entry in sorted(current_dir.iterdir()):
            if entry.name == ".git":
                continue
            if not entry.is_symlink() and entry.is_dir():
                pending_dirs.append(entry)

    return discovered


def _find_single_skill_in_repo(
    repo_root: Path,
    target_skill: str,
) -> tuple[Path, SkillFrontmatter]:
    _assert_directory_contained(repo_root, ignore_git=True)
    folder_match: tuple[Path, SkillFrontmatter] | None = None
    pending_dirs: list[Path] = [repo_root]

    while pending_dirs:
        current_dir = pending_dirs.pop(0)
        skill_file = current_dir / "SKILL.md"
        if skill_file.exists() or skill_file.is_symlink():
            try:
                frontmatter = _validate_and_read_skill(repo_root, current_dir)
            except InstallError:
                if current_dir.name == target_skill:
                    raise
                continue
            if frontmatter.name == target_skill:
                return current_dir, frontmatter
            if current_dir.name == target_skill and folder_match is None:
                folder_match = (current_dir, frontmatter)
            continue

        for entry in sorted(current_dir.iterdir()):
            if entry.name == ".git":
                continue
            if not entry.is_symlink() and entry.is_dir():
                pending_dirs.append(entry)

    if folder_match is not None:
        return folder_match
    raise InstallError(f"Skill '{target_skill}' not found in repository")


def _stage_synthesized_plugin(
    staging_root: Path,
    *,
    plugin_name: str,
    description: str,
    version: str | None = None,
    mcp_config: McpConfig | None = None,
    skills: list[tuple[Path, str]] | None = None,
) -> Path:
    synthesized = staging_root / "synthesized"
    synthesized.mkdir(parents=True, exist_ok=True)
    manifest_payload: dict[str, Any] = {
        "$schema": _PLUGIN_SCHEMA_URL,
        "name": plugin_name,
        "version": version.strip() if version and version.strip() else "1.0.0",
    }
    if description.strip():
        manifest_payload["description"] = description.strip()
    (synthesized / "plugin.json").write_text(
        json.dumps(manifest_payload, indent=2) + "\n",
        encoding="utf-8",
    )
    if mcp_config is not None:
        (synthesized / "mcp.json").write_text(
            mcp_config.model_dump_json(by_alias=True, exclude_none=True, indent=2) + "\n",
            encoding="utf-8",
        )
    if skills:
        skills_root = synthesized / "skills"
        skills_root.mkdir(parents=True, exist_ok=True)
        for src_dir, skill_name in skills:
            safe_skill_name = _validate_skill_install_name(skill_name)
            dest_dir = ensure_within_root(skills_root, skills_root / safe_skill_name)
            shutil.copytree(
                src_dir,
                dest_dir,
                symlinks=True,
                ignore=shutil.ignore_patterns(".git"),
            )
    return synthesized


def _parse_repo_slug(repo_part: str) -> str | None:
    stripped = repo_part.strip()
    if not stripped or ".." in stripped or "\\" in stripped:
        return None
    segments = stripped.split("/")
    if len(segments) != 2:
        return None
    if any(not segment or segment.startswith(".") for segment in segments):
        return None
    owner, repo = segments
    if not _SAFE_PLUGIN_NAME_RE.match(owner) or not _SAFE_PLUGIN_NAME_RE.match(repo):
        return None
    return f"{owner}/{repo}"


def _parse_single_skill_source(source: str) -> tuple[str, str] | None:
    if source.startswith(("https://", "http://", "git@")):
        return None
    body = source[3:].strip() if source.startswith("gh:") else source.strip()
    if ":" not in body:
        return None
    repo_part, skill_target = body.split(":", 1)
    repo_slug = _parse_repo_slug(repo_part)
    if repo_slug is None:
        raise InstallError(f"Unsafe plugin name: '{source}'")
    safe_skill = _validate_skill_install_name(skill_target)
    return repo_slug, safe_skill


def _derive_repo_name_from_url(url: str) -> str:
    if url.startswith("git@") and ":" in url:
        path_part = url.split(":", 1)[1]
    else:
        path_part = urlparse(url).path
    segments = [segment for segment in path_part.strip("/").split("/") if segment]
    if not segments:
        raise InstallError(f"Cannot derive plugin name from repository URL: '{url}'")
    segments[-1] = segments[-1].removesuffix(".git")
    if len(segments) >= 2:
        return sanitize_registry_install_name(f"{segments[-2]}/{segments[-1]}")
    return sanitize_registry_install_name(segments[-1])


def _is_agentpm_gitignored(project_dir: Path) -> bool:
    gitignore_path = project_dir / ".gitignore"
    if not gitignore_path.is_file():
        return False
    try:
        lines = gitignore_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    for line in lines:
        normalized = line.strip()
        if not normalized or normalized.startswith("#") or normalized.startswith("!"):
            continue
        cleaned = normalized.lstrip("/").rstrip("/")
        if cleaned in {".agentpm", ".agentpm/*", ".agentpm/**"}:
            return True
    return False


def _clone_repository(clone_url: str, destination: Path) -> None:
    completed = subprocess.run(
        ["git", "clone", "--depth", "1", clone_url, str(destination)],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or "git clone failed"
        raise InstallError(f"Failed to clone '{clone_url}': {detail}")


def _resolve_directory_as_plugin(
    directory: Path,
    staging_root: Path,
    fallback_name: str,
) -> Path:
    manifest_path = directory / "plugin.json"
    if manifest_path.exists() or manifest_path.is_symlink():
        return directory

    root_skill = directory / "SKILL.md"
    if root_skill.exists() or root_skill.is_symlink():
        _assert_directory_contained(directory, ignore_git=True)
        frontmatter = _validate_and_read_skill(directory, directory)
        skill_name = _validate_skill_install_name(frontmatter.name)
        plugin_name = _derive_plugin_name_from_skill(skill_name)
        return _stage_synthesized_plugin(
            staging_root,
            plugin_name=plugin_name,
            description=frontmatter.description,
            skills=[(directory, skill_name)],
        )

    discovered = _discover_skills_in_tree(directory)
    if discovered:
        plugin_name = _validate_plugin_name(fallback_name)
        return _stage_synthesized_plugin(
            staging_root,
            plugin_name=plugin_name,
            description="",
            skills=[(skill_dir, frontmatter.name) for skill_dir, frontmatter in discovered],
        )

    return directory


def _stage_cloned_repository(
    clone_url: str,
    staging_root: Path,
    repo_hint: str,
) -> Path:
    cloned_dir = staging_root / "repo"
    _clone_repository(clone_url, cloned_dir)
    return _resolve_directory_as_plugin(cloned_dir, staging_root, repo_hint)


def _find_installed_record(
    state: InstallState,
    raw_name: str,
) -> tuple[str, InstalledPluginRecord | None]:
    stripped = raw_name.strip()
    if not stripped or ".." in stripped or "\\" in stripped or stripped.startswith("."):
        raise InstallError(f"Unsafe plugin name: '{raw_name}'")

    if ":" in stripped:
        for key, record in state.plugins.items():
            if record.source == stripped:
                return key, record
        parsed = _parse_single_skill_source(stripped)
        if parsed is None:
            raise InstallError(f"Unsafe plugin name: '{raw_name}'")
        plugin_name = _derive_plugin_name_from_skill(parsed[1])
        return plugin_name, state.plugins.get(plugin_name)

    plugin_name = sanitize_registry_install_name(stripped)
    return plugin_name, state.plugins.get(plugin_name)


class PluginInstaller:
    def __init__(
        self,
        base_dir: Path | None = None,
        registry_service: RegistryService | None = None,
        scope: InstallScope = "global",
        project_dir: Path | None = None,
    ) -> None:
        if scope not in ("global", "project"):
            raise ValueError(f"Unsupported install scope: '{scope}'")
        self._scope: InstallScope = scope
        self._project_dir: Path | None = (
            (project_dir if project_dir is not None else Path.cwd())
            if scope == "project"
            else project_dir
        )
        if base_dir is not None:
            self._base_dir = base_dir
        elif scope == "project":
            project_root = self._project_dir if self._project_dir is not None else Path.cwd()
            self._base_dir = project_root / ".agentpm"
        else:
            self._base_dir = _default_base_dir()
        self._plugins_dir = self._base_dir / "plugins"
        self._data_dir = self._base_dir / "data"
        self._state_path = self._base_dir / "installed.json"
        self._registry_service = registry_service

    @property
    def base_dir(self) -> Path:
        return self._base_dir

    @property
    def plugins_dir(self) -> Path:
        return self._plugins_dir

    @property
    def data_dir(self) -> Path:
        return self._data_dir

    @property
    def scope(self) -> InstallScope:
        return self._scope

    @property
    def project_dir(self) -> Path | None:
        return self._project_dir

    def read_state(self) -> InstallState:
        if not self._state_path.is_file():
            return InstallState()
        try:
            return InstallState.model_validate_json(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValidationError):
            return InstallState()

    def _write_state(self, state: InstallState) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = self._state_path.with_suffix(".tmp")
        temp_path.write_text(state.model_dump_json(indent=2) + "\n", encoding="utf-8")
        temp_path.replace(self._state_path)

    def _stage_local_directory(self, candidate: Path, staging_root: Path) -> Path:
        if not candidate.is_dir():
            raise InstallError(f"Local plugin source is not a directory: {candidate}")
        resolved = candidate.resolve()
        fallback_name = sanitize_registry_install_name(resolved.name)
        return _resolve_directory_as_plugin(resolved, staging_root, fallback_name)

    def _stage_source(self, source: str, staging_root: Path) -> tuple[Path, list[str]]:
        candidate = Path(source).expanduser()
        if candidate.exists() or candidate.is_symlink():
            return self._stage_local_directory(candidate, staging_root), []

        single_skill = _parse_single_skill_source(source)
        if single_skill is not None:
            repo_slug, skill_target = single_skill
            clone_url = f"https://github.com/{repo_slug}.git"
            cloned_dir = staging_root / "repo"
            _clone_repository(clone_url, cloned_dir)
            matched_dir, frontmatter = _find_single_skill_in_repo(cloned_dir, skill_target)
            skill_name = _validate_skill_install_name(frontmatter.name)
            plugin_name = _derive_plugin_name_from_skill(skill_name)
            return (
                _stage_synthesized_plugin(
                    staging_root,
                    plugin_name=plugin_name,
                    description=frontmatter.description,
                    skills=[(matched_dir, skill_name)],
                ),
                [],
            )

        if source.startswith(("https://", "http://", "git@")):
            repo_hint = _derive_repo_name_from_url(source)
            return _stage_cloned_repository(source, staging_root, repo_hint), []

        if source.startswith("gh:"):
            repo_part = source[3:].strip().strip("/")
            gh_repo_slug = _parse_repo_slug(repo_part)
            if gh_repo_slug is None:
                raise InstallError(f"Unsafe plugin source: '{source}'")
            clone_url = f"https://github.com/{gh_repo_slug}.git"
            repo_hint = sanitize_registry_install_name(gh_repo_slug)
            return _stage_cloned_repository(clone_url, staging_root, repo_hint), []

        sanitize_registry_install_name(source)

        warnings: list[str] = []
        if self._registry_service is not None:
            try:
                detail = self._registry_service.get_mcp_server_detail(source)
            except httpx.HTTPError as exc:
                if "/" not in source:
                    raise InstallError(
                        f"Failed to query MCP Registry for '{source}': {exc}"
                    ) from exc
                warnings.append(f"MCP Registry query failed for '{source}': {exc}")
                detail = None

            if detail is not None:
                safe_name = sanitize_registry_install_name(detail.name)
                mcp_config = synthesize_mcp_config(detail)
                return (
                    _stage_synthesized_plugin(
                        staging_root,
                        plugin_name=safe_name,
                        description=detail.description,
                        version=detail.version,
                        mcp_config=mcp_config,
                    ),
                    warnings,
                )

        if "/" in source:
            shorthand_repo_slug = _parse_repo_slug(source)
            if shorthand_repo_slug is not None:
                clone_url = f"https://github.com/{shorthand_repo_slug}.git"
                repo_hint = sanitize_registry_install_name(shorthand_repo_slug)
                return _stage_cloned_repository(clone_url, staging_root, repo_hint), warnings

        raise InstallError(f"Unable to resolve plugin source: '{source}'")

    def install(
        self,
        source: str,
        adapters: list[ClientAdapter],
        secret_prompt: SecretPrompt | None = None,
        write_secrets: bool | None = None,
    ) -> InstallResult:
        self._plugins_dir.mkdir(parents=True, exist_ok=True)
        self._data_dir.mkdir(parents=True, exist_ok=True)

        with tempfile.TemporaryDirectory() as staging_str:
            staged_dir, warnings = self._stage_source(source, Path(staging_str))
            validation = validate_plugin(staged_dir)
            if not validation.is_valid or validation.manifest is None:
                reasons = "; ".join(f"{err.path}: {err.message}" for err in validation.errors)
                raise InstallError(f"Plugin validation failed: {reasons}")

            plugin_name = _validate_plugin_name(validation.manifest.name)
            try:
                install_path = ensure_within_root(
                    self._plugins_dir, self._plugins_dir / plugin_name
                )
                data_path = ensure_within_root(self._data_dir, self._data_dir / plugin_name)
            except PathContainmentError as exc:
                raise InstallError(str(exc)) from exc

            if install_path.exists():
                shutil.rmtree(install_path)
            shutil.copytree(
                staged_dir,
                install_path,
                symlinks=True,
                ignore=shutil.ignore_patterns(".git"),
            )
            data_path.mkdir(parents=True, exist_ok=True)

        installed_validation = validate_plugin(install_path)
        if not installed_validation.is_valid:
            shutil.rmtree(install_path, ignore_errors=True)
            reasons = "; ".join(
                f"{err.path}: {err.message}" for err in installed_validation.errors
            )
            raise InstallError(f"Installed plugin validation failed: {reasons}")

        if (
            self._scope == "project"
            and self._project_dir is not None
            and not _is_agentpm_gitignored(self._project_dir)
        ):
            gitignore_path = self._project_dir / ".gitignore"
            warnings.append(
                f"'.agentpm/' is not ignored in {gitignore_path}; "
                "add '.agentpm/' to .gitignore to avoid committing staged plugin files"
            )

        effective_write_secrets = (
            write_secrets if write_secrets is not None else (self._scope == "global")
        )

        skill_map: dict[str, Path] = {}
        expanded_mcp: McpConfig | None = None
        resolved_global_mcp: McpConfig | None = None
        server_names: list[str] = []

        try:
            for skill in installed_validation.skills:
                skill_name = _validate_skill_install_name(skill.frontmatter.name)
                if skill_name in skill_map:
                    raise InstallError(
                        f"Duplicate skill name '{skill_name}' in plugin '{plugin_name}'"
                    )
                try:
                    skill_dir = ensure_within_root(install_path, install_path / skill.directory)
                except PathContainmentError as exc:
                    raise InstallError(str(exc)) from exc
                skill_map[skill_name] = skill_dir

            if installed_validation.mcp_config is not None:
                expanded_mcp = expand_mcp_variables(
                    installed_validation.mcp_config,
                    install_path,
                    data_path,
                    scope=self._scope,
                    project_dir=self._project_dir,
                )
                server_names = list(expanded_mcp.mcp_servers.keys())
                if effective_write_secrets:
                    resolved_global_mcp = resolve_mcp_env_secrets(
                        expanded_mcp, secret_prompt=secret_prompt
                    )
        except Exception:
            shutil.rmtree(install_path, ignore_errors=True)
            raise

        backups: dict[str, Path] = {}
        synced_clients: list[str] = []
        synced_clients_seen: set[str] = set()
        synced_skills: list[str] = []
        synced_skills_seen: set[str] = set()

        for adapter in adapters:
            client_synced = False
            if expanded_mcp is not None and expanded_mcp.mcp_servers:
                per_adapter_servers = _serialize_servers_for_adapter(
                    expanded_mcp,
                    adapter,
                    write_secrets=effective_write_secrets,
                    resolved_global=resolved_global_mcp,
                )
                backup = adapter.upsert_servers(per_adapter_servers)
                client_synced = True
                if backup is not None:
                    backups[adapter.client_name] = backup

            if skill_map:
                installed_skill_paths = adapter.install_skills(skill_map)
                if installed_skill_paths:
                    client_synced = True
                    for installed_skill in installed_skill_paths:
                        skill_key = installed_skill.name
                        if skill_key not in synced_skills_seen:
                            synced_skills_seen.add(skill_key)
                            synced_skills.append(skill_key)
                elif adapter.skills_dir is None:
                    warnings.append(
                        f"{adapter.display_name} does not support skill directories; "
                        "skipped skill wiring"
                    )

            if client_synced and adapter.client_name not in synced_clients_seen:
                synced_clients_seen.add(adapter.client_name)
                synced_clients.append(adapter.client_name)

        state = self.read_state()
        state.plugins[plugin_name] = InstalledPluginRecord(
            name=plugin_name,
            source=source,
            install_path=install_path,
            data_path=data_path,
            server_names=server_names,
            skill_names=list(skill_map.keys()),
            clients=synced_clients,
            scope=self._scope,
        )
        self._write_state(state)

        return InstallResult(
            name=plugin_name,
            install_path=install_path,
            data_path=data_path,
            scope=self._scope,
            synced_servers=server_names,
            synced_skills=synced_skills,
            synced_clients=synced_clients,
            backups=backups,
            warnings=warnings,
        )

    def uninstall(
        self,
        name: str,
        adapters: list[ClientAdapter],
    ) -> UninstallResult:
        state = self.read_state()
        plugin_name, record = _find_installed_record(state, name)

        candidate_dir = self._plugins_dir / plugin_name
        if record is None and not candidate_dir.exists():
            raise PluginNotInstalledError(f"Plugin '{plugin_name}' is not installed")

        server_names = record.server_names if record is not None else []
        skill_names = record.skill_names if record is not None else []
        protected_skills = {
            skill_name
            for other_name, other_record in state.plugins.items()
            if other_name != plugin_name
            for skill_name in other_record.skill_names
        }
        bundle_lock_path = self._base_dir / "bundle-lock.json"
        if bundle_lock_path.is_file():
            try:
                bundle_lock = BundleLock.model_validate_json(
                    bundle_lock_path.read_text(encoding="utf-8")
                )
            except (OSError, ValidationError, ValueError):
                bundle_lock = None
            if bundle_lock is not None:
                for bundle_entry in bundle_lock.bundles.values():
                    if bundle_entry.active:
                        protected_skills.update(bundle_entry.skill_names)
        removable_skills = [s for s in skill_names if s not in protected_skills]

        removed_servers: dict[str, list[str]] = {}
        removed_skills: dict[str, list[str]] = {}
        backups: dict[str, Path] = {}

        for adapter in adapters:
            if server_names:
                removed, backup = adapter.remove_servers(server_names)
                if removed:
                    removed_servers[adapter.client_name] = removed
                if backup is not None:
                    backups[adapter.client_name] = backup
            if removable_skills:
                removed_client_skills = adapter.remove_skills(removable_skills)
                if removed_client_skills:
                    removed_skills[adapter.client_name] = removed_client_skills

        install_dir = record.install_path if record is not None else candidate_dir
        removed_files = False
        if install_dir.exists():
            try:
                safe_dir = ensure_within_root(self._plugins_dir, install_dir)
            except PathContainmentError as exc:
                raise InstallError(str(exc)) from exc
            shutil.rmtree(safe_dir)
            removed_files = True

        if plugin_name in state.plugins:
            del state.plugins[plugin_name]
            self._write_state(state)

        return UninstallResult(
            name=plugin_name,
            removed_files=removed_files,
            removed_servers=removed_servers,
            removed_skills=removed_skills,
            backups=backups,
        )


def install_plugin(
    source: str,
    target_clients: list[str] | None = None,
    secret_prompt: SecretPrompt | None = None,
    base_dir: Path | None = None,
    scope: InstallScope = "global",
    project_dir: Path | None = None,
    write_secrets: bool | None = None,
) -> InstallResult:
    adapters, adapter_warnings = resolve_target_adapters_with_warnings(
        target_clients,
        scope=scope,
        project_dir=project_dir,
    )
    with RegistryService() as registry_service:
        installer = PluginInstaller(
            base_dir=base_dir,
            registry_service=registry_service,
            scope=scope,
            project_dir=project_dir,
        )
        result = installer.install(
            source,
            adapters=adapters,
            secret_prompt=secret_prompt,
            write_secrets=write_secrets,
        )
    if adapter_warnings:
        result = result.model_copy(
            update={"warnings": [*adapter_warnings, *result.warnings]}
        )
    return result


def uninstall_plugin(
    name: str,
    target_clients: list[str] | None = None,
    base_dir: Path | None = None,
    scope: InstallScope = "global",
    project_dir: Path | None = None,
) -> UninstallResult:
    installer = PluginInstaller(
        base_dir=base_dir,
        scope=scope,
        project_dir=project_dir,
    )
    if target_clients is None:
        state = installer.read_state()
        _, record = _find_installed_record(state, name)
        clients = record.clients if record is not None and record.clients else None
    else:
        clients = target_clients
    adapters, _ = resolve_target_adapters_with_warnings(
        clients,
        scope=scope,
        project_dir=project_dir,
    )
    return installer.uninstall(name, adapters=adapters)


def list_installed(
    scope: Literal["global", "project", "all"] = "all",
    base_dir: Path | None = None,
    project_dir: Path | None = None,
) -> list[InstalledPluginRecord]:
    if scope not in ("global", "project", "all"):
        raise ValueError(f"Unsupported scope filter: '{scope}'")

    records: list[InstalledPluginRecord] = []
    seen_state_paths: set[Path] = set()

    if scope in ("global", "all"):
        global_installer = PluginInstaller(base_dir=base_dir, scope="global")
        resolved_state = global_installer._state_path.resolve()
        seen_state_paths.add(resolved_state)
        for record in global_installer.read_state().plugins.values():
            if record.scope == "global":
                records.append(record)

    if scope in ("project", "all"):
        project_base = base_dir if scope == "project" else None
        project_installer = PluginInstaller(
            base_dir=project_base,
            scope="project",
            project_dir=project_dir,
        )
        resolved_state = project_installer._state_path.resolve()
        if resolved_state not in seen_state_paths:
            seen_state_paths.add(resolved_state)
            for record in project_installer.read_state().plugins.values():
                records.append(
                    record
                    if record.scope == "project"
                    else record.model_copy(update={"scope": "project"})
                )

    return records


__all__: list[str] = [
    "InstallError",
    "MissingEnvSecretError",
    "PluginInstaller",
    "PluginNotInstalledError",
    "SecretPrompt",
    "expand_mcp_variables",
    "install_plugin",
    "list_installed",
    "resolve_mcp_env_secrets",
    "sanitize_registry_install_name",
    "serialize_mcp_server",
    "synthesize_mcp_config",
    "uninstall_plugin",
]
