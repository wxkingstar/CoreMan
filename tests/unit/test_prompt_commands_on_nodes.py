"""提示词里教 AI 敲的 coreman-* 命令，节点上要真有、参数也要真认。

提示词在平台，命令在节点，各写一份。对不上时 AI 只会看到「找不到命令」：多仓库目录里建不了自己的
worktree 就会直接改主检出，和别的会话互相踩；看不了开发环境的日志，就查不到启动失败的原因。
"""

import os
import re
import shlex
import subprocess
import sys
from itertools import product
from pathlib import Path

import pytest

from coreman.core.prompting.system_prompt import build_system_prompt
from coreman.core.runtime_nodes.dev_preview import rule_text
from runtime_daemon import daemon as module
from runtime_daemon import devpreview, files, scratch, seats, worktree
from runtime_daemon.agent import CLI_COMMANDS
from tests.unit.runtime_daemon_support import make_daemon
from tests.unit.test_system_prompt import SEG

MAIN = {
    "coreman-worktree": worktree.main,
    "coreman-dev": devpreview.main,
    "coreman-files": files.main,
}
# 提示词里的占位换成 AI 会填的东西。
FILLED = {
    "<repository directory>": "repos/api",
    "<service>": "web",
    "[service]": "web",
    "<path>": "outputs/report.csv",
    "<name>": "report.csv",
}
SESSION = "3f1c-session"


def commands_taught() -> dict[str, list[str]]:
    """各种员工的系统提示词里出现过的命令：原文 → 填好占位的参数表。"""
    prompts = [
        build_system_prompt(
            segments=SEG,
            backend=backend,
            verbosity_level=3,
            bot_prompt="",
            tag="a1b2c3d4",
            dev_mode=dev_mode,
            dev_preview=rule_text(guide),
            memory_dir="/srv/demo-bot/.coreman-memory",
            background_tasks=True,
            file_storage=file_storage,
        )
        for backend, dev_mode, guide, file_storage in product(
            ("claude", "codex"), (True, False), (True, False), (True, False)
        )
    ]
    taught = {}
    for span in re.findall(r"`(coreman-[^`]+)`", "\n".join(prompts)):
        text = filled = " ".join(span.split())  # 命令可能正好在换行处断开
        for placeholder, value in FILLED.items():
            filled = filled.replace(placeholder, value)
        taught[text] = shlex.split(filled)
    return taught


def git(directory: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=directory, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """一个多仓库的开发模式工作目录，所在节点开着开发环境预览；当前目录就在里面。"""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / "projects" / "demo-bot"
    api = root / "repos" / "api"
    api.mkdir(parents=True)
    git(api, "init", "-q", "-b", "main")
    identity = ("-c", "user.name=Test", "-c", "user.email=test@example.com")
    git(api, *identity, "commit", "-q", "--allow-empty", "-m", "init")
    monkeypatch.setenv(worktree.SESSION_ENV, SESSION)
    # 不当作哪位员工的一轮：存取文件的命令认完参数就停下，不去连平台。
    monkeypatch.delenv(scratch.WORKSPACE_ENV, raising=False)
    monkeypatch.chdir(root)
    return root


@pytest.fixture
def node(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """把命令装进 cli-bin 的守护进程；发布目录里的 Python 就是跑测试的这个。"""
    for key in ("PATH", *seats.ENV_KEY.values(), seats.CLAUDE_TOKEN_ENV):
        monkeypatch.setenv(key, os.environ.get(key, ""))  # prepare 会改它们，用例结束时还原
    release = tmp_path / "release"
    (release / ".venv/bin").mkdir(parents=True)
    python = release / ".venv/bin/python"
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    python.chmod(0o755)
    (release / "runtime_daemon").symlink_to(Path(worktree.__file__).parent)
    for name in ("token", "env"):
        (tmp_path / name).write_text("")
    daemon = make_daemon(
        tmp_path,
        release=str(release),
        dev_preview={
            "domain": "dev.example.com",
            "tunnel_server": "tunnel.example.com",
            "token_file": str(tmp_path / "token"),
            "env_file": str(tmp_path / "env"),
        },
    )
    # 用例目录可能比 socket 路径的长度上限还深；这里不起驱动，放哪儿都行。
    monkeypatch.setattr(module, "choose_socket_dir", lambda *_: tmp_path / "run")
    try:
        daemon.prepare()
        yield daemon
    finally:
        daemon.log_rotator.stop()
        if daemon.lock_file:
            daemon.lock_file.close()


def test_every_command_in_the_prompts_is_accepted(node, workspace, monkeypatch, capsys):
    taught = commands_taught()
    installed = {path.name for path in (node.data_dir / "cli-bin").glob("coreman-*")}
    # 三个命令提示词里都教了，节点上都装了，ping 也按同一份名单报。
    assert {argv[0] for argv in taught.values()} == installed == set(CLI_COMMANDS)

    refused = []
    for text, (name, *args) in taught.items():
        if name != "coreman-worktree":
            args = ["--config", str(node.config_path), *args]
        if text == name:
            continue  # 只是提到这个命令
        # 开发环境的命令在会话的 worktree 里敲。
        monkeypatch.chdir(workspace / "repos/api" if name == "coreman-dev" else workspace)
        try:
            MAIN[name](args)
        except SystemExit:  # 参数解析不认：子命令没有，或参数对不上
            refused.append(f"{text}: {capsys.readouterr().err}")
    assert refused == []


@pytest.mark.parametrize(
    "command,answer",
    [("coreman-dev", devpreview.SETUP_GUIDE), ("coreman-files", files.GUIDE)],
    ids=["dev", "files"],
)
def test_the_guide_the_prompt_points_to_opens_in_the_shell(node, workspace, command, answer):
    """装进 cli-bin 的脚本要真能跑、跑的是它自己：提示词只写了命令名，用法全在这份说明里。"""
    [example] = [text for text in commands_taught() if text == f"{command} guide"]
    done = subprocess.run(["/bin/sh", "-c", example], capture_output=True, text=True, timeout=60)
    assert (done.returncode, done.stdout) == (0, answer), done.stderr


def test_the_worktree_command_answers_the_way_the_prompt_says(node, workspace):
    """照提示词在员工的 shell 里敲：拿到的路径、分支就是提示词说的那个。"""
    [example] = [text for text in commands_taught() if text.startswith("coreman-worktree repos/")]
    done = subprocess.run(["/bin/sh", "-c", example], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    tree = workspace / "repos/api/.coreman-worktrees" / SESSION
    assert done.stdout.strip() == str(tree)
    assert git(tree, "branch", "--show-current") == f"coreman/session-{SESSION}"
