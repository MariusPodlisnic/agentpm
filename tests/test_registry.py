from pathlib import Path
from typing import Any

import httpx
import pytest

from agentpm.models import BundleManifest, BundleMcpServer, CuratedBundle, RegistryEntry
from agentpm.services.registry import (
    DEFAULT_CACHE_TTL_SECONDS,
    GITHUB_REPO_SEARCH_URL,
    MCP_REGISTRY_URL,
    RegistryService,
    _TreeCacheEntry,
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

    assert any(
        entry.name == "io.example/filesystem" and entry.item_type == "MCP"
        for entry in response.results
    )
    assert any(
        entry.name == "starter-mcp" and entry.item_type == "Bundle"
        for entry in response.results
    )
    assert not any(entry.source == "GitHub" for entry in response.results)
    assert len(response.warnings) == 1
    assert "GitHub" in response.warnings[0]


def test_get_mcp_server_detail_returns_latest_active_package_and_env_vars(tmp_path: Path) -> None:
    payload = {
        "servers": [
            {
                "server": {
                    "name": "com.example/fs",
                    "description": "FS server",
                    "version": "1.2.0",
                    "packages": [
                        {
                            "registryType": "npm",
                            "identifier": "@example/mcp-fs",
                            "runtimeHint": "npx",
                            "transport": {"type": "stdio"},
                            "environmentVariables": [
                                {"name": "FS_TOKEN", "isRequired": True, "isSecret": True}
                            ],
                        }
                    ],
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
    detail = RegistryService(client=client, cache_dir=tmp_path / "cache").get_mcp_server_detail(
        "com.example/fs"
    )
    assert detail is not None
    assert detail.packages[0].registry_type == "npm"
    assert detail.packages[0].environment_variables[0].name == "FS_TOKEN"


def test_get_mcp_server_detail_prefers_latest_active_and_ignores_non_exact(tmp_path: Path) -> None:
    payload = {
        "servers": [
            {
                "server": {
                    "name": "com.example/fs-extra",
                    "version": "9.0.0",
                    "packages": [{"registryType": "npm", "identifier": "@example/fs-extra"}],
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
                    "name": "com.example/fs",
                    "version": "1.0.0",
                    "packages": [{"registryType": "npm", "identifier": "@example/fs-old"}],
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
                    "version": "2.0.0",
                    "packages": [{"registryType": "npm", "identifier": "@example/fs-dep"}],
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
                    "name": "com.example/fs",
                    "version": "1.5.0",
                    "packages": [{"registryType": "pypi", "identifier": "example-fs"}],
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

    detail = service.get_mcp_server_detail("com.example/fs")
    assert detail is not None
    assert detail.version == "1.5.0"
    assert detail.packages[0].registry_type == "pypi"
    assert detail.packages[0].identifier == "example-fs"
    assert service.get_mcp_server_detail("com.example/missing") is None
    assert service.get_mcp_server_detail("   ") is None


def test_get_mcp_server_detail_parses_mixed_arguments_and_remotes(tmp_path: Path) -> None:
    payload = {
        "servers": [
            {
                "server": {
                    "name": "com.example/complex",
                    "description": "Complex server",
                    "version": "0.4.0",
                    "repository": {"url": "https://github.com/example/complex"},
                    "packages": [
                        {
                            "registryType": "oci",
                            "identifier": "ghcr.io/example/complex:0.4.0",
                            "runtimeHint": "docker",
                            "runtimeArguments": [
                                "--init",
                                {"type": "named", "name": "-e", "value": "MODE=prod"},
                                {"type": "named", "name": "--read-only"},
                            ],
                            "packageArguments": [
                                {"type": "positional", "value": "/workspace"},
                                {"type": "positional", "default": "/fallback"},
                                {"type": "positional", "valueHint": "optional-dir"},
                                "--strict",
                            ],
                            "environmentVariables": [
                                {
                                    "name": "API_TOKEN",
                                    "description": "Token",
                                    "isRequired": True,
                                    "isSecret": True,
                                },
                                {
                                    "name": "LOG_LEVEL",
                                    "isRequired": False,
                                    "isSecret": False,
                                    "default": "info",
                                },
                            ],
                        }
                    ],
                    "remotes": [
                        {
                            "type": "streamable-http",
                            "url": "https://mcp.example.com/v1",
                            "headers": [
                                {"name": "Authorization", "isRequired": True, "isSecret": True},
                                {"name": "X-Env", "value": "prod"},
                            ],
                        }
                    ],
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
    detail = RegistryService(client=client, cache_dir=tmp_path / "cache").get_mcp_server_detail(
        "com.example/complex"
    )
    assert detail is not None
    assert detail.repository_url == "https://github.com/example/complex"
    pkg = detail.packages[0]
    assert pkg.runtime_arguments == ["--init", "-e", "MODE=prod", "--read-only"]
    assert pkg.package_arguments == ["/workspace", "/fallback", "--strict"]
    assert pkg.environment_variables[0].is_required is True
    assert pkg.environment_variables[0].is_secret is True
    assert pkg.environment_variables[1].default == "info"
    assert detail.remotes[0].transport == "streamable-http"
    assert detail.remotes[0].url == "https://mcp.example.com/v1"
    assert detail.remotes[0].headers == {"Authorization": "${Authorization}", "X-Env": "prod"}


def test_search_indexes_individual_skill_md_and_filters_by_type(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(GITHUB_REPO_SEARCH_URL):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "full_name": "acme/dev-skills",
                            "description": "Developer skills",
                            "html_url": "https://github.com/acme/dev-skills",
                            "topics": ["agent-skills"],
                        }
                    ]
                },
            )
        if url == "https://api.github.com/repos/acme/dev-skills/git/trees/HEAD?recursive=1":
            return httpx.Response(
                200,
                json={"tree": [{"path": "skills/shader-debug/SKILL.md", "type": "blob"}]},
            )
        if url == "https://raw.githubusercontent.com/acme/dev-skills/HEAD/skills/shader-debug/SKILL.md":
            return httpx.Response(
                200,
                text="---\nname: shader-debug\ndescription: Debugs GLSL and HLSL shaders.\n---\n",
            )
        return httpx.Response(200, json={"servers": []})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    service = RegistryService(client=client, cache_dir=tmp_path / "cache")

    resp = service.search("shader", item_type="skill")
    assert len(resp.results) == 1
    assert resp.results[0].name == "acme/dev-skills:shader-debug"
    assert resp.results[0].item_type == "Skill"
    assert resp.results[0].skill_path == "skills/shader-debug/SKILL.md"

    plugin_resp = service.search("shader", item_type="plugin")
    assert plugin_resp.results == []


def test_search_degrades_gracefully_on_github_tree_rate_limit(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(GITHUB_REPO_SEARCH_URL):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "full_name": "acme/dev-skills",
                            "description": "Skills repo",
                            "html_url": "https://github.com/acme/dev-skills",
                            "topics": ["agent-skills"],
                        }
                    ]
                },
            )
        if "/git/trees/" in url:
            return httpx.Response(403, json={"message": "API rate limit exceeded"})
        return httpx.Response(200, json={"servers": []})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    service = RegistryService(client=client, cache_dir=tmp_path / "cache")

    resp = service.search("skills", item_type="all")
    assert any(e.name == "acme/dev-skills" for e in resp.results)
    assert any("rate limit" in w.lower() or "403" in w for w in resp.warnings)


def test_search_github_tree_and_skill_cache_and_cap_of_10(tmp_path: Path) -> None:
    clock = FakeClock(initial=3000.0)
    tree_calls = 0
    raw_calls: list[str] = []

    tree_entries = [
        {"path": f"skills/skill-{idx:02d}/SKILL.md", "type": "blob"}
        for idx in range(14)
    ]
    tree_entries.append({"path": "skills/shader-target/SKILL.md", "type": "blob"})

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal tree_calls
        url = str(request.url)
        if url.startswith(GITHUB_REPO_SEARCH_URL):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "full_name": "acme/many-skills",
                            "description": "Large skill collection",
                            "html_url": "https://github.com/acme/many-skills",
                            "topics": ["agent-skills"],
                        }
                    ]
                },
            )
        if url == "https://api.github.com/repos/acme/many-skills/git/trees/HEAD?recursive=1":
            tree_calls += 1
            return httpx.Response(200, json={"tree": tree_entries})
        if url.startswith("https://raw.githubusercontent.com/acme/many-skills/HEAD/"):
            raw_calls.append(url)
            skill_slug = url.rsplit("/", 2)[-2]
            return httpx.Response(
                200,
                text=f"---\nname: {skill_slug}\ndescription: Helper {skill_slug}.\n---\n",
            )
        return httpx.Response(200, json={"servers": []})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    service = RegistryService(client=client, cache_dir=tmp_path / "cache", clock=clock)

    first = service.search("shader", item_type="skill")
    assert tree_calls == 1
    assert len(raw_calls) <= 10
    assert any(e.name == "acme/many-skills:shader-target" for e in first.results)

    clock.advance(DEFAULT_CACHE_TTL_SECONDS - 10.0)
    second = service.search("shader", item_type="skill")
    assert tree_calls == 1
    assert len(raw_calls) <= 10
    assert [e.name for e in second.results] == [e.name for e in first.results]

    clock.advance(20.0)
    third = service.search("shader", item_type="skill")
    assert tree_calls == 2
    assert any(e.name == "acme/many-skills:shader-target" for e in third.results)

    service.search("shader", item_type="skill", bypass_cache=True)
    assert tree_calls == 3


def test_search_skips_invalid_skill_md_frontmatter(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(GITHUB_REPO_SEARCH_URL):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "full_name": "acme/mixed-skills",
                            "description": "Mixed skills",
                            "html_url": "https://github.com/acme/mixed-skills",
                            "topics": ["agent-skills"],
                        }
                    ]
                },
            )
        if url == "https://api.github.com/repos/acme/mixed-skills/git/trees/HEAD?recursive=1":
            return httpx.Response(
                200,
                json={
                    "tree": [
                        {"path": "skills/broken/SKILL.md", "type": "blob"},
                        {"path": "skills/valid-shader/SKILL.md", "type": "blob"},
                    ]
                },
            )
        if url.endswith("skills/broken/SKILL.md"):
            return httpx.Response(200, text="not valid frontmatter")
        if url.endswith("skills/valid-shader/SKILL.md"):
            return httpx.Response(
                200,
                text="---\nname: valid-shader\ndescription: Valid shader skill.\n---\n",
            )
        return httpx.Response(200, json={"servers": []})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    service = RegistryService(client=client, cache_dir=tmp_path / "cache")

    resp = service.search("shader", item_type="skill")
    assert len(resp.results) == 1
    assert resp.results[0].name == "acme/mixed-skills:valid-shader"
    assert resp.warnings == []


