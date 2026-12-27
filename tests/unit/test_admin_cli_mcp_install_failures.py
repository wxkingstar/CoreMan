"""coreman mcp install：某个工具卡住或起不来时其余照装；桌面版只预览时不写文件。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coreman.admin_cli import mcp_install, remote
from coreman.cli import main

URL = "https://coreman.example.com/api/systems/mcp"
ARGS = ["mcp", "install", "--server", "https://coreman.example.com"]


@pytest.fixture
def tools(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict:
    """本机装了哪些命令（installed）、哪个命令一执行就抛什么（raises），和执行过的命令（calls）。"""
    state: dict = {"installed": {"claude", "codex", "opencode", "agy"}, "raises": {}, "calls": []}
    monkeypatch.setenv(remote.CONFIG_ENV, str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv(remote.SERVER_ENV, raising=False)

    def run(command: list[str], *, timeout: float, **_kw: object) -> subprocess.CompletedProcess:
        cmd = [Path(command[0]).name, *command[1:]]
        state["calls"].append(cmd)
        # 每条命令都带时限，卡住的才停得下来。
        assert 0 < timeout <= 120
        if error := state["raises"].get(tuple(cmd[:3])):
            raise error
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(
        mcp_install.shutil, "which", lambda n: f"/bin/{n}" if n in state["installed"] else None
    )
    monkeypatch.setattr(mcp_install.subprocess, "run", run)
    return state


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (subprocess.TimeoutExpired(["codex"], 60), "timed out"),
        (PermissionError(13, "Permission denied"), "Permission denied"),
    ],
)
def test_a_tool_that_hangs_or_cannot_start_does_not_stop_the_rest(
    tools: dict, capsys: pytest.CaptureFixture[str], error: Exception, reason: str
) -> None:
    tools["raises"] = {("codex", "mcp", "add"): error}
    assert main(ARGS) == 1
    shown = capsys.readouterr()
    assert "Codex：安装失败" in shown.err and reason in shown.err
    # 排在它后面的两个照装，登录步骤里只列装上了的。
    assert ["opencode", "mcp", "add", "--global", "--url", URL, "coreman-systems"] in tools["calls"]
    assert ["agy", "mcp", "add", "--type", "http", "coreman-systems", URL] in tools["calls"]
    assert "✓ OpenCode" in shown.out and "✓ Antigravity" in shown.out
    assert "codex mcp login" not in shown.out


def test_claude_is_installed_even_when_checking_the_old_entry_hangs(tools: dict) -> None:
    tools["installed"] = {"claude"}
    tools["raises"] = {("claude", "mcp", "get"): subprocess.TimeoutExpired(["claude"], 60)}
    assert main(ARGS) == 0
    assert ["claude", "mcp", "add"] in [c[:3] for c in tools["calls"]]


def _desktop(tmp_path: Path) -> Path:
    folder = tmp_path / "home" / ".gemini" / "antigravity-ide"
    folder.mkdir(parents=True)
    return folder / "mcp_config.json"


def test_dry_run_only_prints_the_desktop_config_path(
    tools: dict, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _desktop(tmp_path)
    command = [*ARGS, "--client", "antigravity-desktop"]
    assert main([*command, "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert f"写入 {config.resolve()}" in out and "已加上" not in out
    assert not config.exists()
    # 已有别的配置的文件也一个字节都不动。
    before = json.dumps({"mcpServers": {"other": {"command": "x"}}})
    config.write_text(before, encoding="utf-8")
    assert main([*command, "--dry-run"]) == 0
    assert config.read_text(encoding="utf-8") == before
    assert [p.name for p in config.parent.iterdir()] == [config.name]


def test_naming_the_desktop_app_without_having_it_is_an_error(
    tools: dict, capsys: pytest.CaptureFixture[str]
) -> None:
    # 一起点名的另一个装上了，也不能当成全都装好了。
    assert main([*ARGS, "--client", "codex", "--client", "antigravity-desktop"]) == 1
    shown = capsys.readouterr()
    assert "Antigravity 桌面版：没找到它的配置目录" in shown.err and "✓ Codex" in shown.out
    # 没点名时只是跳过，不影响别的工具，也不算失败。
    assert main(ARGS) == 0
    assert "Antigravity 桌面版：没装" in capsys.readouterr().out
