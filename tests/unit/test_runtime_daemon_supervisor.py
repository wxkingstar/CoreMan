"""监督进程：没有 systemd / launchd 的环境（容器、chroot）里，守护进程崩了由它拉起，停止也经过它。

监督进程和守护进程都是真的子进程；守护进程用一个 shell 脚本代替，按第几次启动决定怎么退出。
"""

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from runtime_daemon import install_service
from runtime_daemon.lifecycle import EXIT_SWITCH, lock_held

ROOT = Path(__file__).resolve().parents[2]
# 只把两次拉起之间的等待改短，其余原样运行。
LAUNCH = (
    "import sys; from runtime_daemon import supervisor; "
    "supervisor.RESTART_DELAY_SECONDS = float(sys.argv.pop(1)); raise SystemExit(supervisor.main())"
)
# 常驻的守护进程：收到 SIGTERM 才退出，并留下收到过的记录。
STAY = """trap 'echo stopped >> "$DATA/stopped"; exit 0' TERM
echo $$ > "$DATA/daemon.pid"
while :; do sleep 0.05; done"""


def wait_until(ready: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + 20
    while not ready():
        assert time.monotonic() < deadline, what
        time.sleep(0.02)


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class Node:
    def __init__(self, data: Path) -> None:
        self.data, self.config = data, data / "config.json"
        self.processes: list[subprocess.Popen] = []

    def release(self, name: str, body: str) -> Path:
        """一个版本目录，里面的 python 就是假的守护进程；$RUN 是第几次启动。"""
        python = self.data / name / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        python.write_text(
            f'#!/bin/sh\nDATA="{self.data}"\necho "{name} $*" >> "$DATA/runs"\n'
            f'pwd -P > "$DATA/cwd"\n'
            f'RUN=$(grep -c . "$DATA/runs")\n{body}\n'
        )
        python.chmod(0o755)
        return python.parents[2]

    def use(self, release: Path) -> None:
        self.config.write_text(json.dumps({"release": str(release)}))

    def supervise(self, delay: float = 0.05) -> subprocess.Popen:
        process = subprocess.Popen(
            [sys.executable, "-c", LAUNCH, str(delay), "--config", str(self.config)],
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        self.processes.append(process)
        return process

    def runs(self) -> list[str]:
        path = self.data / "runs"
        return path.read_text().splitlines() if path.exists() else []

    def daemon_pid(self) -> int:
        path = self.data / "daemon.pid"
        wait_until(lambda: path.exists() and path.read_text().strip() != "", "守护进程没有起来")
        return int(path.read_text())


@pytest.fixture
def node(tmp_path):
    instance = Node(tmp_path)
    yield instance
    for process in instance.processes:
        # 守护进程和监督进程同一个进程组，一起收掉；都已退出时没有可收的。
        with contextlib.suppress(OSError):
            os.killpg(process.pid, signal.SIGKILL)
        process.communicate()


def test_a_crashed_daemon_is_started_again_until_it_stays_up(node):
    # 第一次崩溃，第二次是给换版本让位后退出，第三次才站住。
    node.use(
        node.release(
            "release-a", f"[ $RUN = 1 ] && exit 1\n[ $RUN = 2 ] && exit {EXIT_SWITCH}\n{STAY}"
        )
    )
    supervisor = node.supervise()
    daemon = node.daemon_pid()
    assert node.runs() == [f"release-a -m runtime_daemon.daemon --config {node.config}"] * 3
    assert (node.data / "supervisor.pid").read_text() == str(supervisor.pid)
    # 守护进程的代码在版本目录里，换个目录启动就找不到它。
    assert (node.data / "cwd").read_text().strip() == str((node.data / "release-a").resolve())

    # 升级、卸载都靠这一步停服务：守护进程要收到信号，监督进程随后也退出。
    install_service.stop_service("supervised", node.config, 10)
    assert supervisor.wait(timeout=10) == 0
    assert (node.data / "stopped").read_text() == "stopped\n" and not alive(daemon)
    assert len(node.runs()) == 3
    assert not (node.data / "supervisor.pid").exists()


def test_the_next_start_uses_the_release_switched_to_meanwhile(node):
    after = node.release("release-b", STAY)
    # 旧版本退出之前，配置已经指向新版本。
    before = node.release(
        "release-a", f"""echo '{{"release": "{after}"}}' > "{node.config}"\nexit {EXIT_SWITCH}"""
    )
    node.use(before)
    node.supervise()
    node.daemon_pid()
    assert [line.split()[0] for line in node.runs()] == ["release-a", "release-b"]


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_stopping_between_two_starts_does_not_wait_or_start_again(node, sig):
    node.use(node.release("release-a", 'echo $$ > "$DATA/daemon.pid"\nexit 1'))
    supervisor = node.supervise(delay=600)
    daemon = node.daemon_pid()
    wait_until(lambda: not alive(daemon), "监督进程没有回收退出的守护进程")
    supervisor.send_signal(sig)
    assert supervisor.wait(timeout=10) == 0
    assert len(node.runs()) == 1 and not (node.data / "supervisor.pid").exists()


def test_a_second_supervisor_leaves_the_running_one_alone(node):
    node.use(node.release("release-a", STAY))
    first = node.supervise()
    daemon = node.daemon_pid()
    second = node.supervise()
    _, message = second.communicate(timeout=10)
    assert second.returncode == 0 and "已在运行" in message
    # 停服务要靠 pid 文件找到真正在管事的那个，不能被后来的改掉或删掉。
    assert (node.data / "supervisor.pid").read_text() == str(first.pid)
    assert len(node.runs()) == 1 and first.poll() is None and alive(daemon)
    assert lock_held(node.data / "supervisor.lock")
