"""Install, upgrade and uninstall without touching the developer's real services.

Service managers are replaced by recorders; ``install.sh`` runs for real against a fake
HTTPS server with a stub ``install_service`` and a symlinked ``$HOME``.
"""

import base64
import contextlib
import fcntl
import hashlib
import json
import os
import plistlib
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from runtime_daemon import install_service, lifecycle, supervisor
from runtime_daemon.lifecycle import EXIT_CONFIG, FatalConfigError, InstallError
from tests.unit.runtime_daemon_support import https_server, make_bundle, make_pki, release_files

ROOT = Path(__file__).resolve().parents[2]


class Recorder:
    """Stands in for ``subprocess.run``; commands containing a word in ``fail`` fail."""

    def __init__(self, fail=()):
        self.calls: list[list[str]] = []
        self.fail = set(fail)

    def __call__(self, command, check=False, **kwargs):
        self.calls.append([str(x) for x in command])
        if check and self.fail.intersection(map(str, command)):
            raise subprocess.CalledProcessError(1, command)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    def ran(self, *words):
        return any(all(word in call for word in words) for call in self.calls)


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    return path


@pytest.fixture
def systemd(monkeypatch):
    recorder = Recorder()
    monkeypatch.setattr(install_service.subprocess, "run", recorder)
    monkeypatch.setattr(install_service, "detect_manager", lambda: "systemd")
    monkeypatch.setattr(install_service, "systemd_status", lambda: "systemd-user")
    return recorder


def staged_config(tmp_path, **extra):
    path = tmp_path / "stage-config.json"
    path.write_text(json.dumps({"release": str(tmp_path / "release-a"), "path": "/bin", **extra}))
    return path


# ---------------------------------------------------------------------------
# Service definitions
# ---------------------------------------------------------------------------


def test_service_definitions_do_not_restart_configuration_errors(tmp_path):
    cfg = {"release": "/srv/rt/release-1", "path": "/usr/bin"}
    unit = install_service.systemd_unit(cfg, tmp_path / "config.json")
    assert f"RestartPreventExitStatus={EXIT_CONFIG}" in unit
    assert "Restart=on-failure" in unit
    plist = install_service.launchd_definition(cfg, tmp_path / "config.json")
    assert plist["KeepAlive"] == {"SuccessfulExit": False}
    assert plist["StandardErrorPath"].endswith("service.log")
    assert plistlib.loads(plistlib.dumps(plist))["ProgramArguments"][0].startswith(cfg["release"])
    assert lifecycle.fatal_exit_status("launchd") == 0
    assert lifecycle.fatal_exit_status("systemd-user") == EXIT_CONFIG


class LaunchctlRecorder(Recorder):
    """``launchctl print`` reports ``pid`` only after the given number of probes (None: never)."""

    def __init__(self, running_after=None):
        super().__init__()
        self.running_after = running_after
        self.probes = 0

    def __call__(self, command, check=False, **kwargs):
        super().__call__(command, check=check, **kwargs)
        if list(map(str, command[:2])) == ["launchctl", "print"] and "/" in str(command[2]):
            self.probes += 1
            if self.running_after is not None and self.probes > self.running_after:
                stdout = "com.example = {\n\tstate = running\n\tpid = 4242\n}\n"
                return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")
            stopped = "\tstate = not running\n"
            return subprocess.CompletedProcess(command, 0, stdout=stopped, stderr="")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")


@pytest.fixture
def launchd(home, monkeypatch):
    monkeypatch.setattr(install_service, "launchd_domain", lambda: "gui/501")

    def use(recorder):
        monkeypatch.setattr(install_service.subprocess, "run", recorder)
        return recorder

    return use


def test_launchd_start_does_not_kickstart_a_running_job(tmp_path, launchd):
    recorder = launchd(LaunchctlRecorder(running_after=1))
    install_service.start_service("launchd", tmp_path / "config.json")
    assert recorder.ran("launchctl", "bootstrap", "gui/501")
    assert not recorder.ran("launchctl", "kickstart")


def test_launchd_start_kickstarts_a_job_launchd_left_stopped(
    tmp_path, launchd, monkeypatch, capsys
):
    monkeypatch.setattr(install_service, "LAUNCHD_START_GRACE_SECONDS", 0)
    recorder = launchd(LaunchctlRecorder(running_after=None))
    install_service.start_service("launchd", tmp_path / "config.json")
    kick = [c for c in recorder.calls if c[:2] == ["launchctl", "kickstart"]]
    assert kick == [["launchctl", "kickstart", f"gui/501/{lifecycle.LAUNCHD_LABEL}"]]
    assert "kickstart" in capsys.readouterr().err


def test_systemd_working_directory_is_not_quoted(tmp_path):
    # systemd 不解析 WorkingDirectory= 的引号，带引号时报 "path is not absolute" 并拒绝整个 unit。
    unit = install_service.systemd_unit({"release": "/srv/rt/50%/release-1"}, tmp_path / "c.json")
    assert "WorkingDirectory=/srv/rt/50%%/release-1\n" in unit


def test_supervisor_stops_when_the_daemon_reports_a_configuration_error(tmp_path, monkeypatch):
    release = tmp_path / "release"
    python = release / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text(f"#!/bin/sh\nexit {EXIT_CONFIG}\n")
    python.chmod(0o700)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"release": str(release)}))
    monkeypatch.setattr(supervisor.signal, "signal", lambda *args: None)
    assert supervisor.main(["--config", str(config)]) == EXIT_CONFIG
    assert not (tmp_path / "supervisor.pid").exists()


# ---------------------------------------------------------------------------
# Management command
# ---------------------------------------------------------------------------

ECHO_INSTALL_SERVICE = """
import json, os, sys
def main():
    print(json.dumps({"argv": sys.argv, "cwd": os.getcwd(), "module": __file__}))
    return 0
"""


