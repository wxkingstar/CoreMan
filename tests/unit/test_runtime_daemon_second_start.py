"""同一节点又起了一个守护进程：第二个马上退出并留下原因，不悄悄等着、也不碰在跑的那个。

第二个单独起一个进程：它要是停在原地等锁，由用例到点杀掉并报错，用例自己不会跟着挂住。
"""

import fcntl
import subprocess
import sys
from pathlib import Path

from tests.unit.runtime_daemon_support import make_daemon

ROOT = Path(__file__).resolve().parents[2]


def test_a_second_start_leaves_at_once_instead_of_waiting(tmp_path):
    config = make_daemon(tmp_path).config_path
    before = config.read_bytes()
    with (tmp_path / "daemon.lock").open("a") as running:
        fcntl.flock(running, fcntl.LOCK_EX)
        second = subprocess.Popen(
            [sys.executable, "-m", "runtime_daemon.daemon", "--config", str(config)],
            cwd=ROOT,
            env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            output, _ = second.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            second.kill()
            output, _ = second.communicate()
            raise AssertionError(f"第二个守护进程没有退出：{output}") from None
    # 非零退出，服务管理器才知道没起来；日志里看得出是锁被占着。
    assert second.returncode == 1 and "BlockingIOError" in output
    assert config.read_bytes() == before
    assert not (tmp_path / "cli-bin").exists()
