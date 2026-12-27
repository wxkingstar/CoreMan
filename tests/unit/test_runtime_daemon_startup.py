"""守护进程启动：同一份数据目录只能跑一个、给员工的命令装进 cli-bin、注册结果落盘后不再注册。"""

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import httpx
import pytest

import runtime_daemon.daemon as module
from runtime_daemon.daemon import Daemon
from runtime_daemon.lifecycle import lock_held
from tests.unit.runtime_daemon_support import make_daemon


def script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return path


@pytest.fixture
def boot(tmp_path, monkeypatch):
    """在同一份数据目录上起守护进程（只到 prepare 做完），收尾时把占着的东西都放开。"""
    # pytest 的目录超过 macOS 对 socket 路径的长度上限。
    short = Path(tempfile.mkdtemp(prefix="cm-", dir="/tmp"))
    monkeypatch.setattr(module, "choose_socket_dir", lambda data_dir, node_id: short / "run")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")  # prepare 会改它，用例结束后还原
    started = []

    def prepare(daemon: Daemon) -> Daemon:
        started.append(daemon)
        daemon.prepare()
        return daemon

    prepare.stop = lambda daemon: (daemon.log_rotator.stop(), daemon.lock_file.close())
    yield prepare
    for daemon in started:
        prepare.stop(daemon)
    shutil.rmtree(short, ignore_errors=True)


def test_a_second_daemon_on_the_same_data_directory_refuses_to_start(tmp_path, boot):
    first = boot(make_daemon(tmp_path))
    socket_file = first.socket_dir / "claude.sock"
    socket_file.write_text("in use")
    config = first.config_path.read_bytes()
    with pytest.raises(BlockingIOError):
        boot(Daemon(first.config_path))
    # 在跑的那个不受影响：它的 socket 目录和配置都没被动过。
    assert socket_file.read_text() == "in use"
    assert first.config_path.read_bytes() == config
    # 升级和卸载靠这把锁判断旧进程退没退。
    assert lock_held(tmp_path / "daemon.lock")
    boot.stop(first)
    assert not lock_held(tmp_path / "daemon.lock")
    boot(Daemon(first.config_path))
    assert lock_held(tmp_path / "daemon.lock")


def test_prepare_installs_the_commands_ahead_of_the_system_ones(tmp_path, boot, monkeypatch):
    system = tmp_path / "system-bin"
    killed, listed = tmp_path / "killed", tmp_path / "listed"
    script(system / "pkill", f'echo "called: $*" >> "{killed}"\n')
    script(system / "pgrep", f'cat "{listed}"\n')
    monkeypatch.setenv("PATH", f"{system}:/usr/bin:/bin")
    daemon = boot(make_daemon(tmp_path))

    bin_dir = tmp_path / "cli-bin"
    # 员工的 CLI 继承这个 PATH：排在最前，才盖得住系统自带的同名命令。
    assert os.environ["PATH"] == f"{bin_dir}:{system}:/usr/bin:/bin"
    for name in ("coreman-worktree", "coreman-files", "pkill"):
        assert shutil.which(name) == str(bin_dir / name), name

    def pkill() -> int:
        command = ["pkill", "-f", "next dev"]
        return subprocess.run(command, capture_output=True, timeout=10).returncode

    # 会命中守护进程的不执行，命中别人的照常执行。
    listed.write_text(f"{os.getpid()} python daemon\n")
    assert pkill() == 2 and not killed.exists()
    listed.write_text("4242 node next dev\n")
    assert pkill() == 0 and killed.read_text() == "called: -f next dev\n"

    # 重启之后进程号变了，命令跟着换成新的。
    boot.stop(daemon)
    killed.unlink()
    monkeypatch.setenv("PATH", f"{system}:/usr/bin:/bin")
    with monkeypatch.context() as patch:
        patch.setattr(module.os, "getpid", lambda: 4242)
        boot(Daemon(daemon.config_path))
    assert pkill() == 2 and not killed.exists()
    # 放行时执行的仍是系统的 pkill，不是上次装进 cli-bin 的自己（那样会没完没了地调自己）。
    listed.write_text("5151 node next dev\n")
    assert pkill() == 0 and killed.read_text() == "called: -f next dev\n"


def test_a_path_set_for_the_node_wins_over_the_service_environment(tmp_path, boot):
    """服务管理器给的 PATH 很短，CLI 装在哪由节点配置里的 path 说了算。"""
    tools = tmp_path / "tools"
    script(tools / "demo-cli", "exit 0\n")
    boot(make_daemon(tmp_path, path=f"{tools}:/usr/bin:/bin"))
    assert os.environ["PATH"] == f"{tmp_path / 'cli-bin'}:{tools}:/usr/bin:/bin"
    assert shutil.which("demo-cli") == str(tools / "demo-cli")


def test_installed_commands_run_from_the_release_and_the_node_config(tmp_path, boot):
    release = tmp_path / "release"
    script(release / ".venv/bin/python", 'printf "%s\\n" "$@"\n')
    daemon = boot(make_daemon(tmp_path, release=str(release)))

    def arguments(*command) -> list[str]:
        result = subprocess.run(command, capture_output=True, text=True, check=True)
        return result.stdout.splitlines()

    stored = arguments("coreman-files", "put", "report.txt")
    assert "runtime_daemon.files" in "\n".join(stored) and str(release) in stored
    assert stored[-4:] == ["--config", str(daemon.config_path), "put", "report.txt"]
    created = arguments("coreman-worktree", "demo-repo")
    assert "runtime_daemon.worktree" in "\n".join(created)
    assert created[-2:] == [str(release), "demo-repo"]


async def test_enrolment_is_saved_and_never_repeated(tmp_path):
    daemon = make_daemon(tmp_path, install_token="link.token")
    daemon.config.pop("backends")
    daemon.save()
    backends = {"claude": {"relay_id": "relay-1"}, "codex": {"relay_id": "relay-2"}}
    received = []

    def answer(request):
        received.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"code": 0, "data": {"backends": backends}})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(answer), base_url="https://coreman.example"
    ) as client:
        daemon.http = client
        await daemon.enroll()
        [(path, body)] = received
        assert path == "/api/runtime/enroll" and body["install_token"] == "link.token"
        assert body["node_id"] == daemon.config["node_id"]
        assert body["node_token"] == daemon.config["node_token"]
        # 后端列表留在盘上（coreman-files 也从这里读），用过的安装令牌不留。
        saved = json.loads(daemon.config_path.read_text())
        assert saved.get("backends") == backends and "install_token" not in saved
        assert saved["node_token"] == body["node_token"]

        restarted = Daemon(daemon.config_path)
        restarted.http = client
        await restarted.enroll()
        assert len(received) == 1 and restarted.config["backends"] == backends