def fake_release(path: Path, install_service_source: str) -> Path:
    (path / "runtime_daemon").mkdir(parents=True)
    (path / "runtime_daemon/__init__.py").write_text("")
    (path / "runtime_daemon/install_service.py").write_text(install_service_source)
    python = path / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    return path


def test_manage_command_ignores_the_callers_directory(tmp_path):
    data = tmp_path / "coreman runtime"
    release = fake_release(data / "release-a", ECHO_INSTALL_SERVICE)
    config = data / "config.json"
    command = lifecycle.write_manage_command(config, release)
    assert command == data / "bin/coreman-runtime"
    assert command.stat().st_mode & 0o777 == 0o700
    # A checkout in the current directory must not shadow the release's module.
    fake_release(tmp_path / "checkout", "raise SystemExit('shadowed')")
    env = {**os.environ, "PYTHONPATH": str(tmp_path / "checkout")}

    def run(*args):
        result = subprocess.run(
            [str(command), *args],
            cwd=tmp_path / "checkout",
            env=env,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    upgrade = run("--upgrade", "bundle.tar.gz")
    assert upgrade["module"] == str(release / "runtime_daemon/install_service.py")
    assert upgrade["argv"] == [
        "coreman-runtime",
        "--config",
        str(config),
        "--upgrade",
        "bundle.tar.gz",
    ]
    assert upgrade["cwd"] == str(tmp_path / "checkout")
    assert run()["argv"][-1] == "--help"

    before = command.stat().st_mtime_ns
    lifecycle.write_manage_command(config, release)
    assert command.stat().st_mtime_ns == before
    lifecycle.write_manage_command(config, data / "release-b")
    assert "release-b" in command.read_text() and "release-a" not in command.read_text()


def test_manage_command_help_names_itself(tmp_path, capsys):
    with pytest.raises(SystemExit):
        install_service.main(["--help"])
    output = capsys.readouterr().out
    assert "--register" in output and "--retire" not in output and "--replace" in output


# ---------------------------------------------------------------------------
# install
# ---------------------------------------------------------------------------


def test_registration_failure_leaves_no_identity_or_unit(tmp_path, home, systemd):
    systemd.fail = {"enable"}
    config = tmp_path / "config.json"
    with pytest.raises(InstallError, match="服务注册失败"):
        install_service.install(config, staged_config(tmp_path))
    assert not config.exists()
    assert not install_service.systemd_unit_path().exists()
    assert not lifecycle.manage_command_path(config).exists()
    assert systemd.ran("disable", "--now")


def test_rejected_enrollment_during_install_is_rolled_back(tmp_path, home, systemd, monkeypatch):
    def rejected(*args, **kwargs):
        raise FatalConfigError("安装注册被 CoreMan 拒绝（HTTP 410：安装链接已过期）")

    monkeypatch.setattr(install_service, "wait_online", rejected)
    config = tmp_path / "config.json"
    with pytest.raises(InstallError, match="已过期"):
        install_service.install(config, staged_config(tmp_path))
    assert not config.exists() and not install_service.systemd_unit_path().exists()


def test_unconfirmed_install_is_kept_for_a_restart(tmp_path, home, systemd, monkeypatch):
    def slow(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr(install_service, "wait_online", slow)
    config = tmp_path / "config.json"
    code = install_service.install(config, staged_config(tmp_path))
    assert code == install_service.EXIT_NOT_CONFIRMED
    assert json.loads(config.read_text())["service_status"] == "systemd-user"
    assert config.stat().st_mode & 0o777 == 0o600
    assert install_service.systemd_unit_path().exists()
    assert systemd.ran("restart", "coreman-runtime")
    assert str(tmp_path / "release-a") in lifecycle.manage_command_path(config).read_text()


def test_install_never_overwrites_an_identity(tmp_path, home, systemd):
    config = tmp_path / "config.json"
    config.write_text('{"node_id": "existing"}')
    with pytest.raises(InstallError, match="本机已安装"):
        install_service.install(config, staged_config(tmp_path))
    assert json.loads(config.read_text()) == {"node_id": "existing"}
    assert not systemd.calls


# ---------------------------------------------------------------------------
# upgrade
# ---------------------------------------------------------------------------


@pytest.fixture
def upgradable(tmp_path, monkeypatch):
    data = tmp_path / "coreman-runtime"
    old = data / "release-old"
    older = data / "release-older"
    for path in (old, older):
        path.mkdir(parents=True)
    config = data / "config.json"
    config.write_text(
        json.dumps({"release": str(old), "service_status": "systemd-user", "node_id": "n"})
    )
    bundle = tmp_path / "coreman-runtime-linux-amd64.tar.gz"
    bundle.write_bytes(make_bundle(release_files()))
    digest = hashlib.sha256(bundle.read_bytes()).hexdigest()

    def fake_venv(release):
        python = release / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        python.symlink_to(sys.executable)

    events: list[tuple] = []
    monkeypatch.setattr(lifecycle, "create_venv", fake_venv)
    monkeypatch.setattr(
        install_service, "stop_service", lambda kind, path, *a: events.append(("stop", kind))
    )
    monkeypatch.setattr(
        install_service, "start_service", lambda kind, path: events.append(("start", kind))
    )
    monkeypatch.setattr(
        install_service,
        "write_service",
        lambda kind, cfg, path: events.append(("write", Path(cfg["release"]).name)),
    )
    return {
        "config": config,
        "bundle": bundle,
        "digest": digest,
        "old": old,
        "older": older,
        "events": events,
        "data": data,
    }


def test_upgrade_switches_release_and_keeps_one_previous(upgradable, monkeypatch):
    monkeypatch.setattr(install_service, "wait_online", lambda *args, **kwargs: None)
    install_service.upgrade(upgradable["config"], upgradable["bundle"], upgradable["digest"])
    release = Path(json.loads(upgradable["config"].read_text())["release"])
    assert release.name.startswith("release-" + upgradable["digest"][:16])
    assert (release / "runtime_daemon/bin/runtime-claude").exists()
    assert upgradable["old"].exists() and not upgradable["older"].exists()
    assert [e[0] for e in upgradable["events"]] == ["stop", "write", "start"]
    assert str(release) in lifecycle.manage_command_path(upgradable["config"]).read_text()
    assert not list(upgradable["data"].glob("stage-*"))


def test_failed_upgrade_rolls_back_to_the_previous_release(upgradable, monkeypatch):
    outcomes = iter([TimeoutError("not online"), None])

    def wait(*args, **kwargs):
        outcome = next(outcomes)
        if outcome:
            raise outcome

    monkeypatch.setattr(install_service, "wait_online", wait)
    with pytest.raises(InstallError, match="已回滚到 release-old"):
        install_service.upgrade(upgradable["config"], upgradable["bundle"], upgradable["digest"])
    assert json.loads(upgradable["config"].read_text())["release"] == str(upgradable["old"])
    assert not list(upgradable["data"].glob("release-" + upgradable["digest"][:16] + "*"))
    writes = [e[1] for e in upgradable["events"] if e[0] == "write"]
    assert writes[0].startswith("release-" + upgradable["digest"][:16])
    assert writes[-1] == "release-old"
    command = lifecycle.manage_command_path(upgradable["config"]).read_text()
    assert str(upgradable["old"]) in command and upgradable["digest"][:16] not in command


@pytest.mark.parametrize("recovers", [True, False])
def test_an_upgrade_given_up_while_stopping_brings_the_old_service_back(
    upgradable, monkeypatch, recovers
):
    """停止信号已经发出：旧服务晚一点退出后没人再启动它，不能留下一台停着的节点。"""
    events = upgradable["events"]

    def stop(kind, path, *args):
        events.append(("stop", kind))
        if not recovers or events.count(("stop", kind)) == 1:
            raise InstallError("Runtime 进程未能在限定时间内退出：daemon.lock")

    monkeypatch.setattr(install_service, "stop_service", stop)
    monkeypatch.setattr(install_service, "wait_online", lambda *args, **kwargs: None)
    with pytest.raises(InstallError) as error:
        install_service.upgrade(upgradable["config"], upgradable["bundle"], upgradable["digest"])
    if recovers:
        assert events[-2:] == [("write", "release-old"), ("start", "systemd")]
        assert "release-old 已重新启动" in str(error.value)
    else:
        assert "旧服务可能已停止" in str(error.value)
    assert json.loads(upgradable["config"].read_text())["release"] == str(upgradable["old"])
    assert {p.name for p in upgradable["data"].glob("release-*")} == {
        "release-old",
        "release-older",
    }


def test_upgrade_checks_the_bundle_before_touching_the_service(upgradable):
    with pytest.raises(InstallError, match="校验失败"):
        install_service.upgrade(upgradable["config"], upgradable["bundle"], "0" * 64)
    assert not upgradable["events"]
    assert sorted(p.name for p in upgradable["data"].glob("release-*")) == [
        "release-old",
        "release-older",
    ]


def test_upgrade_aborts_when_the_new_drivers_cannot_run(upgradable, monkeypatch):
    files = release_files()
    files["runtime_daemon/bin/runtime-codex"] = ("#!/bin/sh\nexit 1\n", 0o755)
    upgradable["bundle"].write_bytes(make_bundle(files))
    digest = hashlib.sha256(upgradable["bundle"].read_bytes()).hexdigest()
    with pytest.raises(InstallError, match="自检失败"):
        install_service.upgrade(upgradable["config"], upgradable["bundle"], digest)
    assert not upgradable["events"]
    assert not list(upgradable["data"].glob("release-" + digest[:16] + "*"))


def versioned_bundle(directory: Path, digest: str) -> Path:
    files = release_files()
    files["SOURCE-MANIFEST.json"] = (json.dumps({"source_digest": digest}), 0o644)
    bundle = directory / f"{digest}.tar.gz"
    bundle.write_bytes(make_bundle(files))
    checksum = hashlib.sha256(bundle.read_bytes()).hexdigest()
    (directory / f"{digest}.tar.gz.sha256").write_text(checksum)
    return bundle


def current_release(upgradable) -> Path:
    return Path(json.loads(upgradable["config"].read_text())["release"])


@pytest.fixture
def waiter(upgradable, monkeypatch):
    """Runs the background process in a thread instead of a detached process."""
    threads: list[threading.Thread] = []

    def spawn(config_path, release, kind):
        thread = threading.Thread(target=run_waiter, args=(config_path,))
        thread.start()
        threads.append(thread)

    monkeypatch.setattr(install_service, "wait_online", lambda *args, **kwargs: None)
    monkeypatch.setattr(install_service, "redirect_output", lambda path: None)
    monkeypatch.setattr(install_service, "spawn_waiter", spawn)
    yield threads
    lifecycle.pending_path(upgradable["data"]).unlink(missing_ok=True)
    for thread in threads:
        thread.join(10)


def run_waiter(config_path):
    with contextlib.suppress(InstallError):
        install_service.wait_to_switch(config_path)


@pytest.fixture
def daemon(upgradable):
    """A running daemon: holds daemon.lock and reports that it yields when idle."""
    handle = (upgradable["data"] / "daemon.lock").open("a")
    fcntl.flock(handle, fcntl.LOCK_EX)
    write_state(upgradable, online=True, idle_switch=True)

    class Daemon:
        def leave(self):
            write_state(upgradable, online=False, idle_switch=True, leaving=True)
            time.sleep(0.3)
            self.stop()

        def stop(self):
            fcntl.flock(handle, fcntl.LOCK_UN)

    yield Daemon()
    handle.close()


def write_state(upgradable, **state):
    state["updated_at"] = time.time()
    lifecycle.write_private(upgradable["data"] / "state.json", json.dumps(state))


def last_result(upgradable):
    return lifecycle.read_record(lifecycle.result_path(upgradable["data"]))


def test_several_prepared_versions_need_one_restart(upgradable, tmp_path, waiter, daemon, capsys):
    config, data = upgradable["config"], upgradable["data"]
    for digest in ("v1", "v2", "v2"):
        install_service.prepare(config, versioned_bundle(tmp_path, digest))
    assert "已经准备好" in capsys.readouterr().out
    assert not upgradable["events"] and current_release(upgradable) == upgradable["old"]
    # v1 was replaced; the running release and the older one stay until the switch.
    assert {p.name for p in data.glob("release-*")} == {
        "release-old",
        "release-older",
        lifecycle.read_prepared(data).name,
    }

    assert install_service.activate(config) == 0
    assert install_service.activate(config) == 0  # already waiting
    assert "不重复安排" in capsys.readouterr().out and len(waiter) == 1
    deadline = lifecycle.read_record(lifecycle.pending_path(data))["deadline"]
    assert deadline - time.time() == pytest.approx(3 * 86400, abs=60)
    assert lifecycle.switch_report(data) == {"outcome": "waiting", "detail": ""}

    # A version prepared while waiting is the one the node ends up with; the deadline stays.
    install_service.prepare(config, versioned_bundle(tmp_path, "v3"))
    assert "已在等待空闲" in capsys.readouterr().out
    assert install_service.activate(config) == 0 and len(waiter) == 1
    assert lifecycle.read_record(lifecycle.pending_path(data))["deadline"] == deadline
    install_service.print_status(config)
    assert "等待空闲切换：从" in capsys.readouterr().out
    assert not upgradable["events"]

    daemon.leave()
    waiter[0].join(10)
    assert lifecycle.release_digest(current_release(upgradable)) == "v3"
    assert [e[0] for e in upgradable["events"]] == ["stop", "write", "start"]
    assert upgradable["old"].exists() and not upgradable["older"].exists()
    assert lifecycle.read_prepared(data) is None
    assert last_result(upgradable)["outcome"] == "switched"

    # Nothing left to switch to, and the running version is not prepared again.
    install_service.prepare(config, versioned_bundle(tmp_path, "v3"))
    assert install_service.activate(config) == 0
    assert len(waiter) == 1 and len(upgradable["events"]) == 3


def test_preparing_the_running_version_cancels_the_waiting_switch(
    upgradable, tmp_path, waiter, daemon
):
    (upgradable["old"] / "SOURCE-MANIFEST.json").write_text(json.dumps({"source_digest": "v1"}))
    install_service.prepare(upgradable["config"], versioned_bundle(tmp_path, "v2"))
    prepared = lifecycle.read_prepared(upgradable["data"])
    install_service.activate(upgradable["config"])
    install_service.prepare(upgradable["config"], versioned_bundle(tmp_path, "v1"))
    assert lifecycle.read_prepared(upgradable["data"]) is None and not prepared.exists()
    waiter[0].join(10)
    assert not waiter[0].is_alive() and not upgradable["events"]
    assert lifecycle.switch_report(upgradable["data"]) is None


def test_failed_switch_rolls_back_and_is_reported(
    upgradable, tmp_path, waiter, daemon, monkeypatch
):
    outcomes = iter([TimeoutError("not online"), None])

    def wait(*args, **kwargs):
        outcome = next(outcomes)
        if outcome:
            raise outcome

    monkeypatch.setattr(install_service, "wait_online", wait)
    install_service.prepare(upgradable["config"], versioned_bundle(tmp_path, "v1"))
    install_service.activate(upgradable["config"])
    daemon.leave()
    waiter[0].join(10)
    assert current_release(upgradable) == upgradable["old"]
    assert lifecycle.read_prepared(upgradable["data"]) is None
    report = lifecycle.switch_report(upgradable["data"])
    assert report["outcome"] == "failed" and "已回滚" in report["detail"]


def test_a_daemon_started_again_at_once_is_still_replaced(upgradable, tmp_path, waiter, daemon):
    """launchd does not pause before it restarts the daemon: daemon.lock never looks free."""
    install_service.prepare(upgradable["config"], versioned_bundle(tmp_path, "v1"))
    install_service.activate(upgradable["config"])
    write_state(upgradable, online=False, idle_switch=True, leaving=True)
    waiter[0].join(10)
    assert [e[0] for e in upgradable["events"]] == ["stop", "write", "start"]
    assert last_result(upgradable)["outcome"] == "switched"


def test_a_daemon_back_at_work_is_waited_for_again(upgradable, tmp_path, waiter, daemon):
    install_service.prepare(upgradable["config"], versioned_bundle(tmp_path, "v1"))
    install_service.activate(upgradable["config"])
    with lifecycle.install_lock(upgradable["data"]):  # another command is running
        write_state(upgradable, online=False, idle_switch=True, leaving=True)
        time.sleep(1.5)
        write_state(upgradable, online=True, idle_switch=True, leaving=False)
    time.sleep(1.5)
    assert not upgradable["events"] and waiter[0].is_alive()
    daemon.leave()
    waiter[0].join(10)
    assert last_result(upgradable)["outcome"] == "switched"


def test_a_switch_that_cannot_begin_is_reported_and_not_repeated(
    upgradable, tmp_path, waiter, daemon, monkeypatch
):
    install_service.prepare(upgradable["config"], versioned_bundle(tmp_path, "v1"))
    install_service.activate(upgradable["config"])

    def busy(*args, **kwargs):
        raise InstallError("另一个安装、升级或卸载操作正在进行，请稍后重试")

    monkeypatch.setattr(install_service, "install_lock", busy)
    daemon.leave()
    waiter[0].join(10)
    assert not upgradable["events"]
    # The daemon starts another waiting process for as long as the request is there.
    assert not lifecycle.pending_path(upgradable["data"]).exists()
    assert "另一个安装" in lifecycle.switch_report(upgradable["data"])["detail"]


def test_a_switch_without_an_idle_moment_expires(
    upgradable, tmp_path, waiter, daemon, monkeypatch, capsys
):
    monkeypatch.setattr(install_service, "SWITCH_WAIT_SECONDS", 1)
    install_service.prepare(upgradable["config"], versioned_bundle(tmp_path, "v1"))
    install_service.activate(upgradable["config"])
    waiter[0].join(10)
    assert not upgradable["events"] and lifecycle.read_prepared(upgradable["data"])
    assert last_result(upgradable)["outcome"] == "expired"
    capsys.readouterr()
    install_service.main(["--config", str(upgradable["config"]), "--status"])
    assert "到期未切换" in capsys.readouterr().out
    install_service.activate(upgradable["config"])  # can be asked for again
    assert len(waiter) == 2


def test_a_service_stopped_by_hand_is_not_started(upgradable, tmp_path, waiter, daemon):
    install_service.prepare(upgradable["config"], versioned_bundle(tmp_path, "v1"))
    install_service.activate(upgradable["config"])
    write_state(upgradable, online=False, idle_switch=True, leaving=False)
    daemon.stop()
    time.sleep(1.5)
    assert not upgradable["events"] and waiter[0].is_alive()


def test_an_older_daemon_is_replaced_once_its_drivers_are_quiet(
    upgradable, tmp_path, waiter, daemon, monkeypatch
):
    turns = [1]
    monkeypatch.setattr(install_service, "running_turns", lambda: turns[0])
    write_state(upgradable, online=True)
    install_service.prepare(upgradable["config"], versioned_bundle(tmp_path, "v1"))
    install_service.activate(upgradable["config"])
    time.sleep(1.5)
    assert not upgradable["events"]
    turns[0] = 0
    waiter[0].join(10)
    assert lifecycle.release_digest(current_release(upgradable)) == "v1"


def test_activation_is_undone_when_the_waiter_does_not_start(upgradable, tmp_path, monkeypatch):
    monkeypatch.setattr(install_service, "spawn_waiter", lambda *args: None)
    monkeypatch.setattr(install_service, "WAITER_START_SECONDS", 0.1)
    install_service.prepare(upgradable["config"], versioned_bundle(tmp_path, "v1"))
    with pytest.raises(InstallError, match="无法启动后台等待"):
        install_service.activate(upgradable["config"])
    assert not lifecycle.pending_path(upgradable["data"]).exists()


def test_systemd_waiter_runs_outside_the_service(tmp_path, home, systemd):
    install_service.spawn_waiter(tmp_path / "config.json", tmp_path / "release-a", "systemd")
    command = systemd.calls[-1]
    assert command[:2] == ["systemd-run", "--user"] and command[-1] == "--await-idle"
    assert "--unit=coreman-runtime-switch" in command


def test_running_turns_counts_children_of_drivers(monkeypatch):
    listing = """  10     1 /x/runtime_daemon/bin/runtime-claude --socket s
  11    10 claude -p
  12     1 grep /runtime_daemon/bin/runtime-claude
  13    12 other
"""
    monkeypatch.setattr(
        install_service.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, stdout=listing),
    )
    assert install_service.running_turns() == 1


def test_cli_rejects_flag_combinations(capsys):
    with pytest.raises(SystemExit):
        install_service.main(["--purge"])
    with pytest.raises(SystemExit):
        install_service.main(["--uninstall", "--sha256", "0" * 64])
    assert "--purge" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# uninstall
# ---------------------------------------------------------------------------


def test_uninstall_keeps_identity_unless_purged(tmp_path, home, systemd, capsys):
    data = home / ".local/share/coreman-runtime"
    current, stale = data / "release-current", data / "release-stale"
    for path in (current, stale, data / "cli-bin", data / "run", data / "sessions/claude"):
        path.mkdir(parents=True)
    config = data / "config.json"
    config.write_text(
        json.dumps(
            {"node_id": "0123456789", "release": str(current), "service_status": "systemd-user"}
        )
    )
    unit = install_service.systemd_unit_path()
    unit.parent.mkdir(parents=True)
    unit.write_text("[Unit]\n")

    assert install_service.main(["--uninstall", "--config", str(config)]) == 0
    assert systemd.ran("stop", "coreman-runtime") and systemd.ran("disable", "--now")
    assert not unit.exists()
    assert not (data / "cli-bin").exists() and not (data / "run").exists()
    assert current.exists() and not stale.exists() and (data / "sessions/claude").exists()
    assert json.loads(config.read_text())["service_status"] == "uninstalled"
    command = lifecycle.manage_command_path(config)
    assert str(current) in command.read_text()
    assert f"{command} --register" in capsys.readouterr().out

    assert install_service.main(["--uninstall", "--purge", "--config", str(config)]) == 0
    assert not data.exists()


def test_register_restores_the_service_from_the_kept_identity(tmp_path, home, systemd, monkeypatch):
    monkeypatch.setattr(install_service, "wait_online", lambda *args, **kwargs: None)
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps({"release": str(tmp_path / "release-a"), "service_status": "uninstalled"})
    )
    assert install_service.main(["--register", "--config", str(config)]) == 0
    assert json.loads(config.read_text())["service_status"] == "systemd-user"
    assert systemd.ran("enable", "coreman-runtime") and systemd.ran("restart", "coreman-runtime")


