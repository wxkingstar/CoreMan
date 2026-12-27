"""换版本出岔子时旧版本怎么留住、怎么如实告诉管理员；命令行参数、互斥锁与服务管理器的识别。

服务的停止、启动由安装用例的夹具换成记录；版本目录、配置、结果文件都是真的。识别服务管理器时
用 PATH 里的假 systemctl / loginctl / launchctl，不碰本机真正的服务。
"""

import fcntl
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from runtime_daemon import install_service, lifecycle
from tests.unit import test_runtime_daemon_install as install_cases

home, systemd, upgradable = install_cases.home, install_cases.systemd, install_cases.upgradable


@pytest.fixture(autouse=True)
def no_daemon_to_wait_for(monkeypatch):
    # 没有真的守护进程会上线：走到「等新版本上线」就当场超时，不等满 2 分钟。
    monkeypatch.setattr(install_service, "UPGRADE_TIMEOUT_SECONDS", 0)


def manage(upgradable, *args) -> int:
    """像运维那样敲管理命令。"""
    return install_service.main(["--config", str(upgradable["config"]), *map(str, args)])


def bundle_args(upgradable, action: str) -> tuple:
    return action, upgradable["bundle"], "--sha256", upgradable["digest"]


def new_releases(upgradable) -> list[Path]:
    return list(upgradable["data"].glob("release-" + upgradable["digest"][:16] + "*"))


def unchanged_install(upgradable) -> bool:
    """只剩原来的两个版本目录，没有半截的新版本，配置仍指向旧版本。"""
    names = {p.name for p in upgradable["data"].iterdir() if p.name.startswith(("rel", "stage"))}
    return names == {"release-old", "release-older"} and (
        install_cases.current_release(upgradable) == upgradable["old"]
    )


@pytest.fixture
def waiting(upgradable, monkeypatch):
    """后台等待进程的替身：只占住切换锁；返回已安排的次数。"""
    handle = (upgradable["data"] / lifecycle.SWITCH_LOCK).open("a")
    arranged: list[str] = []

    def spawn(config_path, release, kind):
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        arranged.append(release.name)

    monkeypatch.setattr(install_service, "spawn_waiter", spawn)
    yield arranged
    handle.close()


# ---------------------------------------------------------------------------
# 新旧版本都没起来、旧服务停不下来、新版本装不好
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("old_version", ["silent", "refused"])
def test_admin_is_told_when_the_old_version_did_not_come_back_either(
    upgradable, monkeypatch, capsys, old_version
):
    # 新版本等不到上线；旧版本要么也没动静，要么服务都拉不起来。
    starts: list[str] = []

    def start(kind, path):
        starts.append(install_cases.current_release(upgradable).name)
        if old_version == "refused" and starts[-1] == "release-old":
            raise subprocess.CalledProcessError(1, ["systemctl", "--user", "restart"])

    monkeypatch.setattr(install_service, "start_service", start)
    assert manage(upgradable, *bundle_args(upgradable, "--upgrade")) == 1
    message = capsys.readouterr().err
    assert "已切回 release-old 但尚未确认上线" in message and "runtime.log" in message
    assert "已回滚" not in message
    # 旧版本确实又启动过一次，新版本目录不留着占地方。
    assert len(starts) == 2 and starts[-1] == "release-old"
    assert unchanged_install(upgradable)
    # 平台和 --status 看到的结果同样不说「已回滚」。
    report = lifecycle.switch_report(upgradable["data"])
    assert report["outcome"] == "failed"
    assert "尚未确认上线" in report["detail"] and "已回滚" not in report["detail"]
    assert manage(upgradable, "--status") == 0
    assert "尚未确认上线" in capsys.readouterr().out


