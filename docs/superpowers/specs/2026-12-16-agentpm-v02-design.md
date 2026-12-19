# agentpm v0.2 Design Specification — Developer End-to-End Loop

Date: 2026-12-16
Status: Ready for Approval
Selected Approach: Approach A — End-to-End Developer Loop

## 1. Intent & Why

Developers lose substantial time doing two repetitive setup tasks across AI coding tools for any app or domain:
1. Hunting down a specific `SKILL.md` skill across GitHub repositories and manually copying it into each editor's skill directory.
2. Wiring MCP connections and multi-app stacks (such as Blender + Unity, Postgres + GitHub, Figma + frontend tooling, Docker + Kubernetes, or any custom combination of apps) where multiple MCP servers, runtime prerequisites (`uvx`, `node`, `docker`), local bridge ports, matching skills, and multiple AI client config files all have to line up.

In v0.1, `agentpm` established validation, MCP Registry + GitHub search, Cursor/Claude Desktop/Antigravity config syncing, shareable bundles, `doctor`, and a Textual TUI. However, v0.1 has three concrete gaps for everyday developer workflows:
- Installing servers discovered via `agentpm search` from the Official MCP Registry fails for standard `npm`/`pypi`/`oci`/remote packages because `installer.py` assumes every source is a Git repository with a root `plugin.json`.
- `installer.py` copies plugins into `~/.agentpm/plugins/` and syncs `mcp.json`, but never installs or removes `SKILL.md` directories in AI client skill folders, and `search` only finds whole repositories rather than individual skills.
- Developers cannot choose between **global** machine-wide installs and **project-scoped** repo installs, and lack support for **Claude Code** and **VS Code**, generic multi-app stack prerequisites/port checks, `list`/`rollback`, and non-blocking TUI workflows.

v0.2 makes `agentpm` work cleanly for **any** app, skill, or multi-app stack: a developer can search for any tool or skill, pick Global or Project scope and target clients, install everything in one command (or keystroke), and verify connections immediately.

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
1. **Native MCP Registry Installation**: Synthesize runnable `mcp.json` entries directly from Official MCP Registry `packages` (`npm` -> `npx`, `pypi` -> `uvx`, `oci` -> `docker`) and `remotes` (`streamable-http`, `sse`), prompting for required/secret `environmentVariables`.
2. **User-Chosen Scope (`global` vs. `project`) & Expanded Clients**: Support `--scope global|project` (and a TUI scope selector) across **Cursor**, **Claude Desktop**, **Claude Code**, **VS Code**, and **Antigravity**.
3. **Skill-Level Discovery & Client Skill Wiring**: Search and filter by type (`--type all|mcp|skill|plugin|bundle`), discover individual `SKILL.md` skills (by `name` and `description`) and curated bundles alongside MCP servers, and wire/unwire skill folders into target client skill directories cleanly.
4. **General Multi-App Stack Schema & Diagnostics**: Extend `BundleManifest` and `doctor` with generic `prerequisites`, TCP `port_checks`, `skill_sources`, and `post_install_notes` that work for any app or local bridge, ship wheel-packaged curated community bundles across common domains, and add `--verify` post-install diagnostics.
5. **Daily-Driver CLI & Responsive TUI**: Add `agentpm list` and `agentpm rollback`, upgrade the Textual TUI to non-blocking background workers with debounced live search, type filters, scope selection, and an **Installed** tab.

### Non-Goals
- Hosting a proprietary central registry server or user accounts.
- Hardcoding bespoke app-specific integrations (all apps go through standard MCP Registry metadata, Agent Plugins 1.0, `SKILL.md`, and declarative `BundleManifest` fields).
- Automatically installing external desktop applications or modifying unrelated editor settings outside MCP configs and skill folders.

### Anti-Goals
- Silently overwriting or deleting unmanaged user MCP servers or user-authored skills without creating `.bak` backups.
- Writing raw secrets or machine-specific home paths into exported bundles or into project-scoped client configs by default.
- Freezing the Textual TUI event loop during HTTP calls or crashing when offline or GitHub rate-limited.
- Breaking any v0.1 CLI flags, bundle schema fields, or existing unit tests.

## 3. Constraints

