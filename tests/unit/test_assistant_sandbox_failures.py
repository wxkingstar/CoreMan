"""助理沙箱自检遇到坏情况怎么判、挂载后沙箱里看得到什么，以及只读目录删不删得掉。"""

from __future__ import annotations

import asyncio
import functools
import json
import subprocess
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path

import pytest

from runtime_daemon import assistant_skill_run, assistant_turns, sandbox
from runtime_daemon.daemon import Daemon
from tests.unit.test_assistant_sandbox import ALL_GOOD, inputs, layout

HANG = subprocess.TimeoutExpired("bwrap", 60)
BOTH = {"claude", "codex"}


class Node:
    """节点上的 bubblewrap 与两种 CLI。`answers` 默认全部正常，用例改其中一条。"""

    def __init__(self, clis: Path) -> None:
        self.clis = clis
        self.answers: dict[tuple[str, ...], object] = {
            ("start",): (0, ""),
            ("probe",): (0, json.dumps(ALL_GOOD) + "\n"),
        }
        for name in BOTH:
            self.answers[(name, "--version")] = (0, "1.0.0\n")
            self.answers[(name, "isolated")] = (0, "isolated\n")
        flags = "--strict-mcp-config --setting-sources"
        self.answers[("claude", "--help")] = (0, flags)
        flags = "--ignore-user-config --ignore-rules"
        self.answers[("codex", "exec", "--help")] = (0, flags)
        self.answers[("codex", "exec", "resume", "--help")] = (0, flags)
        self.answers[("codex", "app-server", "--help")] = (0, "")

    def __call__(self, argv, **kwargs):
        command = argv[argv.index("--") + 1 :]
        if command == ["true"]:
            key = ("start",)
        elif "managed-probe" in command[-1]:
            key = ("codex" if "CODEX_HOME" in kwargs["env"] else "claude", "isolated")
        elif sandbox._PROBE in command:
            key = ("probe",)
        else:
            key = tuple(command)
        if key[0] in BOTH:
            assert str(self.clis) in argv, "沙箱里看不到 CLI"
        if key[-1] == "isolated":
            # 不按受管方式挂载，检查脚本在真沙箱里必然不过。
            assert "/files" in argv
        answer = self.answers[key]
        if isinstance(answer, Exception):
            raise answer
        code, out = answer
        return subprocess.CompletedProcess(argv, code, out, "")


@pytest.fixture
def node(tmp_path, monkeypatch) -> Node:
    """两种 CLI 都装在 PATH 里的节点。"""
    clis = tmp_path / "cli"
    clis.mkdir()
    for name in BOTH:
        (clis / name).write_bytes(b"\x7fELF")
        (clis / name).chmod(0o755)
    monkeypatch.setenv("PATH", str(clis))
    return Node(clis)


def check(node: Node, tmp_path: Path) -> sandbox.SelfTestResult:
    base = inputs(tmp_path)
    clis = {name: [tmp_path / "cli"] for name in BOTH}
    result = sandbox.self_test(
        sandbox.SelfTestInputs(**{**base.__dict__, "clis": clis}),
        system_name="Linux",
        bwrap="/usr/bin/bwrap",
        runner=node,
    )
    # 不管结果如何，本轮目录都不留在节点上。
    for left in (base.turns_dir, base.socket_dir):
        assert not left.exists() or not any(left.iterdir())
    return result


def test_both_clis_are_declared_when_everything_works(node, tmp_path):
    result = check(node, tmp_path)
    assert result.providers == {"claude": True, "codex": True}
    assert result.extensions == BOTH and result.code == ""


@pytest.mark.parametrize("name", sorted(BOTH))
def test_a_cli_that_cannot_start_in_the_sandbox_is_not_declared(node, tmp_path, name):
    node.answers[(name, "--version")] = (127, "")
    result = check(node, tmp_path)
    assert result.providers == {other: other != name for other in BOTH}
    assert result.extensions == BOTH - {name}


