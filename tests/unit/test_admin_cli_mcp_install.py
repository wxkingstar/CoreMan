"""coreman mcp install：找出本机装了的工具，依次调各自的 mcp add。"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from coreman.admin_cli import mcp_install, remote
from coreman.cli import main

URL = "https://coreman.example.com/api/systems/mcp?token_env=SSO_TOKEN"


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict:
    """installed：本机有哪些命令；fail：哪条命令（前三个词）返回非 0；calls：执行过的命令。"""
    state: dict = {
        "installed": {"claude", "codex", "opencode", "agy"},
        "fail": set(),
        "calls": [],
        "stdout": "",
    }
    monkeypatch.setenv(remote.CONFIG_ENV, str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv(remote.SERVER_ENV, raising=False)

    def which(name: str) -> str | None:
        return f"/bin/{name}" if name in state["installed"] else None

    def run(command: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        cmd = [Path(command[0]).name, *command[1:]]
        state["calls"].append(cmd)
        code = 1 if tuple(cmd[:3]) in state["fail"] else 0
        return subprocess.CompletedProcess(cmd, code, state["stdout"], "boom" if code else "")

    monkeypatch.setattr(mcp_install.shutil, "which", which)
    monkeypatch.setattr(mcp_install.subprocess, "run", run)
    return state


def test_installs_into_every_tool_found(env: dict, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["mcp", "install", "--server", "https://coreman.example.com/"]) == 0
    assert env["calls"] == [
        ["claude", "mcp", "get", "coreman-systems"],
        ["claude", "mcp", "remove", "-s", "user", "coreman-systems"],
        ["claude", "mcp", "add", "--transport", "http", "-s", "user", "coreman-systems", URL],
        ["codex", "mcp", "add", "coreman_systems", "--url", URL],
        ["opencode", "mcp", "add", "--global", "--url", URL, "coreman-systems"],
        ["agy", "mcp", "add", "--type", "http", "coreman-systems", URL],
    ]
    out = capsys.readouterr().out
    assert "codex mcp login coreman_systems" in out
    assert "opencode mcp auth coreman-systems" in out


def test_skips_missing_tools_and_ignores_missing_old_claude_entry(env: dict) -> None:
    env["installed"] = {"claude"}
    env["fail"] = {("claude", "mcp", "remove")}
    assert main(["mcp", "install", "--server", "https://coreman.example.com"]) == 0
    assert [c[:3] for c in env["calls"]] == [
        ["claude", "mcp", "get"],
        ["claude", "mcp", "remove"],
        ["claude", "mcp", "add"],
    ]


def test_failure_is_reported_and_others_still_install(
    env: dict, capsys: pytest.CaptureFixture[str]
) -> None:
    env["fail"] = {("codex", "mcp", "add")}
    assert main(["mcp", "install", "--server", "https://coreman.example.com"]) == 1
    assert ["agy", "mcp", "add", "--type", "http", "coreman-systems", URL] in env["calls"]
    assert "Codex：安装失败：boom" in capsys.readouterr().err


def test_named_client_must_exist(env: dict) -> None:
    env["installed"] = {"claude"}
    args = ["mcp", "install", "--server", "https://coreman.example.com", "--client", "codex"]
    assert main(args) == 1
    assert env["calls"] == []


def test_dry_run_and_token_env(env: dict, capsys: pytest.CaptureFixture[str]) -> None:
    args = ["mcp", "install", "--server", "https://coreman.example.com"]
    assert main([*args, "--client", "codex", "--token-env", "MY_PAT", "--dry-run"]) == 0
    assert env["calls"] == []
    assert "token_env=MY_PAT" in capsys.readouterr().out
    assert main([*args, "--token-env", "1bad"]) == 2


def test_server_from_login(env: dict) -> None:
    env["installed"] = {"codex"}
    remote.save(remote.Credentials("https://coreman.example.com", "c", "a", "r", 0))
    assert main(["mcp", "install"]) == 0
    assert env["calls"] == [["codex", "mcp", "add", "coreman_systems", "--url", URL]]


def test_needs_a_server(env: dict) -> None:
    assert main(["mcp", "install"]) == 2
    assert main(["mcp", "install", "--server", "http://coreman.example.com"]) == 2


CLAUDE_GET = """coreman-systems:
  Scope: {scope}
  Status: ✔ Connected
  Type: http
  URL: {url}