All standards in `AGENTS.MD` remain binding:
- Python 3.12+, packaged with `uv` (`pyproject.toml`), Typer + Rich, Textual, httpx, Pydantic v2, PyYAML.
- Zero inline comments across `src/` and `tests/`; strict type hints (`mypy --strict`, `ruff` with `ANN`).
- Network, subprocess, and filesystem I/O isolated inside `services/`; client config/skill filesystem I/O isolated inside `adapters/`.
- Mandatory `.bak` backups and atomic `fsync` + `replace` writes before modifying any client config.
- Strict symlink, symlink-loop (`ELOOP`), absolute-path, and `..` containment enforcement across all plugin and skill paths.
- Bundle exports must scrub all env values, secret-like headers (`KEY`, `TOKEN`, `SECRET`, `PASSWORD`, `AUTH`), and home paths; bundle installs must preview everything and require explicit confirmation before touching client configs.

## 4. Approaches Considered

| Approach | Summary | Trade-offs |
|---|---|---|
| **A: End-to-End Developer Loop (Selected)** | Fix native MCP Registry installs, add Global/Project scope + Claude Code & VS Code adapters, wire skills into clients + skill-level search, add generic multi-app stack prerequisites/port checks, plus `list`, `rollback`, and async TUI with Installed tab. | Touches all layers (~5 focused phases), but solves both developer pain points (finding specific skills and wiring any multi-app MCP stack) end-to-end without maintaining a custom backend. |
| **B: Stack-First Recipes** | Native MCP Registry installs, Global/Project scope, skill syncing, and curated stacks, deferring individual skill search, `list`/`rollback`, and TUI upgrades. | Faster (~2 phases), but finding an arbitrary individual skill outside curated bundles remains limited to whole-repo GitHub search. |
| **C: Discovery-First Local Index & TUI Stack Builder** | Build a local fuzzy catalog index (`~/.agentpm/index.json`) and a TUI Stack Builder first, deferring CLI rollback and bridge diagnostics. | Strongest browse UX, but adds index sync/maintenance complexity upfront and delays core install/verify reliability. |

Approach A was selected because developers need both reliable discovery (individual skills + MCPs + stacks for any app) and zero-friction installation/verification in whichever scope (`global` or `project`) fits their workflow.

## 5. Detailed Design

### 5.1 Scoped Client Adapters & Expanded Client Support (`src/agentpm/adapters/`)

Introduce `InstallScope = Literal["global", "project"]` in `models.py`. Extend `ClientAdapter` in `adapters/base.py` with:
- `scope: InstallScope = "global"` and `project_dir: Path | None = None` constructor parameters (defaulting `project_dir` to `Path.cwd()` when `scope == "project"`).
- `servers_key: str = "mcpServers"` class attribute so adapters with different root JSON keys (VS Code uses `"servers"`) reuse the same safe read/backup/atomic-write pipeline.
- `format_env_ref(env_key: str) -> str`: defaults to `f"${{{env_key}}}"`; overridden by `VsCodeAdapter` to `f"${{env:{env_key}}}"`.
- `resolve_config_path(scope, platform_name, home_dir, project_dir) -> Path | None` (returns `None` when a client does not support project-scoped MCP configs, e.g., Claude Desktop).
- `resolve_skills_dir(scope, platform_name, home_dir, project_dir) -> Path | None`.
- `is_installed()` contract (builder-check resolution):
  - Global scope: checks client-specific marker rather than assuming `config_path.parent.exists()` (specifically `ClaudeCodeAdapter` checks `(home / ".claude.json").exists() or (home / ".claude").exists()`, never `home.exists()`).
  - Project scope auto-detection when `--to` is omitted: prefers project-capable clients already initialized in `<project>` (their project config file or client dot-directory exists in `<project>`); if none are initialized in `<project>` yet, falls back to globally detected project-capable clients. In `InstallModal`, switching to `Project` scope disables `Claude Desktop` and pre-selects those detected project-capable clients.
- `install_skills(skills: dict[str, Path]) -> list[Path]` and `remove_skills(skill_names: list[str]) -> list[str]`: validates each skill folder with `ensure_within_root` / `parse_skill_frontmatter`, backs up any existing destination folder to `<skill-name>.bak` before replacing, and only removes explicitly managed skill names.
- `rollback() -> RollbackClientResult` (builder-check resolution): restores `<config>.bak` atomically to `<config>` and restores any `<skill-name>.bak` directories in `skills_dir` back to `<skill-name>`, leaving `agentpm` state files untouched (`agentpm doctor` / `agentpm list` report live state cleanly).