@pytest.mark.parametrize(
    ("command", "answer"),
    [
        (("claude", "--help"), (0, "--setting-sources")),
        (("claude", "--help"), (0, "--strict-mcp-config")),
        (("claude", "--help"), (1, "--strict-mcp-config --setting-sources")),
        (("claude", "isolated"), (0, "leaked\n")),
        (("claude", "isolated"), (1, "isolated\n")),
        (("claude", "isolated"), HANG),
        (("codex", "app-server", "--help"), (2, "")),
        (("codex", "exec", "--help"), (0, "--ignore-rules")),
        (("codex", "exec", "--help"), (0, "--ignore-user-config")),
        (("codex", "exec", "resume", "--help"), (0, "--ignore-rules")),
        (("codex", "isolated"), OSError("bwrap gone")),
    ],
    ids=[
        "claude-without-strict-mcp",
        "claude-without-setting-sources",
        "claude-help-fails",
        "claude-isolation-leaks",
        "claude-isolation-fails",
        "claude-isolation-hangs",
        "codex-without-app-server",
        "codex-reads-user-config",
        "codex-reads-rules",
        "codex-resume-reads-user-config",
        "codex-isolation-breaks",
    ],
)
def test_a_cli_without_isolation_gets_no_managed_turns(node, tmp_path, command, answer):
    """CLI 太旧，少了「只用指定配置」之类的参数：受管的轮次会带上节点用户自己的配置与 MCP。"""
    node.answers[command] = answer
    result = check(node, tmp_path)
    assert result.extensions == BOTH - {command[0]}
    # 另一种 AI 不受影响，沙箱本身也没坏。
    assert result.providers == {"claude": True, "codex": True} and result.code == ""


@pytest.mark.parametrize(
    ("step", "answer", "code"),
    [
        ("start", HANG, "sandbox_start_failed"),
        ("start", OSError("exec format error"), "sandbox_start_failed"),
        ("probe", HANG, "sandbox_start_failed"),
        ("probe", (0, ""), "probe_failed"),
        ("probe", (1, "Traceback (most recent call last):\n"), "probe_failed"),
    ],
    ids=["start-hangs", "start-breaks", "probe-hangs", "probe-is-silent", "probe-is-garbled"],
)
def test_an_unprovable_sandbox_is_unavailable(node, tmp_path, step, answer, code):
    node.answers[(step,)] = answer
    result = check(node, tmp_path)
    assert result.code == code
    assert result.providers == {"claude": False, "codex": False} and not result.extensions


async def test_node_withdraws_the_capability_once_the_sandbox_starts_hanging(
    node, tmp_path, monkeypatch
):
    """复检超时不能让能力停在上一次的「可用」：平台会继续派轮次过来，每轮都失败。"""
    for name in ("home", "projects"):
        (tmp_path / name).mkdir(mode=0o700)
    tmp_path.chmod(0o700)
    config = {
        "workspace_root": str(tmp_path / "projects"),
        "home": str(tmp_path / "home"),
        "api_url": "http://localhost",
        "node_id": "n1",
        "assistant_only": True,
    }
    (tmp_path / "config.json").write_text(json.dumps(config))
    daemon = Daemon(tmp_path / "config.json")
    daemon.socket_dir = Path(tempfile.mkdtemp(dir="/tmp"))
    on_linux = functools.partial(
        sandbox.self_test, system_name="Linux", bwrap="/usr/bin/bwrap", runner=node
    )
    monkeypatch.setattr(sandbox, "self_test", on_linux)

    async def no_skill_run():
        return False

    monkeypatch.setattr(assistant_skill_run, "probe", no_skill_run)
    monkeypatch.setattr(assistant_turns, "SELF_TEST_SECONDS", 0.0)
    monkeypatch.setattr(assistant_turns, "SWEEP_SECONDS", 0.01)

    async def until(ready: bool) -> None:
        deadline = time.monotonic() + 5
        while daemon.assistant.capability("claude") is not ready:
            assert time.monotonic() < deadline, daemon.assistant.code
            await asyncio.sleep(0.01)

    daemon.assistant.start()
    try:
        await until(True)
        node.answers[("start",)] = HANG
        await until(False)
        assert not daemon.assistant.capability("codex")
        assert daemon.assistant.code == "sandbox_start_failed"
    finally:
        await daemon.assistant.stop()


# ---- 挂载后沙箱里看得到什么 --------------------------------------------------------


class Inside:
    """照 bubblewrap 的规则推算沙箱里的文件系统：按参数顺序挂载，后挂的盖住先挂的。"""

    def __init__(self, argv: Sequence[str]) -> None:
        self.mounts: list[tuple[str, str, str]] = []
        options = list(argv[1 : argv.index("--")])
        for index, option in enumerate(options):
            if option in ("--bind", "--ro-bind"):
                self.mounts.append((option, options[index + 1], options[index + 2]))
            elif option in ("--proc", "--dev", "--tmpfs"):
                self.mounts.append((option, "", options[index + 1]))

    def at(self, path: str | Path) -> tuple[str, str]:
        """沙箱里的 `path` 由哪种挂载提供、对应主机上的哪个路径；看不到时两项都是空串。"""
        for option, source, target in reversed(self.mounts):
            if str(path) == target or str(path).startswith(target + "/"):
                return option, source + str(path)[len(target) :] if source else ""
        return "", ""


