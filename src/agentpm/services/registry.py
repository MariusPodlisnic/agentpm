import hashlib
import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field, ValidationError

from agentpm.models import (
    CuratedBundle,
    McpRegistryEnvVar,
    McpRegistryPackage,
    McpRegistryRemote,
    McpRegistryServerDetail,
    RegistryEntry,
    RegistryItemType,
    SearchCacheEntry,
    SearchItemFilter,
    SearchResponse,
)
from agentpm.services.validator import parse_skill_frontmatter

MCP_REGISTRY_URL: str = "https://registry.modelcontextprotocol.io/v0/servers"
GITHUB_REPO_SEARCH_URL: str = "https://api.github.com/search/repositories"
OFFICIAL_REGISTRY_META_KEY: str = "io.modelcontextprotocol.registry/official"
DEFAULT_CACHE_TTL_SECONDS: float = 900.0
DEFAULT_HTTP_TIMEOUT_SECONDS: float = 10.0
MAX_SKILL_FETCHES_PER_SEARCH: int = 10
_GITHUB_FULL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
VALID_SEARCH_FILTERS: tuple[SearchItemFilter, ...] = (
    "all",
    "mcp",
    "skill",
    "plugin",
    "bundle",
)


class _TimedCacheModel(BaseModel):
    cached_at: float


class _TreeCacheEntry(_TimedCacheModel):
    paths: list[str] = Field(default_factory=list)


class _SkillCacheEntry(_TimedCacheModel):
    entry: RegistryEntry | None = None


def _default_curated_bundles() -> tuple[list[CuratedBundle], list[str]]:
    from agentpm.services.bundles import load_curated_bundles

    return load_curated_bundles()


def _is_safe_repo_path(path: str) -> bool:
    stripped = path.strip()
    if not stripped or stripped.startswith("/") or "\\" in stripped:
        return False
    return ".." not in Path(stripped).parts


def _is_safe_github_full_name(full_name: str) -> bool:
    if not _GITHUB_FULL_NAME_RE.fullmatch(full_name):
        return False
    return all(".." not in segment for segment in full_name.split("/"))


def _is_safe_skill_name(name: str) -> bool:
    stripped = name.strip()
    if not stripped or stripped != name:
        return False
    if any(bad in stripped for bad in ("/", "\\", ":", "..")):
        return False
    return not stripped.startswith(".")


def _extract_skill_paths(tree_items: object) -> list[str]:
    if not isinstance(tree_items, list):
        return []
    paths: list[str] = []
    for item in tree_items:
        if not isinstance(item, dict) or item.get("type") != "blob":
            continue
        raw_path = item.get("path")
        if (
            isinstance(raw_path, str)
            and _is_safe_repo_path(raw_path)
            and (raw_path == "SKILL.md" or raw_path.endswith("/SKILL.md"))
        ):
            paths.append(raw_path)
    return paths


def _matches_query(query: str, *fields: str) -> bool:
    tokens = [token for token in query.strip().lower().split() if token]
    if not tokens:
        return True
    haystack = " ".join(field for field in fields if field).lower()
    return all(token in haystack for token in tokens)


def _prioritize_skill_paths(paths: list[str], query: str) -> list[str]:
    tokens = [token for token in query.strip().lower().split() if token]
    if not tokens:
        return list(paths)
    matched: list[str] = []
    unmatched: list[str] = []
    for path in paths:
        lowered = path.lower()
        if all(token in lowered for token in tokens):
            matched.append(path)
        else:
            unmatched.append(path)
    return [*matched, *unmatched]


def _is_rate_limit_error(exc: httpx.HTTPError) -> bool:
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (403, 429)


def _format_github_http_warning(prefix: str, exc: httpx.HTTPError) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        status_code = exc.response.status_code
        detail = f"HTTP {status_code}"
        if status_code in (403, 429):
            detail = f"{detail} rate limit"
        try:
            payload: object = exc.response.json()
            if isinstance(payload, dict) and isinstance(payload.get("message"), str):
                detail = f"{detail} ({payload['message']})"
        except ValueError:
            pass
        return f"{prefix}: {detail}"
    return f"{prefix}: {exc}"


