import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from agentpm.adapters import ClientAdapter, resolve_target_adapters
from agentpm.models import (
    InstalledPluginRecord,
    InstallResult,
    InstallState,
    McpConfig,
    McpRegistryPackage,
    McpRegistryRemote,
    McpRegistryServerDetail,
    McpServerConfig,
    TransportType,
    UninstallResult,
)
from agentpm.services.registry import RegistryService
from agentpm.services.validator import (
    PathContainmentError,
    ensure_within_root,
    validate_plugin,
)

SecretPrompt = Callable[[str, str], str]

_SAFE_PLUGIN_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_ENV_PLACEHOLDER_RE = re.compile(r"^\$\{[A-Za-z_][A-Za-z0-9_]*\}$")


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


def _expand_string(value: str, plugin_root: str, plugin_data: str) -> str:
    return value.replace("${PLUGIN_ROOT}", plugin_root).replace("${PLUGIN_DATA}", plugin_data)


def expand_mcp_variables(
    mcp_config: McpConfig,
    plugin_root: Path,
    plugin_data: Path,
) -> McpConfig:
    root_str = str(plugin_root.resolve())
    data_str = str(plugin_data.resolve())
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


def resolve_mcp_env_secrets(
    mcp_config: McpConfig,
    secret_prompt: SecretPrompt | None = None,
) -> McpConfig:
    resolved_servers: dict[str, McpServerConfig] = {}

    for server_name, server in mcp_config.mcp_servers.items():
        resolved_env: dict[str, str] = {}
        for env_key, env_value in server.env.items():
            if _needs_secret_value(env_value):
                if secret_prompt is not None:
                    entered = secret_prompt(server_name, env_key)
                    if not entered.strip():
                        raise MissingEnvSecretError(
                            f"Missing required secret '{env_key}' for server '{server_name}'"
                        )
                    resolved_env[env_key] = entered
                elif env_key in os.environ and os.environ[env_key].strip():
                    resolved_env[env_key] = os.environ[env_key]
                else:
                    raise MissingEnvSecretError(
                        f"Missing required environment variable '{env_key}' "
                        f"for server '{server_name}'"
                    )
            else:
                resolved_env[env_key] = env_value

        resolved_servers[server_name] = server.model_copy(update={"env": resolved_env})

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


def _resolve_git_clone_url(source: str, registry_service: RegistryService | None) -> str:
    if source.startswith(("https://", "http://", "git@")):
        return source
    if source.startswith("gh:"):
        repo = source[3:].strip().strip("/")
        return f"https://github.com/{repo}.git"
    if registry_service is not None:
        matches = registry_service.search_mcp_registry(source, limit=20)
        for match in matches:
            if match.name == source and match.url:
                return match.url
    if "/" in source and not source.startswith("."):
        return f"https://github.com/{source.strip('/')}.git"
    raise InstallError(f"Unable to resolve plugin source: '{source}'")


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


