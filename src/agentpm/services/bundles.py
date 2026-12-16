import json
import os
import re
from collections.abc import Callable
from importlib.resources import files
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from pydantic import ValidationError

from agentpm.adapters import ClientAdapter, resolve_target_adapters
from agentpm.models import (
    BundleInstallResult,
    BundleLock,
    BundleLockEntry,
    BundleManifest,
    BundleMcpServer,
    BundlePluginEntry,
    BundleSwitchResult,
    CuratedBundle,
    TransportType,
)
from agentpm.services.installer import (
    MissingEnvSecretError,
    PluginInstaller,
    SecretPrompt,
)

PreviewCallback = Callable[[BundleManifest], None]
ConfirmCallback = Callable[[BundleManifest], bool]

DEFAULT_BUNDLE_FILENAME: str = "agentpm-bundle.json"
DEFAULT_CURATED_BUNDLES_REPO: str = "MariusPodlisnic/agentpm"
DEFAULT_HTTP_TIMEOUT_SECONDS: float = 10.0

_SECRET_KEY_TOKENS: tuple[str, ...] = ("KEY", "TOKEN", "SECRET", "PASSWORD", "AUTH")
_MACOS_HOME_RE = re.compile(r"/Users/[^/\s\"'\\]+")
_LINUX_HOME_RE = re.compile(r"/home/[^/\s\"'\\]+")
_WINDOWS_HOME_BS_RE = re.compile(r"[A-Za-z]:\\Users\\[^\\\s\"']+")
_WINDOWS_HOME_FS_RE = re.compile(r"[A-Za-z]:/Users/[^/\s\"']+")
_LEAKED_HOME_PATTERNS: tuple[re.Pattern[str], ...] = (
    _MACOS_HOME_RE,
    _LINUX_HOME_RE,
    _WINDOWS_HOME_BS_RE,
    _WINDOWS_HOME_FS_RE,
)


class BundleError(RuntimeError):
    pass


class BundleNotFoundError(BundleError):
    pass


class BundleSecurityError(BundleError):
    pass


def _default_base_dir() -> Path:
    return Path.home() / ".agentpm"


def _lock_file_path(base_dir: Path | None) -> Path:
    root = base_dir if base_dir is not None else _default_base_dir()
    return root / "bundle-lock.json"


def is_secret_env_key(key: str) -> bool:
    upper_key = key.upper()
    return any(token in upper_key for token in _SECRET_KEY_TOKENS)


def sanitize_portable_string(
    value: str,
    home_dir: Path | None = None,
    plugin_roots: dict[Path, str] | None = None,
) -> str:
    sanitized = value
    if plugin_roots:
        for root_path, token in plugin_roots.items():
            for variant in (str(root_path), str(root_path.resolve())):
                if variant and variant in sanitized:
                    sanitized = sanitized.replace(variant, token)

    active_home = home_dir if home_dir is not None else Path.home()
    for home_variant in (str(active_home.resolve()), str(active_home)):
        if home_variant and home_variant in sanitized:
            sanitized = sanitized.replace(home_variant, "${HOME}")

    sanitized = _MACOS_HOME_RE.sub("${HOME}", sanitized)
    sanitized = _LINUX_HOME_RE.sub("${HOME}", sanitized)
    sanitized = _WINDOWS_HOME_BS_RE.sub("${HOME}", sanitized)
    sanitized = _WINDOWS_HOME_FS_RE.sub("${HOME}", sanitized)
    return sanitized


def _assert_portable_json(serialized_json: str) -> None:
    for pattern in _LEAKED_HOME_PATTERNS:
        if pattern.search(serialized_json):
            raise BundleSecurityError("Exported bundle contains machine-specific home paths")


def _detect_transport(raw_server: dict[str, Any]) -> TransportType:
    raw_transport = raw_server.get("transport") or raw_server.get("type")
    if raw_transport == "streamable-http":
        return "streamable-http"
    if raw_transport == "sse":
        return "sse"
    if raw_transport == "stdio":
        return "stdio"
    if isinstance(raw_server.get("url"), str) and not raw_server.get("command"):
        return "streamable-http"
    return "stdio"