def _merge_expanded_github_entries(
    repo_entries: list[RegistryEntry],
    *,
    discovered_by_repo: dict[str, tuple[list[RegistryEntry], int, bool]],
    query: str,
    item_type: SearchItemFilter,
) -> list[RegistryEntry]:
    expanded: list[RegistryEntry] = []
    seen_keys: set[tuple[str, str | None]] = set()

    def append_unique(candidate: RegistryEntry) -> None:
        key = (candidate.name, candidate.skill_path)
        if key not in seen_keys:
            seen_keys.add(key)
            expanded.append(candidate)

    for repo_entry in repo_entries:
        matched_skills, valid_count, tree_failed = discovered_by_repo.get(
            repo_entry.name,
            ([], 0, False),
        )
        if repo_entry.item_type == "Skill":
            if matched_skills:
                for skill_entry in matched_skills:
                    append_unique(skill_entry)
            elif (
                tree_failed
                or valid_count == 0
                or _matches_query(query, repo_entry.name, repo_entry.description)
            ):
                append_unique(repo_entry)
        else:
            if item_type == "all":
                append_unique(repo_entry)
            for skill_entry in matched_skills:
                append_unique(skill_entry)

    return expanded


def _default_cache_dir() -> Path:
    return Path.home() / ".agentpm" / "cache"


def _extract_official_meta(item: dict[str, Any], server_data: dict[str, Any]) -> dict[str, Any]:
    raw_meta = item.get("_meta")
    if not isinstance(raw_meta, dict):
        raw_meta = server_data.get("_meta")
    if not isinstance(raw_meta, dict):
        return {}
    official = raw_meta.get(OFFICIAL_REGISTRY_META_KEY)
    return official if isinstance(official, dict) else {}


def _extract_transports(server_data: dict[str, Any]) -> str:
    transports: list[str] = []

    raw_packages = server_data.get("packages")
    if isinstance(raw_packages, list):
        for package in raw_packages:
            if not isinstance(package, dict):
                continue
            transport_value = package.get("transport")
            if isinstance(transport_value, dict):
                transport_type = transport_value.get("type")
                if isinstance(transport_type, str) and transport_type not in transports:
                    transports.append(transport_type)
            elif isinstance(transport_value, str) and transport_value not in transports:
                transports.append(transport_value)

    raw_remotes = server_data.get("remotes")
    if isinstance(raw_remotes, list):
        for remote in raw_remotes:
            if not isinstance(remote, dict):
                continue
            remote_type = remote.get("type")
            if isinstance(remote_type, str) and remote_type not in transports:
                transports.append(remote_type)
            else:
                remote_transport = remote.get("transport")
                if isinstance(remote_transport, dict):
                    nested_type = remote_transport.get("type")
                    if isinstance(nested_type, str) and nested_type not in transports:
                        transports.append(nested_type)

    return ", ".join(transports) if transports else "unknown"


def _extract_repository_url(server_data: dict[str, Any]) -> str | None:
    repository = server_data.get("repository")
    if isinstance(repository, dict):
        url = repository.get("url")
        if isinstance(url, str) and url.strip():
            return url
    return None


def _extract_required_env(server_data: dict[str, Any]) -> list[str]:
    env_names: list[str] = []
    raw_packages = server_data.get("packages")
    if isinstance(raw_packages, list):
        for package in raw_packages:
            if not isinstance(package, dict):
                continue
            env_vars = package.get("environmentVariables")
            if not isinstance(env_vars, list):
                continue
            for env_var in env_vars:
                if not isinstance(env_var, dict):
                    continue
                name = env_var.get("name")
                if isinstance(name, str) and name.strip() and name not in env_names:
                    env_names.append(name.strip())
    return env_names


def _extract_tools(server_data: dict[str, Any]) -> list[str]:
    raw_tools = server_data.get("tools")
    if not isinstance(raw_tools, list):
        return []
    tools: list[str] = []
    for item in raw_tools:
        if isinstance(item, str) and item.strip():
            tools.append(item.strip())
        elif isinstance(item, dict):
            name = item.get("name")
            if isinstance(name, str) and name.strip():
                tools.append(name.strip())
    return tools