@pytest.fixture
def turn(tmp_path, node):
    """一轮助理对话在主机上的目录；旁边还有别的员工和另一轮的目录。"""
    built = layout(tmp_path)
    work = tmp_path / "projects" / "bot-1"
    work.mkdir(parents=True)
    (built.root / "skills").mkdir()
    credential = built.secrets / "credential"
    credential.write_text("{}")
    assert sandbox.link_cli(built, "claude")
    yield functools.partial(
        sandbox.Launch,
        bwrap="/usr/bin/bwrap",
        layout=built,
        workdir=work,
        provider="claude",
        env={},
        ro_paths=[tmp_path / "release", *sandbox.cli_mounts("claude")],
        credential=credential,
        system=["--ro-bind", "/usr", "/usr"],
        workspace_root=tmp_path / "projects",
    )
    built.remove()


@pytest.mark.parametrize("managed", [False, True])
def test_a_turn_sees_only_its_own_files(turn, tmp_path, managed):
    launch = turn(managed=managed)
    built = launch.layout
    inside = Inside(sandbox.bwrap_argv(launch, ["driver"]))
    # CLI 和脚本离不开的几样：少了 /dev/null 或 /proc，自检到节点上才会发现起不来。
    assert inside.at("/dev/null")[0] == "--dev"
    assert inside.at("/proc/self/fd")[0] == "--proc"
    assert inside.at("/tmp/x") == ("--tmpfs", "")
    # 员工的文件可写；受管时放在 /files，工作目录是空的，里面的项目配置不会被自动加载。
    files = "/files" if managed else "/work"
    assert inside.at(f"{files}/notes.md") == ("--bind", f"{launch.workdir}/notes.md")
    if managed:
        assert inside.at("/work/.mcp.json") == ("--tmpfs", "")
        skill = ("--ro-bind", f"{built.root}/skills/report/SKILL.md")
        assert inside.at("/turn/config/skills/report/SKILL.md") == skill
    # 本轮自己的目录：配置可写，登录凭证只读，两个 socket 与守护进程这一侧是同一个。
    assert inside.at("/turn/config/history.jsonl")[0] == "--bind"
    credential = ("--ro-bind", str(launch.credential))
    assert inside.at("/turn/config/.credentials.json") == credential
    assert inside.at("/turn/run/d.sock") == ("--bind", str(built.driver_socket))
    assert inside.at("/turn/run/e.sock") == ("--bind", str(built.egress_socket))
    # PATH 第一项里的 claude 是软链，指到的真实程序也要看得见，而且改不了。
    real = str(Path(inside.at("/turn/bin/claude")[1]).resolve())
    assert inside.at(real) == ("--ro-bind", real)
    assert inside.at(tmp_path / "release" / "runtime_daemon")[0] == "--ro-bind"
    # 别的员工、别的轮次、凭证副本所在目录、本安装的配置，在主机路径上都看不到。
    for hidden in (
        tmp_path / "projects" / "bot-2",
        launch.workdir,
        built.root.parent / "another-turn",
        built.secrets,
        tmp_path / "config.json",
    ):
        # 临时目录在 /tmp 下的机器上，这些路径落在沙箱自己的空 /tmp 里，同样看不到。
        assert inside.at(hidden) in {("", ""), ("--tmpfs", "")}
    assert inside.at("/turn/secrets/credential") == ("", "")


# ---- 收尾 ------------------------------------------------------------------------


def test_read_only_directories_left_by_tools_are_removed_in_one_go(tmp_path):
    """有的工具把下载的缓存设成只读目录：删不掉就每轮漏一点磁盘。"""
    top = tmp_path / "turn"
    cache = top / "home" / "mod" / "cache"
    cache.mkdir(parents=True)
    folders = [cache, cache.parent, cache.parent.parent]
    for folder in folders:
        for name in ("a", "b"):
            (folder / name).write_text("x")
            (folder / name).chmod(0o444)
    for folder in folders:
        folder.chmod(0o555)
    sandbox.remove_tree(top)
    assert not top.exists()
