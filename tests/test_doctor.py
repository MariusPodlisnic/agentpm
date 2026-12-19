import json
import socket
import sys
from pathlib import Path

import httpx
import pytest

from agentpm.adapters import ClaudeAdapter, CursorAdapter
from agentpm.models import (
    BundleLock,
    BundleLockEntry,
    BundlePortCheck,
    BundlePrerequisite,
)
from agentpm.services.doctor import probe_tcp_port, run_doctor


def write_mock_mcp_stdio_server(path: Path) -> Path:
    script = (
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    if msg.get('method') == 'initialize':\n"
        "        resp = {\n"
        "            'jsonrpc': '2.0',\n"
        "            'id': msg['id'],\n"
        "            'result': {\n"
        "                'protocolVersion': '2024-11-05',\n"
        "                'capabilities': {},\n"
        "                'serverInfo': {'name': 'mock-mcp', 'version': '0.1.0'},\n"
        "            },\n"
        "        }\n"
        "        sys.stdout.write(json.dumps(resp) + '\\n')\n"
        "        sys.stdout.flush()\n"
    )
    path.write_text(script, encoding="utf-8")
    return path


def test_doctor_passes_healthy_stdio_server_handshake(tmp_path: Path) -> None:
    server_script = write_mock_mcp_stdio_server(tmp_path / "mock_server.py")
    cursor_cfg = tmp_path / "cursor" / "mcp.json"
    cursor_cfg.parent.mkdir(parents=True)
    cursor_cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "healthy-stdio": {
                        "command": sys.executable,
                        "args": [str(server_script)],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    report = run_doctor(
        adapters=[CursorAdapter(config_path=cursor_cfg)],
        base_dir=tmp_path / "agentpm-home",
        handshake_timeout=5.0,
    )

    assert not report.has_failures
    assert report.passed_count == 1
    assert report.checks[0].status == "pass"
    assert "healthy-stdio" in report.checks[0].target


def test_doctor_fails_when_stdio_executable_missing(tmp_path: Path) -> None:
    cursor_cfg = tmp_path / "cursor" / "mcp.json"
    cursor_cfg.parent.mkdir(parents=True)
    cursor_cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "missing-bin": {
                        "command": "nonexistent-mcp-binary-xyz-99999",
                        "args": [],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    report = run_doctor(
        adapters=[CursorAdapter(config_path=cursor_cfg)],
        base_dir=tmp_path / "agentpm-home",
    )

    assert report.has_failures
    assert report.failed_count == 1
    assert "PATH" in report.checks[0].detail


def test_doctor_fails_when_stdio_handshake_times_out(tmp_path: Path) -> None:
    cursor_cfg = tmp_path / "cursor" / "mcp.json"
    cursor_cfg.parent.mkdir(parents=True)
    cursor_cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "hung-server": {
                        "command": sys.executable,
                        "args": ["-c", "import time; time.sleep(10)"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    report = run_doctor(
        adapters=[CursorAdapter(config_path=cursor_cfg)],
        base_dir=tmp_path / "agentpm-home",
        handshake_timeout=0.25,
    )

    assert report.has_failures
    assert any("timed out" in check.detail.lower() for check in report.checks)


def test_doctor_fails_when_stdio_server_exits_before_handshake(tmp_path: Path) -> None:
    cursor_cfg = tmp_path / "cursor" / "mcp.json"
    cursor_cfg.parent.mkdir(parents=True)
    cursor_cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "crashing-server": {
                        "command": sys.executable,
                        "args": ["-c", "import sys; sys.exit(2)"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    report = run_doctor(
        adapters=[CursorAdapter(config_path=cursor_cfg)],
        base_dir=tmp_path / "agentpm-home",
        handshake_timeout=2.0,
    )

    assert report.has_failures
    assert report.checks[0].status == "fail"


def test_doctor_pings_streamable_http_endpoints(tmp_path: Path) -> None:
    cursor_cfg = tmp_path / "cursor" / "mcp.json"
    cursor_cfg.parent.mkdir(parents=True)
    cursor_cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "ok-http": {
                        "type": "streamable-http",
                        "url": "https://ok.example.com/mcp",
                    },
                    "auth-http": {
                        "type": "streamable-http",
                        "url": "https://auth.example.com/mcp",
                    },
                    "down-http": {
                        "type": "streamable-http",
                        "url": "https://down.example.com/mcp",
                    },
                    "unreachable-http": {
                        "type": "streamable-http",
                        "url": "https://unreachable.example.com/mcp",
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "ok.example.com":
            return httpx.Response(200)
        if host == "auth.example.com":
            return httpx.Response(405)
        if host == "down.example.com":
            return httpx.Response(503)
        raise httpx.ConnectError("connection refused")

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    report = run_doctor(
        adapters=[CursorAdapter(config_path=cursor_cfg)],
        base_dir=tmp_path / "agentpm-home",
        http_client=http_client,
    )

    status_by_target = {check.target: check.status for check in report.checks}
    assert status_by_target["cursor / ok-http"] == "pass"
    assert status_by_target["cursor / auth-http"] == "pass"
    assert status_by_target["cursor / down-http"] == "fail"
    assert status_by_target["cursor / unreachable-http"] == "fail"
    assert report.has_failures


def test_doctor_validates_installed_skills_and_reports_broken_configs(tmp_path: Path) -> None:
    agentpm_home = tmp_path / "agentpm-home"
    good_plugin = agentpm_home / "plugins" / "good-plugin"
    (good_plugin / "skills" / "good-skill").mkdir(parents=True)
    (good_plugin / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agentplugins.dev/schemas/plugin.v1.json",
                "name": "good-plugin",
            }
        ),
        encoding="utf-8",
    )
    (good_plugin / "skills" / "good-skill" / "SKILL.md").write_text(
        "---\nname: good-skill\ndescription: Valid skill.\n---\n",
        encoding="utf-8",
    )

    bad_plugin = agentpm_home / "plugins" / "bad-plugin"
    (bad_plugin / "skills" / "broken-skill").mkdir(parents=True)
    (bad_plugin / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agentplugins.dev/schemas/plugin.v1.json",
                "name": "bad-plugin",
            }
        ),
        encoding="utf-8",
    )
    (bad_plugin / "skills" / "broken-skill" / "SKILL.md").write_text(
        "---\nname: broken-skill\n---\n",
        encoding="utf-8",
    )

    corrupt_cfg = tmp_path / "cursor" / "mcp.json"
    corrupt_cfg.parent.mkdir(parents=True)
    corrupt_cfg.write_text("{invalid json", encoding="utf-8")

    report = run_doctor(
        adapters=[CursorAdapter(config_path=corrupt_cfg)],
        base_dir=agentpm_home,
    )

    assert report.has_failures
    assert any(
        check.category == "Client Config" and check.status == "fail"
        for check in report.checks
    )
    assert any(
        check.category == "Skill" and check.status == "pass" and "good-plugin" in check.target
        for check in report.checks
    )
    assert any(
        check.category == "Skill" and check.status == "fail" and "bad-plugin" in check.target
        for check in report.checks
    )


def test_probe_tcp_port_reports_reachable_and_unreachable_ports() -> None:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    open_port = listener.getsockname()[1]

    closed_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    closed_sock.bind(("127.0.0.1", 0))
    closed_port = closed_sock.getsockname()[1]
    closed_sock.close()

    try:
        open_ok, open_detail = probe_tcp_port("127.0.0.1", open_port, timeout_seconds=1.0)
        closed_ok, closed_detail = probe_tcp_port("127.0.0.1", closed_port, timeout_seconds=0.5)
    finally:
        listener.close()

    assert open_ok is True
    assert str(open_port) in open_detail
    assert closed_ok is False
    assert str(closed_port) in closed_detail


def test_doctor_checks_active_bundle_prerequisites_and_tcp_ports(tmp_path: Path) -> None:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    open_port = listener.getsockname()[1]

    closed_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    closed_sock.bind(("127.0.0.1", 0))
    closed_port = closed_sock.getsockname()[1]
    closed_sock.close()

    try:
        base_dir = tmp_path / "agentpm"
        base_dir.mkdir()
        lock = BundleLock(
            active_bundle="creative-stack",
            bundles={
                "creative-stack": BundleLockEntry(
                    name="creative-stack",
                    source="local",
                    active=True,
                    prerequisites=[
                        BundlePrerequisite(
                            command="nonexistent-prereq-xyz",
                            install_hint="Install via brew",
                            required=True,
                        )
                    ],
                    port_checks=[
                        BundlePortCheck(name="Open Bridge", port=open_port, hint="Running"),
                        BundlePortCheck(
                            name="Closed Bridge",
                            port=closed_port,
                            hint="Open app addon",
                        ),
                    ],
                )
            },
        )
        (base_dir / "bundle-lock.json").write_text(lock.model_dump_json(), encoding="utf-8")

        report = run_doctor(adapters=[], base_dir=base_dir, scope="global")
    finally:
        listener.close()

    by_target = {check.target: check for check in report.checks}
    assert by_target["creative-stack / nonexistent-prereq-xyz"].status == "fail"
    assert "brew" in by_target["creative-stack / nonexistent-prereq-xyz"].detail
    assert by_target["creative-stack / Open Bridge"].status == "pass"
    assert by_target["creative-stack / Closed Bridge"].status == "warn"
    assert "Open app addon" in by_target["creative-stack / Closed Bridge"].detail


def test_doctor_skips_inactive_bundles_and_warns_on_optional_prereq(tmp_path: Path) -> None:
    base_dir = tmp_path / "agentpm"
    base_dir.mkdir()
    lock = BundleLock(
        active_bundle="active-stack",
        bundles={
            "active-stack": BundleLockEntry(
                name="active-stack",
                source="local",
                active=True,
                prerequisites=[
                    BundlePrerequisite(
                        command=sys.executable,
                        required=True,
                    ),
                    BundlePrerequisite(
                        command="optional-missing-tool-xyz",
                        install_hint="Optional helper",
                        required=False,
                    ),
                ],
            ),
            "inactive-stack": BundleLockEntry(
                name="inactive-stack",
                source="local",
                active=False,
                prerequisites=[
                    BundlePrerequisite(
                        command="should-not-be-checked-xyz",
                        required=True,
                    )
                ],
            ),
        },
    )
    (base_dir / "bundle-lock.json").write_text(lock.model_dump_json(), encoding="utf-8")

    report = run_doctor(adapters=[], base_dir=base_dir, scope="global")
    by_target = {check.target: check for check in report.checks}
    assert by_target[f"active-stack / {sys.executable}"].status == "pass"
    assert by_target["active-stack / optional-missing-tool-xyz"].status == "warn"
    assert "Optional helper" in by_target["active-stack / optional-missing-tool-xyz"].detail
    assert "inactive-stack / should-not-be-checked-xyz" not in by_target
    assert not report.has_failures


def test_doctor_project_scope_inspects_project_config_skills_and_bundle_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home_dir = tmp_path / "home"
    project_dir = tmp_path / "project"
    home_dir.mkdir()
    project_dir.mkdir()
    monkeypatch.setenv("HOME", str(home_dir))

    global_cursor_cfg = home_dir / ".cursor" / "mcp.json"
    global_cursor_cfg.parent.mkdir(parents=True)
    global_cursor_cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "global-broken": {"command": "missing-global-bin-xyz"},
                }
            }
        ),
        encoding="utf-8",
    )
    global_skill_dir = home_dir / ".agentpm" / "skills" / "global-skill"
    global_skill_dir.mkdir(parents=True)
    (global_skill_dir / "SKILL.md").write_text(
        "---\nname: global-skill\ndescription: Global skill.\n---\n",
        encoding="utf-8",
    )

    project_cursor_cfg = project_dir / ".cursor" / "mcp.json"
    project_cursor_cfg.parent.mkdir(parents=True)
    server_script = write_mock_mcp_stdio_server(tmp_path / "project_server.py")
    project_cursor_cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "proj-srv": {
                        "command": sys.executable,
                        "args": [str(server_script)],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    project_skill_dir = project_dir / ".agentpm" / "skills" / "proj-skill"
    project_skill_dir.mkdir(parents=True)
    (project_skill_dir / "SKILL.md").write_text(
        "---\nname: proj-skill\ndescription: Project skill.\n---\n",
        encoding="utf-8",
    )
    project_lock = BundleLock(
        active_bundle="proj-bundle",
        bundles={
            "proj-bundle": BundleLockEntry(
                name="proj-bundle",
                source="local",
                active=True,
                scope="project",
                prerequisites=[BundlePrerequisite(command="missing-proj-tool-xyz", required=True)],
            )
        },
    )
    (project_dir / ".agentpm" / "bundle-lock.json").write_text(
        project_lock.model_dump_json(),
        encoding="utf-8",
    )

    project_report = run_doctor(
        target_clients=["cursor"],
        scope="project",
        project_dir=project_dir,
    )
    project_targets = {check.target: check for check in project_report.checks}
    assert project_targets["cursor / proj-srv"].status == "pass"
    assert project_targets["skills / proj-skill"].status == "pass"
    assert project_targets["proj-bundle / missing-proj-tool-xyz"].status == "fail"
    assert "cursor / global-broken" not in project_targets
    assert "skills / global-skill" not in project_targets

    all_report = run_doctor(
        target_clients=["cursor"],
        scope="all",
        project_dir=project_dir,
    )
    all_targets = {check.target: check for check in all_report.checks}
    assert "cursor / proj-srv" in all_targets
    assert "cursor / global-broken" in all_targets
    assert "skills / proj-skill" in all_targets
    assert "skills / global-skill" in all_targets
    assert "proj-bundle / missing-proj-tool-xyz" in all_targets

    claude_cfg = ClaudeAdapter(home_dir=home_dir).config_path
    assert claude_cfg is not None
    claude_cfg.parent.mkdir(parents=True, exist_ok=True)
    claude_cfg.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    claude_all_report = run_doctor(
        target_clients=["claude"],
        scope="all",
        project_dir=project_dir,
    )
    assert "skills / proj-skill" in {check.target for check in claude_all_report.checks}


def test_doctor_reports_failure_for_malformed_bundle_lock(tmp_path: Path) -> None:
    base_dir = tmp_path / "agentpm-home"
    base_dir.mkdir(parents=True)
    lock_path = base_dir / "bundle-lock.json"
    lock_path.write_text("{not-valid-json", encoding="utf-8")

    report = run_doctor(adapters=[], base_dir=base_dir, scope="global")

    assert report.has_failures
    lock_checks = [check for check in report.checks if check.category == "Bundle Lock"]
    assert len(lock_checks) == 1
    assert lock_checks[0].target == str(lock_path)
    assert lock_checks[0].status == "fail"
    assert "Invalid bundle lock:" in lock_checks[0].detail
