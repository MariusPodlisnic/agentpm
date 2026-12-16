# Project Rules: agentpm

## Stack & Environment
- Language: Python 3.12+
- Packaging & Runner: uv (`pyproject.toml`)
- CLI: Typer + Rich
- TUI: Textual
- HTTP & Validation: httpx, pydantic v2, pyyaml

## Standards to Follow
- Agent Plugins 1.0 layout: root `plugin.json` (requires `$schema` and `name`), `skills/<skill-name>/SKILL.md` (YAML frontmatter with `name` and `description`), and sibling `mcp.json` (`stdio`, `streamable-http`, or `sse`).
- Official MCP Registry API: `https://registry.modelcontextprotocol.io/v0/servers` (check `_meta["io.modelcontextprotocol.registry/official"].status == "active"` to filter deprecated entries).
- Never overwrite user config files blindly; always create a `.bak` backup before modifying client MCP configs.
- Reject plugin paths that escape the plugin root via symlinks or `..`.

## Coding Standards
- Zero inline comments; write clean, self-documenting code.
- Strict type hints across all modules.
- Isolate network/filesystem I/O inside `services/` and client config adapters inside `adapters/`.
- Execute only ONE phase from `PLAN.md` per session and run its verification command before finishing.
