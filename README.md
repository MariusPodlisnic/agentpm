# agentpm

Package manager, validator, diagnostics tool, and interactive TUI browser for **Agent Plugins 1.0**, **Agent Skills**, and **MCP servers** across Cursor, Claude Desktop, and Antigravity.

## Demo

![agentpm demo](demo.gif)

Record or regenerate the 10-second demo GIF using [VHS](https://github.com/charmbracelet/vhs):

```bash
vhs demo.tape
```

## Features

- **Agent Plugins 1.0 Validator (`agentpm validate`)**: Validates `plugin.json` (`$schema`, `name`), `skills/<skill-name>/SKILL.md` YAML frontmatter, and `mcp.json` (`stdio`, `streamable-http`, `sse`) with strict symlink and `..` path-containment enforcement.
- **Registry & GitHub Discovery (`agentpm search`)**: Searches the Official MCP Registry (`status == "active"` only) and GitHub (`agent-plugin`, `agent-skills`, `plugin.json`) with a 15-minute atomic local JSON cache.
- **One-Command Cross-Platform Wiring (`agentpm install` / `uninstall`)**: Expands `${PLUGIN_ROOT}` and `${PLUGIN_DATA}`, prompts securely (`hide_input=True`) for missing env secrets, and syncs MCP servers into Cursor, Claude Desktop, and Antigravity on macOS, Linux, and Windows with automatic `.bak` backups and atomic writes.
- **Shareable Bundles & Profile Switching (`agentpm bundle`)**: Exports portable, secret-scrubbed `agentpm-bundle.json` files (zero leaked env values or `/Users/...` / `C:\Users\...` paths), previews and requires confirmation before installation, and switches active profiles cleanly without deleting unmanaged user servers.
- **Diagnostics (`agentpm doctor`)**: Checks `stdio` executables on `PATH`, runs a 5-second JSON-RPC `initialize` handshake against local servers, pings `streamable-http` / `sse` endpoints, and validates installed `SKILL.md` files.
- **Interactive TUI (`agentpm`)**: Textual split-pane browser with **Discover** and **Bundles** tabs, live search filtering, README/tools/transport/env preview, client checkbox install modal (`i`), diagnostics modal (`d`), cache refresh (`r`), and quit (`q`).

## Installation

### Via `uv` (PyPI)

```bash
uv tool install agentpm
```

### Via Homebrew Tap

```bash
brew tap MariusPodlisnic/agentpm https://github.com/MariusPodlisnic/agentpm
brew install agentpm
```

### From Source

```bash
git clone https://github.com/MariusPodlisnic/agentpm.git
cd agentpm
uv sync
uv run agentpm --help
```

## Quickstart

```bash
agentpm
agentpm search filesystem
agentpm validate ./my-plugin
agentpm install ./my-plugin --to cursor,claude,antigravity
agentpm uninstall my-plugin
agentpm bundle export --name team-stack --output agentpm-bundle.json
agentpm bundle install gh:MariusPodlisnic/agentpm/bundles/starter-mcp.json --to cursor,claude,antigravity
agentpm bundle use team-stack
agentpm bundle list
agentpm doctor
```

## Security & Portability Guarantees

- **Strict Path Containment**: Rejects symlinks, symlink loops, absolute references, and `..` path traversals that escape the plugin root.
- **Safe Client Config Writes**: Never overwrites client MCP configs blindly — always writes a `.bak` backup before atomic `fsync` + `replace`.
- **Zero Secret or Local Path Leaks**: `agentpm bundle export` strips all env values and secret-like headers (`KEY`, `TOKEN`, `SECRET`, `PASSWORD`, `AUTH`) into `required_env` key names only, and replaces machine-specific home paths with portable tokens.
- **Explicit Confirmation**: Installing any bundle previews all MCP servers, commands, and required env vars and requires explicit user confirmation before writing to client configs.

## Development

```bash
uv sync
uv run ruff check .
uv run mypy src tests
uv run pytest
```

## License

MIT
