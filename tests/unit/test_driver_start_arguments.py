"""节点启动驱动的命令行：驱动不认识的参数会让它直接退出，值给错则找不回以前的会话。

驱动那一侧由各驱动的 Go 用例用同样的参数名启动真正的 main 来守。
"""

import os

import pytest

from tests.unit.runtime_daemon_support import make_daemon


@pytest.mark.parametrize("provider", ["claude", "codex", "opencode", "antigravity"])
def test_node_starts_each_driver_with_its_own_paths(tmp_path, provider):
    record = tmp_path / "arguments"
    driver = tmp_path / f"release/runtime_daemon/bin/runtime-{provider}"
    driver.parent.mkdir(parents=True)
    driver.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > '{record}'\n")
    driver.chmod(0o700)
    daemon = make_daemon(tmp_path, release=str(tmp_path / "release"))
    daemon.socket_dir = tmp_path / "run"

    daemon.start_driver(provider)
    assert daemon.drivers[provider].wait(timeout=30) == 0

    sessions = daemon.data_dir / "sessions" / provider
    assert record.read_text().splitlines() == [
        *("--parent-pid", str(os.getpid())),
        *("--socket", str(daemon.socket_path(provider))),
        *("--sessions-dir", str(sessions)),
        *("--log-file", "-"),
    ]
    assert sessions.is_dir()
