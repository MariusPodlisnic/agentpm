from pathlib import Path

import httpx

from agentpm.services.registry import (
    DEFAULT_CACHE_TTL_SECONDS,
    GITHUB_REPO_SEARCH_URL,
    MCP_REGISTRY_URL,
    RegistryService,
)


class FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.current = initial

    def __call__(self) -> float:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += seconds


def test_search_mcp_registry_filters_deprecated_and_inactive_entries(tmp_path: Path) -> None:
    payload = {
        "servers": [
            {
                "server": {
                    "name": "io.example/active-fs",
                    "description": "Active filesystem MCP server.",
                    "version": "1.2.0",
                    "packages": [{"transport": {"type": "stdio"}}],
                },
                "_meta": {
                    "io.modelcontextprotocol.registry/official": {
                        "status": "active",
                        "isLatest": True,
                    }
                },
            },
            {
                "server": {
                    "name": "io.example/deprecated-fs",
                    "description": "Deprecated server.",
                    "version": "0.9.0",
                    "packages": [{"transport": {"type": "stdio"}}],
                },
                "_meta": {
                    "io.modelcontextprotocol.registry/official": {
                        "status": "deprecated",
                        "isLatest": True,
                    }
                },
            },
            {
                "server": {
                    "name": "io.example/deleted-fs",
                    "description": "Deleted server.",
                    "version": "0.1.0",
                },
                "_meta": {
                    "io.modelcontextprotocol.registry/official": {
                        "status": "deleted",
                    }
                },
            },
            {
                "server": {
                    "name": "io.example/unverified-fs",
                    "description": "Missing official metadata.",
                    "version": "0.1.0",
                },
                "_meta": {},
            },
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url).startswith(MCP_REGISTRY_URL)
        assert request.url.params.get("search") == "filesystem"
        return httpx.Response(200, json=payload)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    service = RegistryService(client=client, cache_dir=tmp_path / "cache")

    entries = service.search_mcp_registry("filesystem")

    assert len(entries) == 1
    assert entries[0].name == "io.example/active-fs"
    assert entries[0].item_type == "MCP"
    assert entries[0].transport == "stdio"
    assert entries[0].source == "MCP Registry"
    assert entries[0].version == "1.2.0"


def test_search_mcp_registry_deduplicates_versions_preferring_latest(tmp_path: Path) -> None:
    payload = {
        "servers": [
            {
                "server": {
                    "name": "com.example/fs",
                    "description": "Old active version.",
                    "version": "1.0.0",
                    "packages": [{"transport": {"type": "stdio"}}],
                },
                "_meta": {
                    "io.modelcontextprotocol.registry/official": {
                        "status": "active",
                        "isLatest": False,
                    }
                },
            },
            {
                "server": {
                    "name": "com.example/fs",
                    "description": "Latest active version.",
                    "version": "1.1.0",
                    "remotes": [{"type": "streamable-http", "url": "https://example.com/mcp"}],
                },
                "_meta": {
                    "io.modelcontextprotocol.registry/official": {
                        "status": "active",
                        "isLatest": True,
                    }
                },
            },
        ]
    }

    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
    client = httpx.Client(transport=transport)
    service = RegistryService(client=client, cache_dir=tmp_path / "cache")

    entries = service.search_mcp_registry("fs")

    assert len(entries) == 1
    assert entries[0].version == "1.1.0"
    assert entries[0].transport == "streamable-http"


def test_search_mcp_registry_extracts_multiple_transports(tmp_path: Path) -> None:
    payload = {
        "servers": [
            {
                "server": {
                    "name": "com.example/hybrid",
                    "description": "Supports stdio and sse.",
                    "packages": [{"transport": {"type": "stdio"}}],
                    "remotes": [{"type": "sse", "url": "https://example.com/sse"}],
                },
                "_meta": {
                    "io.modelcontextprotocol.registry/official": {
                        "status": "active",
                        "isLatest": True,
                    }
                },
            }
        ]
    }

    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
    client = httpx.Client(transport=transport)
    service = RegistryService(client=client, cache_dir=tmp_path / "cache")

    entries = service.search_mcp_registry("hybrid")

    assert len(entries) == 1
    assert entries[0].transport == "stdio, sse"


def test_search_github_classifies_plugins_and_skills(tmp_path: Path) -> None:
    payload = {
        "items": [
            {
                "full_name": "acme/fs-plugin",
                "description": "Agent plugin for filesystem tasks.",
                "html_url": "https://github.com/acme/fs-plugin",
                "topics": ["agent-plugin", "mcp"],
            },
            {
                "full_name": "acme/review-skills",
                "description": "Collection of coding agent skills.",
                "html_url": "https://github.com/acme/review-skills",
                "topics": ["agent-skills"],
            },
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url).startswith(GITHUB_REPO_SEARCH_URL)
        return httpx.Response(200, json=payload)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    service = RegistryService(client=client, cache_dir=tmp_path / "cache")

    entries = service.search_github("filesystem")

    assert len(entries) == 2
    assert entries[0].name == "acme/fs-plugin"
    assert entries[0].item_type == "Plugin"
    assert entries[0].source == "GitHub"
    assert entries[1].name == "acme/review-skills"
    assert entries[1].item_type == "Skill"
    assert entries[1].source == "GitHub"


def test_search_github_caches_results_for_15_minutes_and_refreshes_after_ttl(
    tmp_path: Path,
) -> None:
    calls = 0
    clock = FakeClock(initial=1000.0)

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "full_name": f"acme/plugin-v{calls}",
                        "description": "Cached plugin.",
                        "html_url": f"https://github.com/acme/plugin-v{calls}",
                        "topics": ["agent-plugin"],
                    }
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    service = RegistryService(
        client=client,
        cache_dir=tmp_path / "cache",
        clock=clock,
    )

    first = service.search_github("filesystem")
    clock.advance(DEFAULT_CACHE_TTL_SECONDS - 1.0)
    second = service.search_github("filesystem")

    assert calls == 1
    assert first[0].name == "acme/plugin-v1"
    assert second[0].name == "acme/plugin-v1"

    clock.advance(2.0)
    third = service.search_github("filesystem")

    assert calls == 2
    assert third[0].name == "acme/plugin-v2"


def test_search_github_bypass_cache_forces_refresh(tmp_path: Path) -> None:
    calls = 0
    clock = FakeClock(initial=2000.0)

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "full_name": f"acme/plugin-{calls}",
                        "description": "Plugin.",
                        "html_url": "https://github.com/acme/plugin",
                        "topics": ["agent-plugin"],
                    }
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    service = RegistryService(client=client, cache_dir=tmp_path / "cache", clock=clock)

    service.search_github("filesystem")
    refreshed = service.search_github("filesystem", bypass_cache=True)

    assert calls == 2
    assert refreshed[0].name == "acme/plugin-2"