def test_search_includes_curated_bundles_and_filters_by_type(tmp_path: Path) -> None:
    custom_bundle = CuratedBundle(
        source="shader-pack",
        manifest=BundleManifest(
            name="shader-pack",
            version="1.0.0",
            description="Graphics debugging toolkit.",
            skills=["shader-debug"],
            mcp_servers={
                "renderdoc": BundleMcpServer(
                    name="renderdoc",
                    transport="stdio",
                    command="uvx",
                    args=["renderdoc-mcp"],
                )
            },
        ),
    )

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
                                "description": "Filesystem MCP.",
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
        return httpx.Response(200, json={"items": []})

    client = httpx.Client(transport=httpx.MockTransport(handler))

    packaged_service = RegistryService(client=client, cache_dir=tmp_path / "cache-packaged")
    bundle_resp = packaged_service.search("filesystem", item_type="bundle")
    assert len(bundle_resp.results) == 1
    assert bundle_resp.results[0].name == "starter-mcp"
    assert bundle_resp.results[0].item_type == "Bundle"
    assert bundle_resp.results[0].url is None

    mcp_resp = packaged_service.search("filesystem", item_type="mcp")
    assert len(mcp_resp.results) == 1
    assert mcp_resp.results[0].name == "io.example/filesystem"
    assert mcp_resp.results[0].item_type == "MCP"

    custom_service = RegistryService(
        client=client,
        cache_dir=tmp_path / "cache-custom",
        curated_bundles_fn=lambda: ([custom_bundle], []),
    )
    skill_bundle_resp = custom_service.search("shader-debug", item_type="bundle")
    assert len(skill_bundle_resp.results) == 1
    assert skill_bundle_resp.results[0].name == "shader-pack"

    invalid_search: Any = custom_service.search
    with pytest.raises(ValueError, match="Unsupported item type"):
        invalid_search("shader", item_type="unknown")


