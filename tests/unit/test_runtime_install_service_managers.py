"""launchd 与容器里的监督进程：安装、升级、回滚、卸载真的停得下旧的、起得来新的。

launchctl 换成有状态的假对象（不碰本机真实的服务）；监督进程真的起，只有守护进程是占位。
"""

import contextlib
import fcntl
import hashlib
import json
import os
import plistlib
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from runtime_daemon import install_service, lifecycle
from runtime_daemon.lifecycle import LAUNCHD_LABEL, InstallError, lock_held
from tests.unit.runtime_daemon_support import make_bundle, release_files

ROOT = Path(__file__).resolve().parents[2]
UID = os.getuid()

# 占住 daemon.lock、报上线；目录里有 reject 文件时报重启也解决不了的错误，但进程还在。
FAKE_DAEMON = """
import argparse, fcntl, json, os, pathlib, signal, sys, time

def stop(*_):
    print("placeholder stopped", flush=True)
    sys.exit(0)

def main():
    signal.signal(signal.SIGTERM, stop)
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=pathlib.Path)
    data = parser.parse_args().config.parent
    lock = open(data / "daemon.lock", "a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    print("placeholder daemon", flush=True)
    state = {"updated_at": time.time(), "release": os.getcwd()}
    if (data / "reject").exists():
        state.update(online=False, fatal=True, error="link expired")
    else:
        state.update(online=True)
    (data / "state.tmp").write_text(json.dumps(state))
    os.replace(data / "state.tmp", data / "state.json")
    parent = os.getppid()
    while os.getppid() == parent:
        time.sleep(0.02)

if __name__ == "__main__":
    main()
"""


class Node:
    """一台节点的安装目录：已解包的旧版本，和一个可以升级到的发布包。"""

    def __init__(self, tmp_path: Path, home: Path) -> None:
        self.data = home / ".local/share/coreman-runtime"
        self.config = self.data / "config.json"
        self.release = self.data / "release-old"
        self.release.mkdir(parents=True)
        files = release_files()
        files["runtime_daemon/daemon.py"] = (FAKE_DAEMON, 0o644)
        for name in ("lifecycle.py", "supervisor.py"):
            files["runtime_daemon/" + name] = ((ROOT / "runtime_daemon" / name).read_text(), 0o644)
        self.bundle = tmp_path / "bundle.tar.gz"
        self.bundle.write_bytes(make_bundle(files))
        self.checksum = hashlib.sha256(self.bundle.read_bytes()).hexdigest()
        lifecycle.extract_bundle(self.bundle.read_bytes(), self.release)
        placeholder_venv(self.release)
        self.staged = tmp_path / "staged.json"
        self.staged.write_text(
            json.dumps({"release": str(self.release), "path": "/bin", "node_id": "0123456789"})
        )

    def install(self) -> int:
        return install_service.install(self.config, self.staged)

    def upgrade(self) -> None:
        install_service.upgrade(self.config, self.bundle, self.checksum)

    def main(self, *args) -> int:
        return install_service.main([*args, "--config", str(self.config)])

    def saved(self) -> dict:
        return json.loads(self.config.read_text())

    def upgraded_release(self) -> str:
        [release] = self.data.glob(f"release-{self.checksum[:16]}-*")
        return str(release)

    def is_not_installed(self) -> bool:
        return not self.config.exists() and not lifecycle.manage_command_path(self.config).exists()


def placeholder_venv(release: Path) -> None:
    python = release / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)