def retired_install(home):
    data = home / ".local/share/coreman-runtime"
    for path in (
        data / "release-old/.venv",
        data / "sessions/claude",
        data / "stage-new",
        data / "bin",
    ):
        path.mkdir(parents=True)
    (data / "install.lock").write_text("")
    (data / "runtime.log").write_text("old log")
    config = data / "config.json"
    config.write_text(json.dumps({"node_id": "0123456789", "service_status": "systemd-user"}))
    unit = install_service.systemd_unit_path()
    unit.parent.mkdir(parents=True)
    unit.write_text("[Unit]\n")
    return data, config, unit


def test_retire_stops_the_runtime_and_moves_everything_aside(tmp_path, home, systemd):
    data, config, unit = retired_install(home)
    backup = tmp_path / "coreman-runtime.bak"
    assert install_service.main(["--config", str(config), "--retire", str(backup)]) == 0
    assert systemd.ran("disable", "--now") and not unit.exists()
    assert sorted(p.name for p in data.iterdir()) == ["install.lock", "stage-new"]
    assert json.loads((backup / "config.json").read_text())["node_id"] == "0123456789"
    assert (backup / "runtime.log").read_text() == "old log"
    assert (backup / "release-old/.venv").is_dir() and (backup / "sessions/claude").is_dir()
    assert backup.stat().st_mode & 0o777 == 0o700