def _scrub_server_entry(
    server_name: str,
    raw_server: dict[str, Any],
    home_dir: Path,
    plugin_roots: dict[Path, str],
) -> BundleMcpServer:
    required_env: set[str] = set()

    raw_env = raw_server.get("env")
    if isinstance(raw_env, dict):
        for env_key in raw_env:
            if isinstance(env_key, str) and env_key.strip():
                required_env.add(env_key.strip())

    clean_headers: dict[str, str] = {}
    raw_headers = raw_server.get("headers")
    if isinstance(raw_headers, dict):
        for header_key, header_val in raw_headers.items():
            if not isinstance(header_key, str) or not isinstance(header_val, str):
                continue
            if is_secret_env_key(header_key) or "bearer " in header_val.lower():
                required_env.add(header_key.strip())
            else:
                clean_headers[header_key] = sanitize_portable_string(
                    header_val, home_dir=home_dir, plugin_roots=plugin_roots
                )

    raw_command = raw_server.get("command")
    command = (
        sanitize_portable_string(raw_command, home_dir=home_dir, plugin_roots=plugin_roots)
        if isinstance(raw_command, str)
        else None
    )

    raw_args = raw_server.get("args")
    args = (
        [
            sanitize_portable_string(arg, home_dir=home_dir, plugin_roots=plugin_roots)
            for arg in raw_args
            if isinstance(arg, str)
        ]
        if isinstance(raw_args, list)
        else []
    )

    raw_cwd = raw_server.get("cwd")
    cwd = (
        sanitize_portable_string(raw_cwd, home_dir=home_dir, plugin_roots=plugin_roots)
        if isinstance(raw_cwd, str)
        else None
    )

    raw_url = raw_server.get("url")
    url = (
        sanitize_portable_string(raw_url, home_dir=home_dir, plugin_roots=plugin_roots)
        if isinstance(raw_url, str)
        else None
    )

    return BundleMcpServer(
        name=server_name,
        transport=_detect_transport(raw_server),
        command=command,
        args=args,
        cwd=cwd,
        url=url,
        headers=clean_headers,
        required_env=sorted(required_env),
    )


def _discover_plugin_skills(install_path: Path) -> list[str]:
    skills_dir = install_path / "skills"
    if not skills_dir.is_dir():
        return []
    discovered: list[str] = []
    for entry in sorted(skills_dir.iterdir()):
        if entry.is_dir() and (entry / "SKILL.md").is_file():
            discovered.append(entry.name)
    return discovered


def export_bundle(
    clients: list[ClientAdapter],
    name: str,
    output_path: Path,
    base_dir: Path | None = None,
    description: str = "",
) -> BundleManifest:
    home_dir = Path.home()
    installer = PluginInstaller(base_dir=base_dir)
    install_state = installer.read_state()

    plugin_roots: dict[Path, str] = {}
    plugins: list[BundlePluginEntry] = []
    skills: set[str] = set()

    for record in install_state.plugins.values():
        plugin_roots[record.install_path] = "${PLUGIN_ROOT}"
        plugin_roots[record.data_path] = "${PLUGIN_DATA}"
        plugin_skills = _discover_plugin_skills(record.install_path)
        skills.update(plugin_skills)
        portable_source = sanitize_portable_string(
            record.source,
            home_dir=home_dir,
            plugin_roots=plugin_roots,
        )
        plugins.append(
            BundlePluginEntry(
                name=record.name,
                source=portable_source,
                skills=plugin_skills,
            )
        )

    mcp_servers: dict[str, BundleMcpServer] = {}
    all_required_env: set[str] = set()

    for adapter in clients:
        for server_name, raw_server in adapter.list_servers().items():
            scrubbed = _scrub_server_entry(
                server_name,
                raw_server,
                home_dir=home_dir,
                plugin_roots=plugin_roots,
            )
            mcp_servers[server_name] = scrubbed
            all_required_env.update(scrubbed.required_env)

    bundle = BundleManifest(
        name=name,
        description=description,
        plugins=plugins,
        skills=sorted(skills),
        mcp_servers=mcp_servers,
        required_env=sorted(all_required_env),
    )

    serialized = json.dumps(bundle.model_dump(by_alias=True), indent=2) + "\n"
    _assert_portable_json(serialized)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = output_path.with_suffix(".tmp")
    temp_path.write_text(serialized, encoding="utf-8")
    temp_path.replace(output_path)
    return bundle


def _parse_bundle_payload(raw_text: str, source: str) -> BundleManifest:
    try:
        return BundleManifest.model_validate_json(raw_text)
    except ValidationError as exc:
        raise BundleError(f"Invalid bundle manifest from '{source}': {exc}") from exc


