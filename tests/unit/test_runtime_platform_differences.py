"""节点代码里 macOS 和 Linux 走不同分支的地方：两边都在任意一台机器上测到，不靠在哪跑。"""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from runtime_daemon import install_service, nodecache, parking, pkill_guard
from tests.unit.test_runtime_nodecache import NOW, entry, record
from tests.unit.test_runtime_parking import tree  # noqa: F401  fixture


def _tool(folder: Path, name: str, body: str) -> Path:
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return path


# ---- 防误伤的 pkill ----

# 冒充守护进程：自己隔一层 shell 去执行写错的 pkill，和员工的命令一样是它的后代。
DAEMON = """
import subprocess, sys
print("up", flush=True)
script = sys.stdin.readline().strip()
command = ["/bin/sh", "-c", '/bin/sh "$0" "$@"; exit $?', script, "-f", sys.argv[1]]
done = subprocess.run(command, capture_output=True, text=True)
print(done.returncode, done.stderr, flush=True)
"""


@pytest.mark.skipif(not shutil.which("pgrep"), reason="needs pgrep")
def test_pkill_run_below_the_daemon_still_sees_it(tmp_path):
    """macOS 的 pgrep 默认不列自己的祖先进程，守护进程正是每条命令的祖先。"""
    tag = f"below{os.getpid()}x"
    tools, calls = tmp_path / "tools", tmp_path / "calls"
    _tool(tools, "pkill", f'printf "%s\\n" "$@" > "{calls}"')
    (tools / "pgrep").symlink_to(shutil.which("pgrep"))
    daemon = subprocess.Popen(
        [sys.executable, "-c", DAEMON, f"/srv/{tag}/daemon"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        daemon.stdout.readline()
        script = tmp_path / "pkill"
        script.write_text(pkill_guard.command_script(daemon.pid, str(tools)))
        out, _ = daemon.communicate(f"{script}\n", timeout=30)
    finally:
        daemon.kill()
        daemon.wait()
    assert out.startswith("2 ") and "已拦截" in out
    assert not calls.exists()


@pytest.mark.parametrize("signal", [[], ["-9"], ["-KILL"], ["--signal=TERM"], ["--signal", "TERM"]])
@pytest.mark.parametrize(
    ("listed", "refused"),
    [("4321 python daemon", True), ("4321", True), ("43210 other", False), ("", False)],
)
def test_every_argument_of_pkill_is_checked_in_order(tmp_path, signal, listed, refused):
    """选项写在匹配词后面时，macOS 把它们都当匹配词：要原样、按顺序全部拿去查。"""
    tools, asked, calls = tmp_path / "tools", tmp_path / "asked", tmp_path / "calls"
    _tool(tools, "pkill", f'printf "%s\\n" "$@" > "{calls}"')
    # 同 macOS：没有 -a 就不列祖先进程。
    _tool(
        tools,
        "pgrep",
        f'printf "%s\\n" "$@" > "{asked}"\n'
        f'for word in "$@"; do [ "$word" = -a ] && echo "{listed}"; done\nexit 0',
    )
    script = tmp_path / "pkill"
    script.write_text(pkill_guard.command_script(4321, str(tools)))
    args = ["-f", "next dev", "-u", "someone"]
    done = subprocess.run(
        ["/bin/sh", str(script), *signal, *args], capture_output=True, text=True, timeout=30
    )
    assert [word for word in asked.read_text().splitlines() if word != "-a"] == args
    if refused:
        assert done.returncode == 2 and "已拦截" in done.stderr and not calls.exists()
    else:
        assert done.returncode == 0 and calls.read_text().splitlines() == [*signal, *args]


def test_options_that_look_like_a_signal_are_still_checked(tmp_path):
    """`-P 父进程号`、`-U 用户` 是单个大写字母的选项，不是信号：去掉就查成了别的范围。"""
    tools, asked = tmp_path / "tools", tmp_path / "asked"
    _tool(tools, "pkill", "exit 0")
    _tool(tools, "pgrep", f'printf "%s\\n" "$@" > "{asked}"')
    script = tmp_path / "pkill"
    script.write_text(pkill_guard.command_script(4321, str(tools)))
    for args in (["-P", "4321"], ["-U", "someone", "-f", "next dev"]):
        subprocess.run(["/bin/sh", str(script), *args], check=True, timeout=30)
        assert [word for word in asked.read_text().splitlines() if word != "-a"] == args


# ---- 闲置 worktree 里有没有进程 ----


@pytest.fixture
def without_proc(tmp_path, monkeypatch):
    """像 macOS 那样没有 /proc，`lsof` 换成输出固定内容的；返回设置它的函数。"""
    monkeypatch.setattr(
        parking, "Path", lambda *at: tmp_path / "no-proc" if at == ("/proc",) else Path(*at)
    )
    tools = tmp_path / "lsof-tools"

    def use(listing: str | None) -> None:
        if listing is None:
            tools.mkdir()
            monkeypatch.setenv("PATH", str(tools))
            return
        (tmp_path / "listing").write_text(listing)
        # 不限定只看当前目录时，打开的文件也会列出来；有进程看不了时退出码是 1，列出来的照样算数。
        _tool(
            tools,
            "lsof",
            f'case " $* " in *" -d cwd "*) /bin/cat "{tmp_path}/listing" ;; '
            f"*) echo n/etc/hosts ;; esac\nexit 1",
        )
        monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")

    return use


def test_working_directories_come_from_lsof_without_proc(tree, without_proc):  # noqa: F811
    without_proc(f"p11\nfcwd\nn/\np12\nfcwd\nn{os.path.realpath(tree)}/sub dir\n")
    found = parking.working_directories()
    assert found == {"/", f"{os.path.realpath(tree)}/sub dir"}
    assert parking.judge(tree, found)["keep"] == "process"
    without_proc("p11\nfcwd\nn/\n")
    assert parking.judge(tree, parking.working_directories())["keep"] is None


@pytest.mark.parametrize("listing", [None, ""])
def test_nothing_is_parked_when_lsof_cannot_tell(
    tmp_path,
    tree,  # noqa: F811
    without_proc,
    monkeypatch,
    listing,
):
    """没有 lsof、它什么也没列出来：看不清楚，一个也不收。"""
    before = os.environ["PATH"]
    without_proc(listing)
    found = parking.working_directories()
    monkeypatch.setenv("PATH", before)
    assert parking.judge(tree, found)["keep"] == "process"


def test_nothing_is_parked_when_lsof_hangs(tree, without_proc, monkeypatch):  # noqa: F811
    """lsof 卡在失联的网络盘上：到时间就当看不清楚，不能让清理报错中断。"""

    def hang(command, **options):
        raise subprocess.TimeoutExpired(command, options["timeout"])

    without_proc("p11\nfcwd\nn/\n")
    with monkeypatch.context() as patched:
        patched.setattr(parking.subprocess, "run", hang)
        found = parking.working_directories()
    assert parking.judge(tree, found)["keep"] == "process"


# ---- 节点清理 ----


@pytest.mark.parametrize(
    ("platform", "env", "cache"),
    [
        ("darwin", {}, "home/Library/Caches/go-build"),
        ("linux", {}, "home/.cache/go-build"),
        ("linux", {"XDG_CACHE_HOME": "{tmp}/xdg"}, "xdg/go-build"),
        # Go 只认绝对路径。
        ("linux", {"XDG_CACHE_HOME": "xdg"}, "home/.cache/go-build"),
        ("darwin", {"GOCACHE": "off"}, "home/Library/Caches/go-build"),
        # macOS 上 Go 不看这个变量。
        ("darwin", {"XDG_CACHE_HOME": "{tmp}/xdg"}, "home/Library/Caches/go-build"),
    ],
)
def test_default_go_cache_of_each_platform_is_trimmed(tmp_path, monkeypatch, platform, env, cache):
    """没设 GOCACHE（节点上都没设）、或设的不是目录时，清的是 Go 在这个平台上真正用的目录。"""
    places = ["home/Library/Caches/go-build", "home/.cache/go-build", "xdg/go-build"]
    entries = {place: entry(tmp_path / place, "aa", 4096, 48) for place in places}
    monkeypatch.setattr(nodecache, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(nodecache.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setenv(nodecache.GO_CACHE_ENV, "0.000001")  # 约 1 KB：有东西就算超了
    monkeypatch.delenv("GOCACHE", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value.format(tmp=tmp_path))
    none = tmp_path / "none"
    done = nodecache.run(tmp_path / "home", none, none, none, now=NOW)
    assert done is not None and done["go_cache_bytes"] > 0
    assert [place for place in places if not entries[place].exists()] == [cache]


@pytest.mark.parametrize(("platform", "removed"), [("darwin", 1), ("linux", 0)])
def test_records_whose_path_differs_only_in_case(tmp_path, monkeypatch, platform, removed):
    """macOS 的盘不分大小写，配置里写的和记录里的是同一个目录；Linux 上是两个目录，不能动。"""
    monkeypatch.setattr(nodecache, "sys", SimpleNamespace(platform=platform))
    root, bot = tmp_path / "Workspace", tmp_path / "workspace" / "demo-bot"
    folder = "".join(char if char.isalnum() else "-" for char in str(bot))
    claude = record(tmp_path / "projects" / folder / "11111111.jsonl", bot, 9)
    codex = record(tmp_path / "sessions" / "2026" / "rollout-a.jsonl", bot, 9)
    deadline = time.monotonic() + 30
    found = (
        nodecache.prune_claude_records(tmp_path / "projects", root, NOW, deadline),
        nodecache.prune_codex_records(tmp_path / "sessions", root, NOW, deadline),
    )
    assert found == (removed, removed)
    assert (claude.exists(), codex.exists()) == (not removed, not removed)


# ---- 安装时选哪种服务管理方式 ----

LAUNCHD, SYSTEMD, SUPERVISED = "launchd", "systemd-user", "supervised"


@pytest.mark.parametrize(
    ("system", "systemctl", "expected"),
    [
        ("Darwin", None, LAUNCHD),
        ("Linux", 0, SYSTEMD),
        # 装了 systemd、但当前用户用不了（多半在容器里）。
        ("Linux", 1, SUPERVISED),
        ("Linux", None, SUPERVISED),
    ],
)
def test_service_is_registered_with_what_the_machine_has(
    tmp_path, monkeypatch, system, systemctl, expected
):
    home, tools, log = tmp_path / "home", tmp_path / "tools", tmp_path / "systemctl.log"
    home.mkdir()
    tools.mkdir()
    (tools / "sh").symlink_to("/bin/sh")
    if systemctl is not None:
        _tool(
            tools,
            "systemctl",
            f'echo "$*" >> "{log}"\n'
            # 只有当前用户的那个用不了；整机的（不带 --user）问得到，不能拿来当数。
            f'case "$*" in "--user show-environment") exit {systemctl} ;; esac\nexit 0',
        )
    _tool(tools, "loginctl", "echo yes")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(tools))
    real = os.uname()
    monkeypatch.setattr(
        install_service.os, "uname", lambda: os.uname_result((system, *tuple(real)[1:]))
    )
    # 服务真的起来、守护进程上线，不在这里测。
    started: list[str] = []
    monkeypatch.setattr(install_service, "start_service", lambda kind, _: started.append(kind))
    monkeypatch.setattr(install_service, "wait_online", lambda *_: None)
    staged = tmp_path / "stage.json"
    staged.write_text(json.dumps({"release": str(tmp_path / "release-a"), "path": "/bin"}))
    config = tmp_path / "data" / "config.json"
    config.parent.mkdir()

    assert install_service.install(config, staged) == 0
    assert json.loads(config.read_text())["service_status"] == expected
    # 开机自己起来靠的是下面这几个文件里的一个，只能有对的那个。
    plist, unit = install_service.launchd_plist_path(), install_service.systemd_unit_path()
    script = install_service.supervisor_script_path(config)
    assert (plist.exists(), unit.exists(), script.exists()) == (
        expected == LAUNCHD,
        expected == SYSTEMD,
        expected == SUPERVISED,
    )
    assert started == [{SYSTEMD: "systemd"}.get(expected, expected)]
    if expected == LAUNCHD:
        assert plistlib.loads(plist.read_bytes())["RunAtLoad"] is True
    enabled = log.read_text() if log.exists() else ""
    assert ("--user enable coreman-runtime" in enabled) is (expected == SYSTEMD)