def test_retire_moves_nothing_while_the_daemon_still_runs(tmp_path, home, systemd, monkeypatch):
    data, config, _ = retired_install(home)
    # The lock stays held on purpose: give up at once instead of waiting STOP_TIMEOUT_SECONDS.
    wait = install_service.wait_for_unlock
    monkeypatch.setattr(install_service, "wait_for_unlock", lambda path, timeout: wait(path, 0))
    with (data / "daemon.lock").open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        code = install_service.main(["--config", str(config), "--retire", str(tmp_path / "bak")])
    assert code == 1
    assert config.exists() and (data / "runtime.log").exists() and not (tmp_path / "bak").exists()


def test_retire_leaves_the_service_alone_when_no_backup_can_be_made(
    tmp_path, home, systemd, monkeypatch, capsys
):
    # Like a data directory bind-mounted under a read-only ~/.local/share.
    data, config, unit = retired_install(home)
    code = install_service.main(["--config", str(config), "--retire", str(tmp_path / "ro/bak")])
    assert code == 1 and "未改动现有 Runtime" in capsys.readouterr().err
    assert not systemd.calls and unit.exists() and config.exists()

    real_stat = Path.stat

    def other_device(path, *args, **kwargs):
        result = real_stat(path, *args, **kwargs)
        if path.name != "bak":
            return result
        return os.stat_result((*result[:2], result.st_dev + 1, *result[3:]))

    monkeypatch.setattr(Path, "stat", other_device)
    code = install_service.main(["--config", str(config), "--retire", str(tmp_path / "bak")])
    assert code == 1 and "不在同一文件系统" in capsys.readouterr().err
    assert not systemd.calls and unit.exists() and not (tmp_path / "bak").exists()