To remove this server, run: claude mcp remove coreman-systems -s user
"""


def test_same_claude_address_is_left_alone_to_keep_its_login(env: dict) -> None:
    env["installed"] = {"claude"}
    env["stdout"] = CLAUDE_GET.format(scope="User config (available in all your projects)", url=URL)
    assert main(["mcp", "install", "--server", "https://coreman.example.com"]) == 0
    assert env["calls"] == [["claude", "mcp", "get", "coreman-systems"]]


@pytest.mark.parametrize(
    ("scope", "url"),
    [
        ("User config (available in all your projects)", URL.replace("SSO_TOKEN", "OLD")),
        ("Local config (private to you in this project)", URL),
    ],
)
def test_other_claude_entry_is_replaced(env: dict, scope: str, url: str) -> None:
    env["installed"] = {"claude"}
    env["stdout"] = CLAUDE_GET.format(scope=scope, url=url)
    assert main(["mcp", "install", "--server", "https://coreman.example.com"]) == 0
    assert [c[:3] for c in env["calls"]][1:] == [
        ["claude", "mcp", "remove"],
        ["claude", "mcp", "add"],
    ]


def _gemini(tmp_path: Path) -> Path:
    return tmp_path / "home" / ".gemini"


def test_antigravity_desktop_config_is_written(env: dict, tmp_path: Path) -> None:
    env["installed"] = set()
    ide = _gemini(tmp_path) / "antigravity-ide"
    ide.mkdir(parents=True)
    (ide / "mcp_config.json").write_text("")  # 桌面版建的空文件
    old = _gemini(tmp_path) / "antigravity"
    old.mkdir()
    (old / "mcp_config.json").write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}))
    args = ["mcp", "install", "--server", "https://coreman.example.com"]
    assert main(args) == 0
    for d in (ide, old):
        servers = json.loads((d / "mcp_config.json").read_text())["mcpServers"]
        assert servers["coreman-systems"] == {"serverUrl": URL}
    assert "other" in json.loads((old / "mcp_config.json").read_text())["mcpServers"]
    before = (ide / "mcp_config.json").stat().st_mtime_ns
    assert main(args) == 0
    assert (ide / "mcp_config.json").stat().st_mtime_ns == before


def test_antigravity_desktop_link_to_agy_config_is_left_to_agy(env: dict, tmp_path: Path) -> None:
    env["installed"] = set()
    shared = _gemini(tmp_path) / "config"
    shared.mkdir(parents=True)
    (shared / "mcp_config.json").write_text("{}")
    (_gemini(tmp_path) / "antigravity").mkdir()
    os.symlink(shared / "mcp_config.json", _gemini(tmp_path) / "antigravity" / "mcp_config.json")
    assert main(["mcp", "install", "--server", "https://coreman.example.com"]) == 1
    assert (shared / "mcp_config.json").read_text() == "{}"


def test_antigravity_desktop_bad_json_is_not_overwritten(
    env: dict, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env["installed"] = set()
    ide = _gemini(tmp_path) / "antigravity-ide"
    ide.mkdir(parents=True)
    (ide / "mcp_config.json").write_text("{oops")
    args = ["mcp", "install", "--server", "https://coreman.example.com"]
    assert main([*args, "--client", "antigravity-desktop"]) == 1
    assert (ide / "mcp_config.json").read_text() == "{oops"
    assert "写不了" in capsys.readouterr().err
