"""守护进程的起停：用哪个 CLI、驱动怎么起、空闲时给新版本让位、驱动不肯退出时强杀。"""

import asyncio
import contextlib
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

import runtime_daemon.daemon as module
from runtime_daemon.daemon import Daemon
from runtime_daemon.direct_transfer import DirectTransfer
from runtime_daemon.lifecycle import EXIT_SWITCH, SWITCH_LOCK
from tests.unit.runtime_daemon_support import make_daemon


@pytest.fixture
def sockets(tmp_path, monkeypatch):
    """prepare() 与换席位会改进程环境，用例结束还原；socket 路径太长，放到 /tmp 下。"""
    directory = Path(tempfile.mkdtemp(prefix="cm-", dir="/tmp"))
    monkeypatch.setattr(module, "choose_socket_dir", lambda data_dir, node_id: directory / "run")
    (tmp_path / "empty").mkdir()
    with mock.patch.dict(os.environ, {"PATH": str(tmp_path / "empty")}):
        for key in ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN"):
            os.environ.pop(key, None)
        yield directory / "run"
    shutil.rmtree(directory, ignore_errors=True)


@contextlib.contextmanager
def held(path: Path):
    """另一个进程占着这把文件锁（flock 按打开的文件算，同一进程里也互斥）。"""
    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield handle


# --- 指定 CLI 路径 -----------------------------------------------------------------------


