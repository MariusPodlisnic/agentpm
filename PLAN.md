# Implementation Plan: agentpm

## Phase 1: Skeleton, Models & Manifest Validator
- Initialize project with `uv` (`typer`, `textual`, `httpx`, `pydantic`, `pyyaml`, `pytest`).
- Create structure:
  - `src/agentpm/cli.py`
  - `src/agentpm/models.py`
  - `src/agentpm/services/registry.py`
  - `src/agentpm/services/validator.py`
  - `src/agentpm/services/installer.py`
  - `src/agentpm/adapters/` (`base.py`, `claude.py`, `cursor.py`, `antigravity.py`)
  - `src/agentpm/ui/app.py`
- Implement Pydantic models for `PluginManifest` (`plugin.json`), `SkillFrontmatter` (`SKILL.md`), and `McpConfig` (`mcp.json`).
- Implement `agentpm validate <path>` to validate local Agent Plugin directories and enforce path-containment safety.
- **Verify:** `uv run pytest` passes validation unit tests (valid plugin, missing `$schema`, path traversal rejection, invalid `SKILL.md` frontmatter).

## Phase 2: Registry Search & Discovery Service
- Implement `services/registry.py` using `httpx`:
  - Query `GET https://registry.modelcontextprotocol.io/v0/servers?search=<q>` and filter out deprecated entries.
  - Query GitHub Search API for repos containing `plugin.json` or topic `agent-plugin` / `agent-skills` with local JSON caching (TTL 15 minutes).
- Implement `agentpm search <query>` with a clean Rich table showing Name, Type (MCP / Skill / Plugin), Transport, and Source.
- **Verify:** `uv run agentpm search filesystem` returns live active results and mocked HTTP tests pass via `uv run pytest`.

## Phase 3: Client Adapters & One-Command MCP Wiring
- Implement client config adapters in `adapters/` that detect installed AI clients on macOS, Linux, and Windows and read/write their MCP config files safely (with automatic `.bak` backups and atomic writes).
- Implement `services/installer.py`:
  - Clone or fetch plugin/skill folders into `~/.agentpm/plugins/<name>`.
  - Expand `${PLUGIN_ROOT}` and `${PLUGIN_DATA}` variables in `mcp.json`.
  - Prompt interactively for missing `env` secrets (never hardcode or log them).
  - Sync the server entry into selected client configs (`--to cursor,claude,antigravity`).
- Implement `agentpm install <name>` and `agentpm uninstall <name>`.
- **Verify:** End-to-end tests using temporary directories confirm config merging preserves existing user servers and creates `.bak` files.

## Phase 4: `agentpm doctor` Diagnostics
- Implement `agentpm doctor` to inspect all configured MCP servers and installed skills:
  - Verify `stdio` executables exist on `PATH` (`node`, `npx`, `uvx`, `python`, `docker`).
  - Ping `streamable-http` endpoints for reachability.
  - Attempt a lightweight JSON-RPC `initialize` handshake against local `stdio` servers with a 5-second timeout.
  - Validate installed `SKILL.md` files and report broken configs cleanly.
- **Verify:** `uv run agentpm doctor` outputs a pass/fail diagnostic table and exits non-zero when a broken test server is injected.

## Phase 5: Interactive TUI Browser
- Build `ui/app.py` with Textual:
  - Live search bar querying MCP Registry + GitHub Plugins.
  - Split-pane view: left list of results, right preview pane showing README, tools, transport type, and required env vars.
  - Keybindings: `i` to install and pick target clients via checkboxes, `d` to run doctor check, `r` to refresh cache, `q` to quit.
- **Verify:** Launching `uv run agentpm` renders smoothly, filters results live, and handles offline/rate-limit states without crashing.

## Phase 6: Packaging & Launch Assets
- Add GitHub Actions CI (`ruff check`, `mypy`, `pytest`).
- Configure PyPI (`uv tool install agentpm`) and a Homebrew tap formula.
- Write `README.md` with a 10-second `VHS` demo GIF (`demo.tape`) showing: search -> pick client -> install -> `agentpm doctor` all green.
- **Verify:** `ruff check . && mypy src && pytest` all pass cleanly.