def _iter_active_mcp_servers(
    raw_servers: list[dict[str, Any]],
) -> list[tuple[str, bool, dict[str, Any]]]:
    active: list[tuple[str, bool, dict[str, Any]]] = []
    for item in raw_servers:
        server_data = item.get("server")
        if not isinstance(server_data, dict):
            server_data = item

        official_meta = _extract_official_meta(item, server_data)
        if official_meta.get("status") != "active":
            continue

        name = server_data.get("name")
        if not isinstance(name, str) or not name.strip():
            continue

        is_latest = bool(official_meta.get("isLatest", False))
        active.append((name, is_latest, server_data))
    return active


def _parse_registry_packages(raw_packages: object) -> list[McpRegistryPackage]:
    if not isinstance(raw_packages, list):
        return []
    packages: list[McpRegistryPackage] = []
    for item in raw_packages:
        if not isinstance(item, dict):
            continue
        registry_type = item.get("registryType")
        identifier = item.get("identifier")
        if (
            not isinstance(registry_type, str)
            or not registry_type.strip()
            or not isinstance(identifier, str)
            or not identifier.strip()
        ):
            continue

        raw_env_vars = item.get("environmentVariables")
        env_vars: list[McpRegistryEnvVar] = []
        if isinstance(raw_env_vars, list):
            for env_item in raw_env_vars:
                if not isinstance(env_item, dict):
                    continue
                env_name = env_item.get("name")
                if not isinstance(env_name, str) or not env_name.strip():
                    continue
                try:
                    env_vars.append(McpRegistryEnvVar.model_validate(env_item))
                except ValidationError:
                    continue

        package_payload = dict(item)
        package_payload["environmentVariables"] = env_vars
        try:
            packages.append(McpRegistryPackage.model_validate(package_payload))
        except ValidationError:
            continue
    return packages


def _parse_registry_remotes(raw_remotes: object) -> list[McpRegistryRemote]:
    if not isinstance(raw_remotes, list):
        return []
    remotes: list[McpRegistryRemote] = []
    for item in raw_remotes:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        if not isinstance(url, str) or not url.strip():
            continue
        transport_value = item.get("type")
        if not (isinstance(transport_value, str) and transport_value.strip()):
            transport_value = item.get("transport")
        if isinstance(transport_value, dict):
            transport_value = transport_value.get("type")
        if not isinstance(transport_value, str) or not transport_value.strip():
            continue
        try:
            remotes.append(McpRegistryRemote.model_validate(item))
        except ValidationError:
            continue
    return remotes


def _classify_github_repo(topics: list[str]) -> RegistryItemType:
    normalized = {topic.lower() for topic in topics}
    if "agent-skills" in normalized and "agent-plugin" not in normalized:
        return "Skill"
    return "Plugin"