def test_purge_refuses_directories_that_are_not_an_install(tmp_path, home, systemd):
    stranger = tmp_path / "documents"
    stranger.mkdir()
    (stranger / "notes.txt").write_text("keep")
    code = install_service.main(["--uninstall", "--purge", "--config", str(stranger / "x.json")])
    assert code == 1 and (stranger / "notes.txt").exists()


# ---------------------------------------------------------------------------
# install.sh
# ---------------------------------------------------------------------------

# Registration is faked; --retire runs the real code, which finds no service in the fake $HOME.
STUB_INSTALL_SERVICE = """
import argparse, json, os, pathlib, shutil, sys
if "--retire" in sys.argv:
    from runtime_daemon import real_install_service
    sys.exit(real_install_service.main())
from runtime_daemon.lifecycle import write_manage_command
parser = argparse.ArgumentParser()
parser.add_argument("--config")
parser.add_argument("--staged-config")
parser.add_argument("--register", action="store_true")
args = parser.parse_args()
if args.register:
    print("registered")
    sys.exit(0)
if os.environ.get("FAKE_INSTALL_MODE") == "ok":
    shutil.copy(args.staged_config, args.config)
    release = json.loads(pathlib.Path(args.staged_config).read_text())["release"]
    write_manage_command(pathlib.Path(args.config), pathlib.Path(release))
    sys.exit(0)
print("launchctl bootstrap failed: 5", file=sys.stderr)
sys.exit(1)
"""