def _fetch_gh_shorthand(source: str, http_client: httpx.Client) -> BundleManifest:
    spec = source[3:].strip().strip("/")
    ref = "main"
    if "@" in spec:
        spec, ref = spec.split("@", 1)
    parts = [part for part in spec.split("/") if part]
    if len(parts) < 2:
        raise BundleError(f"Invalid GitHub bundle shorthand: '{source}'")
    owner, repo = parts[0], parts[1]
    file_path = "/".join(parts[2:]) if len(parts) > 2 else DEFAULT_BUNDLE_FILENAME

    refs_to_try = [ref] if "@" in source else ["main", "master"]
    last_error: Exception | None = None
    for candidate_ref in refs_to_try:
        raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{candidate_ref}/{file_path}"
        try:
            response = http_client.get(raw_url, headers={"User-Agent": "agentpm"})
            if response.status_code == 404:
                continue
            response.raise_for_status()
            return _parse_bundle_payload(response.text, source)
        except httpx.HTTPError as exc:
            last_error = exc

    detail = f": {last_error}" if last_error is not None else ""
    raise BundleError(f"Could not fetch bundle from '{source}'{detail}")


def _fetch_gist_url(source: str, http_client: httpx.Client) -> BundleManifest:
    parsed = urlparse(source)
    if parsed.netloc == "gist.githubusercontent.com":
        response = http_client.get(source, headers={"User-Agent": "agentpm"})
        response.raise_for_status()
        return _parse_bundle_payload(response.text, source)

    path_parts = [part for part in parsed.path.split("/") if part]
    if not path_parts:
        raise BundleError(f"Invalid GitHub Gist URL: '{source}'")
    gist_id = path_parts[-1]
    api_url = f"https://api.github.com/gists/{gist_id}"
    headers: dict[str, str] = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "agentpm",
    }
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"

    response = http_client.get(api_url, headers=headers)
    response.raise_for_status()
    payload: object = response.json()
    if not isinstance(payload, dict):
        raise BundleError(f"Unexpected Gist API response for '{source}'")

    files = payload.get("files")
    if not isinstance(files, dict) or not files:
        raise BundleError(f"Gist '{source}' contains no files")

    target_file: dict[str, Any] | None = None
    if DEFAULT_BUNDLE_FILENAME in files and isinstance(files[DEFAULT_BUNDLE_FILENAME], dict):
        target_file = files[DEFAULT_BUNDLE_FILENAME]
    else:
        for file_name, file_meta in files.items():
            if (
                isinstance(file_name, str)
                and file_name.endswith(".json")
                and isinstance(file_meta, dict)
            ):
                target_file = file_meta
                break

    if target_file is None:
        raise BundleError(f"No JSON bundle file found in Gist '{source}'")

    content = target_file.get("content")
    if isinstance(content, str):
        return _parse_bundle_payload(content, source)

    raw_url = target_file.get("raw_url")
    if isinstance(raw_url, str):
        raw_resp = http_client.get(raw_url, headers={"User-Agent": "agentpm"})
        raw_resp.raise_for_status()
        return _parse_bundle_payload(raw_resp.text, source)

    raise BundleError(f"Gist file in '{source}' has no readable content")


def _is_plain_bundle_name(source: str) -> bool:
    if not source or not source.strip():
        return False
    return not ("/" in source or "\\" in source or "://" in source or source.startswith("gh:"))


def _load_packaged_curated_bundles() -> list[CuratedBundle]:
    bundles: list[CuratedBundle] = []
    try:
        package_root = files("agentpm.bundles")
    except (ModuleNotFoundError, FileNotFoundError, OSError):
        return bundles

    for resource in sorted(package_root.iterdir(), key=lambda entry: entry.name):
        if not resource.is_file() or not resource.name.endswith(".json"):
            continue
        try:
            manifest = BundleManifest.model_validate_json(resource.read_text(encoding="utf-8"))
        except (OSError, ValidationError):
            continue
        bundles.append(CuratedBundle(source=manifest.name, manifest=manifest))
    return bundles


def _resolve_packaged_curated_bundle(source: str) -> BundleManifest | None:
    for curated in _load_packaged_curated_bundles():
        if curated.manifest.name == source:
            return curated.manifest
    return None


def is_curated_bundle_name(source: str) -> bool:
    if not _is_plain_bundle_name(source):
        return False
    if (_default_local_bundles_dir() / f"{source}.json").is_file():
        return True
    return _resolve_packaged_curated_bundle(source) is not None


