import hashlib
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from pydantic import ValidationError

from agentpm.models import (
    McpRegistryEnvVar,
    McpRegistryPackage,
    McpRegistryRemote,
    McpRegistryServerDetail,
    RegistryEntry,
    RegistryItemType,
    SearchCacheEntry,
    SearchResponse,
)

MCP_REGISTRY_URL: str = "https://registry.modelcontextprotocol.io/v0/servers"
GITHUB_REPO_SEARCH_URL: str = "https://api.github.com/search/repositories"
OFFICIAL_REGISTRY_META_KEY: str = "io.modelcontextprotocol.registry/official"
DEFAULT_CACHE_TTL_SECONDS: float = 900.0
DEFAULT_HTTP_TIMEOUT_SECONDS: float = 10.0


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

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "RegistryService":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _cache_file_path(self, source: str, query: str, limit: int) -> Path:
        key_input = f"{source}:{query.strip().lower()}:{limit}".encode()
        digest = hashlib.sha256(key_input).hexdigest()[:24]
        return self._cache_dir / f"{source}_{digest}.json"

    def _read_cache(self, path: Path) -> list[RegistryEntry] | None:
        if not path.is_file():
            return None
        try:
            cached = SearchCacheEntry.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValidationError):
            return None
        age = self._clock() - cached.cached_at
        if age < 0 or age >= self._cache_ttl_seconds:
            return None
        return cached.results

    def _write_cache(self, path: Path, results: list[RegistryEntry]) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            entry = SearchCacheEntry(cached_at=self._clock(), results=results)
            temp_path = path.with_suffix(".tmp")
            temp_path.write_text(entry.model_dump_json(), encoding="utf-8")
            temp_path.replace(path)
        except OSError:
            return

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

        headers: dict[str, str] = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "agentpm",
        }
        if self._github_token:
            headers["Authorization"] = f"Bearer {self._github_token}"

        search_expression = (
            f"{query} topic:agent-plugin OR {query} topic:agent-skills OR {query} plugin.json"
        )
        response = self._client.get(
            GITHUB_REPO_SEARCH_URL,
            params={"q": search_expression, "per_page": limit},
            headers=headers,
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
            if not isinstance(full_name, str) or not full_name.strip():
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

    def search(
        self,
        query: str,
        limit: int = 20,
        bypass_cache: bool = False,
    ) -> SearchResponse:
        results: list[RegistryEntry] = []
        warnings: list[str] = []

        try:
            results.extend(self.search_mcp_registry(query, limit=limit))
        except httpx.HTTPError as exc:
            warnings.append(f"MCP Registry query failed: {exc}")

        try:
            results.extend(self.search_github(query, limit=limit, bypass_cache=bypass_cache))
        except httpx.HTTPError as exc:
            warnings.append(f"GitHub search query failed: {exc}")

        return SearchResponse(query=query, results=results, warnings=warnings)


def search_registry(
    query: str,
    limit: int = 20,
    bypass_cache: bool = False,
) -> SearchResponse:
    with RegistryService() as service:
        return service.search(query, limit=limit, bypass_cache=bypass_cache)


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
    "MCP_REGISTRY_URL",
    "OFFICIAL_REGISTRY_META_KEY",
    "RegistryService",
    "fetch_entry_readme",
    "search_registry",
]
