import json
import sys
from pathlib import Path

import httpx

from agentpm.adapters import CursorAdapter
from agentpm.services.doctor import run_doctor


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