Client path matrix (architectural call based on each client's layout):

| Client (`client_name`) | `servers_key` | Global MCP Config | Project MCP Config | Global Skills Dir | Project Skills Dir |
|---|---|---|---|---|---|
| `cursor` | `mcpServers` | `~/.cursor/mcp.json` | `<project>/.cursor/mcp.json` | `~/.cursor/skills` | `<project>/.cursor/skills` |
| `claude` | `mcpServers` | macOS `~/Library/Application Support/Claude/claude_desktop_config.json`; Linux `~/.config/Claude/claude_desktop_config.json`; Win `%APPDATA%/Claude/claude_desktop_config.json` | `None` (global-only; warn & skip if mixed, error if sole target) | `None` | `None` |
| `claude-code` | `mcpServers` | `~/.claude.json` | `<project>/.mcp.json` | `~/.claude/skills` | `<project>/.claude/skills` |
| `vscode` | `servers` | macOS `~/Library/Application Support/Code/User/mcp.json`; Linux `~/.config/Code/User/mcp.json`; Win `%APPDATA%/Code/User/mcp.json` | `<project>/.vscode/mcp.json` | `~/.copilot/skills` | `<project>/.github/skills` |
| `antigravity` | `mcpServers` | `~/.gemini/antigravity/mcp_config.json` | `<project>/.gemini/mcp_config.json` | `~/.gemini/antigravity/skills` | `<project>/.agents/skills` |

### 5.2 Project-Scope Secret & Path Rules (Builder-Check Resolution)

To keep project-scoped configs safe to commit to Git while remaining easy to use locally:
- **State directory**: Global scope uses `~/.agentpm/`; project scope uses `<project>/.agentpm/` (emitting a warning if `.agentpm/` is not listed in `<project>/.gitignore`).
- **Paths in project scope**: `expand_mcp_variables` emits repo-relative paths (e.g., `.agentpm/plugins/<name>`, `.agentpm/data/<name>`) instead of machine-specific `/Users/...` or `C:\Users\...` paths when `scope == "project"`.
- **Secrets in project scope**: By default (`write_secrets=False` in project scope), `install` and `bundle install` skip prompting for raw secrets and write client-appropriate env references (`adapter.format_env_ref(key)`, i.e., `${VAR}` or `${env:VAR}` for VS Code) into the project's client MCP config and `<project>/.agentpm/bundle-lock.json` — so zero raw secrets are written into the repository. Passing `--write-secrets` (CLI flag / TUI checkbox when in `Project` scope) opts into masked secret prompting and writes resolved values locally (keeping `bundle-lock.json` at mode `0o600`).
- **Global scope**: Keeps existing v0.1 interactive secret prompting behavior (`hide_input=True`, `bundle-lock.json` at mode `0o600`).

### 5.3 Native Official MCP Registry & Standalone Skill Installation (`services/registry.py`, `services/installer.py`)

Add structured models (`McpRegistryPackage`, `McpRegistryRemote`, `McpRegistryEnvVar`, `McpRegistryServerDetail`) to `models.py`.

1. `RegistryService.get_mcp_server_detail(name: str) -> McpRegistryServerDetail | None`:
   - Queries `GET https://registry.modelcontextprotocol.io/v0/servers?search=<name>`, filters `status == "active"`, matches exact `server["name"] == name` (preferring `isLatest: true`), and returns full package, remote, and env metadata.
2. `synthesize_mcp_config(detail: McpRegistryServerDetail) -> McpConfig`:
   - Selection priority: first supported package (`npm`, `pypi`, `oci`), else first supported remote (`streamable-http`, `sse`).
   - Package command synthesis:
     - `npm`: `command = runtime_hint or "npx"`, `args = [*runtime_args, identifier, *package_args]` (injecting `"-y"` before `identifier` when `command == "npx"` and `"-y"` is absent).
     - `pypi`: `command = runtime_hint or "uvx"`, `args = [*runtime_args, identifier, *package_args]`.
     - `oci`: `command = runtime_hint or "docker"`, `args = ["run", "-i", "--rm", *runtime_args, identifier, *package_args]`.
   - Required/secret `environmentVariables` become `"${ENV_NAME}"` placeholders in `McpServerConfig.env`, flowing through `resolve_mcp_env_secrets` (prompted in global scope or with `--write-secrets`; emitted via `adapter.format_env_ref` by default in project scope).
3. Unified source resolution order for `agentpm install <source>`:
   1. Existing local path (directory with `plugin.json`, OR standalone skill directory containing `SKILL.md`).
   2. Curated bundle short name (e.g., `starter-mcp`, `fullstack-dev`) — routes through the mandatory bundle preview + confirmation flow (`AGENTS.MD`), installing the bundle cleanly in one command.
   3. Explicit Git URL (`https://`, `http://`, `git@`) or `gh:owner/repo` (and `owner/repo:skill-name` syntax for installing a single skill from a skill repo).
   4. Exact match in Official MCP Registry -> synthesizes minimal `plugin.json` + `mcp.json` into `<base_dir>/plugins/<safe-name>` (`/` mapped to `--`, validated strictly against path traversal).
   5. GitHub `owner/repo` shorthand fallback when `source` contains `/`.
4. After installing, `PluginInstaller` syncs BOTH `mcp.json` servers (via `adapter.upsert_servers`) AND discovered `SKILL.md` directories (via `adapter.install_skills`), recording `scope`, `skill_names`, `server_names`, and `clients` in `InstalledPluginRecord`.
5. Optional `--verify` flag on `agentpm install` and `agentpm bundle install` runs targeted `doctor` checks immediately after install for the newly installed servers and skills.

### 5.4 Skill-Level Discovery & Filtered Search (`services/registry.py`, `cli.py`)

Extend `RegistryItemType = Literal["MCP", "Skill", "Plugin", "Bundle"]` and add `--type all|mcp|skill|plugin|bundle` to `agentpm search <query>`.

1. **Individual `SKILL.md` discovery from GitHub skill repos**:
   - For GitHub search hits tagged `agent-skills` (or matching `SKILL.md` repos), inspect the default branch tree via GitHub Git Trees API (`GET /repos/{owner}/{repo}/git/trees/HEAD?recursive=1`) using the 15-minute atomic JSON cache.
   - For matching `SKILL.md` paths (capped per repo to protect unauthenticated rate limits, e.g., up to 10 matching paths per search), fetch raw `SKILL.md`, validate YAML frontmatter via `parse_skill_frontmatter`, and emit individual `RegistryEntry` items (`item_type="Skill"`, `name="<owner>/<repo>:<skill-name>"`, `description=frontmatter.description`) installable directly via `agentpm install <owner>/<repo>:<skill-name>`.
   - On GitHub 403/429 or offline errors, degrade gracefully to repo-level results + warning without crashing.
2. **Curated Bundles in Search & Short-Name Resolution (Builder-Check Resolution)**:
   - Move/package curated bundle JSONs under `src/agentpm/bundles/` (loaded via `importlib.resources` with fallback to repo `bundles/` and GitHub `bundles/`) so `load_curated_bundles()` and `fetch_bundle("<short-name>")` work offline anywhere after `uv tool install agentpm`.
   - Include matching curated bundles in `RegistryService.search()` when `item_type` is `"all"` or `"bundle"` (matching query against bundle name, description, MCP server names, and skills).

### 5.5 General Multi-App Stack Schema, Skill Switching & Enhanced `doctor` (`models.py`, `services/bundles.py`, `services/doctor.py`)

Extend `BundleManifest` with backward-compatible optional fields usable by **any** app or multi-app stack:
- `prerequisites: list[BundlePrerequisite] = Field(default_factory=list)` (`command: str`, `install_hint: str`, `required: bool = True`).
- `port_checks: list[BundlePortCheck] = Field(default_factory=list)` (`name: str`, `host: str = "127.0.0.1"`, `port: int`, `hint: str`).
- `skill_sources: list[BundleSkillEntry] = Field(default_factory=list)` (`name: str`, `source: str`).
- `post_install_notes: list[str] = Field(default_factory=list)`.

Bundle skill lifecycle & export (builder-check resolution):
- `BundleLockEntry` records `skill_names: list[str]` and `skill_paths: dict[str, Path]` (pointing to staged skill folders under `<base_dir>/plugins/`).
- `activate_bundle` / `deactivate_bundle` (`agentpm bundle use <name>`) swaps **both** the bundle's managed MCP servers AND its managed skills in/out of target client directories (removing the deactivated bundle's skills unless also referenced by another active/standalone installed plugin, then wiring the activated bundle's skills) so switching profiles prevents both tool and skill context overload.
- `agentpm bundle export` accepts `--scope global|project` and exports installed plugins, MCP servers (scrubbed), and standalone `skill_sources` (scrubbing all secrets and home paths).

Enhance `services/doctor.py`:
- Accept `scope: Literal["global", "project", "all"] = "all"` and `project_dir: Path | None = None`.
- Add `probe_tcp_port(host: str, port: int, timeout_seconds: float = 1.5) -> tuple[bool, str]` to check active bundle `port_checks` (reporting `warn` with the bundle's `hint` when a local desktop bridge isn't currently running, and `pass` when reachable) and `prerequisites` (`fail` with `install_hint` if a required runtime is missing).
- Validate installed skills across both global and project scopes.

### 5.6 Daily-Driver CLI & Non-Blocking Textual TUI (`cli.py`, `ui/app.py`)

#### New & Updated CLI Commands
- `agentpm list [--scope global|project|all]`: Renders a Rich table of installed plugins, skills, MCP servers, and active bundles with scope and clients.
- `agentpm rollback [--clients ...] [--scope global|project] [--yes]`: Restores `.bak` config and skill backups for selected clients after confirmation.
- `agentpm install`, `agentpm uninstall`, `agentpm bundle install`, `agentpm bundle use`, `agentpm bundle export`, and `agentpm doctor` accept `--scope global|project` (`doctor` and `list` default to `all`; mutating commands default to `global`).

#### Textual TUI Upgrades (`ui/app.py`)
- Convert search, README preview fetching, curated bundle loading, install execution, and doctor execution to non-blocking Textual background workers (`@work(thread=True, exclusive=True)`) so the interface stays responsive while network or handshake calls run.
- Add debounced live search (~300ms timer on `#search-input`) and type filter buttons (`All`, `MCP`, `Skill`, `Plugin`, `Bundle`).
- Add an **Installed** tab (`#installed-tab`) listing installed plugins, skills, and bundles (global and project) with keybindings: `u` uninstall selected item, `a` activate/switch bundle, `d` run doctor.
- Update `InstallModal` with a **Scope** toggle (`Global` / `Project`), checkboxes for all 5 clients (`Cursor`, `Claude Desktop`, `Claude Code`, `VS Code`, `Antigravity`), and optional `Write literal secrets` toggle when in `Project` scope.

## 6. Phased Delivery Roadmap (High-Level)

Implementation will proceed one phase per session (following `AGENTS.MD`), detailed via `writing-plans` once this design is approved:
1. **Phase 7**: Scoped Client Adapters (`global` / `project`), Claude Code & VS Code adapters, client skill folder wiring, and `agentpm rollback`.
2. **Phase 8**: Native Official MCP Registry package/remote synthesis, standalone skill & curated short-name installs (`installer.py`), `agentpm list`, and `--verify`.
3. **Phase 9**: Skill-level discovery (`SKILL.md` frontmatter indexing + `--type` filtering) and wheel-packaged curated bundle search integration.
4. **Phase 10**: General multi-app stack schema (`prerequisites`, `port_checks`, `skill_sources`, `post_install_notes`), bundle skill profile switching, and scoped/port-aware `agentpm doctor`.
5. **Phase 11**: Non-blocking Textual TUI workers, debounced live search, type filters, Scope selector in `InstallModal`, and **Installed** tab.

## 7. Left to the Builder

- Internal helper decomposition and module-private utilities inside `services/` and `adapters/`.
- Exact cache key format/versioning for GitHub tree and `SKILL.md` caching (must respect 15-minute TTL and atomic writes).
- Textual CSS styling details and modal dimensions (must remain usable on an 80x24 viewport).
- Unit test and Textual pilot test organization (all I/O mocked via `httpx.MockTransport` and `tmp_path`).