def test_a_service_that_will_not_stop_keeps_the_old_version(upgradable, monkeypatch, capsys):
    def stop(kind, path, *args):
        lifecycle.wait_for_unlock(path.parent / "daemon.lock", 0)

    monkeypatch.setattr(install_service, "stop_service", stop)
    with (upgradable["data"] / "daemon.lock").open("a") as daemon:
        fcntl.flock(daemon, fcntl.LOCK_EX)
        assert manage(upgradable, *bundle_args(upgradable, "--upgrade")) == 1
    assert "未能在限定时间内退出" in capsys.readouterr().err
    assert unchanged_install(upgradable)
    # 新版本从头到尾没有登记成服务。
    assert not [
        name for kind, name in upgradable["events"] if kind == "write" and "old" not in name
    ]


@pytest.mark.parametrize("action", ["--upgrade", "--prepare"])
def test_a_release_that_cannot_be_installed_leaves_nothing_behind(
    upgradable, monkeypatch, capsys, action
):
    def offline_wheels_missing(release):
        (release / ".venv/bin").mkdir(parents=True)
        raise subprocess.CalledProcessError(1, ["python", "-m", "pip", "install"])

    monkeypatch.setattr(lifecycle, "create_venv", offline_wheels_missing)
    assert manage(upgradable, *bundle_args(upgradable, action)) == 1
    message = capsys.readouterr().err
    assert "新版本准备失败" in message and "服务未受影响" in message
    assert "python -m pip 退出码 1" in message
    assert not upgradable["events"] and unchanged_install(upgradable)
    assert lifecycle.read_prepared(upgradable["data"]) is None


# ---------------------------------------------------------------------------
# 空闲时切换：助理专用实例
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("assistant_only", "idle_switch", "arranged"),
    [(True, False, False), (True, True, True), (False, False, True)],
    ids=["old-assistant", "new-assistant", "old-ordinary"],
)
def test_old_assistant_nodes_are_not_switched_while_someone_may_be_using_them(
    upgradable, waiting, capsys, assistant_only, idle_switch, arranged
):
    """旧版助理节点不会自己让位，后台也看不出它有没有在途的轮次，只能让运维挑时间升级。"""
    config, data = upgradable["config"], upgradable["data"]
    config.write_text(
        json.dumps({**json.loads(config.read_text()), "assistant_only": assistant_only})
    )
    # 旧版守护进程的状态文件里没有 idle_switch 这一项。
    install_cases.write_state(
        upgradable, online=True, **({"idle_switch": True} if idle_switch else {})
    )
    assert manage(upgradable, *bundle_args(upgradable, "--prepare")) == 0
    capsys.readouterr()

    code = manage(upgradable, "--activate")
    output = capsys.readouterr()
    assert (code == 0) is arranged and bool(waiting) is arranged
    assert lifecycle.pending_path(data).exists() is arranged
    if not arranged:
        assert "不支持空闲切换" in output.err and "--upgrade" in output.err
    # 准备好的版本还在，被拒绝之后可以直接改用 --upgrade。
    assert lifecycle.read_prepared(data) in new_releases(upgradable)


# ---------------------------------------------------------------------------
# 命令行参数各自做什么
# ---------------------------------------------------------------------------


def test_prepare_on_the_command_line_does_not_touch_the_service(upgradable, monkeypatch, capsys):
    monkeypatch.chdir(upgradable["bundle"].parent)
    relative = Path(upgradable["bundle"].name)
    assert manage(upgradable, "--prepare", relative, "--sha256", upgradable["digest"]) == 0
    assert "服务未受影响" in capsys.readouterr().out
    assert not upgradable["events"]
    assert install_cases.current_release(upgradable) == upgradable["old"]
    assert [lifecycle.read_prepared(upgradable["data"])] == new_releases(upgradable)


def test_upgrade_on_the_command_line_switches_at_once(upgradable, monkeypatch, capsys):
    monkeypatch.setattr(install_service, "wait_online", lambda *args, **kwargs: None)
    assert manage(upgradable, *bundle_args(upgradable, "--upgrade")) == 0
    assert "升级完成" in capsys.readouterr().out
    assert [e[0] for e in upgradable["events"]] == ["stop", "write", "start"]
    assert [install_cases.current_release(upgradable)] == new_releases(upgradable)