def install_script_bundle() -> bytes:
    files = release_files(STUB_INSTALL_SERVICE)
    for name in ("lifecycle.py", "install_service.py"):
        source = (ROOT / "runtime_daemon" / name).read_text()
        files["runtime_daemon/" + name.replace("install_service", "real_install_service")] = (
            source,
            0o644,
        )
    return make_bundle(files)


def test_install_script_retries_cleanly_with_private_ca_and_symlinked_home(tmp_path):
    pki = make_pki(tmp_path / "pki")
    bundle = install_script_bundle()
    digest = hashlib.sha256(bundle).hexdigest()
    real_home = tmp_path / "data-home"
    real_home.mkdir()
    (tmp_path / "home").symlink_to(real_home)
    workspace = (tmp_path / "projects").resolve()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "python3").symlink_to(sys.executable)
    install_dir = real_home.resolve() / ".local/share/coreman-runtime"

    def respond(path):
        if path.endswith("/bundle"):
            return 200, {"X-SHA256": digest, "Content-Type": "application/gzip"}, bundle
        return 404, {}, b""

    def run(mode, *args, **cfg):
        script = (ROOT / "runtime_daemon/install.sh").read_text()
        payload = {
            "api_url": f"https://127.0.0.1:{port}",
            "install_token": "link.token",
            "workspace_root": str(workspace),
            **cfg,
        }
        path = tmp_path / "install.sh"
        path.write_text(
            script.replace(
                "__COREMAN_CONFIG__", base64.b64encode(json.dumps(payload).encode()).decode()
            )
        )
        env = {
            "HOME": str(tmp_path / "home"),
            "PATH": f"{bindir}:/usr/bin:/bin",
            "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
            "FAKE_INSTALL_MODE": mode,
        }
        return subprocess.run(
            ["sh", str(path), *args], env=env, capture_output=True, text=True, timeout=300
        )

    with https_server(pki, respond) as port:
        untrusted = run("ok")
        assert untrusted.returncode != 0 and "私有 CA" in untrusted.stderr
        assert not (install_dir / "config.json").exists()

        failed = run("fail", ca_pem=pki.ca_pem)
        assert failed.returncode != 0, failed.stderr
        assert "服务注册失败，已清理本次安装" in failed.stderr
        assert not (install_dir / "config.json").exists()
        assert not (install_dir / "ca.pem").exists()
        assert not list(install_dir.glob("release-*")) and not list(install_dir.glob("stage-*"))

        (install_dir / "release-interrupted").mkdir()
        installed = run("ok", ca_pem=pki.ca_pem)
        assert installed.returncode == 0, installed.stderr

    config = json.loads((install_dir / "config.json").read_text())
    assert "ca_pem" not in config
    assert config["ca_file"] == str(install_dir / "ca.pem")
    assert (install_dir / "ca.pem").read_text() == pki.ca_pem
    assert (install_dir / "ca.pem").stat().st_mode & 0o777 == 0o600
    release = Path(config["release"])
    assert release.parent == install_dir and (release / ".venv/bin/python").exists()
    assert [p.name for p in install_dir.glob("release-*")] == [release.name]
    assert not list(install_dir.glob("stage-*"))

    again = run("ok", ca_pem=pki.ca_pem)
    assert again.returncode != 0 and "未做任何改动" in again.stderr
    assert "同一平台" in again.stderr and "| sh -s -- --replace" in again.stderr
    assert "--cacert coreman-ca.pem" in again.stderr
    assert f"{install_dir}/bin/coreman-runtime --upgrade" in again.stderr

    def printed(result, marker):
        return next(line.strip() for line in result.stderr.splitlines() if marker in line)

    # Every printed command must work from any directory, not only from inside the release.
    upgrade = printed(again, "--upgrade")
    assert (
        subprocess.run(
            ["sh", "-c", upgrade.split(" --upgrade")[0] + " --help"],
            cwd=tmp_path,
            capture_output=True,
        ).returncode
        == 0
    )

    (install_dir / "config.json").write_text(
        json.dumps({**config, "service_status": "uninstalled"})
    )
    uninstalled = run("ok", ca_pem=pki.ca_pem)
    assert f"{install_dir}/bin/coreman-runtime --register" in uninstalled.stderr

    # Installs from before bin/coreman-runtime get a command that changes into the release.
    shutil.rmtree(install_dir / "bin")
    legacy = run("ok", ca_pem=pki.ca_pem)
    assert "恢复原节点" in legacy.stderr
    restore = printed(legacy, "runtime_daemon.install_service")
    assert restore.startswith("cd ") and restore.endswith("-m runtime_daemon.install_service")
    assert (
        subprocess.run(
            ["sh", "-c", restore + " --help"], cwd=tmp_path, capture_output=True
        ).returncode
        == 0
    )

    shutil.rmtree(release)
    broken = run("ok", ca_pem=pki.ca_pem)
    assert (
        broken.returncode != 0 and "--replace" in broken.stderr and "--upgrade" not in broken.stderr
    )