def test_search_plugin_repo_with_skill_filters_by_type_and_matches_repo_name(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(GITHUB_REPO_SEARCH_URL):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "full_name": "acme/graphics-pack",
                            "description": "Graphics plugin",
                            "html_url": "https://github.com/acme/graphics-pack",
                            "topics": ["agent-plugin"],
                        }
                    ]
                },
            )
        if url == "https://api.github.com/repos/acme/graphics-pack/git/trees/HEAD?recursive=1":
            return httpx.Response(
                200,
                json={"tree": [{"path": "skills/mesh-check/SKILL.md", "type": "blob"}]},
            )
        if url == "https://raw.githubusercontent.com/acme/graphics-pack/HEAD/skills/mesh-check/SKILL.md":
            return httpx.Response(
                200,
                text="---\nname: mesh-check\ndescription: Validates 3D meshes.\n---\n",
            )
        return httpx.Response(200, json={"servers": []})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    service = RegistryService(
        client=client,
        cache_dir=tmp_path / "cache",
        curated_bundles_fn=lambda: ([], []),
    )

    all_resp = service.search("graphics-pack", item_type="all")
    assert [(e.name, e.item_type) for e in all_resp.results] == [
        ("acme/graphics-pack", "Plugin"),
        ("acme/graphics-pack:mesh-check", "Skill"),
    ]

    skill_resp = service.search("graphics-pack", item_type="skill")
    assert [(e.name, e.item_type) for e in skill_resp.results] == [
        ("acme/graphics-pack:mesh-check", "Skill"),
    ]

    plugin_resp = service.search("graphics-pack", item_type="plugin")
    assert [(e.name, e.item_type) for e in plugin_resp.results] == [
        ("acme/graphics-pack", "Plugin"),
    ]