def fetch_bundle(source: str, client: httpx.Client | None = None) -> BundleManifest:
    candidate = Path(source).expanduser()
    if candidate.exists():
        bundle_file = candidate / DEFAULT_BUNDLE_FILENAME if candidate.is_dir() else candidate
        if not bundle_file.is_file():
            raise BundleError(f"Bundle file not found: {bundle_file}")
        return _parse_bundle_payload(bundle_file.read_text(encoding="utf-8"), source)

    if _is_plain_bundle_name(source):
        local_curated_file = _default_local_bundles_dir() / f"{source}.json"
        if local_curated_file.is_file():
            return _parse_bundle_payload(local_curated_file.read_text(encoding="utf-8"), source)
        packaged_manifest = _resolve_packaged_curated_bundle(source)
        if packaged_manifest is not None:
            return packaged_manifest

    owns_client = client is None
    http_client = (
        client
        if client is not None
        else httpx.Client(timeout=DEFAULT_HTTP_TIMEOUT_SECONDS, follow_redirects=True)
    )
    try:
        if source.startswith("gh:"):
            return _fetch_gh_shorthand(source, http_client)

        parsed = urlparse(source)
        if parsed.scheme in ("http", "https"):
            if parsed.netloc in ("gist.github.com", "gist.githubusercontent.com"):
                return _fetch_gist_url(source, http_client)
            response = http_client.get(source, headers={"User-Agent": "agentpm"})
            response.raise_for_status()
            return _parse_bundle_payload(response.text, source)
    except httpx.HTTPError as exc:
        raise BundleError(f"Failed to fetch bundle from '{source}': {exc}") from exc
    finally:
        if owns_client:
            http_client.close()

    raise BundleError(f"Unsupported or missing bundle source: '{source}'")


def _read_bundle_lock(base_dir: Path | None) -> BundleLock:
    lock_path = _lock_file_path(base_dir)
    if not lock_path.is_file():
        return BundleLock()
    try:
        return BundleLock.model_validate_json(lock_path.read_text(encoding="utf-8"))
    except (OSError, ValidationError):
        return BundleLock()


def _write_bundle_lock(lock: BundleLock, base_dir: Path | None) -> None:
    lock_path = _lock_file_path(base_dir)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = lock_path.with_suffix(".tmp")
    temp_path.write_text(lock.model_dump_json(indent=2) + "\n", encoding="utf-8")
    os.chmod(temp_path, 0o600)
    temp_path.replace(lock_path)


def _expand_home_token(value: str, home_str: str) -> str:
    return value.replace("${HOME}", home_str)


def _materialize_bundle_server(
    server: BundleMcpServer,
    secret_values: dict[str, str],
    home_str: str,
) -> dict[str, Any]:
    if server.transport == "stdio":
        entry: dict[str, Any] = {
            "command": _expand_home_token(server.command or "", home_str),
            "args": [_expand_home_token(arg, home_str) for arg in server.args],
        }
        if server.cwd is not None:
            entry["cwd"] = _expand_home_token(server.cwd, home_str)
        env_map = {key: secret_values[key] for key in server.required_env if key in secret_values}
        if env_map:
            entry["env"] = env_map
        return entry

    headers = {
        key: _expand_home_token(val, home_str) for key, val in server.headers.items()
    }
    for key in server.required_env:
        if key in secret_values:
            headers[key] = secret_values[key]
    remote_entry: dict[str, Any] = {
        "type": server.transport,
        "url": _expand_home_token(server.url or "", home_str),
    }
    if headers:
        remote_entry["headers"] = headers
    return remote_entry


def _collect_required_secrets(
    bundle: BundleManifest,
    secret_prompt: SecretPrompt | None,
) -> dict[str, str]:
    required_keys: list[str] = []
    seen: set[str] = set()
    for key in bundle.required_env:
        if key not in seen:
            seen.add(key)
            required_keys.append(key)
    for server in bundle.mcp_servers.values():
        for key in server.required_env:
            if key not in seen:
                seen.add(key)
                required_keys.append(key)

    resolved: dict[str, str] = {}
    for key in required_keys:
        if secret_prompt is not None:
            entered = secret_prompt(bundle.name, key)
            if not entered.strip():
                raise MissingEnvSecretError(
                    f"Missing required secret '{key}' for bundle '{bundle.name}'"
                )
            resolved[key] = entered
        elif key in os.environ and os.environ[key].strip():
            resolved[key] = os.environ[key]
        else:
            raise MissingEnvSecretError(
                f"Missing required environment variable '{key}' for bundle '{bundle.name}'"
            )
    return resolved