def test_install_script_replace_backs_up_the_existing_runtime(tmp_path):
    pki = make_pki(tmp_path / "pki")
    bundle = install_script_bundle()
    digest = hashlib.sha256(bundle).hexdigest()
    home = tmp_path / "home"
    home.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "python3").symlink_to(sys.executable)
    install_dir = home.resolve() / ".local/share/coreman-runtime"

    def respond(path):
        if "expired" in path:
            return 410, {}, b""
        if path.endswith("/bundle"):
            return 200, {"X-SHA256": digest, "Content-Type": "application/gzip"}, bundle
        return 404, {}, b""

    def run(mode, *args, token="link.token"):
        payload = {
            "api_url": f"https://127.0.0.1:{port}",
            "install_token": token,
            "workspace_root": str(tmp_path / "projects"),
            "ca_pem": pki.ca_pem,
        }
        path = tmp_path / "install.sh"
        path.write_text(
            (ROOT / "runtime_daemon/install.sh")
            .read_text()
            .replace("__COREMAN_CONFIG__", base64.b64encode(json.dumps(payload).encode()).decode())
        )
        env = {
            "HOME": str(home),
            "PATH": f"{bindir}:/usr/bin:/bin",
            "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
            "FAKE_INSTALL_MODE": mode,
        }
        return subprocess.run(
            ["sh", str(path), *args], env=env, capture_output=True, text=True, timeout=300
        )

    def backups():
        return sorted(install_dir.parent.glob("coreman-runtime.bak-*"))

    # The previous runtime: another platform's identity plus sessions and logs.
    install_dir.mkdir(parents=True)
    old_config = {"api_url": "http://localhost:8081", "node_id": "old-node-id"}
    (install_dir / "config.json").write_text(json.dumps(old_config))
    (install_dir / "sessions").mkdir()
    (install_dir / "runtime.log").write_text("old log")

    with https_server(pki, respond) as port:
        assert run("ok", "--force").returncode != 0

        expired = run("ok", "--replace", token="expired.token")
        assert expired.returncode != 0 and "安装包下载失败" in expired.stderr
        assert json.loads((install_dir / "config.json").read_text()) == old_config
        assert not backups()

        failed = run("fail", "--replace")
        assert failed.returncode != 0 and "服务注册失败" in failed.stderr
        assert "要恢复原 Runtime" in failed.stderr
        assert not (install_dir / "config.json").exists()
        [backup] = backups()
        assert json.loads((backup / "config.json").read_text()) == old_config
        assert (backup / "runtime.log").read_text() == "old log"

        restore = next(line.strip() for line in failed.stderr.splitlines() if "&& mv " in line)
        assert subprocess.run(["sh", "-c", restore], capture_output=True).returncode == 0
        assert json.loads((install_dir / "config.json").read_text()) == old_config
        assert not backups()

        replaced = run("ok", "--replace")
        assert replaced.returncode == 0, replaced.stderr
        assert "已替换原 Runtime" in replaced.stdout and "http://localhost:8081" in replaced.stdout

    config = json.loads((install_dir / "config.json").read_text())
    assert config["api_url"].startswith("https://127.0.0.1:") and "node_id" not in config
    assert (install_dir / "ca.pem").read_text() == pki.ca_pem
    assert (install_dir / "bin/coreman-runtime").is_file()
    [backup] = backups()
    assert json.loads((backup / "config.json").read_text()) == old_config
    assert (backup / "sessions").is_dir() and not (install_dir / "runtime.log").exists()
    assert (backup / "install.lock").exists() is False


