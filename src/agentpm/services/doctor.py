import contextlib
import json
import os
import queue
import shutil
import subprocess
import threading
import time
from io import TextIOBase
from pathlib import Path
from typing import Any

import httpx

from agentpm.adapters import ClientAdapter, ConfigFormatError, resolve_target_adapters
from agentpm.models import DiagnosticCheck, DoctorReport, TransportType
from agentpm.services.validator import parse_skill_frontmatter, validate_plugin

DEFAULT_HANDSHAKE_TIMEOUT_SECONDS: float = 5.0
DEFAULT_HTTP_TIMEOUT_SECONDS: float = 5.0

_INITIALIZE_REQUEST_ID: int = 1
_INITIALIZE_PAYLOAD: dict[str, Any] = {
    "jsonrpc": "2.0",
    "id": _INITIALIZE_REQUEST_ID,
    "method": "initialize",
    "params": {
        "protocolVersion": "2024-11-05",
        "capabilities": {},
        "clientInfo": {"name": "agentpm", "version": "0.1.0"},
    },
}


def _default_base_dir() -> Path:
    return Path.home() / ".agentpm"


def check_executable_exists(command: str) -> bool:
    stripped = command.strip()
    if not stripped:
        return False
    if "/" in stripped or "\\" in stripped:
        candidate = Path(stripped).expanduser()
        return candidate.is_file() and os.access(candidate, os.X_OK)
    return shutil.which(stripped) is not None


def _detect_server_transport(raw_server: dict[str, Any]) -> TransportType:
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


def _pump_stdout_lines(stream: TextIOBase, output_queue: queue.Queue[str | None]) -> None:
    try:
        for line in stream:
            output_queue.put(line)
    except OSError:
        pass
    finally:
        output_queue.put(None)


def probe_stdio_server(
    command: str,
    args: list[str],
    env: dict[str, str],
    cwd: str | None = None,
    timeout_seconds: float = DEFAULT_HANDSHAKE_TIMEOUT_SECONDS,
) -> tuple[bool, str]:
    if not check_executable_exists(command):
        return False, f"Executable '{command}' not found on PATH"

    merged_env = dict(os.environ)
    merged_env.update(env)

    try:
        proc = subprocess.Popen(
            [command, *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=merged_env,
            text=True,
        )
    except OSError as exc:
        return False, f"Failed to launch '{command}': {exc}"

    lines_queue: queue.Queue[str | None] = queue.Queue()
    try:
        if proc.stdin is None or proc.stdout is None:
            return False, "Subprocess stdio pipes unavailable"

        reader_thread = threading.Thread(
            target=_pump_stdout_lines,
            args=(proc.stdout, lines_queue),
            daemon=True,
        )
        reader_thread.start()

        try:
            proc.stdin.write(json.dumps(_INITIALIZE_PAYLOAD) + "\n")
            proc.stdin.flush()
        except OSError as exc:
            return False, f"Failed writing initialize request: {exc}"

        deadline = time.monotonic() + timeout_seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return (
                    False,
                    f"Timed out after {timeout_seconds:.1f}s waiting for initialize handshake",
                )
            try:
                line = lines_queue.get(timeout=remaining)
            except queue.Empty:
                return (
                    False,
                    f"Timed out after {timeout_seconds:.1f}s waiting for initialize handshake",
                )

            if line is None:
                exit_code = proc.poll()
                return (
                    False,
                    f"Server exited before completing initialize handshake (code {exit_code})",
                )

            stripped = line.strip()
            if not stripped:
                continue

            try:
                parsed: object = json.loads(stripped)
            except json.JSONDecodeError:
                continue

            if not isinstance(parsed, dict) or parsed.get("id") != _INITIALIZE_REQUEST_ID:
                continue

            if "result" in parsed:
                return True, "stdio initialize handshake succeeded"
            if "error" in parsed:
                return False, f"JSON-RPC initialize returned error: {parsed['error']}"
    finally:
        if proc.stdin is not None:
            with contextlib.suppress(OSError):
                proc.stdin.close()
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=0.5)
        if proc.stdout is not None:
            with contextlib.suppress(OSError):
                proc.stdout.close()
        if proc.stderr is not None:
            with contextlib.suppress(OSError):
                proc.stderr.close()


def probe_http_endpoint(
    url: str,
    headers: dict[str, str],
    http_client: httpx.Client,
) -> tuple[bool, str]:
    stripped = url.strip()
    if not stripped.startswith(("http://", "https://")):
        return False, f"Invalid HTTP endpoint URL: '{url}'"

    try:
        response = http_client.get(stripped, headers=headers)
    except httpx.HTTPError as exc:
        return False, f"Endpoint unreachable: {exc}"

    if response.status_code < 400 or response.status_code in (401, 403, 405):
        return True, f"Endpoint reachable (HTTP {response.status_code})"
    return False, f"Endpoint returned HTTP {response.status_code}"