def test_search_raw_skill_rate_limit_degrades_gracefully(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(GITHUB_REPO_SEARCH_URL):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "full_name": "acme/dev-skills",
                            "description": "Skills repo",
                            "html_url": "https://github.com/acme/dev-skills",
                            "topics": ["agent-skills"],
                        }
                    ]
                },
            )
        if url == "https://api.github.com/repos/acme/dev-skills/git/trees/HEAD?recursive=1":
            return httpx.Response(
                200,
                json={"tree": [{"path": "skills/shader-debug/SKILL.md", "type": "blob"}]},
            )
        if url.startswith("https://raw.githubusercontent.com/"):
            return httpx.Response(429, json={"message": "Too many requests"})
        return httpx.Response(200, json={"servers": []})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    service = RegistryService(client=client, cache_dir=tmp_path / "cache")

    resp = service.search("skills", item_type="all")
    assert any(e.name == "acme/dev-skills" for e in resp.results)
    assert any("429" in w and "rate limit" in w.lower() for w in resp.warnings)


def test_search_stops_github_tree_requests_once_skill_budget_exhausted(
    tmp_path: Path,
) -> None:
    tree_urls: list[str] = []
    raw_urls: list[str] = []

    repo_one_tree = [{"path": "skills/shader-00/SKILL.md", "type": "blob"}] + [
        {"path": f"skills/extra-{idx:02d}/SKILL.md", "type": "blob"}
        for idx in range(1, 12)
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(GITHUB_REPO_SEARCH_URL):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "full_name": "acme/repo-one",
                            "description": "First skills repo",
                            "html_url": "https://github.com/acme/repo-one",
                            "topics": ["agent-skills"],
                        },
                        {
                            "full_name": "acme/repo-two",
                            "description": "Second skills repo",
                            "html_url": "https://github.com/acme/repo-two",
                            "topics": ["agent-skills"],
                        },
                        {
                            "full_name": "acme/repo-three",
                            "description": "Third plugin repo",
                            "html_url": "https://github.com/acme/repo-three",
                            "topics": ["agent-plugin"],
                        },
                    ]
                },
            )
        if "/git/trees/" in url:
            tree_urls.append(url)
            if "acme/repo-one" in url:
                return httpx.Response(200, json={"tree": repo_one_tree})
            return httpx.Response(403, json={"message": "API rate limit exceeded"})
        if url.startswith("https://raw.githubusercontent.com/acme/repo-one/HEAD/"):
            raw_urls.append(url)
            slug = url.rsplit("/", 2)[-2]
            return httpx.Response(
                200,
                text=f"---\nname: {slug}\ndescription: Skill {slug}.\n---\n",
            )
        return httpx.Response(200, json={"servers": []})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    service = RegistryService(
        client=client,
        cache_dir=tmp_path / "cache",
        curated_bundles_fn=lambda: ([], []),
    )

    resp = service.search("shader", item_type="all")
    assert tree_urls == [
        "https://api.github.com/repos/acme/repo-one/git/trees/HEAD?recursive=1"
    ]
    assert len(raw_urls) == 10
    assert resp.warnings == []
    names = [entry.name for entry in resp.results]
    assert "acme/repo-one:shader-00" in names
    assert "acme/repo-two" in names
    assert "acme/repo-three" in names

    direct = service._inspect_repo_skills(
        resp.results[-1],
        query="shader",
        bypass_cache=True,
        remaining_budget=0,
        rate_limited=False,
    )
    assert direct == ([], 0, False, 0, False, [])
    assert len(tree_urls) == 1


