"""等空闲切换的后台进程：真的独立运行、有日志、只有一个；等待期间被人手动处理过就作罢。"""

import fcntl
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from runtime_daemon import install_service, lifecycle
from runtime_daemon.lifecycle import FatalConfigError, InstallError, lock_held
from tests.unit.test_runtime_daemon_install import (
    current_release,
    home,
    last_result,
    systemd,
    upgradable,
    versioned_bundle,
)

ROOT = Path(__file__).resolve().parents[2]
# 夹具要在本模块里可见；写进 __all__ 免得被当成没用到的 import。
__all__ = ["home", "systemd", "upgradable"]


def write_leaving(data: Path) -> None:
    """守护进程已在空闲时让位。时刻写晚一点：等待进程只认它开始等之后写下的。"""
    state = {"online": False, "idle_switch": True, "leaving": True, "updated_at": time.time() + 60}
    lifecycle.write_private(data / "state.json", json.dumps(state))


def request_switch(data: Path) -> None:
    now = time.time()
    record = {"requested_at": now, "deadline": now + 3600}
    lifecycle.write_private(lifecycle.pending_path(data), json.dumps(record))


# ---- 真的起一个等待进程 ----


@pytest.fixture
def started(monkeypatch, tmp_path):
    """记下真的启动了的进程，结束时收掉。launchctl 换成必定失败的占位，绝不碰本机的服务。"""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "launchctl").write_text("#!/bin/sh\nexit 1\n")
    (bindir / "launchctl").chmod(0o700)
    monkeypatch.setenv("PATH", f"{bindir}:/usr/bin:/bin")
    processes: list[subprocess.Popen] = []
    popen = subprocess.Popen

    def record(*args, **kwargs):
        processes.append(popen(*args, **kwargs))
        return processes[-1]

    monkeypatch.setattr(install_service.subprocess, "Popen", record)
    yield processes
    for process in processes:
        if process.poll() is None:
            process.kill()
        process.wait()


@pytest.fixture
def prepared_node(tmp_path, home):
    """已准备好新版本的节点；新版本里是真的安装程序，等待进程由它运行。"""
    data = home / ".local/share/coreman-runtime"
    release = data / "release-new"
    (release / "runtime_daemon").mkdir(parents=True)
    for name in ("__init__.py", "lifecycle.py", "install_service.py"):
        shutil.copy(ROOT / "runtime_daemon" / name, release / "runtime_daemon" / name)
    python = release / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    (data / "release-old").mkdir()
    lifecycle.write_prepared(data, release)
    return data / "config.json"


@pytest.mark.parametrize("kind", ["launchd", "supervised"])
def test_the_waiter_outlives_its_caller_and_logs_why_it_failed(
    prepared_node, started, capsys, kind
):
    config, data = prepared_node, prepared_node.parent
    settings = {"release": str(data / "release-old"), "service_status": kind}
    config.write_text(json.dumps(settings))
    assert install_service.main(["--activate", "--config", str(config)]) == 0
    assert "已安排" in capsys.readouterr().out
    [waiter] = started
    assert lock_held(data / lifecycle.SWITCH_LOCK) and waiter.poll() is None
    # 单独的会话：终端关闭、守护进程退出都不会带走它。
    assert os.getsid(waiter.pid) == waiter.pid != os.getsid(0)

    # 配置坏了，轮到切换时才发现：原因要能在 switch.log 和上次结果里看到。
    config.write_text(json.dumps({"service_status": kind}))
    write_leaving(data)
    assert waiter.wait(30) == 1
    log = data / "switch.log"
    assert "Runtime 配置缺少 release" in log.read_text()
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    report = lifecycle.switch_report(data)
    assert report["outcome"] == "failed" and "缺少 release" in report["detail"]
    assert not lock_held(data / lifecycle.SWITCH_LOCK)


def test_everything_the_waiter_prints_goes_to_its_log(tmp_path):
    log = tmp_path / "switch.log"
    log.write_text("earlier switch\n")
    source = (
        "import os, pathlib, sys\n"
        "from runtime_daemon.install_service import redirect_output\n"
        f"redirect_output(pathlib.Path({str(log)!r}))\n"
        "print('progress', flush=True)\n"
        "print('reason', file=sys.stderr, flush=True)\n"
        "os.system('echo from a command')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", source], cwd=ROOT, capture_output=True, text=True, check=True
    )
    assert result.stdout == result.stderr == ""
    assert log.read_text().splitlines() == [
        "earlier switch",
        "progress",
        "reason",
        "from a command",
    ]


# ---- 只有一个；被人手动处理过就作罢 ----