@pytest.mark.parametrize("action", ["--upgrade", "--prepare"])
def test_the_given_checksum_is_the_one_that_counts(upgradable, capsys, action):
    # 同目录的 .sha256 是对的，但运维给了另一个值：以他给的为准，拒绝安装。
    sidecar = upgradable["bundle"].with_name(upgradable["bundle"].name + ".sha256")
    sidecar.write_text(upgradable["digest"])
    assert manage(upgradable, action, upgradable["bundle"], "--sha256", "0" * 64) == 1
    assert "校验失败" in capsys.readouterr().err
    assert not upgradable["events"] and unchanged_install(upgradable)


def test_activate_on_the_command_line_arranges_the_switch(upgradable, waiting, capsys):
    assert manage(upgradable, "--activate") == 0
    assert "没有准备好的新版本" in capsys.readouterr().out and not waiting
    manage(upgradable, *bundle_args(upgradable, "--prepare"))
    assert manage(upgradable, "--activate") == 0
    assert "已安排" in capsys.readouterr().out
    assert waiting == [new_releases(upgradable)[0].name]
    assert lifecycle.switch_report(upgradable["data"])["outcome"] == "waiting"
    assert not upgradable["events"]


def test_await_idle_on_the_command_line_performs_the_switch(upgradable, monkeypatch):
    # 后台进程就是用这个参数启动的；它不生效，安排好的切换永远不会发生。
    monkeypatch.setattr(install_service, "wait_online", lambda *args, **kwargs: None)
    monkeypatch.setattr(install_service, "redirect_output", lambda path: None)
    data = upgradable["data"]
    manage(upgradable, *bundle_args(upgradable, "--prepare"))
    [release] = new_releases(upgradable)
    now = time.time()
    lifecycle.pending_path(data).write_text(
        json.dumps({"requested_at": now, "deadline": now + 3600})
    )
    # 守护进程已经让位（时间写在后面，等待进程一看就算数）。
    (data / "state.json").write_text(
        json.dumps({"online": False, "idle_switch": True, "leaving": True, "updated_at": now + 60})
    )
    assert manage(upgradable, "--await-idle") == 0
    assert install_cases.current_release(upgradable) == release
    assert [e[0] for e in upgradable["events"]] == ["stop", "write", "start"]
    assert lifecycle.switch_report(data) == {"outcome": "switched", "detail": ""}


# ---------------------------------------------------------------------------
# 安装、升级、卸载互斥
# ---------------------------------------------------------------------------


def snapshot(root: Path) -> dict[str, bytes | None]:
    return {
        str(path.relative_to(root)): path.read_bytes() if path.is_file() else None
        for path in root.rglob("*")
    }


@pytest.mark.parametrize("action", ["--upgrade", "--prepare", "--activate", "--uninstall", "purge"])
def test_only_one_command_changes_the_install_at_a_time(home, upgradable, systemd, capsys, action):
    data = upgradable["data"]
    commands = {
        "--upgrade": bundle_args(upgradable, "--upgrade"),
        "--prepare": bundle_args(upgradable, "--prepare"),
        "purge": ("--uninstall", "--purge"),
    }
    with lifecycle.install_lock(data):  # 例如后台等到了空闲，正在切换
        before = snapshot(data)
        assert manage(upgradable, *commands.get(action, (action,))) == 1
        assert snapshot(data) == before
    assert "正在进行" in capsys.readouterr().err
    assert not upgradable["events"] and not systemd.calls


# ---------------------------------------------------------------------------
# 识别服务管理器：能不能开机自启、launchd 用哪个域
# ---------------------------------------------------------------------------