class RegistryService:
    def __init__(
        self,
        client: httpx.Client | None = None,
        cache_dir: Path | None = None,
        cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
        github_token: str | None = None,
        clock: Callable[[], float] | None = None,
        curated_bundles_fn: Callable[[], tuple[list[CuratedBundle], list[str]]] | None = None,
    ) -> None:
        self._owns_client = client is None
        self._client = (
            client
            if client is not None
            else httpx.Client(timeout=DEFAULT_HTTP_TIMEOUT_SECONDS, follow_redirects=True)
        )
        self._cache_dir = cache_dir if cache_dir is not None else _default_cache_dir()
        self._cache_ttl_seconds = cache_ttl_seconds
        self._github_token = (
            github_token
            if github_token is not None
            else os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        )
        self._clock: Callable[[], float] = clock if clock is not None else time.time
        self._curated_bundles_fn = curated_bundles_fn

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "RegistryService":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _github_api_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "agentpm",
        }
        if self._github_token:
            headers["Authorization"] = f"Bearer {self._github_token}"
        return headers

    def _cache_file_path(self, source: str, query: str, limit: int) -> Path:
        key_input = f"{source}:{query.strip().lower()}:{limit}".encode()
        digest = hashlib.sha256(key_input).hexdigest()[:24]
        return self._cache_dir / f"{source}_{digest}.json"

    def _read_model_cache[CacheModelT: BaseModel](
        self,
        path: Path,
        model_cls: type[CacheModelT],
    ) -> CacheModelT | None:
        if not path.is_file():
            return None
        try:
            cached = model_cls.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValidationError):
            return None
        cached_at = getattr(cached, "cached_at", None)
        if not isinstance(cached_at, (int, float)) or isinstance(cached_at, bool):
            return None
        age = self._clock() - float(cached_at)
        if age < 0 or age >= self._cache_ttl_seconds:
            return None
        return cached

    def _write_model_cache(self, path: Path, payload: BaseModel) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp_path = path.with_suffix(".tmp")
            temp_path.write_text(payload.model_dump_json(), encoding="utf-8")
            temp_path.replace(path)
        except OSError:
            return

    def _read_cache(self, path: Path) -> list[RegistryEntry] | None:
        cached = self._read_model_cache(path, SearchCacheEntry)
        return cached.results if cached is not None else None

    def _write_cache(self, path: Path, results: list[RegistryEntry]) -> None:
        entry = SearchCacheEntry(cached_at=self._clock(), results=results)
        self._write_model_cache(path, entry)

    def _fetch_mcp_registry_servers(self, query: str, limit: int) -> list[dict[str, Any]]:
        response = self._client.get(
            MCP_REGISTRY_URL,
            params={"search": query, "limit": limit},
            headers={"Accept": "application/json", "User-Agent": "agentpm"},
        )
        response.raise_for_status()
        payload: object = response.json()
        if not isinstance(payload, dict):
            return []

        raw_servers = payload.get("servers")
        if not isinstance(raw_servers, list):
            return []
        return [item for item in raw_servers if isinstance(item, dict)]

    def search_mcp_registry(self, query: str, limit: int = 20) -> list[RegistryEntry]:
        raw_servers = self._fetch_mcp_registry_servers(query, limit=limit)
        deduped: dict[str, tuple[bool, RegistryEntry]] = {}
        for name, is_latest, server_data in _iter_active_mcp_servers(raw_servers):
            description = server_data.get("description")
            version = server_data.get("version")

            entry = RegistryEntry(
                name=name,
                item_type="MCP",
                transport=_extract_transports(server_data),
                source="MCP Registry",
                description=description if isinstance(description, str) else "",
                url=_extract_repository_url(server_data),
                version=version if isinstance(version, str) else None,
                tools=_extract_tools(server_data),
                required_env=_extract_required_env(server_data),
            )

            existing = deduped.get(name)
            if existing is None or (is_latest and not existing[0]):
                deduped[name] = (is_latest, entry)

        return [entry for _, entry in deduped.values()]

    def get_mcp_server_detail(self, name: str) -> McpRegistryServerDetail | None:
        target_name = name.strip()
        if not target_name:
            return None

        raw_servers = self._fetch_mcp_registry_servers(target_name, limit=20)
        selected: tuple[bool, dict[str, Any]] | None = None
        for server_name, is_latest, server_data in _iter_active_mcp_servers(raw_servers):
            if server_name != target_name:
                continue
            if selected is None or (is_latest and not selected[0]):
                selected = (is_latest, server_data)

        if selected is None:
            return None

        server_data = selected[1]
        description = server_data.get("description")
        version = server_data.get("version")
        return McpRegistryServerDetail(
            name=target_name,
            description=description if isinstance(description, str) else "",
            version=version if isinstance(version, str) else None,
            repository_url=_extract_repository_url(server_data),
            packages=_parse_registry_packages(server_data.get("packages")),
            remotes=_parse_registry_remotes(server_data.get("remotes")),
        )

    def search_github(
        self,
        query: str,
        limit: int = 20,
        bypass_cache: bool = False,
    ) -> list[RegistryEntry]:
        cache_path = self._cache_file_path("github", query, limit)
        if not bypass_cache:
            cached = self._read_cache(cache_path)
            if cached is not None:
                return cached

        search_expression = (
            f"{query} topic:agent-plugin OR {query} topic:agent-skills OR {query} plugin.json"
        )
        response = self._client.get(
            GITHUB_REPO_SEARCH_URL,
            params={"q": search_expression, "per_page": limit},
            headers=self._github_api_headers(),
        )
        response.raise_for_status()
        payload: object = response.json()
        if not isinstance(payload, dict):
            return []

        raw_items = payload.get("items")
        if not isinstance(raw_items, list):
            return []

        results: list[RegistryEntry] = []
        for repo in raw_items:
            if not isinstance(repo, dict):
                continue
            full_name = repo.get("full_name")
            if not isinstance(full_name, str) or not _is_safe_github_full_name(full_name):
                continue
            raw_topics = repo.get("topics")
            topics = (
                [topic for topic in raw_topics if isinstance(topic, str)]
                if isinstance(raw_topics, list)
                else []
            )
            description = repo.get("description")
            html_url = repo.get("html_url")
            results.append(
                RegistryEntry(
                    name=full_name,
                    item_type=_classify_github_repo(topics),
                    transport="n/a",
                    source="GitHub",
                    description=description if isinstance(description, str) else "",
                    url=html_url if isinstance(html_url, str) else None,
                )
            )

        self._write_cache(cache_path, results)
        return results

    def _fetch_github_tree_skill_paths(
        self,
        full_name: str,
        bypass_cache: bool,
        *,
        allow_network: bool = True,
    ) -> list[str] | None:
        if not _is_safe_github_full_name(full_name):
            return []
        cache_path = self._cache_file_path("github_tree", full_name, 1)
        if not bypass_cache:
            cached = self._read_model_cache(cache_path, _TreeCacheEntry)
            if cached is not None:
                return [path for path in cached.paths if _is_safe_repo_path(path)]
        if not allow_network:
            return None

        tree_url = f"https://api.github.com/repos/{full_name}/git/trees/HEAD?recursive=1"
        response = self._client.get(tree_url, headers=self._github_api_headers())
        if response.status_code == 404:
            return []
        response.raise_for_status()
        payload: object = response.json()
        if not isinstance(payload, dict):
            return []

        paths = _extract_skill_paths(payload.get("tree"))
        self._write_model_cache(
            cache_path,
            _TreeCacheEntry(cached_at=self._clock(), paths=paths),
        )
        return paths

    def _fetch_github_skill_entry(
        self,
        repo_entry: RegistryEntry,
        skill_path: str,
        bypass_cache: bool,
        *,
        allow_network: bool = True,
    ) -> RegistryEntry | None:
        if not _is_safe_github_full_name(repo_entry.name) or not _is_safe_repo_path(skill_path):
            return None
        cache_key = f"{repo_entry.name}:{skill_path}"
        cache_path = self._cache_file_path("github_skill", cache_key, 1)
        if not bypass_cache:
            cached = self._read_model_cache(cache_path, _SkillCacheEntry)
            if cached is not None:
                return cached.entry
        if not allow_network:
            return None

        raw_url = (
            f"https://raw.githubusercontent.com/{repo_entry.name}/HEAD/{skill_path.lstrip('/')}"
        )
        response = self._client.get(raw_url, headers={"User-Agent": "agentpm"})
        if response.status_code == 404:
            return None
        response.raise_for_status()

        try:
            frontmatter = parse_skill_frontmatter(response.text.lstrip("\ufeff"))
        except (ValueError, ValidationError):
            self._write_model_cache(
                cache_path,
                _SkillCacheEntry(cached_at=self._clock(), entry=None),
            )
            return None

        if not _is_safe_skill_name(frontmatter.name):
            self._write_model_cache(
                cache_path,
                _SkillCacheEntry(cached_at=self._clock(), entry=None),
            )
            return None

        entry = RegistryEntry(
            name=f"{repo_entry.name}:{frontmatter.name}",
            item_type="Skill",
            transport="n/a",
            source="GitHub",
            description=frontmatter.description,
            url=repo_entry.url,
            skill_path=skill_path,
        )
        self._write_model_cache(
            cache_path,
            _SkillCacheEntry(cached_at=self._clock(), entry=entry),
        )
        return entry

    def _inspect_repo_skills(
        self,
        repo_entry: RegistryEntry,
        query: str,
        bypass_cache: bool,
        remaining_budget: int,
        rate_limited: bool,
    ) -> tuple[list[RegistryEntry], int, bool, int, bool, list[str]]:
        if remaining_budget <= 0:
            return [], 0, False, remaining_budget, rate_limited, []
        warnings: list[str] = []
        try:
            skill_paths = self._fetch_github_tree_skill_paths(
                repo_entry.name,
                bypass_cache=bypass_cache,
                allow_network=not rate_limited,
            )
        except httpx.HTTPError as exc:
            warnings.append(
                _format_github_http_warning(
                    f"GitHub tree lookup failed for '{repo_entry.name}'",
                    exc,
                )
            )
            return (
                [],
                0,
                True,
                remaining_budget,
                rate_limited or _is_rate_limit_error(exc),
                warnings,
            )
        except ValueError as exc:
            warnings.append(f"GitHub tree lookup failed for '{repo_entry.name}': {exc}")
            return [], 0, True, remaining_budget, rate_limited, warnings

        if skill_paths is None:
            return [], 0, True, remaining_budget, rate_limited, warnings

        matched_skills: list[RegistryEntry] = []
        valid_skill_count = 0
        for skill_path in _prioritize_skill_paths(skill_paths, query):
            if remaining_budget <= 0:
                break
            remaining_budget -= 1
            try:
                skill_entry = self._fetch_github_skill_entry(
                    repo_entry,
                    skill_path,
                    bypass_cache=bypass_cache,
                    allow_network=not rate_limited,
                )
            except httpx.HTTPError as exc:
                warnings.append(
                    _format_github_http_warning(
                        f"Failed to fetch SKILL.md '{skill_path}' from '{repo_entry.name}'",
                        exc,
                    )
                )
                if _is_rate_limit_error(exc):
                    rate_limited = True
                continue

            if skill_entry is None:
                continue
            valid_skill_count += 1
            skill_name = skill_entry.name.split(":", 1)[-1]
            if _matches_query(
                query,
                repo_entry.name,
                skill_path,
                skill_name,
                skill_entry.description,
            ):
                matched_skills.append(skill_entry)

        return matched_skills, valid_skill_count, False, remaining_budget, rate_limited, warnings

    def _expand_github_entries(
        self,
        repo_entries: list[RegistryEntry],
        query: str,
        bypass_cache: bool,
        item_type: SearchItemFilter,
    ) -> tuple[list[RegistryEntry], list[str]]:
        if item_type == "plugin":
            return [entry for entry in repo_entries if entry.item_type == "Plugin"], []

        warnings: list[str] = []
        prioritized_repos = [
            *(entry for entry in repo_entries if entry.item_type == "Skill"),
            *(entry for entry in repo_entries if entry.item_type != "Skill"),
        ]
        discovered_by_repo: dict[str, tuple[list[RegistryEntry], int, bool]] = {}
        remaining_skill_budget = MAX_SKILL_FETCHES_PER_SEARCH
        rate_limited = False

        for repo_entry in prioritized_repos:
            if remaining_skill_budget <= 0:
                break
            if repo_entry.name in discovered_by_repo:
                continue
            (
                matched_skills,
                valid_count,
                tree_failed,
                remaining_skill_budget,
                rate_limited,
                repo_warnings,
            ) = self._inspect_repo_skills(
                repo_entry,
                query=query,
                bypass_cache=bypass_cache,
                remaining_budget=remaining_skill_budget,
                rate_limited=rate_limited,
            )
            discovered_by_repo[repo_entry.name] = (matched_skills, valid_count, tree_failed)
            warnings.extend(repo_warnings)

        expanded = _merge_expanded_github_entries(
            repo_entries,
            discovered_by_repo=discovered_by_repo,
            query=query,
            item_type=item_type,
        )
        return expanded, warnings

    def search_curated_bundles(
        self,
        query: str,
        limit: int = 20,
    ) -> tuple[list[RegistryEntry], list[str]]:
        loader = (
            self._curated_bundles_fn
            if self._curated_bundles_fn is not None
            else _default_curated_bundles
        )
        bundles, warnings = loader()
        entries: list[RegistryEntry] = []
        for curated in bundles:
            manifest = curated.manifest
            plugin_names = [plugin.name for plugin in manifest.plugins]
            plugin_skills = [skill for plugin in manifest.plugins for skill in plugin.skills]
            if not _matches_query(
                query,
                manifest.name,
                manifest.description,
                *manifest.mcp_servers.keys(),
                *manifest.skills,
                *plugin_names,
                *plugin_skills,
            ):
                continue
            entries.append(
                RegistryEntry(
                    name=manifest.name,
                    item_type="Bundle",
                    transport="n/a",
                    source="Curated Bundles",
                    description=manifest.description,
                    url=None,
                    version=manifest.version,
                    tools=list(manifest.mcp_servers.keys()),
                    required_env=list(manifest.required_env),
                )
            )
            if len(entries) >= limit:
                break
        return entries, warnings

    def search(
        self,
        query: str,
        limit: int = 20,
        bypass_cache: bool = False,
        item_type: SearchItemFilter = "all",
    ) -> SearchResponse:
        if item_type not in VALID_SEARCH_FILTERS:
            raise ValueError(f"Unsupported item type filter: '{item_type}'")

        results: list[RegistryEntry] = []
        warnings: list[str] = []

        if item_type in ("all", "mcp"):
            try:
                results.extend(self.search_mcp_registry(query, limit=limit))
            except (httpx.HTTPError, ValueError) as exc:
                warnings.append(f"MCP Registry query failed: {exc}")

        if item_type in ("all", "skill", "plugin"):
            try:
                repo_entries = self.search_github(query, limit=limit, bypass_cache=bypass_cache)
                expanded, skill_warnings = self._expand_github_entries(
                    repo_entries,
                    query=query,
                    bypass_cache=bypass_cache,
                    item_type=item_type,
                )
                results.extend(expanded)
                warnings.extend(skill_warnings)
            except (httpx.HTTPError, ValueError) as exc:
                warnings.append(f"GitHub search query failed: {exc}")

        if item_type in ("all", "bundle"):
            try:
                bundle_entries, bundle_warnings = self.search_curated_bundles(query, limit=limit)
                results.extend(bundle_entries)
                warnings.extend(bundle_warnings)
            except Exception as exc:
                warnings.append(f"Curated bundle search failed: {exc}")

        return SearchResponse(query=query, results=results, warnings=warnings)