@pytest.fixture
def node(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(lifecycle, "create_venv", placeholder_venv)
    # 等待照常按条件判断，只把轮询间隔和上限缩短：停不下来时十几秒内就报错。
    monkeypatch.setattr(
        install_service,
        "wait_online",
        lambda data, since, timeout: lifecycle.wait_online(data, since, 30, sleep=pause),
    )
    monkeypatch.setattr(
        install_service,
        "wait_for_unlock",
        lambda path, timeout: lifecycle.wait_for_unlock(path, 15, sleep=pause),
    )
    return Node(tmp_path, home)


def pause(_seconds) -> None:
    time.sleep(0.02)


def manager(monkeypatch, kind: str) -> None:
    monkeypatch.setattr(install_service, "detect_manager", lambda: kind)


# ---------------------------------------------------------------------------
# launchd
# ---------------------------------------------------------------------------


class FakeLaunchd:
    """装载着的任务按 plist 里的版本运行：占着 daemon.lock，启动时写上线状态。

    bootout 立即返回，进程要过一会儿才退出、放开 daemon.lock，与真的 launchctl 一样。
    """

    def __init__(self, data: Path) -> None:
        self.data = data
        self.jobs: dict[str, tuple[dict, object]] = {}
        self.exiting: list = []
        self.gui = True
        self.refuse = False
        self.rejected: set[str] = set()
        self.real_run = subprocess.run

    def __call__(self, command, check=False, **kwargs):
        command = [str(part) for part in command]
        if command[0] != "launchctl":
            return self.real_run(command, check=check, **kwargs)
        code, output = getattr(self, command[1])(*command[2:])
        if check and code:
            raise subprocess.CalledProcessError(code, command)
        return subprocess.CompletedProcess(command, code, stdout=output, stderr="")

    def print(self, target):
        if target.count("/") == 1:
            return (0 if self.gui or target.startswith("user/") else 113), ""
        return (0, "\tpid = 4242\n") if target in self.jobs else (113, "")

    def bootstrap(self, domain, plist):
        definition = plistlib.loads(Path(plist).read_bytes())
        target = f"{domain}/{definition['Label']}"
        if self.refuse or target in self.jobs:
            return 5, ""
        lock = (self.data / "daemon.lock").open("a")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.jobs[target] = (definition, lock)
        state = {"online": True, "updated_at": time.time()}
        if definition["WorkingDirectory"] in self.rejected:
            state.update(online=False, fatal=True, error="link expired")
        (self.data / "state.json").write_text(json.dumps(state))
        return 0, ""

    def bootout(self, target):
        if target not in self.jobs:
            return 113, ""
        self.exiting.append(self.jobs.pop(target)[1])
        return 0, ""

    def pause(self, _seconds) -> None:
        while self.exiting:
            self.exiting.pop().close()

    def running(self) -> dict[str, str]:
        return {target: job["WorkingDirectory"] for target, (job, _) in self.jobs.items()}


@pytest.fixture
def launchd(node, monkeypatch):
    fake = FakeLaunchd(node.data)
    monkeypatch.setattr(install_service.subprocess, "run", fake)
    monkeypatch.setattr(
        install_service,
        "wait_for_unlock",
        lambda path, timeout: lifecycle.wait_for_unlock(path, 15, sleep=fake.pause),
    )
    manager(monkeypatch, "launchd")
    yield fake
    for lock in [*fake.exiting, *(lock for _, lock in fake.jobs.values())]:
        lock.close()


GUI, USER = f"gui/{UID}/{LAUNCHD_LABEL}", f"user/{UID}/{LAUNCHD_LABEL}"
in_either_domain = pytest.mark.parametrize("domain", [GUI, USER], ids=["gui", "user"])


def plist_path() -> Path:
    return Path.home() / f"Library/LaunchAgents/{LAUNCHD_LABEL}.plist"


def test_launchd_install_registers_an_agent_that_starts_at_login(node, launchd):
    assert node.install() == 0
    assert launchd.running() == {GUI: str(node.release)}
    assert plist_path().stat().st_mode & 0o777 == 0o600
    definition = plistlib.loads(plist_path().read_bytes())
    assert definition["ProgramArguments"] == [
        str(node.release / ".venv/bin/python"),
        "-m",
        "runtime_daemon.daemon",
        "--config",
        str(node.config),
    ]
    assert definition["RunAtLoad"] is True
    assert node.saved()["service_status"] == "launchd"


@in_either_domain
def test_launchd_upgrade_replaces_the_running_job(node, launchd, monkeypatch, domain):
    # 远程登录装的在 user 域，桌面登录装的在 gui 域：升级时两边都要能停下旧的。
    launchd.gui = domain == GUI
    node.install()
    assert launchd.running() == {domain: str(node.release)}
    launchd.gui = True
    # 用安装时记下的方式，不重新探测。
    manager(monkeypatch, "supervised")
    node.upgrade()
    assert launchd.running() == {GUI: node.upgraded_release()}
    assert plistlib.loads(plist_path().read_bytes())["WorkingDirectory"] == node.upgraded_release()


def test_launchd_goes_back_to_the_old_release_when_the_new_one_fails(node, launchd, monkeypatch):
    node.install()
    start = launchd.bootstrap

    def bootstrap(domain, plist):
        release = plistlib.loads(Path(plist).read_bytes())["WorkingDirectory"]
        if release != str(node.release):
            launchd.rejected.add(release)
        return start(domain, plist)

    monkeypatch.setattr(launchd, "bootstrap", bootstrap)
    with pytest.raises(InstallError, match="已回滚到 release-old"):
        node.upgrade()
    assert launchd.rejected and launchd.running() == {GUI: str(node.release)}
    assert plistlib.loads(plist_path().read_bytes())["WorkingDirectory"] == str(node.release)


@in_either_domain
def test_launchd_uninstall_leaves_nothing_that_starts_again(node, launchd, domain):
    launchd.gui = domain == GUI
    node.install()
    launchd.gui = True
    assert node.main("--uninstall") == 0
    assert launchd.running() == {} and not plist_path().exists()
    assert node.saved()["service_status"] == "uninstalled"

    assert node.main("--register") == 0
    assert launchd.running() == {GUI: str(node.release)}
    assert node.saved()["service_status"] == "launchd"


def test_launchd_service_is_found_without_a_readable_config(node, launchd):
    node.install()
    node.config.write_text("{broken")
    assert node.main("--uninstall") == 0
    assert launchd.running() == {} and not plist_path().exists()


@in_either_domain
def test_launchd_job_of_a_rejected_enrollment_is_removed(node, launchd, domain):
    launchd.gui = domain == GUI
    launchd.rejected.add(str(node.release))
    with pytest.raises(InstallError, match="link expired"):
        node.install()
    assert launchd.running() == {} and not plist_path().exists()
    assert node.is_not_installed()


# ---------------------------------------------------------------------------
# 注册时服务启动失败
# ---------------------------------------------------------------------------


class FakeSystemd:
    """代替 systemctl --user；启动成功时写上线状态。"""

    def __init__(self, data: Path) -> None:
        self.data, self.refuse = data, False

    def __call__(self, command, check=False, **kwargs):
        if "restart" in command:
            if self.refuse:
                raise subprocess.CalledProcessError(1, command)
            state = {"online": True, "updated_at": time.time()}
            (self.data / "state.json").write_text(json.dumps(state))
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")


@pytest.fixture(params=["systemd", "launchd"])
def refusing(request, node, monkeypatch):
    if request.param == "launchd":
        fake = request.getfixturevalue("launchd")
        fake.definition = plist_path
    else:
        fake = FakeSystemd(node.data)
        fake.definition = install_service.systemd_unit_path
        monkeypatch.setattr(install_service.subprocess, "run", fake)
        monkeypatch.setattr(install_service, "systemd_status", lambda: "systemd-user")
        manager(monkeypatch, "systemd")
    fake.refuse = True
    return fake


def test_an_install_whose_service_does_not_start_can_simply_be_repeated(node, refusing):
    """身份文件留着的话，重跑安装命令只会说「本机已安装」。"""
    with pytest.raises(InstallError, match="服务注册失败.*已撤销本次注册"):
        node.install()
    assert node.is_not_installed() and not refusing.definition().exists()
    refusing.refuse = False
    assert node.install() == 0
    assert node.saved()["node_id"] == "0123456789" and refusing.definition().exists()


def test_a_failed_registration_keeps_an_identity_it_did_not_create(node, refusing, capsys):
    node.config.write_text(json.dumps({"release": str(node.release), "node_id": "0123456789"}))
    assert node.main("--register") == 1
    assert "服务注册失败" in capsys.readouterr().err
    assert node.saved()["node_id"] == "0123456789" and not refusing.definition().exists()
    # 管理命令也留着：修好之后就用它再注册一次。
    assert lifecycle.manage_command_path(node.config).exists()


# ---------------------------------------------------------------------------
# 没有服务管理器：监督进程
# ---------------------------------------------------------------------------


@pytest.fixture
def supervised(node, tmp_path, monkeypatch):
    manager(monkeypatch, "supervised")
    # 从别的目录启动，也不借仓库里的模块：脚本得自己找到版本目录。
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PYTHONPATH", raising=False)
    yield node
    if lock_held(node.data / "supervisor.lock"):
        # 占位守护进程发现监督进程没了会自己退出。
        with contextlib.suppress(OSError, ValueError):
            os.kill(int((node.data / "supervisor.pid").read_text()), signal.SIGKILL)


def supervisor_pid(node) -> int:
    return int((node.data / "supervisor.pid").read_text())


def running(node) -> bool:
    return lock_held(node.data / "supervisor.lock") or lock_held(node.data / "daemon.lock")


def running_release(node) -> str:
    assert lock_held(node.data / "supervisor.lock") and lock_held(node.data / "daemon.lock")
    return json.loads((node.data / "state.json").read_text())["release"]


def test_supervised_install_keeps_running_after_the_terminal_closes(supervised, capsys):
    assert supervised.install() == 0
    assert running_release(supervised) == str(supervised.release)
    pid = supervisor_pid(supervised)
    assert os.getsid(pid) == pid != os.getsid(0)
    script = supervised.data / "supervise.sh"
    assert script.stat().st_mode & 0o777 == 0o700
    assert str(script) in capsys.readouterr().out  # 开机自启要由宿主机托管这个脚本
    assert "placeholder daemon" in (supervised.data / "service.log").read_text()
    assert supervised.saved()["service_status"] == "supervised"


def test_supervised_upgrade_restarts_on_the_new_release(supervised, monkeypatch):
    supervised.install()
    before = supervisor_pid(supervised)
    # 用安装时记下的方式，不重新探测。
    manager(monkeypatch, "systemd")
    supervised.upgrade()
    assert running_release(supervised) == supervised.upgraded_release()
    assert supervisor_pid(supervised) != before
    # 旧进程是正常停下的；日志接着写，不冲掉升级之前的。
    assert (supervised.data / "service.log").read_text().splitlines() == [
        "placeholder daemon",
        "placeholder stopped",
        "placeholder daemon",
    ]
    # 脚本里一处都不能还指着旧版本：它迟早被清理，宿主机下次就起不来。
    script = (supervised.data / "supervise.sh").read_text()
    assert supervised.upgraded_release() in script and "release-old" not in script


@pytest.mark.parametrize("traces", ["everything", "script-only", "process-only"])
def test_supervised_uninstall_stops_the_processes(supervised, traces):
    supervised.install()
    script = supervised.data / "supervise.sh"
    if traces != "everything":
        supervised.config.write_text("{broken")
    if traces == "process-only":
        script.unlink()
    if traces == "script-only":
        os.kill(supervisor_pid(supervised), signal.SIGTERM)
        lifecycle.wait_for_unlock(supervised.data / "supervisor.lock", 10, sleep=pause)
    assert supervised.main("--uninstall") == 0
    assert not running(supervised) and not script.exists()
    assert not (supervised.data / "supervisor.pid").exists()
    # 守护进程收到了停止信号，自己收尾后退出。
    assert "placeholder stopped" in (supervised.data / "service.log").read_text()
    if traces == "everything":
        assert supervised.saved()["service_status"] == "uninstalled"


@pytest.mark.parametrize("content", [None, "-1"], ids=["pid-file-missing", "pid-file-invalid"])
def test_a_supervisor_that_cannot_be_located_is_reported(supervised, monkeypatch, capsys, content):
    supervised.install()
    pid_file = supervised.data / "supervisor.pid"
    pid = pid_file.read_text()
    pid_file.unlink() if content is None else pid_file.write_text(content)
    signals = []
    with monkeypatch.context() as patch:
        # 0 和负数会发给整个进程组：真的发出去会连测试进程一起停掉。
        patch.setattr(install_service.os, "kill", lambda target, number: signals.append(target))
        code = supervised.main("--upgrade", str(supervised.bundle), "--sha256", supervised.checksum)
    pid_file.write_text(pid)
    assert code == 1 and signals == []
    assert "请先停止宿主机托管的 supervise.sh 后重试" in capsys.readouterr().err
    # 原来的版本照常在跑，准备好的新版本已清理。
    assert running_release(supervised) == str(supervised.release)
    assert [p.name for p in supervised.data.glob("release-*")] == ["release-old"]


def test_a_leftover_pid_file_does_not_get_another_process_killed(node):
    """监督进程早已退出时，记下的编号可能已经是别人的进程。"""
    with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE) as stranger:
        (node.data / "supervisor.lock").touch()
        (node.data / "supervisor.pid").write_text(str(stranger.pid))
        install_service.stop_service("supervised", node.config)
        stranger.communicate(b"\n")
    assert stranger.returncode == 0


def test_supervisor_of_a_rejected_enrollment_is_stopped(supervised):
    (supervised.data / "reject").touch()
    with pytest.raises(InstallError, match="link expired"):
        supervised.install()
    assert not running(supervised) and not (supervised.data / "supervise.sh").exists()
    assert supervised.is_not_installed()