def install_bundle(
    source: str,
    target_clients: list[str] | None = None,
    *,
    adapters: list[ClientAdapter] | None = None,
    preview: PreviewCallback | None = None,
    confirm: ConfirmCallback | None = None,
    secret_prompt: SecretPrompt | None = None,
    base_dir: Path | None = None,
    http_client: httpx.Client | None = None,
) -> BundleInstallResult:
    bundle = fetch_bundle(source, client=http_client)
    if preview is not None:
        preview(bundle)

    if confirm is None or not confirm(bundle):
        return BundleInstallResult(name=bundle.name, cancelled=True)

    resolved_adapters = (
        adapters if adapters is not None else resolve_target_adapters(target_clients)
    )
    secret_values = _collect_required_secrets(bundle, secret_prompt)

    installer = PluginInstaller(base_dir=base_dir)
    installed_plugins: list[str] = []
    for plugin_entry in bundle.plugins:
        plugin_result = installer.install(
            plugin_entry.source,
            adapters=resolved_adapters,
            secret_prompt=secret_prompt,
        )
        installed_plugins.append(plugin_result.name)

    home_str = str(Path.home().resolve())
    materialized_servers: dict[str, dict[str, Any]] = {
        server_name: _materialize_bundle_server(server, secret_values, home_str)
        for server_name, server in bundle.mcp_servers.items()
    }

    lock = _read_bundle_lock(base_dir)
    lock.bundles[bundle.name] = BundleLockEntry(
        name=bundle.name,
        source=source,
        active=False,
        clients=[adapter.client_name for adapter in resolved_adapters],
        server_names=list(materialized_servers.keys()),
        plugin_names=installed_plugins,
        servers=materialized_servers,
    )
    _write_bundle_lock(lock, base_dir)

    switch_result = activate_bundle(
        bundle.name,
        adapters=resolved_adapters,
        base_dir=base_dir,
    )

    return BundleInstallResult(
        name=bundle.name,
        cancelled=False,
        installed_plugins=installed_plugins,
        synced_servers=list(materialized_servers.keys()),
        synced_clients=switch_result.updated_clients,
        backups=switch_result.backups,
    )


def activate_bundle(
    name: str,
    target_clients: list[str] | None = None,
    *,
    adapters: list[ClientAdapter] | None = None,
    base_dir: Path | None = None,
) -> BundleSwitchResult:
    lock = _read_bundle_lock(base_dir)
    target_entry = lock.bundles.get(name)
    if target_entry is None:
        raise BundleNotFoundError(f"Bundle '{name}' is not installed")

    clients_to_use = (
        target_clients
        if target_clients is not None
        else (target_entry.clients if target_entry.clients else None)
    )
    resolved_adapters = (
        adapters if adapters is not None else resolve_target_adapters(clients_to_use)
    )

    deactivated_bundles: list[str] = []
    backups: dict[str, Path] = {}

    for other_name, other_entry in lock.bundles.items():
        if other_name == name or not other_entry.active:
            continue
        if other_entry.server_names:
            for adapter in resolved_adapters:
                _, backup = adapter.remove_servers(other_entry.server_names)
                if backup is not None:
                    backups[adapter.client_name] = backup
        other_entry.active = False
        deactivated_bundles.append(other_name)

    updated_clients: list[str] = []
    for adapter in resolved_adapters:
        if target_entry.servers:
            backup = adapter.upsert_servers(target_entry.servers)
            if backup is not None:
                backups[adapter.client_name] = backup
        updated_clients.append(adapter.client_name)

    target_entry.active = True
    lock.active_bundle = name
    _write_bundle_lock(lock, base_dir)

    return BundleSwitchResult(
        active_bundle=name,
        deactivated_bundles=deactivated_bundles,
        updated_clients=updated_clients,
        backups=backups,
    )