def search_registry(
    query: str,
    limit: int = 20,
    bypass_cache: bool = False,
    item_type: SearchItemFilter = "all",
) -> SearchResponse:
    with RegistryService() as service:
        return service.search(
            query,
            limit=limit,
            bypass_cache=bypass_cache,
            item_type=item_type,
        )


def fetch_entry_readme(
    entry: RegistryEntry,
    client: httpx.Client | None = None,
) -> str:
    if entry.readme.strip():
        return entry.readme
    fallback = entry.description or "No README available."
    if not entry.url:
        return fallback

    parsed = urlparse(entry.url)
    if parsed.netloc not in ("github.com", "www.github.com"):
        return fallback

    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if len(parts) < 2:
        return fallback

    owner, repo = parts[0], parts[1].removesuffix(".git")
    owns_client = client is None
    http_client = (
        client
        if client is not None
        else httpx.Client(timeout=DEFAULT_HTTP_TIMEOUT_SECONDS, follow_redirects=True)
    )
    try:
        for branch in ("main", "master"):
            raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/README.md"
            try:
                resp = http_client.get(raw_url, headers={"User-Agent": "agentpm"})
                if resp.status_code == 200 and resp.text.strip():
                    return resp.text[:4000]
            except httpx.HTTPError:
                return fallback
    finally:
        if owns_client:
            http_client.close()
    return fallback


__all__: list[str] = [
    "DEFAULT_CACHE_TTL_SECONDS",
    "GITHUB_REPO_SEARCH_URL",
    "MAX_SKILL_FETCHES_PER_SEARCH",
    "MCP_REGISTRY_URL",
    "OFFICIAL_REGISTRY_META_KEY",
    "RegistryService",
    "VALID_SEARCH_FILTERS",
    "fetch_entry_readme",
    "search_registry",
]