@pytest.fixture
def ready_to_switch(upgradable, tmp_path, monkeypatch):
    """守护进程已让位、新版本已准备好：等待进程一运行就会切换。"""
    data = upgradable["data"]
    monkeypatch.setattr(install_service, "wait_online", lambda *args, **kwargs: None)
    redirected: list[Path] = []
    monkeypatch.setattr(install_service, "redirect_output", redirected.append)
    install_service.prepare(upgradable["config"], versioned_bundle(tmp_path, "v1"))
    request_switch(data)
    write_leaving(data)
    return {**upgradable, "redirected": redirected, "prepared": lifecycle.read_prepared(data)}


def test_a_second_waiter_leaves_the_switch_to_the_first(ready_to_switch, monkeypatch):
    monkeypatch.setattr(install_service.time, "sleep", lambda seconds: None)
    data = ready_to_switch["data"]
    with (data / lifecycle.SWITCH_LOCK).open("a") as first:
        fcntl.flock(first, fcntl.LOCK_EX)
        assert install_service.wait_to_switch(ready_to_switch["config"]) == 0
    assert ready_to_switch["events"] == [] and ready_to_switch["redirected"] == []
    assert current_release(ready_to_switch) == ready_to_switch["old"]
    assert lifecycle.pending_path(data).exists() and last_result(ready_to_switch) is None


def test_a_glance_at_the_lock_does_not_turn_the_waiter_away(ready_to_switch, monkeypatch):
    """守护进程、--status 看一眼锁时会占住它一瞬间，不能当成已有等待进程。"""
    with (ready_to_switch["data"] / lifecycle.SWITCH_LOCK).open("a") as glance:
        fcntl.flock(glance, fcntl.LOCK_SH)
        monkeypatch.setattr(
            install_service.time, "sleep", lambda seconds: fcntl.flock(glance, fcntl.LOCK_UN)
        )
        assert install_service.wait_to_switch(ready_to_switch["config"]) == 0
    assert last_result(ready_to_switch)["outcome"] == "switched"
    assert current_release(ready_to_switch) == ready_to_switch["prepared"]


def before_the_waiter_gets_the_install_lock(monkeypatch, command) -> None:
    """守护进程刚让位，管理员的命令先拿到了安装锁；等待进程拿到锁时它已经做完。"""
    install_lock = install_service.install_lock

    def lock(data_dir, wait=0):
        if wait:
            command()
        return install_lock(data_dir, wait)

    monkeypatch.setattr(install_service, "install_lock", lock)


def test_a_node_uninstalled_meanwhile_is_not_brought_back(
    ready_to_switch, home, systemd, monkeypatch
):
    config, data = ready_to_switch["config"], ready_to_switch["data"]
    before_the_waiter_gets_the_install_lock(monkeypatch, lambda: install_service.uninstall(config))
    assert install_service.wait_to_switch(config) == 0
    assert "start" not in [event[0] for event in ready_to_switch["events"]]
    assert "write" not in [event[0] for event in ready_to_switch["events"]]
    assert json.loads(config.read_text())["service_status"] == "uninstalled"
    assert current_release(ready_to_switch) == ready_to_switch["old"]
    assert lifecycle.switch_report(data) is None


def test_a_manual_upgrade_meanwhile_has_the_last_word(ready_to_switch, tmp_path, monkeypatch):
    """手动升级失败、已回滚：准备好的版本还在，但等待已取消，不能接着又换一次。"""
    config, data = ready_to_switch["config"], ready_to_switch["data"]
    outcomes = iter([FatalConfigError("link expired"), None])

    def wait_online(*args, **kwargs):
        outcome = next(outcomes)
        if outcome:
            raise outcome

    monkeypatch.setattr(install_service, "wait_online", wait_online)

    def upgrade_by_hand():
        with pytest.raises(InstallError, match="已回滚到 release-old"):
            install_service.upgrade(config, versioned_bundle(tmp_path, "v2"))
        ready_to_switch["events"].append("done by hand")

    before_the_waiter_gets_the_install_lock(monkeypatch, upgrade_by_hand)
    assert install_service.wait_to_switch(config) == 0
    assert lifecycle.read_prepared(data) == ready_to_switch["prepared"]
    assert ready_to_switch["events"][-1] == "done by hand"
    assert current_release(ready_to_switch) == ready_to_switch["old"]
    assert "已回滚" in last_result(ready_to_switch)["detail"]


def test_a_request_whose_release_is_gone_is_dropped(ready_to_switch, monkeypatch):
    data = ready_to_switch["data"]
    before_the_waiter_gets_the_install_lock(
        monkeypatch, lambda: shutil.rmtree(ready_to_switch["prepared"])
    )
    assert install_service.wait_to_switch(ready_to_switch["config"]) == 0
    assert ready_to_switch["events"] == []
    # 请求不留着：否则平台上一直显示在等待空闲。
    assert not lifecycle.pending_path(data).exists() and lifecycle.switch_report(data) is None