@pytest.fixture
def node(tmp_path, home, monkeypatch):
    """一台装好配置、尚未注册服务的节点；PATH 上只有用例放进去的命令。"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "sh").symlink_to("/bin/sh")
    monkeypatch.setenv("PATH", str(bin_dir))
    release = tmp_path / "release-a"
    python = release / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\necho "$2" > "{tmp_path}/started"\n')
    python.chmod(0o755)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"release": str(release)}))
    # 守护进程上线后会写的状态。
    (tmp_path / "state.json").write_text(
        json.dumps({"online": True, "updated_at": time.time() + 60})
    )

    class Node:
        log = tmp_path / "commands.log"
        started = tmp_path / "started"

        def system(self, name):
            uname = os.uname_result((name, "node", "1", "1", "x86_64"))
            monkeypatch.setattr(install_service.os, "uname", lambda: uname)

        def tool(self, name, body=""):
            path = bin_dir / name
            path.write_text(f'#!/bin/sh\necho "{name} $*" >> "{self.log}"\n{body}\n')
            path.chmod(0o755)

        def register(self) -> str:
            assert install_service.main(["--config", str(config), "--register"]) == 0
            return json.loads(config.read_text())["service_status"]

        def commands(self) -> list[str]:
            return self.log.read_text().splitlines()

    return Node()


@pytest.mark.parametrize(
    ("loginctl", "status", "warned"),
    [
        ("echo yes", "systemd-user", False),
        ("echo no", "systemd-user-session", True),
        (None, "systemd-user-session", True),
    ],
    ids=["linger", "no-linger", "no-loginctl"],
)
def test_linux_nodes_that_will_not_start_at_boot_are_pointed_out(
    node, capsys, loginctl, status, warned
):
    node.system("Linux")
    node.tool("systemctl")
    if loginctl is not None:
        node.tool("loginctl", loginctl)
    assert node.register() == status
    assert ("linger" in capsys.readouterr().out) is warned
    commands = node.commands()
    assert "systemctl --user enable coreman-runtime" in commands
    assert "systemctl --user restart coreman-runtime" in commands
    if loginctl is not None:
        assert f"loginctl show-user {os.getuid()} -p Linger --value" in commands


@pytest.mark.parametrize(
    "systemctl",
    [None, 'case "$*" in *show-environment*) exit 1;; esac'],
    ids=["no-systemd", "no-user-session"],
)
def test_linux_without_a_user_service_manager_runs_the_supervisor(node, capsys, systemctl):
    # 没装 systemd，或装了但没有用户会话（容器、chroot）：都改用自带的监督进程。
    node.system("Linux")
    if systemctl is not None:
        node.tool("systemctl", systemctl)
    assert node.register() == "supervised"
    assert "supervise.sh" in capsys.readouterr().out
    deadline = time.monotonic() + 10
    while not node.started.exists() or not node.started.read_text():
        assert time.monotonic() < deadline, "监督进程没有启动"
        time.sleep(0.02)
    assert node.started.read_text().strip() == "runtime_daemon.supervisor"


@pytest.mark.parametrize(
    ("graphical", "domain"), [(True, "gui"), (False, "user")], ids=["desktop", "headless"]
)
def test_mac_service_goes_into_the_domain_that_exists(node, graphical, domain):
    # 没有图形登录的 Mac 没有 gui 域，注册进去会失败，要改用 user 域。
    node.system("Darwin")
    uid = os.getuid()
    node.tool(
        "launchctl",
        f'case "$*" in\n'
        f'"print gui/{uid}") exit {0 if graphical else 113};;\n'
        f'"print {domain}/{uid}/{lifecycle.LAUNCHD_LABEL}") echo "pid = 4242";;\n'
        f"esac",
    )
    assert node.register() == "launchd"
    plist = install_service.launchd_plist_path()
    assert plist.is_file()
    assert f"launchctl bootstrap {domain}/{uid} {plist}" in node.commands()
    assert not [line for line in node.commands() if "kickstart" in line]