def test_search_github_recovers_from_corrupt_cache_file(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True)

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "full_name": "acme/recovered-plugin",
                        "description": "Recovered.",
                        "html_url": "https://github.com/acme/recovered-plugin",
                        "topics": ["agent-plugin"],
                    }
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    service = RegistryService(client=client, cache_dir=cache_dir)
    service.search_github("filesystem")

    for cache_file in cache_dir.glob("*.json"):
        cache_file.write_text("{corrupt-json", encoding="utf-8")

    entries = service.search_github("filesystem")

    assert len(entries) == 1
    assert entries[0].name == "acme/recovered-plugin"


def test_search_combines_sources_and_handles_partial_http_failure(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(MCP_REGISTRY_URL):
            return httpx.Response(
                200,
                json={
                    "servers": [
                        {
                            "server": {
                                "name": "io.example/filesystem",
                                "description": "Active MCP.",
                                "packages": [{"transport": {"type": "stdio"}}],
                            },
                            "_meta": {
                                "io.modelcontextprotocol.registry/official": {
                                    "status": "active",
                                    "isLatest": True,
                                }
                            },
                        }
                    ]
                },
            )
        return httpx.Response(403, json={"message": "API rate limit exceeded"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    service = RegistryService(client=client, cache_dir=tmp_path / "cache")

    response = service.search("filesystem")

    assert len(response.results) == 1
    assert response.results[0].name == "io.example/filesystem"
    assert len(response.warnings) == 1
    assert "GitHub" in response.warnings[0]