def test_search_degrades_gracefully_on_non_json_http_200_responses(tmp_path: Path) -> None:
    def mcp_bad_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(MCP_REGISTRY_URL):
            return httpx.Response(200, text="<html>bad gateway</html>")
        if url.startswith(GITHUB_REPO_SEARCH_URL):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "full_name": "acme/demo-plugin",
                            "description": "Demo plugin.",
                            "html_url": "https://github.com/acme/demo-plugin",
                            "topics": ["agent-plugin"],
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"tree": []})

    mcp_bad_service = RegistryService(
        client=httpx.Client(transport=httpx.MockTransport(mcp_bad_handler)),
        cache_dir=tmp_path / "cache-mcp-bad",
        curated_bundles_fn=lambda: ([], []),
    )
    mcp_bad_resp = mcp_bad_service.search("demo", item_type="all")
    assert any(entry.name == "acme/demo-plugin" for entry in mcp_bad_resp.results)
    assert any("MCP Registry query failed" in w for w in mcp_bad_resp.warnings)

    def gh_bad_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(MCP_REGISTRY_URL):
            return httpx.Response(
                200,
                json={
                    "servers": [
                        {
                            "server": {
                                "name": "io.example/fs",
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
        return httpx.Response(200, text="<html>github maintenance</html>")

    gh_bad_service = RegistryService(
        client=httpx.Client(transport=httpx.MockTransport(gh_bad_handler)),
        cache_dir=tmp_path / "cache-gh-bad",
        curated_bundles_fn=lambda: ([], []),
    )
    gh_bad_resp = gh_bad_service.search("fs", item_type="all")
    assert any(entry.name == "io.example/fs" for entry in gh_bad_resp.results)
    assert any("GitHub search query failed" in w for w in gh_bad_resp.warnings)

    def tree_bad_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(MCP_REGISTRY_URL):
            return httpx.Response(200, json={"servers": []})
        if url.startswith(GITHUB_REPO_SEARCH_URL):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "full_name": "acme/dev-skills",
                            "description": "Skills repo",
                            "html_url": "https://github.com/acme/dev-skills",
                            "topics": ["agent-skills"],
                        }
                    ]
                },
            )
        return httpx.Response(200, text="not-json-tree")

    tree_bad_service = RegistryService(
        client=httpx.Client(transport=httpx.MockTransport(tree_bad_handler)),
        cache_dir=tmp_path / "cache-tree-bad",
        curated_bundles_fn=lambda: ([], []),
    )
    tree_bad_resp = tree_bad_service.search("skills", item_type="all")
    assert any(entry.name == "acme/dev-skills" for entry in tree_bad_resp.results)
    assert any("GitHub tree lookup failed" in w for w in tree_bad_resp.warnings)


def test_search_github_skips_unsafe_full_name_skill_name_and_cached_tree_paths(
    tmp_path: Path,
) -> None:
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        if url.startswith(GITHUB_REPO_SEARCH_URL):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"full_name": "../evil", "topics": ["agent-skills"]},
                        {"full_name": "acme/repo?x=1", "topics": ["agent-skills"]},
                        {"full_name": "acme/repo#frag", "topics": ["agent-skills"]},
                        {"full_name": "acme/bad repo", "topics": ["agent-skills"]},
                        {"full_name": "acme/sub/extra", "topics": ["agent-skills"]},
                        {
                            "full_name": "acme/valid-skills",
                            "description": "Valid repo",
                            "html_url": "https://github.com/acme/valid-skills",
                            "topics": ["agent-skills"],
                        },
                    ]
                },
            )
        if url == "https://api.github.com/repos/acme/valid-skills/git/trees/HEAD?recursive=1":
            return httpx.Response(
                200,
                json={
                    "tree": [
                        {"path": "skills/slash/SKILL.md", "type": "blob"},
                        {"path": "skills/backslash/SKILL.md", "type": "blob"},
                        {"path": "skills/colon/SKILL.md", "type": "blob"},
                        {"path": "skills/dotdot/SKILL.md", "type": "blob"},
                        {"path": "skills/leading-dot/SKILL.md", "type": "blob"},
                        {"path": "skills/ok-skill/SKILL.md", "type": "blob"},
                    ]
                },
            )
        if url.endswith("skills/slash/SKILL.md"):
            return httpx.Response(200, text="---\nname: bad/name\ndescription: Bad.\n---\n")
        if url.endswith("skills/backslash/SKILL.md"):
            return httpx.Response(200, text="---\nname: bad\\name\ndescription: Bad.\n---\n")
        if url.endswith("skills/colon/SKILL.md"):
            return httpx.Response(200, text="---\nname: bad:name\ndescription: Bad.\n---\n")
        if url.endswith("skills/dotdot/SKILL.md"):
            return httpx.Response(200, text="---\nname: bad..name\ndescription: Bad.\n---\n")
        if url.endswith("skills/leading-dot/SKILL.md"):
            return httpx.Response(200, text="---\nname: .hidden\ndescription: Bad.\n---\n")
        if url.endswith("skills/ok-skill/SKILL.md"):
            return httpx.Response(200, text="---\nname: ok-skill\ndescription: Safe skill.\n---\n")
        return httpx.Response(200, json={"servers": []})

    service = RegistryService(
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        cache_dir=tmp_path / "cache",
        curated_bundles_fn=lambda: ([], []),
    )

    resp = service.search("skill", item_type="skill")
    assert [entry.name for entry in resp.results] == ["acme/valid-skills:ok-skill"]
    assert all(
        "evil" not in u and "?x=1" not in u and "#frag" not in u and "bad%20repo" not in u
        for u in requested_urls
        if "/repos/" in u
    )

    assert (
        service._fetch_github_tree_skill_paths("acme/bad?x=1", bypass_cache=True) == []
    )
    assert (
        service._fetch_github_skill_entry(
            RegistryEntry(
                name="../evil",
                item_type="Skill",
                transport="n/a",
                source="GitHub",
            ),
            "skills/ok/SKILL.md",
            bypass_cache=True,
        )
        is None
    )

    tree_cache_path = service._cache_file_path("github_tree", "acme/cached-repo", 1)
    service._write_model_cache(
        tree_cache_path,
        _TreeCacheEntry(
            cached_at=service._clock(),
            paths=[
                "../escape/SKILL.md",
                "/abs/SKILL.md",
                "skills\\win\\SKILL.md",
                "skills/safe/SKILL.md",
            ],
        ),
    )
    cached_paths = service._fetch_github_tree_skill_paths(
        "acme/cached-repo",
        bypass_cache=False,
        allow_network=False,
    )
    assert cached_paths == ["skills/safe/SKILL.md"]