def cli_script(path: Path, says: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\necho {says}\n")
    path.chmod(0o755)
    return path


def prepared_with(config_path: Path, **changes) -> None:
    """改配置后重启一次守护进程（只到 prepare）。"""
    config = {**json.loads(config_path.read_text()), **changes}
    config_path.write_text(json.dumps(config))
    node = Daemon(config_path)
    try:
        node.prepare()
    finally:
        node.log_rotator.stop()
        node.lock_file.close()


def answer_of(command: str) -> str:
    return subprocess.run([command], capture_output=True, text=True, timeout=10).stdout.strip()


def test_configured_cli_paths_win_over_the_system_ones(tmp_path, sockets):
    system = tmp_path / "system"
    for name in ("claude", "agy", "opencode"):
        cli_script(system / name, "system")
    config_path = make_daemon(tmp_path / "data", path=f"{system}:/bin").config_path

    first = cli_script(tmp_path / "one/claude-a", "first")
    agy = cli_script(tmp_path / "one/agy-a", "agy-first")
    prepared_with(config_path, claude_path=str(first), antigravity_path=str(agy))
    assert answer_of("claude") == "first"
    assert answer_of("agy") == "agy-first"  # 命令名与后端名不同的也要按命令名找得到
    assert answer_of("opencode") == "system"  # 没指定的照旧用系统里的

    # 换了路径重启：用新的，旧链接不留。
    second = cli_script(tmp_path / "two/claude-b", "second")
    prepared_with(config_path, claude_path=str(second))
    assert answer_of("claude") == "second"


@pytest.mark.parametrize("target", ["missing", "not-executable", "directory"])
def test_an_unusable_cli_path_stops_the_start(tmp_path, sockets, target):
    (tmp_path / "not-executable").write_text("#!/bin/sh\n")
    (tmp_path / "not-executable").chmod(0o600)
    (tmp_path / "directory").mkdir()
    config_path = make_daemon(tmp_path / "data", path="/usr/bin:/bin").config_path
    with pytest.raises(ValueError, match="codex CLI 路径不可执行"):
        prepared_with(config_path, codex_path=str(tmp_path / target))


# --- 起驱动 -----------------------------------------------------------------------------

RECORDING_DRIVER = """#!{python}
import json, os, sys
with open({record!r}, "w") as handle:
    json.dump({{"argv": sys.argv[1:], "env": dict(os.environ)}}, handle)
"""


def test_a_driver_follows_the_daemon_and_sees_no_internal_variables(tmp_path, sockets, monkeypatch):
    record = tmp_path / "driver.json"
    driver = tmp_path / "release/runtime_daemon/bin/runtime-claude"
    driver.parent.mkdir(parents=True)
    driver.write_text(RECORDING_DRIVER.format(python=sys.executable, record=str(record)))
    driver.chmod(0o700)
    monkeypatch.setenv("COREMAN_NODE_SECRET", "synthetic")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.com:3128")
    daemon = make_daemon(tmp_path, release=str(tmp_path / "release"))
    daemon.socket_dir = sockets
    seat = daemon.seats.create("claude", "B")
    daemon.seats.activate("claude", seat)

    daemon.start_driver("claude")
    assert daemon.drivers["claude"].wait(timeout=30) == 0

    started = json.loads(record.read_text())
    options = dict(zip(started["argv"][::2], started["argv"][1::2], strict=True))
    # 驱动靠这个进程号发现守护进程没了，跟着退出；不带就会一直留着。
    assert options.get("--parent-pid") == str(os.getpid())
    assert options["--socket"] == str(sockets / "claude.sock")
    assert [key for key in started["env"] if key.startswith("COREMAN_")] == []
    seat_dir = str(daemon.seats.directory("claude", seat))
    assert started["env"].get("CLAUDE_CONFIG_DIR") == seat_dir
    assert started["env"].get("HTTPS_PROXY") == "http://proxy.example.com:3128"


# --- 空闲时让位 ---------------------------------------------------------------------------


@contextlib.contextmanager
def installing(node):
    """正在准备另一个版本。"""
    with held(node.data_dir / "install.lock"):
        yield


@contextlib.contextmanager
def claiming(node):
    """被顶替的那一轮领取还没返回，可能已经领到活。"""
    late = asyncio.get_running_loop().create_future()
    node.late_polls.add(late)
    yield
    node.late_polls.discard(late)


@contextlib.contextmanager
def downloading(node):
    """另一台节点正从本机直连拉换机包。"""
    node.direct = DirectTransfer("office", "192.0.2.10:18443", node.data_dir)
    pack = node.data_dir / "pack.tar"
    # 只登记压缩包，不真的开下载口。
    with mock.patch.object(node.direct, "start"):
        assert node.direct.serve("token", pack)
    yield
    node.direct.withdraw(pack)


@contextlib.contextmanager
def withdrawn(node):
    """复查时安排已经撤销。"""
    real, lock = node.refresh_live, node.waiting

    async def refresh_live(*, force=False):
        await real(force=force)
        fcntl.flock(lock, fcntl.LOCK_UN)

    node.refresh_live = refresh_live
    yield
    node.refresh_live = real
    fcntl.flock(lock, fcntl.LOCK_EX)


@pytest.mark.parametrize("busy", [installing, claiming, downloading, withdrawn])
async def test_the_daemon_stays_while_something_still_needs_it(tmp_path, busy):
    node = make_daemon(tmp_path)
    with held(node.data_dir / SWITCH_LOCK) as node.waiting:
        with busy(node):
            assert await node.leave_for_switch() is False
            assert node.leaving is False and not (node.data_dir / "state.json").exists()
        # 挡住它的只有这一件事：过去之后就让位。
        assert await node.leave_for_switch() is True
        assert json.loads((node.data_dir / "state.json").read_text())["leaving"] is True


def run_main(config_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(module, "configure_logging", lambda *args, **kwargs: [])
    monkeypatch.setattr(sys, "argv", ["daemon", "--config", str(config_path)])
    module.main()


def test_leaving_for_a_new_version_asks_to_be_started_again(tmp_path, sockets, monkeypatch):
    """换版本的进程若中途没了，靠这个非零退出码让服务管理器把节点再拉起来。"""
    daemon = make_daemon(tmp_path, api_url="http://127.0.0.1:1")
    with held(tmp_path / SWITCH_LOCK), pytest.raises(SystemExit) as caught:
        run_main(daemon.config_path, monkeypatch)
    assert caught.value.code == EXIT_SWITCH == 75
    assert json.loads((tmp_path / "state.json").read_text())["leaving"] is True


def test_an_ordinary_stop_exits_cleanly(tmp_path, sockets, monkeypatch):
    daemon = make_daemon(tmp_path, api_url="http://127.0.0.1:1")

    async def stopped_while_polling(self):
        self.stopping.set()

    monkeypatch.setattr(Daemon, "poll_once", stopped_while_polling)
    run_main(daemon.config_path, monkeypatch)  # 抛 SystemExit 就会被服务管理器重新拉起
    assert json.loads((tmp_path / "state.json").read_text())["leaving"] is False


# --- 驱动不肯退出 --------------------------------------------------------------------------

STUBBORN = (
    "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "print('ready', flush=True); time.sleep(600)"
)


@pytest.fixture
def stubborn(monkeypatch):
    """收到 SIGTERM 不理会的假驱动；不肯退出时最多等 15 秒，这里缩到 0.2 秒。"""
    started = []

    def start():
        process = subprocess.Popen([sys.executable, "-c", STUBBORN], stdout=subprocess.PIPE)
        started.append(process)
        assert process.stdout.readline() == b"ready\n"
        wait = process.wait
        monkeypatch.setattr(
            process,
            "wait",
            lambda timeout=None: wait(timeout if timeout is None else min(timeout, 0.2)),
        )
        return process

    yield start
    for process in started:
        if process.poll() is None:
            process.kill()
        process.wait()
        process.stdout.close()


def killed(process, timeout: float = 10) -> bool:
    deadline = time.monotonic() + timeout
    while process.poll() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    return process.returncode == -signal.SIGKILL


def test_a_stuck_driver_is_killed_so_it_can_be_restarted(tmp_path, stubborn):
    daemon = make_daemon(tmp_path)
    daemon.drivers["claude"] = process = stubborn()
    stopping = threading.Thread(target=daemon.stop_driver, args=("claude",), daemon=True)
    stopping.start()
    stopping.join(10)
    # 返回时必须已经收尸：紧接着的重启看到旧进程还在就不会起新的。
    assert not stopping.is_alive() and process.returncode == -signal.SIGKILL


def test_a_stuck_driver_of_the_previous_seat_is_killed(tmp_path, stubborn, sockets, monkeypatch):
    daemon = make_daemon(tmp_path)
    daemon.socket_dir = sockets
    monkeypatch.setattr(daemon, "_start_driver", lambda provider: None)
    daemon.drivers["claude"] = process = stubborn()
    wait, release = process.wait, threading.Event()

    def held_wait(timeout=None):
        assert release.wait(20)
        return wait(timeout)

    monkeypatch.setattr(process, "wait", held_wait)
    rotating = threading.Thread(target=daemon.rotate_driver, args=("claude",), daemon=True)
    rotating.start()
    rotating.join(10)
    blocked = rotating.is_alive()
    release.set()
    # 换席位不等旧驱动退出，否则新席位要晚十几秒才接活。
    assert not blocked
    assert killed(process) and daemon.retired == []


async def test_shutdown_does_not_wait_for_stuck_drivers(tmp_path, stubborn):
    daemon = make_daemon(tmp_path)
    current, retired = stubborn(), stubborn()
    daemon.drivers["claude"] = current
    daemon.retired.append(("claude", 0, retired))
    stopping = asyncio.create_task(daemon.stop_work())
    try:
        done, _ = await asyncio.wait({stopping}, timeout=10)
        assert done, "停机卡在等驱动退出"
        assert current.returncode == retired.returncode == -signal.SIGKILL
    finally:
        for process in (current, retired):
            if process.poll() is None:
                process.kill()
        await asyncio.gather(stopping, return_exceptions=True)
