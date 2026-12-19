import json
import os
import re
import shutil
import tempfile
from collections.abc import Callable
from importlib.resources import files
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from pydantic import ValidationError

from agentpm.adapters import (
    ClientAdapter,
    resolve_target_adapters,
    resolve_target_adapters_with_warnings,
)
from agentpm.models import (
    BundleInstallResult,
    BundleLock,
    BundleLockEntry,
    BundleManifest,
    BundleMcpServer,
    BundlePluginEntry,
    BundleSkillEntry,
    BundleSwitchResult,
    CuratedBundle,
    InstallScope,
    TransportType,
)
from agentpm.services.installer import (
    InstallError,
    MissingEnvSecretError,
    PluginInstaller,
    SecretPrompt,
)
from agentpm.services.validator import (
    PathContainmentError,
    ensure_within_root,
    validate_plugin,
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
_ENV_REF_PATTERN = re.compile(r"^\$\{(?:env:)?([A-Za-z_][A-Za-z0-9_]*)\}$")
_EMBEDDED_ENV_REF_PATTERN = re.compile(r"\$\{(?:env:)?([A-Za-z_][A-Za-z0-9_]*)\}")
_SAFE_SEGMENT_CLEANUP_RE = re.compile(r"[^A-Za-z0-9._-]+")


class BundleError(RuntimeError):
    pass


class BundleNotFoundError(BundleError):
    pass


class BundleSecurityError(BundleError):
    pass


def _default_base_dir() -> Path:
    return Path.home() / ".agentpm"


def _resolve_project_dir(scope: InstallScope, project_dir: Path | None) -> Path | None:
    if scope not in ("global", "project"):
        raise ValueError(f"Unsupported install scope: '{scope}'")
    if scope == "project":
        return project_dir if project_dir is not None else Path.cwd()
    return project_dir


def _resolve_base_dir(
    base_dir: Path | None,
    scope: InstallScope,
    project_dir: Path | None,
) -> Path:
    if scope not in ("global", "project"):
        raise ValueError(f"Unsupported install scope: '{scope}'")
    if base_dir is not None:
        return base_dir
    if scope == "project":
        root = project_dir if project_dir is not None else Path.cwd()
        return root / ".agentpm"
    return _default_base_dir()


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
            env_refs = _EMBEDDED_ENV_REF_PATTERN.findall(header_val)
            is_secret_header = (
                is_secret_env_key(header_key) or "bearer " in header_val.lower()
            )
            if is_secret_header:
                if env_refs:
                    residual = _EMBEDDED_ENV_REF_PATTERN.sub("", header_val).strip().lower()
                    if residual in {"", "bearer", "basic", "token"}:
                        for env_key in env_refs:
                            required_env.add(env_key)
                        clean_headers[header_key] = _EMBEDDED_ENV_REF_PATTERN.sub(
                            lambda match: f"${{{match.group(1)}}}",
                            header_val,
                        )
                        continue
                required_env.add(header_key.strip())
                continue
            if env_refs:
                for env_key in env_refs:
                    required_env.add(env_key)
                normalized_val = _EMBEDDED_ENV_REF_PATTERN.sub(
                    lambda match: f"${{{match.group(1)}}}",
                    header_val,
                )
                clean_headers[header_key] = sanitize_portable_string(
                    normalized_val, home_dir=home_dir, plugin_roots=plugin_roots
                )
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


def _is_standalone_skill_record(
    name: str,
    source: str,
    install_path: Path,
    server_names: list[str],
    skill_names: list[str],
) -> bool:
    if server_names or (install_path / "mcp.json").is_file() or not skill_names:
        return False
    if ":" in source and not source.startswith(("http://", "https://", "git@")):
        return True
    candidate = Path(source).expanduser()
    if candidate.is_dir():
        return not (candidate / "plugin.json").exists()
    return len(skill_names) == 1 and name == skill_names[0]


def _sanitize_export_source(
    source: str,
    home_dir: Path,
    plugin_roots: dict[Path, str],
    project_dir: Path | None,
) -> str:
    if project_dir is not None:
        candidate = Path(source).expanduser()
        if candidate.is_absolute() and candidate.exists():
            resolved_project = project_dir.resolve()
            resolved_candidate = candidate.resolve()
            if resolved_candidate.is_relative_to(resolved_project):
                return resolved_candidate.relative_to(resolved_project).as_posix()
    return sanitize_portable_string(
        source,
        home_dir=home_dir,
        plugin_roots=plugin_roots,
    )


def export_bundle(
    clients: list[ClientAdapter],
    name: str,
    output_path: Path,
    base_dir: Path | None = None,
    description: str = "",
    scope: InstallScope = "global",
    project_dir: Path | None = None,
) -> BundleManifest:
    resolved_project_dir = _resolve_project_dir(scope, project_dir)
    resolved_base_dir = _resolve_base_dir(base_dir, scope, resolved_project_dir)
    home_dir = Path.home()
    installer = PluginInstaller(
        base_dir=resolved_base_dir,
        scope=scope,
        project_dir=resolved_project_dir,
    )
    install_state = installer.read_state()

    plugin_roots: dict[Path, str] = {}
    plugins: list[BundlePluginEntry] = []
    skill_sources: list[BundleSkillEntry] = []
    seen_skill_entries: set[tuple[str, str]] = set()
    skills: set[str] = set()

    for record in install_state.plugins.values():
        plugin_roots[record.install_path] = "${PLUGIN_ROOT}"
        plugin_roots[record.data_path] = "${PLUGIN_DATA}"
        portable_source = _sanitize_export_source(
            record.source,
            home_dir=home_dir,
            plugin_roots=plugin_roots,
            project_dir=resolved_project_dir,
        )
        if _is_standalone_skill_record(
            record.name,
            record.source,
            record.install_path,
            record.server_names,
            record.skill_names,
        ):
            for skill_name in record.skill_names:
                skills.add(skill_name)
                entry_key = (skill_name, portable_source)
                if entry_key not in seen_skill_entries:
                    seen_skill_entries.add(entry_key)
                    skill_sources.append(
                        BundleSkillEntry(name=skill_name, source=portable_source)
                    )
            continue

        plugin_skills = _discover_plugin_skills(record.install_path)
        skills.update(plugin_skills)
        plugins.append(
            BundlePluginEntry(
                name=record.name,
                source=portable_source,
                skills=plugin_skills,
            )
        )

    if scope == "project" and resolved_project_dir is not None:
        lock = _read_bundle_lock(resolved_base_dir)
        active_bundle_skills = {
            skill_name
            for lock_entry in lock.bundles.values()
            if lock_entry.active
            for skill_name in lock_entry.skill_names
        }
        resolved_project = resolved_project_dir.resolve()
        for adapter in clients:
            for skill_name, skill_path in adapter.list_skills().items():
                if skill_name in skills or skill_name in active_bundle_skills:
                    continue
                try:
                    contained_path = ensure_within_root(resolved_project, skill_path)
                except PathContainmentError:
                    continue
                rel_source = contained_path.relative_to(resolved_project).as_posix()
                skills.add(skill_name)
                entry_key = (skill_name, rel_source)
                if entry_key not in seen_skill_entries:
                    seen_skill_entries.add(entry_key)
                    skill_sources.append(
                        BundleSkillEntry(name=skill_name, source=rel_source)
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
        skill_sources=skill_sources,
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


def _expand_bundle_value(
    value: str,
    home_str: str | None,
    format_env_ref: Callable[[str], str] | None,
) -> str:
    expanded = value
    if home_str is not None:
        expanded = _expand_home_token(expanded, home_str)
    if format_env_ref is not None:
        expanded = _EMBEDDED_ENV_REF_PATTERN.sub(
            lambda match: format_env_ref(match.group(1)),
            expanded,
        )
    return expanded


def _materialize_bundle_server(
    server: BundleMcpServer,
    secret_values: dict[str, str],
    home_str: str | None,
    format_env_ref: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    if server.transport == "stdio":
        entry: dict[str, Any] = {
            "command": _expand_bundle_value(server.command or "", home_str, format_env_ref),
            "args": [
                _expand_bundle_value(arg, home_str, format_env_ref) for arg in server.args
            ],
        }
        if server.cwd is not None:
            entry["cwd"] = _expand_bundle_value(server.cwd, home_str, format_env_ref)
        env_map: dict[str, str] = {}
        for key in server.required_env:
            if key in secret_values:
                env_map[key] = secret_values[key]
            elif format_env_ref is not None:
                env_map[key] = format_env_ref(key)
        if env_map:
            entry["env"] = env_map
        return entry

    referenced_in_headers: set[str] = set()
    headers: dict[str, str] = {}
    for header_key, header_val in server.headers.items():
        updated_val = header_val
        for env_key, secret_val in secret_values.items():
            token = f"${{{env_key}}}"
            if token in updated_val:
                updated_val = updated_val.replace(token, secret_val)
                referenced_in_headers.add(env_key)
        if format_env_ref is not None:
            for match in _EMBEDDED_ENV_REF_PATTERN.finditer(updated_val):
                referenced_in_headers.add(match.group(1))
        headers[header_key] = _expand_bundle_value(updated_val, home_str, format_env_ref)

    for key in server.required_env:
        if key in referenced_in_headers:
            continue
        if key in secret_values:
            headers[key] = secret_values[key]
        elif format_env_ref is not None:
            headers[key] = format_env_ref(key)

    remote_entry: dict[str, Any] = {
        "type": server.transport,
        "url": _expand_bundle_value(server.url or "", home_str, format_env_ref),
    }
    if headers:
        remote_entry["headers"] = headers
    return remote_entry


def _adapt_servers_for_client(
    servers: dict[str, dict[str, Any]],
    adapter: ClientAdapter,
    *,
    rewrite_env_refs: bool,
) -> dict[str, dict[str, Any]]:
    if not rewrite_env_refs:
        return servers

    adapted: dict[str, dict[str, Any]] = {}
    for server_name, raw_server in servers.items():
        copied = dict(raw_server)
        for field_name in ("command", "cwd", "url"):
            raw_val = copied.get(field_name)
            if isinstance(raw_val, str):
                copied[field_name] = _EMBEDDED_ENV_REF_PATTERN.sub(
                    lambda match: adapter.format_env_ref(match.group(1)),
                    raw_val,
                )
        raw_args = copied.get("args")
        if isinstance(raw_args, list):
            copied["args"] = [
                _EMBEDDED_ENV_REF_PATTERN.sub(
                    lambda match: adapter.format_env_ref(match.group(1)),
                    arg,
                )
                if isinstance(arg, str)
                else arg
                for arg in raw_args
            ]
        raw_env = copied.get("env")
        if isinstance(raw_env, dict):
            adapted_env: dict[str, str] = {}
            for env_key, env_val in raw_env.items():
                if not isinstance(env_key, str) or not isinstance(env_val, str):
                    continue
                match = _ENV_REF_PATTERN.match(env_val.strip())
                adapted_env[env_key] = (
                    adapter.format_env_ref(match.group(1)) if match is not None else env_val
                )
            copied["env"] = adapted_env
        raw_headers = copied.get("headers")
        if isinstance(raw_headers, dict):
            adapted_headers: dict[str, str] = {}
            for header_key, header_val in raw_headers.items():
                if not isinstance(header_key, str) or not isinstance(header_val, str):
                    continue
                adapted_headers[header_key] = _EMBEDDED_ENV_REF_PATTERN.sub(
                    lambda match: adapter.format_env_ref(match.group(1)),
                    header_val,
                )
            copied["headers"] = adapted_headers
        adapted[server_name] = copied
    return adapted


def _safe_bundle_stage_segment(raw: str) -> str:
    stripped = raw.strip().replace("/", "--").replace("\\", "-")
    cleaned = _SAFE_SEGMENT_CLEANUP_RE.sub("-", stripped).strip(".-")
    if not cleaned or cleaned in {".", ".."} or ".." in cleaned:
        raise BundleError(f"Unsafe bundle or skill identifier: '{raw}'")
    return cleaned


def _validate_skill_key(skill_name: str) -> str:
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
        raise BundleError(f"Unsafe skill name: '{skill_name}'")
    return stripped


def _resolve_skill_source(source: str, project_dir: Path | None) -> str:
    stripped = source.strip()
    if not stripped:
        raise BundleError("Bundle skill source must not be empty")
    if "${HOME}" in stripped:
        stripped = stripped.replace("${HOME}", str(Path.home().resolve()))
    if stripped.startswith(("https://", "http://", "git@", "gh:")):
        return stripped
    if ":" in stripped:
        return stripped

    candidate = Path(stripped).expanduser()
    if candidate.is_absolute():
        return str(candidate)

    if project_dir is not None:
        raw_target = project_dir / candidate
        try:
            contained = ensure_within_root(project_dir, raw_target)
        except PathContainmentError as exc:
            raise BundleError(
                f"Bundle skill source '{source}' escapes project directory '{project_dir}'"
            ) from exc
        if contained.exists() or raw_target.is_symlink():
            return str(contained)
        if stripped.startswith((".", "/")) or "\\" in stripped:
            raise BundleError(
                f"Bundle skill source '{source}' not found inside '{project_dir}'"
            )

    return stripped


def _stage_bundle_skill_entry(
    bundle_name: str,
    entry: BundleSkillEntry,
    installer: PluginInstaller,
    project_dir: Path | None = None,
) -> tuple[dict[str, Path], list[str]]:
    installer.plugins_dir.mkdir(parents=True, exist_ok=True)
    safe_bundle = _safe_bundle_stage_segment(bundle_name)
    safe_entry = _safe_bundle_stage_segment(entry.name)
    stage_dir_name = f"bundle--{safe_bundle}--{safe_entry}"
    try:
        install_path = ensure_within_root(
            installer.plugins_dir,
            installer.plugins_dir / stage_dir_name,
        )
    except PathContainmentError as exc:
        raise BundleError(str(exc)) from exc

    resolved_source = _resolve_skill_source(entry.source, project_dir)
    with tempfile.TemporaryDirectory() as staging_str:
        try:
            staged_dir, warnings = installer._stage_source(resolved_source, Path(staging_str))
        except InstallError as exc:
            raise BundleError(
                f"Failed to stage bundle skill '{entry.name}' from '{entry.source}': {exc}"
            ) from exc
        validation = validate_plugin(staged_dir)
        if not validation.is_valid or validation.manifest is None:
            reasons = "; ".join(f"{err.path}: {err.message}" for err in validation.errors)
            raise BundleError(f"Bundle skill '{entry.name}' validation failed: {reasons}")

        if install_path.exists():
            shutil.rmtree(install_path)
        shutil.copytree(
            staged_dir,
            install_path,
            symlinks=True,
            ignore=shutil.ignore_patterns(".git"),
        )

    installed_validation = validate_plugin(install_path)
    if not installed_validation.is_valid:
        shutil.rmtree(install_path, ignore_errors=True)
        reasons = "; ".join(
            f"{err.path}: {err.message}" for err in installed_validation.errors
        )
        raise BundleError(f"Staged bundle skill '{entry.name}' validation failed: {reasons}")

    if not installed_validation.skills:
        shutil.rmtree(install_path, ignore_errors=True)
        raise BundleError(f"Bundle skill source '{entry.source}' contains no valid SKILL.md files")

    selected_skills = installed_validation.skills
    if len(installed_validation.skills) > 1:
        matched = [
            skill
            for skill in installed_validation.skills
            if skill.frontmatter.name == entry.name or Path(skill.directory).name == entry.name
        ]
        if not matched:
            shutil.rmtree(install_path, ignore_errors=True)
            raise BundleError(f"Skill '{entry.name}' not found in '{entry.source}'")
        selected_skills = matched

    skill_paths: dict[str, Path] = {}
    for skill in selected_skills:
        skill_name = _validate_skill_key(skill.frontmatter.name)
        try:
            skill_dir = ensure_within_root(install_path, install_path / skill.directory)
        except PathContainmentError as exc:
            raise BundleError(str(exc)) from exc
        skill_paths[skill_name] = skill_dir
    return skill_paths, warnings


def _read_standalone_skills(
    base_dir: Path,
    scope: InstallScope,
    project_dir: Path | None,
) -> set[str]:
    installer = PluginInstaller(
        base_dir=base_dir,
        scope=scope,
        project_dir=project_dir,
    )
    state = installer.read_state()
    return {
        skill_name
        for record in state.plugins.values()
        for skill_name in record.skill_names
    }


def _resolve_bundle_adapters(
    target_clients: list[str] | None,
    adapters: list[ClientAdapter] | None,
    scope: InstallScope,
    project_dir: Path | None,
) -> tuple[list[ClientAdapter], list[str]]:
    if adapters is not None:
        if target_clients is not None:
            allowed = set(target_clients)
            return [adapter for adapter in adapters if adapter.client_name in allowed], []
        return adapters, []
    if scope == "global" and project_dir is None:
        return resolve_target_adapters(target_clients), []
    return resolve_target_adapters_with_warnings(
        target_clients,
        scope=scope,
        project_dir=project_dir,
    )


def _resolve_cleanup_adapters(
    client_names: list[str],
    current_adapters: list[ClientAdapter],
    explicit_adapters: list[ClientAdapter] | None,
    scope: InstallScope,
    project_dir: Path | None,
) -> list[ClientAdapter]:
    if explicit_adapters is not None:
        if not client_names:
            return explicit_adapters
        allowed = set(client_names)
        matched = [adapter for adapter in explicit_adapters if adapter.client_name in allowed]
        return matched if matched else explicit_adapters

    by_name: dict[str, ClientAdapter] = {
        adapter.client_name: adapter for adapter in current_adapters
    }
    requested = client_names if client_names else list(by_name.keys())
    missing = [client_name for client_name in requested if client_name not in by_name]
    if missing:
        extra_adapters, _ = _resolve_bundle_adapters(
            missing,
            None,
            scope,
            project_dir,
        )
        for adapter in extra_adapters:
            by_name[adapter.client_name] = adapter
    return [by_name[client_name] for client_name in requested if client_name in by_name]


def _default_env_ref(key: str) -> str:
    return f"${{{key}}}"


def _dedupe_ordered(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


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
    scope: InstallScope = "global",
    project_dir: Path | None = None,
    write_secrets: bool | None = None,
) -> BundleInstallResult:
    resolved_project_dir = _resolve_project_dir(scope, project_dir)
    resolved_base_dir = _resolve_base_dir(base_dir, scope, resolved_project_dir)

    bundle = fetch_bundle(source, client=http_client)
    if preview is not None:
        preview(bundle)

    if confirm is None or not confirm(bundle):
        return BundleInstallResult(name=bundle.name, cancelled=True, scope=scope)

    resolved_adapters, warnings = _resolve_bundle_adapters(
        target_clients,
        adapters,
        scope,
        resolved_project_dir,
    )

    if (
        scope == "project"
        and resolved_project_dir is not None
        and not _is_agentpm_gitignored(resolved_project_dir)
    ):
        gitignore_path = resolved_project_dir / ".gitignore"
        warnings.append(
            f"'.agentpm/' is not ignored in {gitignore_path}; "
            "add '.agentpm/' to .gitignore to avoid committing staged plugin files"
        )

    effective_write_secrets = (
        write_secrets if write_secrets is not None else (scope == "global")
    )
    secret_values = (
        _collect_required_secrets(bundle, secret_prompt)
        if effective_write_secrets
        else {}
    )

    installer = PluginInstaller(
        base_dir=resolved_base_dir,
        scope=scope,
        project_dir=resolved_project_dir,
    )
    installed_plugins: list[str] = []
    synced_skills: list[str] = []
    for plugin_entry in bundle.plugins:
        plugin_result = installer.install(
            plugin_entry.source,
            adapters=resolved_adapters,
            secret_prompt=secret_prompt,
            write_secrets=effective_write_secrets,
        )
        installed_plugins.append(plugin_result.name)
        synced_skills.extend(plugin_result.synced_skills)
        warnings.extend(plugin_result.warnings)

    staged_skill_paths: dict[str, Path] = {}
    for skill_entry in bundle.skill_sources:
        entry_paths, entry_warnings = _stage_bundle_skill_entry(
            bundle.name,
            skill_entry,
            installer,
            project_dir=resolved_project_dir,
        )
        staged_skill_paths.update(entry_paths)
        warnings.extend(entry_warnings)

    skill_names = list(staged_skill_paths.keys())

    home_str = str(Path.home().resolve()) if scope == "global" else None
    lock_format_env_ref: Callable[[str], str] | None
    if effective_write_secrets:
        lock_format_env_ref = None
    elif len(resolved_adapters) == 1:
        lock_format_env_ref = resolved_adapters[0].format_env_ref
    else:
        lock_format_env_ref = _default_env_ref

    materialized_servers: dict[str, dict[str, Any]] = {
        server_name: _materialize_bundle_server(
            server,
            secret_values,
            home_str,
            format_env_ref=lock_format_env_ref,
        )
        for server_name, server in bundle.mcp_servers.items()
    }

    lock = _read_bundle_lock(resolved_base_dir)
    previous_entry = lock.bundles.get(bundle.name)
    if previous_entry is not None and previous_entry.active:
        cleanup_adapters = _resolve_cleanup_adapters(
            previous_entry.clients,
            resolved_adapters,
            adapters,
            scope,
            resolved_project_dir,
        )
        current_client_names = {adapter.client_name for adapter in resolved_adapters}
        standalone_and_other_skills = _read_standalone_skills(
            resolved_base_dir,
            scope,
            resolved_project_dir,
        )
        other_active_servers: set[str] = set()
        for other_name, other_entry in lock.bundles.items():
            if other_name != bundle.name and other_entry.active:
                standalone_and_other_skills.update(other_entry.skill_names)
                other_active_servers.update(other_entry.server_names)
        retained_protected_skills = standalone_and_other_skills | set(skill_names)
        dropped_server_names = [
            srv for srv in previous_entry.server_names if srv not in materialized_servers
        ]
        dropped_skill_names = [
            sname
            for sname in previous_entry.skill_names
            if sname not in retained_protected_skills
        ]
        removed_client_servers = [
            srv for srv in previous_entry.server_names if srv not in other_active_servers
        ]
        removed_client_skills = [
            sname
            for sname in previous_entry.skill_names
            if sname not in standalone_and_other_skills
        ]
        for adapter in cleanup_adapters:
            if adapter.client_name in current_client_names:
                if dropped_server_names:
                    adapter.remove_servers(dropped_server_names)
                if dropped_skill_names:
                    adapter.remove_skills(dropped_skill_names)
            else:
                if removed_client_servers:
                    adapter.remove_servers(removed_client_servers)
                if removed_client_skills:
                    adapter.remove_skills(removed_client_skills)

    if previous_entry is not None:
        resolved_plugins_dir = installer.plugins_dir.resolve()
        retained_paths = {path.resolve() for path in staged_skill_paths.values()}
        for old_path in previous_entry.skill_paths.values():
            resolved_old = old_path.resolve()
            if resolved_old in retained_paths or not resolved_old.is_relative_to(
                resolved_plugins_dir
            ):
                continue
            rel_parts = resolved_old.relative_to(resolved_plugins_dir).parts
            if not rel_parts or not rel_parts[0].startswith("bundle--"):
                continue
            stage_root = installer.plugins_dir / rel_parts[0]
            resolved_stage_root = stage_root.resolve()
            if any(
                retained.is_relative_to(resolved_stage_root)
                for retained in retained_paths
            ):
                continue
            if stage_root.exists():
                try:
                    safe_parent = ensure_within_root(installer.plugins_dir, stage_root)
                except PathContainmentError:
                    continue
                shutil.rmtree(safe_parent, ignore_errors=True)

    lock.bundles[bundle.name] = BundleLockEntry(
        name=bundle.name,
        source=source,
        active=False,
        scope=scope,
        write_secrets=effective_write_secrets,
        clients=[adapter.client_name for adapter in resolved_adapters],
        server_names=list(materialized_servers.keys()),
        plugin_names=installed_plugins,
        skill_names=skill_names,
        skill_paths=staged_skill_paths,
        prerequisites=list(bundle.prerequisites),
        port_checks=list(bundle.port_checks),
        servers=materialized_servers,
    )
    _write_bundle_lock(lock, resolved_base_dir)

    switch_result = _activate_bundle_impl(
        bundle.name,
        resolved_adapters=resolved_adapters,
        explicit_adapters=adapters,
        resolved_base_dir=resolved_base_dir,
        scope=scope,
        resolved_project_dir=resolved_project_dir,
    )

    if staged_skill_paths:
        for adapter in resolved_adapters:
            if adapter.skills_dir is None:
                warnings.append(
                    f"{adapter.display_name} does not support skill directories; "
                    "skipped skill wiring"
                )
            else:
                for skill_name, skill_path in staged_skill_paths.items():
                    if skill_path.is_dir():
                        synced_skills.append(skill_name)

    return BundleInstallResult(
        name=bundle.name,
        cancelled=False,
        scope=scope,
        installed_plugins=installed_plugins,
        synced_servers=list(materialized_servers.keys()),
        synced_skills=_dedupe_ordered(synced_skills),
        synced_clients=switch_result.updated_clients,
        backups=switch_result.backups,
        post_install_notes=list(bundle.post_install_notes),
        warnings=_dedupe_ordered(warnings),
    )


def _activate_bundle_impl(
    name: str,
    *,
    resolved_adapters: list[ClientAdapter],
    explicit_adapters: list[ClientAdapter] | None,
    resolved_base_dir: Path,
    scope: InstallScope,
    resolved_project_dir: Path | None,
) -> BundleSwitchResult:
    lock = _read_bundle_lock(resolved_base_dir)
    target_entry = lock.bundles.get(name)
    if target_entry is None:
        raise BundleNotFoundError(f"Bundle '{name}' is not installed")

    standalone_skills = _read_standalone_skills(
        resolved_base_dir,
        scope,
        resolved_project_dir,
    )
    protected_skills = standalone_skills | set(target_entry.skill_names)

    target_client_names = {adapter.client_name for adapter in resolved_adapters}
    deactivated_bundles: list[str] = []
    backups: dict[str, Path] = {}

    for other_name, other_entry in lock.bundles.items():
        if other_name == name or not other_entry.active:
            continue
        cleanup_adapters = _resolve_cleanup_adapters(
            other_entry.clients,
            resolved_adapters,
            explicit_adapters,
            scope,
            resolved_project_dir,
        )
        shared_removable_servers = [
            srv for srv in other_entry.server_names if srv not in target_entry.servers
        ]
        shared_removable_skills = [
            sname for sname in other_entry.skill_names if sname not in protected_skills
        ]
        dropped_client_skills = [
            sname for sname in other_entry.skill_names if sname not in standalone_skills
        ]
        for adapter in cleanup_adapters:
            if adapter.client_name in target_client_names:
                if shared_removable_servers:
                    _, backup = adapter.remove_servers(shared_removable_servers)
                    if backup is not None:
                        backups[adapter.client_name] = backup
                if shared_removable_skills:
                    adapter.remove_skills(shared_removable_skills)
            else:
                if other_entry.server_names:
                    _, backup = adapter.remove_servers(other_entry.server_names)
                    if backup is not None:
                        backups[adapter.client_name] = backup
                if dropped_client_skills:
                    adapter.remove_skills(dropped_client_skills)
        other_entry.active = False
        deactivated_bundles.append(other_name)

    target_skills = {
        skill_name: skill_path
        for skill_name, skill_path in target_entry.skill_paths.items()
        if skill_path.is_dir()
    }
    rewrite_env_refs = (
        (not target_entry.write_secrets)
        if target_entry.write_secrets is not None
        else (target_entry.scope == "project")
    )

    updated_clients: list[str] = []
    for adapter in resolved_adapters:
        if target_entry.servers:
            per_adapter_servers = _adapt_servers_for_client(
                target_entry.servers,
                adapter,
                rewrite_env_refs=rewrite_env_refs,
            )
            backup = adapter.upsert_servers(per_adapter_servers)
            if backup is not None:
                backups[adapter.client_name] = backup
        if target_skills:
            adapter.install_skills(target_skills)
        updated_clients.append(adapter.client_name)

    target_entry.active = True
    lock.active_bundle = name
    _write_bundle_lock(lock, resolved_base_dir)

    return BundleSwitchResult(
        active_bundle=name,
        deactivated_bundles=deactivated_bundles,
        updated_clients=updated_clients,
        backups=backups,
    )


def activate_bundle(
    name: str,
    target_clients: list[str] | None = None,
    *,
    adapters: list[ClientAdapter] | None = None,
    base_dir: Path | None = None,
    scope: InstallScope = "global",
    project_dir: Path | None = None,
) -> BundleSwitchResult:
    resolved_project_dir = _resolve_project_dir(scope, project_dir)
    resolved_base_dir = _resolve_base_dir(base_dir, scope, resolved_project_dir)

    lock = _read_bundle_lock(resolved_base_dir)
    target_entry = lock.bundles.get(name)
    if target_entry is None:
        raise BundleNotFoundError(f"Bundle '{name}' is not installed")

    clients_to_use = (
        target_clients
        if target_clients is not None
        else (target_entry.clients if target_entry.clients else None)
    )
    resolved_adapters, _ = _resolve_bundle_adapters(
        clients_to_use,
        adapters,
        scope,
        resolved_project_dir,
    )
    return _activate_bundle_impl(
        name,
        resolved_adapters=resolved_adapters,
        explicit_adapters=adapters,
        resolved_base_dir=resolved_base_dir,
        scope=scope,
        resolved_project_dir=resolved_project_dir,
    )


def deactivate_bundle(
    name: str,
    target_clients: list[str] | None = None,
    *,
    adapters: list[ClientAdapter] | None = None,
    base_dir: Path | None = None,
    scope: InstallScope = "global",
    project_dir: Path | None = None,
) -> BundleSwitchResult:
    resolved_project_dir = _resolve_project_dir(scope, project_dir)
    resolved_base_dir = _resolve_base_dir(base_dir, scope, resolved_project_dir)

    lock = _read_bundle_lock(resolved_base_dir)
    target_entry = lock.bundles.get(name)
    if target_entry is None:
        raise BundleNotFoundError(f"Bundle '{name}' is not installed")

    clients_to_use = (
        target_clients
        if target_clients is not None
        else (target_entry.clients if target_entry.clients else None)
    )
    resolved_adapters, _ = _resolve_bundle_adapters(
        clients_to_use,
        adapters,
        scope,
        resolved_project_dir,
    )

    protected_skills = _read_standalone_skills(
        resolved_base_dir,
        scope,
        resolved_project_dir,
    )
    protected_servers: set[str] = set()
    for other_name, other_entry in lock.bundles.items():
        if other_name == name or not other_entry.active:
            continue
        protected_skills.update(other_entry.skill_names)
        protected_servers.update(other_entry.server_names)

    removable_servers = [
        srv for srv in target_entry.server_names if srv not in protected_servers
    ]
    removable_skills = [
        sname for sname in target_entry.skill_names if sname not in protected_skills
    ]

    backups: dict[str, Path] = {}
    updated_clients: list[str] = []
    for adapter in resolved_adapters:
        client_changed = False
        if removable_servers:
            removed_servers, backup = adapter.remove_servers(removable_servers)
            if removed_servers:
                client_changed = True
            if backup is not None:
                backups[adapter.client_name] = backup
        if removable_skills:
            removed_skills = adapter.remove_skills(removable_skills)
            if removed_skills:
                client_changed = True
        if client_changed:
            updated_clients.append(adapter.client_name)

    target_entry.active = False
    if lock.active_bundle == name:
        lock.active_bundle = None
    _write_bundle_lock(lock, resolved_base_dir)

    return BundleSwitchResult(
        active_bundle=lock.active_bundle,
        deactivated_bundles=[name],
        updated_clients=updated_clients,
        backups=backups,
    )


def list_bundles(
    base_dir: Path | None = None,
    scope: InstallScope = "global",
    project_dir: Path | None = None,
) -> BundleLock:
    resolved_project_dir = _resolve_project_dir(scope, project_dir)
    resolved_base_dir = _resolve_base_dir(base_dir, scope, resolved_project_dir)
    return _read_bundle_lock(resolved_base_dir)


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