class PluginInstaller:
    def __init__(
        self,
        base_dir: Path | None = None,
        registry_service: RegistryService | None = None,
    ) -> None:
        self._base_dir = base_dir if base_dir is not None else _default_base_dir()
        self._plugins_dir = self._base_dir / "plugins"
        self._data_dir = self._base_dir / "data"
        self._state_path = self._base_dir / "installed.json"
        self._registry_service = registry_service

    @property
    def plugins_dir(self) -> Path:
        return self._plugins_dir

    @property
    def data_dir(self) -> Path:
        return self._data_dir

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

    def _stage_source(self, source: str, staging_root: Path) -> Path:
        candidate = Path(source).expanduser()
        if candidate.exists():
            if not candidate.is_dir():
                raise InstallError(f"Local plugin source is not a directory: {candidate}")
            return candidate.resolve()

        clone_url = _resolve_git_clone_url(source, self._registry_service)
        cloned_dir = staging_root / "repo"
        _clone_repository(clone_url, cloned_dir)
        return cloned_dir

    def install(
        self,
        source: str,
        adapters: list[ClientAdapter],
        secret_prompt: SecretPrompt | None = None,
    ) -> InstallResult:
        self._plugins_dir.mkdir(parents=True, exist_ok=True)
        self._data_dir.mkdir(parents=True, exist_ok=True)

        with tempfile.TemporaryDirectory() as staging_str:
            staged_dir = self._stage_source(source, Path(staging_str))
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

        serialized_servers: dict[str, dict[str, Any]] = {}
        if installed_validation.mcp_config is not None:
            expanded = expand_mcp_variables(
                installed_validation.mcp_config, install_path, data_path
            )
            resolved = resolve_mcp_env_secrets(expanded, secret_prompt=secret_prompt)
            serialized_servers = {
                server_name: serialize_mcp_server(server)
                for server_name, server in resolved.mcp_servers.items()
            }

        backups: dict[str, Path] = {}
        synced_clients: list[str] = []
        if serialized_servers:
            for adapter in adapters:
                backup = adapter.upsert_servers(serialized_servers)
                synced_clients.append(adapter.client_name)
                if backup is not None:
                    backups[adapter.client_name] = backup

        state = self.read_state()
        state.plugins[plugin_name] = InstalledPluginRecord(
            name=plugin_name,
            source=source,
            install_path=install_path,
            data_path=data_path,
            server_names=list(serialized_servers.keys()),
            clients=synced_clients,
        )
        self._write_state(state)

        return InstallResult(
            name=plugin_name,
            install_path=install_path,
            data_path=data_path,
            synced_servers=list(serialized_servers.keys()),
            synced_clients=synced_clients,
            backups=backups,
        )

    def uninstall(
        self,
        name: str,
        adapters: list[ClientAdapter],
    ) -> UninstallResult:
        plugin_name = _validate_plugin_name(name)
        state = self.read_state()
        record = state.plugins.get(plugin_name)

        candidate_dir = self._plugins_dir / plugin_name
        if record is None and not candidate_dir.exists():
            raise PluginNotInstalledError(f"Plugin '{plugin_name}' is not installed")

        server_names = record.server_names if record is not None else []
        removed_servers: dict[str, list[str]] = {}
        backups: dict[str, Path] = {}

        if server_names:
            for adapter in adapters:
                removed, backup = adapter.remove_servers(server_names)
                if removed:
                    removed_servers[adapter.client_name] = removed
                if backup is not None:
                    backups[adapter.client_name] = backup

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
            backups=backups,
        )


def install_plugin(
    source: str,
    target_clients: list[str] | None = None,
    secret_prompt: SecretPrompt | None = None,
    base_dir: Path | None = None,
) -> InstallResult:
    adapters = resolve_target_adapters(target_clients)
    with RegistryService() as registry_service:
        installer = PluginInstaller(base_dir=base_dir, registry_service=registry_service)
        return installer.install(source, adapters=adapters, secret_prompt=secret_prompt)


def uninstall_plugin(
    name: str,
    target_clients: list[str] | None = None,
    base_dir: Path | None = None,
) -> UninstallResult:
    installer = PluginInstaller(base_dir=base_dir)
    if target_clients is None:
        state = installer.read_state()
        record = state.plugins.get(name)
        clients = record.clients if record is not None and record.clients else None
        adapters = resolve_target_adapters(clients)
    else:
        adapters = resolve_target_adapters(target_clients)
    return installer.uninstall(name, adapters=adapters)


__all__: list[str] = [
    "InstallError",
    "MissingEnvSecretError",
    "PluginInstaller",
    "PluginNotInstalledError",
    "SecretPrompt",
    "expand_mcp_variables",
    "install_plugin",
    "resolve_mcp_env_secrets",
    "serialize_mcp_server",
    "synthesize_mcp_config",
    "uninstall_plugin",
]