def run_install_script(tmp_path, *args):
    """只跑到参数与用户核对：用不存在的平台地址，后面一步下载必然失败。"""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    payload = {
        "api_url": "https://127.0.0.1:1",
        "install_token": "link.token",
        "workspace_root": str(tmp_path / "projects"),
    }
    path = tmp_path / "install.sh"
    path.write_text(
        (ROOT / "runtime_daemon/install.sh")
        .read_text()
        .replace("__COREMAN_CONFIG__", base64.b64encode(json.dumps(payload).encode()).decode())
    )
    env = {
        "HOME": str(home),
        "PATH": os.environ["PATH"],
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
    }
    return subprocess.run(
        ["sh", str(path), *args], env=env, capture_output=True, text=True, timeout=120
    )


def test_expect_uid_refuses_the_wrong_user_before_touching_anything(tmp_path):
    result = run_install_script(tmp_path, f"--expect-uid={os.getuid() + 1}")
    assert result.returncode != 0 and "--expect-uid" in result.stderr
    assert "没有做任何改动" in result.stderr
    assert not (tmp_path / "projects").exists()
    assert not (tmp_path / "home/.local").exists()


def test_expect_uid_for_the_right_user_installs_like_the_default(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    plain = run_install_script(tmp_path / "a")
    checked = run_install_script(tmp_path / "b", f"--expect-uid={os.getuid()}")
    # 两次都走到同一步（下载安装包）才失败，输出除了路径之外完全一样。
    assert plain.returncode == checked.returncode != 0
    assert plain.stderr.replace(str(tmp_path / "a"), "X") == checked.stderr.replace(
        str(tmp_path / "b"), "X"
    )
    assert "--expect-uid" not in checked.stderr


def test_default_run_output_is_pinned(tmp_path):
    """不带新参数时输出逐字节固定：上面的对比两边都是新脚本，只有这条能发现默认路径被改动。"""
    for args in ((), ("--replace",)):
        result = run_install_script(tmp_path, *args)
        assert result.returncode == 1
        assert result.stdout == (
            f"运行用户 UID: {os.getuid()} HOME: {os.path.realpath(tmp_path / 'home')} \n"
            f"项目主目录: {tmp_path / 'projects'}\n"
        )
        assert result.stderr.startswith(
            "安装包下载失败（URLError）；请检查平台地址、链接有效期与发布包"
        )
        assert result.stderr.endswith("。\n")
        assert (tmp_path / "home/.local/share/coreman-runtime/install.lock").is_file()
        shutil.rmtree(tmp_path / "home/.local")


def test_unknown_arguments_are_still_refused(tmp_path):
    for bad in ("--expect-uid=abc", "--force"):
        result = run_install_script(tmp_path, bad)
        assert result.returncode != 0 and "不支持的参数" in result.stderr


def test_assistant_only_flag_writes_the_mode_into_the_config(tmp_path):
    """--assistant-only 只让写出的 config.json 多一个 assistant_only: true；不带就没有这个键。"""
    pki = make_pki(tmp_path / "pki")
    bundle = install_script_bundle()
    digest = hashlib.sha256(bundle).hexdigest()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "python3").symlink_to(sys.executable)

    def respond(path):
        if path.endswith("/bundle"):
            return 200, {"X-SHA256": digest, "Content-Type": "application/gzip"}, bundle
        return 404, {}, b""

    def install(name, *args):
        home = tmp_path / name
        home.mkdir()
        payload = {
            "api_url": f"https://127.0.0.1:{port}",
            "install_token": "link.token",
            "workspace_root": str(tmp_path / name / "projects"),
            "ca_pem": pki.ca_pem,
        }
        path = tmp_path / f"install-{name}.sh"
        path.write_text(
            (ROOT / "runtime_daemon/install.sh")
            .read_text()
            .replace("__COREMAN_CONFIG__", base64.b64encode(json.dumps(payload).encode()).decode())
        )
        env = {
            "HOME": str(home),
            "PATH": f"{bindir}:/usr/bin:/bin",
            "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
            "FAKE_INSTALL_MODE": "ok",
        }
        result = subprocess.run(
            ["sh", str(path), *args], env=env, capture_output=True, text=True, timeout=300
        )
        assert result.returncode == 0, result.stderr
        config = home.resolve() / ".local/share/coreman-runtime/config.json"
        return json.loads(config.read_text())

    with https_server(pki, respond) as port:
        assert "assistant_only" not in install("plain")
        assert install("dedicated", "--assistant-only")["assistant_only"] is True
        combined = install("both", f"--expect-uid={os.getuid()}", "--assistant-only")
        assert combined["assistant_only"] is True


def test_assistant_only_flag_runs_like_the_default_up_to_the_download(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    plain = run_install_script(tmp_path / "a")
    dedicated = run_install_script(tmp_path / "b", "--assistant-only")
    assert plain.returncode == dedicated.returncode != 0
    assert plain.stderr.replace(str(tmp_path / "a"), "X") == dedicated.stderr.replace(
        str(tmp_path / "b"), "X"
    )