def deactivate_bundle(
    name: str,
    target_clients: list[str] | None = None,
    *,
    adapters: list[ClientAdapter] | None = None,
    base_dir: Path | None = None,
) -> BundleSwitchResult:
    lock = _read_bundle_lock(base_dir)
    target_entry = lock.bundles.get(name)
    if target_entry is None:
        raise BundleNotFoundError(f"Bundle '{name}' is not installed")

    clients_to_use = (
        target_clients
        if target_clients is not None
        else (target_entry.clients if target_entry.clients else None)
    )
    resolved_adapters = (
        adapters if adapters is not None else resolve_target_adapters(clients_to_use)
    )

    backups: dict[str, Path] = {}
    updated_clients: list[str] = []
    for adapter in resolved_adapters:
        if target_entry.server_names:
            removed, backup = adapter.remove_servers(target_entry.server_names)
            if removed:
                updated_clients.append(adapter.client_name)
            if backup is not None:
                backups[adapter.client_name] = backup

    target_entry.active = False
    if lock.active_bundle == name:
        lock.active_bundle = None
    _write_bundle_lock(lock, base_dir)

    return BundleSwitchResult(
        active_bundle=lock.active_bundle,
        deactivated_bundles=[name],
        updated_clients=updated_clients,
        backups=backups,
    )


def list_bundles(base_dir: Path | None = None) -> BundleLock:
    return _read_bundle_lock(base_dir)


def _default_local_bundles_dir() -> Path:
    return Path.cwd() / "bundles"


def load_curated_bundles(
    repo: str = DEFAULT_CURATED_BUNDLES_REPO,
    local_bundles_dir: Path | None = None,
    client: httpx.Client | None = None,
) -> tuple[list[CuratedBundle], list[str]]:
    bundles: list[CuratedBundle] = []
    warnings: list[str] = []

    resolved_local = (
        local_bundles_dir if local_bundles_dir is not None else _default_local_bundles_dir()
    )
    if resolved_local.is_dir():
        for bundle_file in sorted(resolved_local.glob("*.json")):
            try:
                manifest = BundleManifest.model_validate_json(
                    bundle_file.read_text(encoding="utf-8")
                )
                bundles.append(CuratedBundle(source=str(bundle_file), manifest=manifest))
            except (OSError, ValidationError) as exc:
                warnings.append(f"Skipped invalid local bundle '{bundle_file.name}': {exc}")
        if bundles:
            return bundles, warnings

    if local_bundles_dir is None and client is None:
        packaged = _load_packaged_curated_bundles()
        if packaged:
            return packaged, warnings

    owns_client = client is None
    http_client = (
        client
        if client is not None
        else httpx.Client(timeout=DEFAULT_HTTP_TIMEOUT_SECONDS, follow_redirects=True)
    )
    headers: dict[str, str] = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "agentpm",
    }
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"

    try:
        contents_url = f"https://api.github.com/repos/{repo}/contents/bundles"
        response = http_client.get(contents_url, headers=headers)
        if response.status_code == 404:
            return bundles, warnings
        response.raise_for_status()
        payload: object = response.json()
        if not isinstance(payload, list):
            return bundles, warnings

        for item in payload:
            if not isinstance(item, dict):
                continue
            file_name = item.get("name")
            download_url = item.get("download_url")
            if (
                not isinstance(file_name, str)
                or not file_name.endswith(".json")
                or not isinstance(download_url, str)
            ):
                continue
            try:
                raw_resp = http_client.get(download_url, headers={"User-Agent": "agentpm"})
                raw_resp.raise_for_status()
                manifest = BundleManifest.model_validate_json(raw_resp.text)
                bundles.append(CuratedBundle(source=download_url, manifest=manifest))
            except (httpx.HTTPError, ValidationError) as exc:
                warnings.append(f"Failed to load curated bundle '{file_name}': {exc}")
    except httpx.HTTPError as exc:
        warnings.append(f"Unable to fetch curated bundles from GitHub: {exc}")
    finally:
        if owns_client:
            http_client.close()

    if not bundles:
        packaged = _load_packaged_curated_bundles()
        if packaged:
            return packaged, warnings

    return bundles, warnings


__all__: list[str] = [
    "BundleError",
    "BundleNotFoundError",
    "BundleSecurityError",
    "ConfirmCallback",
    "DEFAULT_BUNDLE_FILENAME",
    "DEFAULT_CURATED_BUNDLES_REPO",
    "PreviewCallback",
    "activate_bundle",
    "deactivate_bundle",
    "export_bundle",
    "fetch_bundle",
    "install_bundle",
    "is_curated_bundle_name",
    "is_secret_env_key",
    "list_bundles",
    "load_curated_bundles",
    "sanitize_portable_string",
]
