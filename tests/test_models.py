import pytest
from pydantic import ValidationError

from agentpm.models import McpConfig, McpServerConfig, PluginManifest, SkillFrontmatter


def test_plugin_manifest_requires_schema_and_name() -> None:
    manifest = PluginManifest.model_validate(
        {
            "$schema": "https://agentplugins.dev/schemas/plugin.v1.json",
            "name": "sample-plugin",
            "version": "1.0.0",
        }
    )

    assert manifest.schema_url == "https://agentplugins.dev/schemas/plugin.v1.json"
    assert manifest.name == "sample-plugin"
    assert manifest.version == "1.0.0"


def test_plugin_manifest_rejects_missing_schema() -> None:
    with pytest.raises(ValidationError):
        PluginManifest.model_validate({"name": "sample-plugin"})


def test_plugin_manifest_rejects_blank_schema() -> None:
    with pytest.raises(ValidationError):
        PluginManifest.model_validate({"$schema": "   ", "name": "sample-plugin"})


def test_plugin_manifest_rejects_missing_name() -> None:
    with pytest.raises(ValidationError):
        PluginManifest.model_validate(
            {"$schema": "https://agentplugins.dev/schemas/plugin.v1.json"}
        )


def test_skill_frontmatter_validates_required_fields() -> None:
    frontmatter = SkillFrontmatter.model_validate(
        {
            "name": "code-review",
            "description": "Reviews pull requests for defects and security issues.",
        }
    )

    assert frontmatter.name == "code-review"
    assert frontmatter.description == "Reviews pull requests for defects and security issues."


def test_skill_frontmatter_rejects_missing_description() -> None:
    with pytest.raises(ValidationError):
        SkillFrontmatter.model_validate({"name": "code-review"})


def test_skill_frontmatter_rejects_blank_name() -> None:
    with pytest.raises(ValidationError):
        SkillFrontmatter.model_validate({"name": "   ", "description": "Valid description"})


def test_mcp_config_supports_all_transports() -> None:
    config = McpConfig.model_validate(
        {
            "mcpServers": {
                "local-fs": {
                    "transport": "stdio",
                    "command": "npx",
                    "args": ["-y", "@modelcontextprotocol/server-filesystem"],
                    "env": {"NODE_ENV": "production"},
                },
                "remote-http": {
                    "type": "streamable-http",
                    "url": "https://example.com/mcp",
                    "headers": {"Authorization": "Bearer token"},
                },
                "legacy-sse": {
                    "transport": "sse",
                    "url": "https://example.com/sse",
                },
            }
        }
    )

    assert config.mcp_servers["local-fs"].transport == "stdio"
    assert config.mcp_servers["remote-http"].transport == "streamable-http"
    assert config.mcp_servers["legacy-sse"].transport == "sse"


def test_mcp_server_rejects_unsupported_transport() -> None:
    with pytest.raises(ValidationError):
        McpServerConfig.model_validate(
            {"transport": "websocket", "url": "wss://example.com/mcp"}
        )


def test_mcp_server_stdio_requires_command() -> None:
    with pytest.raises(ValidationError):
        McpServerConfig.model_validate({"transport": "stdio"})


def test_mcp_server_http_requires_valid_url() -> None:
    with pytest.raises(ValidationError):
        McpServerConfig.model_validate({"transport": "streamable-http", "url": "ftp://invalid"})


def test_mcp_config_requires_mcp_servers_key() -> None:
    with pytest.raises(ValidationError):
        McpConfig.model_validate({})