def _diagnose_server(
    client_name: str,
    server_name: str,
    raw_server: dict[str, Any],
    handshake_timeout: float,
    http_client: httpx.Client,
) -> DiagnosticCheck:
    target = f"{client_name} / {server_name}"
    transport = _detect_server_transport(raw_server)

    if transport == "stdio":
        raw_command = raw_server.get("command")
        if not isinstance(raw_command, str) or not raw_command.strip():
            return DiagnosticCheck(
                category="MCP Server",
                target=target,
                status="fail",
                detail="stdio server is missing a command",
            )
        raw_args = raw_server.get("args")
        args = (
            [arg for arg in raw_args if isinstance(arg, str)]
            if isinstance(raw_args, list)
            else []
        )
        raw_env = raw_server.get("env")
        env = (
            {
                key: val
                for key, val in raw_env.items()
                if isinstance(key, str) and isinstance(val, str)
            }
            if isinstance(raw_env, dict)
            else {}
        )
        raw_cwd = raw_server.get("cwd")
        cwd = raw_cwd if isinstance(raw_cwd, str) else None

        ok, detail = probe_stdio_server(
            raw_command,
            args,
            env,
            cwd=cwd,
            timeout_seconds=handshake_timeout,
        )
        return DiagnosticCheck(
            category="MCP Server",
            target=target,
            status="pass" if ok else "fail",
            detail=detail,
        )

    raw_url = raw_server.get("url")
    if not isinstance(raw_url, str) or not raw_url.strip():
        return DiagnosticCheck(
            category="MCP Server",
            target=target,
            status="fail",
            detail=f"{transport} server is missing a url",
        )
    raw_headers = raw_server.get("headers")
    headers = (
        {
            key: val
            for key, val in raw_headers.items()
            if isinstance(key, str) and isinstance(val, str)
        }
        if isinstance(raw_headers, dict)
        else {}
    )
    ok, detail = probe_http_endpoint(raw_url, headers, http_client)
    return DiagnosticCheck(
        category="MCP Server",
        target=target,
        status="pass" if ok else "fail",
        detail=detail,
    )


def check_installed_skills(base_dir: Path) -> list[DiagnosticCheck]:
    checks: list[DiagnosticCheck] = []
    plugins_dir = base_dir / "plugins"

    if plugins_dir.is_dir():
        for plugin_dir in sorted(plugins_dir.iterdir()):
            if not plugin_dir.is_dir():
                continue
            validation = validate_plugin(plugin_dir)
            for skill in validation.skills:
                checks.append(
                    DiagnosticCheck(
                        category="Skill",
                        target=f"{plugin_dir.name} / {skill.directory}",
                        status="pass",
                        detail=f"Valid SKILL.md ({skill.frontmatter.name})",
                    )
                )
            for issue in validation.errors:
                is_skill_issue = "SKILL.md" in issue.path or "skills" in issue.path
                category = "Skill" if is_skill_issue else "Plugin"
                checks.append(
                    DiagnosticCheck(
                        category=category,
                        target=f"{plugin_dir.name} / {issue.path}",
                        status="fail",
                        detail=issue.message,
                    )
                )

    standalone_skills = base_dir / "skills"
    if standalone_skills.is_dir():
        for skill_dir in sorted(standalone_skills.iterdir()):
            if not skill_dir.is_dir():
                continue
            skill_file = skill_dir / "SKILL.md"
            target = f"skills / {skill_dir.name}"
            if not skill_file.is_file():
                checks.append(
                    DiagnosticCheck(
                        category="Skill",
                        target=target,
                        status="fail",
                        detail="Missing SKILL.md",
                    )
                )
                continue
            try:
                frontmatter = parse_skill_frontmatter(skill_file.read_text(encoding="utf-8-sig"))
            except Exception as exc:
                checks.append(
                    DiagnosticCheck(
                        category="Skill",
                        target=target,
                        status="fail",
                        detail=str(exc),
                    )
                )
                continue
            checks.append(
                DiagnosticCheck(
                    category="Skill",
                    target=target,
                    status="pass",
                    detail=f"Valid SKILL.md ({frontmatter.name})",
                )
            )

    return checks


def run_doctor(
    target_clients: list[str] | None = None,
    *,
    adapters: list[ClientAdapter] | None = None,
    base_dir: Path | None = None,
    handshake_timeout: float = DEFAULT_HANDSHAKE_TIMEOUT_SECONDS,
    http_client: httpx.Client | None = None,
) -> DoctorReport:
    resolved_adapters = (
        adapters if adapters is not None else resolve_target_adapters(target_clients)
    )
    resolved_base_dir = base_dir if base_dir is not None else _default_base_dir()
    owns_client = http_client is None
    client = (
        http_client
        if http_client is not None
        else httpx.Client(timeout=DEFAULT_HTTP_TIMEOUT_SECONDS, follow_redirects=True)
    )

    checks: list[DiagnosticCheck] = []
    try:
        for adapter in resolved_adapters:
            try:
                servers = adapter.list_servers()
            except ConfigFormatError as exc:
                checks.append(
                    DiagnosticCheck(
                        category="Client Config",
                        target=adapter.client_name,
                        status="fail",
                        detail=str(exc),
                    )
                )
                continue

            for server_name, raw_server in servers.items():
                checks.append(
                    _diagnose_server(
                        adapter.client_name,
                        server_name,
                        raw_server,
                        handshake_timeout=handshake_timeout,
                        http_client=client,
                    )
                )

        checks.extend(check_installed_skills(resolved_base_dir))
    finally:
        if owns_client:
            client.close()

    return DoctorReport(checks=checks)


__all__: list[str] = [
    "DEFAULT_HANDSHAKE_TIMEOUT_SECONDS",
    "check_executable_exists",
    "check_installed_skills",
    "probe_http_endpoint",
    "probe_stdio_server",
    "run_doctor",
]
