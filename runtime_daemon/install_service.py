"""Install, upgrade or remove the current user's service without altering an existing CLI login.

Operators run it through ``~/.local/share/coreman-runtime/bin/coreman-runtime``, which works
from any directory; ``python -m runtime_daemon.install_service`` only works inside a release.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import plistlib
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from runtime_daemon.lifecycle import (
    EXIT_CONFIG,
    LAUNCHD_LABEL,
    MANIFEST_NAME,
    SERVICE_NAME,
    SWITCH_LOCK,
    FatalConfigError,
    InstallError,
    build_release,
    bundle_digest,
    check_release,
    create_private,
    default_data_dir,
    discard_prepared,
    install_lock,
    load_bundle,
    lock_held,
    manage_command,
    manage_command_path,
    pending_path,
    prepared_path,
    prune_releases,
    read_expected_sha256,
    read_prepared,
    read_record,
    read_state,
    release_digest,
    remove_socket_dirs,
    result_path,
    wait_for_unlock,
    wait_online,
    write_manage_command,
    write_prepared,
    write_private,
    write_result,
)

# Registered and running, but not yet confirmed online: install.sh keeps the install.
EXIT_NOT_CONFIRMED = 3
# How long a requested switch waits for an idle moment before it is given up.
SWITCH_WAIT_SECONDS = 3 * 24 * 3600
WAITER_START_SECONDS = 15
ONLINE_TIMEOUT_SECONDS = 60
UPGRADE_TIMEOUT_SECONDS = 120
STOP_TIMEOUT_SECONDS = 45
# How long a freshly bootstrapped launchd job may take to get a pid before we kickstart it.
LAUNCHD_START_GRACE_SECONDS = 5


def systemd_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def systemd_path(value: str) -> str:
    # WorkingDirectory= 等路径型设置不做引号解析，加引号会被当成相对路径而拒绝整个 unit；
    # 只转义说明符 %。
    return value.replace("%", "%%")


def run(command: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(command, check=True, **kwargs)


def run_quiet(command: list[str]) -> None:
    with contextlib.suppress(OSError):
        subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


def daemon_command(release: Path, config_path: Path) -> list[str]:
    return [
        str(release / ".venv/bin/python"),
        "-m",
        "runtime_daemon.daemon",
        "--config",
        str(config_path),
    ]


def launchd_plist_path() -> Path:
    return Path.home() / "Library/LaunchAgents" / (LAUNCHD_LABEL + ".plist")


def systemd_unit_path() -> Path:
    return Path.home() / ".config/systemd/user" / (SERVICE_NAME + ".service")


def supervisor_script_path(config_path: Path) -> Path:
    return config_path.parent / "supervise.sh"


# ---------------------------------------------------------------------------
# Service definitions
# ---------------------------------------------------------------------------


def detect_manager() -> str:
    if os.uname().sysname == "Darwin":
        return "launchd"
    probe = subprocess.run(
        [
            "sh",
            "-c",
            "command -v systemctl >/dev/null && systemctl --user show-environment >/dev/null 2>&1",
        ],
        check=False,
    )
    return "systemd" if probe.returncode == 0 else "supervised"


def manager_of(cfg: dict) -> str:
    status = str(cfg.get("service_status", ""))
    if status == "launchd":
        return "launchd"
    if status.startswith("systemd"):
        return "systemd"
    if status == "supervised":
        return "supervised"
    return detect_manager()


def launchd_definition(cfg: dict, config_path: Path) -> dict:
    release = Path(cfg["release"])
    service_log = str(config_path.parent / "service.log")
    return {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": daemon_command(release, config_path),
        "WorkingDirectory": str(release),
        "RunAtLoad": True,
        # Restart unsuccessful exits only: on errors a restart cannot fix the daemon exits 0
        # under launchd, which has no per-status equivalent of RestartPreventExitStatus.
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 10,
        "EnvironmentVariables": {
            "HOME": str(Path.home()),
            "PATH": cfg.get("path") or os.environ.get("PATH", ""),
        },
        # runtime.log is the main log. Only warnings and crash tracebacks reach this file,
        # and the daemon copy-truncates it while it runs.
        "StandardOutPath": service_log,
        "StandardErrorPath": service_log,
    }


def systemd_unit(cfg: dict, config_path: Path) -> str:
    release = Path(cfg["release"])
    return "\n".join(
        [
            "[Unit]",
            "Description=CoreMan Runtime",
            "After=network-online.target",
            "[Service]",
            "Type=simple",
            "WorkingDirectory=" + systemd_path(str(release)),
            "Environment=" + systemd_quote("HOME=" + str(Path.home())),
            "Environment="
            + systemd_quote("PATH=" + (cfg.get("path") or os.environ.get("PATH", ""))),
            "ExecStart=" + " ".join(systemd_quote(x) for x in daemon_command(release, config_path)),
            "Restart=on-failure",
            "RestartSec=10",
            f"RestartPreventExitStatus={EXIT_CONFIG}",
            "TimeoutStopSec=30",
            "KillMode=control-group",
            "UMask=0077",
            "[Install]",
            "WantedBy=default.target",
            "",
        ]
    )


def supervisor_script(cfg: dict, config_path: Path) -> str:
    release = Path(cfg["release"])
    command = [
        str(release / ".venv/bin/python"),
        "-m",
        "runtime_daemon.supervisor",
        "--config",
        str(config_path),
    ]
    return (
        "#!/bin/sh\ncd "
        + shlex.quote(str(release))
        + "\nexec "
        + " ".join(shlex.quote(x) for x in command)
        + "\n"
    )


def systemd_status() -> str:
    try:
        linger = (
            subprocess.run(
                ["loginctl", "show-user", str(os.getuid()), "-p", "Linger", "--value"],
                capture_output=True,
                text=True,
            ).stdout.strip()
            == "yes"
        )
    except OSError:
        linger = False
    return "systemd-user" if linger else "systemd-user-session"


def launchd_domain() -> str:
    domain = f"gui/{os.getuid()}"
    probe = subprocess.run(
        ["launchctl", "print", domain], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    return domain if probe.returncode == 0 else f"user/{os.getuid()}"


def launchd_pid(target: str) -> int | None:
    """The running pid of ``domain/label``, or None when it is not loaded or not running."""
    result = subprocess.run(
        ["launchctl", "print", target], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        return None
    for line in (result.stdout or "").splitlines():
        key, sep, value = line.strip().partition(" = ")
        if key == "pid" and sep and value.isdigit():
            return int(value)
    return None


def ensure_launchd_running(
    target: str,
    grace: float | None = None,
    *,
    sleep=time.sleep,
    clock=time.monotonic,
) -> None:
    """``bootstrap`` only registers the job; RunAtLoad does not always start it (seen after an
    upgrade, where the node stayed offline until a manual kickstart). Kickstart it if no
    process shows up within the grace period."""
    deadline = clock() + (LAUNCHD_START_GRACE_SECONDS if grace is None else grace)
    while launchd_pid(target) is None:
        if clock() >= deadline:
            print("launchd 未拉起 Runtime 进程，正在 kickstart…", file=sys.stderr, flush=True)
            run(["launchctl", "kickstart", target])
            return
        sleep(0.5)


def write_service(kind: str, cfg: dict, config_path: Path) -> None:
    if kind == "launchd":
        write_private(launchd_plist_path(), plistlib.dumps(launchd_definition(cfg, config_path)))
    elif kind == "systemd":
        write_private(systemd_unit_path(), systemd_unit(cfg, config_path))
        run(["systemctl", "--user", "daemon-reload"])
        run(["systemctl", "--user", "enable", SERVICE_NAME])
    else:
        script = supervisor_script_path(config_path)
        write_private(script, supervisor_script(cfg, config_path))
        script.chmod(0o700)


def start_service(kind: str, config_path: Path) -> None:
    if kind == "launchd":
        domain = launchd_domain()
        run(["launchctl", "bootstrap", domain, str(launchd_plist_path())])
        ensure_launchd_running(f"{domain}/{LAUNCHD_LABEL}")
    elif kind == "systemd":
        # A unit that hit 78 stays "failed"; clear it so a fixed config can start again.
        run_quiet(["systemctl", "--user", "reset-failed", SERVICE_NAME])
        run(["systemctl", "--user", "restart", SERVICE_NAME])
    else:
        with (config_path.parent / "service.log").open("ab") as log:
            subprocess.Popen(
                [str(supervisor_script_path(config_path))],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )


def stop_supervisor(data_dir: Path, timeout: float = STOP_TIMEOUT_SECONDS) -> None:
    lock = data_dir / "supervisor.lock"
    if not lock_held(lock):
        return
    try:
        pid = int((data_dir / "supervisor.pid").read_text().strip())
    except (OSError, ValueError):
        pid = 0
    if pid <= 0:
        raise InstallError("监督进程正在运行但无法定位；请先停止宿主机托管的 supervise.sh 后重试")
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGTERM)
    wait_for_unlock(lock, timeout)


def stop_service(kind: str, config_path: Path, timeout: float = STOP_TIMEOUT_SECONDS) -> None:
    if kind == "launchd":
        for domain in (f"gui/{os.getuid()}", f"user/{os.getuid()}"):
            run_quiet(["launchctl", "bootout", f"{domain}/{LAUNCHD_LABEL}"])
    elif kind == "systemd":
        run_quiet(["systemctl", "--user", "stop", SERVICE_NAME])
    else:
        stop_supervisor(config_path.parent, timeout)
    wait_for_unlock(config_path.parent / "daemon.lock", timeout)


def remove_service(kind: str, config_path: Path) -> None:
    """Best effort: undo ``write_service``/``start_service`` without raising."""
    if kind == "launchd":
        for domain in (f"gui/{os.getuid()}", f"user/{os.getuid()}"):
            run_quiet(["launchctl", "bootout", f"{domain}/{LAUNCHD_LABEL}"])
        launchd_plist_path().unlink(missing_ok=True)
    elif kind == "systemd":
        run_quiet(["systemctl", "--user", "disable", "--now", SERVICE_NAME])
        systemd_unit_path().unlink(missing_ok=True)
        run_quiet(["systemctl", "--user", "daemon-reload"])
        run_quiet(["systemctl", "--user", "reset-failed", SERVICE_NAME])
    else:
        with contextlib.suppress(InstallError, OSError):
            stop_supervisor(config_path.parent)
        supervisor_script_path(config_path).unlink(missing_ok=True)


def installed_kinds(config_path: Path, cfg: dict) -> list[str]:
    kinds = []
    if launchd_plist_path().exists():
        kinds.append("launchd")
    if systemd_unit_path().exists():
        kinds.append("systemd")
    if supervisor_script_path(config_path).exists() or lock_held(
        config_path.parent / "supervisor.lock"
    ):
        kinds.append("supervised")
    if not kinds and cfg.get("service_status") not in (None, "", "uninstalled"):
        kinds.append(manager_of(cfg))
    return kinds


def describe(exc: BaseException) -> str:
    if isinstance(exc, subprocess.CalledProcessError):
        command = exc.cmd if isinstance(exc.cmd, str) else " ".join(map(str, exc.cmd[:3]))
        return f"{command} 退出码 {exc.returncode}"
    return str(exc) or type(exc).__name__


def load_config(config_path: Path) -> dict:
    try:
        return json.loads(config_path.read_text())
    except FileNotFoundError:
        raise InstallError(f"未找到 Runtime 配置 {config_path}") from None
    except (OSError, ValueError) as exc:
        raise InstallError(f"无法读取 Runtime 配置 {config_path}：{describe(exc)}") from exc


def save_config(config_path: Path, cfg: dict) -> None:
    write_private(config_path, json.dumps(cfg, indent=2))


# ---------------------------------------------------------------------------
# Install / upgrade / uninstall
# ---------------------------------------------------------------------------


def install(config_path: Path, staged_config: Path | None = None) -> int:
    """Register and start the service, then wait until the daemon reports online.

    With ``staged_config`` (install.sh) the identity file is created only after the service
    manager accepted the definition, and removed again if registration or enrollment fails,
    so the install command can simply be run again.
    """
    data_dir = config_path.parent
    if staged_config is not None:
        if config_path.exists():
            raise InstallError(
                "本机已安装 CoreMan Runtime，本次安装未做改动；重新运行安装命令查看处理方式。"
            )
        cfg = json.loads(staged_config.read_text())
    else:
        cfg = load_config(config_path)
    kind = detect_manager()
    cfg["service_status"] = {"launchd": "launchd", "supervised": "supervised"}.get(kind) or (
        systemd_status()
    )
    created = False
    try:
        write_service(kind, cfg, config_path)
        write_manage_command(config_path, Path(cfg["release"]))
        if staged_config is not None:
            create_private(config_path, json.dumps(cfg, indent=2))
            created = True
        else:
            save_config(config_path, cfg)
        started = time.time()
        start_service(kind, config_path)
    except (OSError, subprocess.SubprocessError, InstallError) as exc:
        remove_service(kind, config_path)
        if staged_config is not None:
            manage_command_path(config_path).unlink(missing_ok=True)
        if created:
            config_path.unlink(missing_ok=True)
        raise InstallError(f"服务注册失败（{describe(exc)}），已撤销本次注册。") from exc
    if kind == "systemd" and cfg["service_status"] == "systemd-user-session":
        print("用户服务已启动；无人登录时开机自启需由管理员启用该用户的 linger。")
    if kind == "supervised":
        print(
            "监督进程已启动；本环境无用户服务管理器。开机自启需由宿主机托管：",
            supervisor_script_path(config_path),
        )
    try:
        wait_online(data_dir, started, ONLINE_TIMEOUT_SECONDS)
    except FatalConfigError as exc:
        remove_service(kind, config_path)
        if staged_config is not None:
            manage_command_path(config_path).unlink(missing_ok=True)
        if created:
            config_path.unlink(missing_ok=True)
        raise InstallError(f"Runtime 无法完成注册，已撤销本次注册：{exc}") from exc
    except TimeoutError:
        print(
            "服务已安装，但尚未确认上线。请查看安装目录中的 runtime.log；"
            "修复后直接重启服务，无需重新兑换链接。",
            file=sys.stderr,
        )
        return EXIT_NOT_CONFIRMED
    print("Runtime 已注册并上线。请在运行时管理中查看 Claude/Codex 状态。")
    manage = shlex.quote(str(manage_command_path(config_path)))
    print(f"本机管理命令（升级、卸载等）：{manage} --help")
    return 0


def switch_release(config_path: Path, release: Path, kind: str) -> None:
    cfg = load_config(config_path)  # the daemon may have saved it since we last read it
    cfg["release"] = str(release)
    save_config(config_path, cfg)
    write_service(kind, cfg, config_path)
    write_manage_command(config_path, release)


def upgrade(config_path: Path, bundle: Path, sha256: str | None = None) -> None:
    with install_lock(config_path.parent):
        old_release, kind = installed_release(config_path)
        expected = read_expected_sha256(bundle, sha256)
        data = load_bundle(bundle, expected)
        new_release = build_checked(data, config_path.parent, expected)
        print("正在停止服务并切换版本…", flush=True)
        try:
            stop_service(kind, config_path)
        except InstallError as exc:
            # 停止信号已经发出，旧服务迟早会退出、没人再启动它：等它停下后重新启动。
            print(f"旧服务没有按时停下（{exc}），放弃升级，正在恢复…", file=sys.stderr, flush=True)
            restored = rollback(config_path, kind, old_release)
            shutil.rmtree(new_release, ignore_errors=True)
            if restored:
                raise InstallError(f"升级已放弃（{exc}），{old_release.name} 已重新启动") from exc
            hint = "请查看 runtime.log"
            if kind == "supervised":
                hint = f"请确认旧进程退出后运行 {supervisor_script_path(config_path)} 重新启动"
            raise InstallError(f"升级已放弃（{exc}）；旧服务可能已停止，{hint}") from exc
        start_release(config_path, kind, old_release, new_release)


def prepare(config_path: Path, bundle: Path, sha256: str | None = None) -> None:
    """Build and check a release without touching the service; ``activate`` switches to it.

    Only the last prepared release is kept, also while a switch is already waiting, so
    preparing several versions in a row costs a single restart.
    """
    data_dir = config_path.parent
    with install_lock(data_dir):
        current, _ = installed_release(config_path)
        expected = read_expected_sha256(bundle, sha256)
        data = load_bundle(bundle, expected)
        digest = bundle_digest(data)
        if digest and digest == release_digest(current):
            pending_path(data_dir).unlink(missing_ok=True)
            discard_prepared(data_dir)
            print(f"当前运行的 {current.name} 就是这个版本，无需准备。")
            return
        replaced = read_prepared(data_dir)
        if digest and replaced is not None and digest == release_digest(replaced):
            print(f"{replaced.name} 就是这个版本，已经准备好。")
            return
        release = build_checked(data, data_dir, expected)
        write_prepared(data_dir, release)
        if replaced is not None:
            shutil.rmtree(replaced, ignore_errors=True)
        if read_record(pending_path(data_dir)):
            print(f"已准备好 {release.name}；节点已在等待空闲，届时直接切换到这个版本。")
        else:
            print(f"已准备好 {release.name}，服务未受影响；用 --activate 安排在空闲时切换。")


def activate(config_path: Path) -> int:
    """Have a background process switch to the prepared release at an idle moment."""
    data_dir = config_path.parent
    with install_lock(data_dir):
        _, kind = installed_release(config_path)
        release = read_prepared(data_dir)
        if release is None:
            print("没有准备好的新版本，无需切换。")
            return 0
        if load_config(config_path).get("assistant_only") and not yields_when_idle(data_dir):
            raise InstallError(
                "助理专用实例正在运行的版本不支持空闲切换；"
                "请等在途任务结束后用 --upgrade 升级这一次"
            )
        pending = read_record(pending_path(data_dir))
        if pending is None or time.time() >= float(pending.get("deadline") or 0):
            now = time.time()
            pending = {"requested_at": now, "deadline": now + SWITCH_WAIT_SECONDS}
            write_private(pending_path(data_dir), json.dumps(pending))
        until = local_time(pending["deadline"])
        if lock_held(data_dir / SWITCH_LOCK):
            print(f"已经在等待空闲（最迟 {until}），不重复安排；届时切换到 {release.name}。")
            return 0
        try:
            spawn_waiter(config_path, release, kind)
            wait_for_waiter(data_dir)
        except (OSError, subprocess.SubprocessError, InstallError) as exc:
            pending_path(data_dir).unlink(missing_ok=True)
            raise InstallError(f"无法启动后台等待（{describe(exc)}），未安排切换") from exc
    print(f"已安排：节点空闲时自动切换到 {release.name}，最迟等到 {until}；用 --status 查看。")
    return 0


def local_time(moment: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(moment))


def yields_when_idle(data_dir: Path) -> bool:
    """Whether the running daemon exits by itself for a waiting switch."""
    return bool(read_state(data_dir).get("idle_switch"))


def spawn_waiter(config_path: Path, release: Path, kind: str) -> None:
    """Start ``wait_to_switch`` outside the service, which it is going to stop."""
    command = [*manage_command(config_path, release), "--await-idle"]
    if kind == "systemd":
        # A child of the daemon (see ensure_switch_waiter) would be killed with its cgroup.
        unit = f"{SERVICE_NAME}-switch"
        run_quiet(["systemctl", "--user", "reset-failed", unit])
        environment = [
            f"--setenv={name}={os.environ[name]}" for name in ("HOME", "PATH") if name in os.environ
        ]
        run(
            ["systemd-run", "--user", "--quiet", "--collect", f"--unit={unit}", *environment]
            + command
        )
        return
    subprocess.Popen(
        command,
        cwd=config_path.parent,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def wait_for_waiter(data_dir: Path) -> None:
    deadline = time.monotonic() + WAITER_START_SECONDS
    while not lock_held(data_dir / SWITCH_LOCK):
        if time.monotonic() >= deadline:
            raise InstallError("后台进程没有启动，见 switch.log")
        time.sleep(0.2)


def wait_to_switch(config_path: Path) -> int:
    """The background process: wait for an idle moment, switch, and record the outcome."""
    data_dir = config_path.parent
    with (data_dir / SWITCH_LOCK).open("a") as handle:
        if not own_switch_lock(handle):
            return 0  # one is waiting already
        redirect_output(data_dir / "switch.log")
        try:
            while not switch_when_idle(config_path):
                pass
        except Exception as exc:
            if pending_path(data_dir).exists():  # otherwise start_release has recorded it
                # Do not leave the request behind: the daemon would start this process again.
                pending_path(data_dir).unlink(missing_ok=True)
                write_result(data_dir, "failed", describe(exc))
            raise
    return 0


def own_switch_lock(handle) -> bool:
    for _ in range(10):  # lock_held() of another process holds it for an instant
        with contextlib.suppress(BlockingIOError):
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        time.sleep(0.1)
    return False


def switch_when_idle(config_path: Path) -> bool:
    """One wait and switch; False when the idle moment passed before the switch could begin."""
    data_dir = config_path.parent
    if not wait_for_idle(config_path):
        if pending_path(data_dir).exists():
            pending_path(data_dir).unlink(missing_ok=True)
            days = SWITCH_WAIT_SECONDS / 86400
            write_result(data_dir, "expired", f"等了 {days:g} 天没有空闲，没有切换")
        return True
    with install_lock(data_dir, wait=600):
        new_release = read_prepared(data_dir)
        if new_release is None or not pending_path(data_dir).exists():
            # Uninstalled or upgraded by hand meanwhile; a daemon that already made way is
            # restarted by the service manager.
            pending_path(data_dir).unlink(missing_ok=True)
            return True
        state = read_state(data_dir)
        if state.get("idle_switch") and not state.get("leaving"):
            return False  # back at work while another command held the install lock
        old_release, kind = installed_release(config_path)
        print(f"{local_time(time.time())} 正在切换到 {new_release.name}…", flush=True)
        start_release(config_path, kind, old_release, new_release, stop_first=True)
    return True


def redirect_output(path: Path) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.dup2(fd, 1)
    os.dup2(fd, 2)
    os.close(fd)


def wait_for_idle(config_path: Path) -> bool:
    """True once the service may be replaced; False when the wait was cancelled or ran out.

    The daemon decides for itself, between two claims, while SWITCH_LOCK is held, and records
    that it is leaving before it shuts down. Daemons that predate this are taken as idle when
    their drivers have no child process. A service stopped by hand is left alone.
    """
    data_dir = config_path.parent
    asked = time.time()
    quiet = 0
    while True:
        state = read_state(data_dir)
        if state.get("leaving") and float(state.get("updated_at") or 0) >= asked:
            # Do not wait for daemon.lock here: launchd starts the daemon again the moment it
            # exits, so only stopping the service (see start_release) frees the lock.
            return True
        pending = read_record(pending_path(data_dir))
        if pending is None or time.time() >= float(pending.get("deadline") or 0):
            return False
        if (
            state.get("idle_switch")
            or not state.get("online")
            or not lock_held(data_dir / "daemon.lock")
            or lock_held(data_dir / "install.lock")
            or running_turns()
        ):
            quiet = 0
        else:
            quiet += 1
            if quiet >= 3:
                return True
        time.sleep(1)


def running_turns() -> int:
    """Child processes of this user's drivers: each one is a turn in progress."""
    listing = subprocess.run(
        ["ps", "-U", str(os.getuid()), "-o", "pid=,ppid=,command="],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    rows = [line.split(None, 2) for line in listing.splitlines()]
    drivers = {
        row[0]
        for row in rows
        if len(row) == 3 and "/runtime_daemon/bin/runtime-" in row[2].split(" ", 1)[0]
    }
    return sum(row[1] in drivers for row in rows if len(row) == 3)


def print_status(config_path: Path) -> None:
    data_dir = config_path.parent
    current, _ = installed_release(config_path)
    prepared, pending = read_prepared(data_dir), read_record(pending_path(data_dir))
    result = read_record(result_path(data_dir))
    online = lock_held(data_dir / "daemon.lock") and read_state(data_dir).get("online")
    print(f"当前版本：{release_label(current)}（{'在线' if online else '未在线'}）")
    print(f"准备好的版本：{release_label(prepared) if prepared else '无'}")
    if pending:
        since, until = local_time(pending["requested_at"]), local_time(pending["deadline"])
        waiting = lock_held(data_dir / SWITCH_LOCK)
        note = "" if waiting else "；后台进程不在，服务运行时会在一分钟内自动补起"
        print(f"等待空闲切换：从 {since} 起，最迟 {until}{note}")
    else:
        print("等待空闲切换：无")
    if result:
        names = {"switched": "已切换", "failed": "失败", "expired": "到期未切换"}
        outcome = names.get(str(result.get("outcome")), "未知")
        detail = f"：{result['detail']}" if result.get("detail") else ""
        print(f"上次结果：{outcome}{detail}（{local_time(result['finished_at'])}）")


def release_label(release: Path) -> str:
    manifest = read_record(release / MANIFEST_NAME) or {}
    revision = manifest.get("revision")
    return f"{revision}（{release.name}）" if revision else release.name


def installed_release(config_path: Path) -> tuple[Path, str]:
    cfg = load_config(config_path)
    if not cfg.get("release"):
        raise InstallError("Runtime 配置缺少 release，无法升级；请重新安装")
    return Path(cfg["release"]), manager_of(cfg)


def build_checked(data: bytes, data_dir: Path, checksum: str) -> Path:
    print("正在准备新版本（服务仍在运行）…", flush=True)
    try:
        release = build_release(data, data_dir, checksum)
    except (OSError, subprocess.SubprocessError) as exc:
        raise InstallError(f"新版本准备失败（{describe(exc)}），服务未受影响") from exc
    try:
        check_release(release)
    except InstallError:
        shutil.rmtree(release, ignore_errors=True)
        raise
    return release


def start_release(
    config_path: Path,
    kind: str,
    old_release: Path,
    new_release: Path,
    *,
    stop_first: bool = False,
) -> None:
    """Start ``new_release`` in place of a stopped service; go back to the old one on failure."""
    data_dir = config_path.parent
    began = time.monotonic()
    try:
        if stop_first:  # the daemon is leaving, its service manager would start it again
            stop_service(kind, config_path)
        switch_release(config_path, new_release, kind)
        started = time.time()
        start_service(kind, config_path)
        wait_online(data_dir, started, UPGRADE_TIMEOUT_SECONDS)
    except (
        OSError,
        subprocess.SubprocessError,
        InstallError,
        FatalConfigError,
        TimeoutError,
    ) as exc:
        reason = describe(exc)
        print(f"新版本未能上线（{reason}），正在回滚…", file=sys.stderr, flush=True)
        restored = rollback(config_path, kind, old_release)
        shutil.rmtree(new_release, ignore_errors=True)
        pending_path(data_dir).unlink(missing_ok=True)
        after = "已回滚" if restored else "已切回旧版本但尚未确认上线"
        write_result(data_dir, "failed", f"新版本未能上线（{reason}），{after}")
        if not restored:
            raise InstallError(
                f"升级失败（{reason}），已切回 {old_release.name} 但尚未确认上线；"
                "请查看 runtime.log"
            ) from exc
        raise InstallError(f"升级失败（{reason}），已回滚到 {old_release.name}") from exc
    offline = time.monotonic() - began
    pending_path(data_dir).unlink(missing_ok=True)
    prepared_path(data_dir).unlink(missing_ok=True)
    write_result(data_dir, "switched")
    removed = prune_releases(data_dir, keep=[new_release, old_release])
    print(
        f"升级完成：{new_release.name} 已上线（启动用时 {offline:.1f} 秒）；"
        f"保留上一版本 {old_release.name} 以便手工回退，清理 {len(removed)} 个更早的目录。"
    )


def rollback(config_path: Path, kind: str, release: Path) -> bool:
    try:
        stop_service(kind, config_path)
        switch_release(config_path, release, kind)
        started = time.time()
        start_service(kind, config_path)
        wait_online(config_path.parent, started, UPGRADE_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError, InstallError, FatalConfigError, TimeoutError):
        return False
    return True


def uninstall(config_path: Path, *, purge: bool = False) -> None:
    data_dir = config_path.parent
    if not data_dir.is_dir():
        print(f"未找到 Runtime 安装目录 {data_dir}，无需卸载。")
        return
    if purge and (
        data_dir.is_symlink()
        or data_dir in (Path("/"), Path.home(), Path(os.path.realpath(Path.home())))
        or not (config_path.exists() or data_dir == default_data_dir())
    ):
        raise InstallError(f"{data_dir} 不像 Runtime 安装目录，拒绝删除")
    with install_lock(data_dir):
        cfg = read_config_leniently(config_path)
        stop_runtime(config_path, cfg)
        shutil.rmtree(data_dir / "cli-bin", ignore_errors=True)
        for name in ("state.json", "trust.pem", "supervisor.pid", "supervisor.lock"):
            (data_dir / name).unlink(missing_ok=True)
        if purge:
            shutil.rmtree(data_dir)
            print(f"已删除 {data_dir}（含节点身份、会话与日志）。请在「运行时管理」中撤销该节点。")
            return
        if not cfg:
            print(f"已停止并移除 Runtime 服务；{data_dir} 中没有可用的节点配置。")
            return
        current = [Path(cfg["release"])] if cfg.get("release") else []
        pending_path(data_dir).unlink(missing_ok=True)
        prepared_path(data_dir).unlink(missing_ok=True)
        prune_releases(data_dir, keep=current)
        cfg["service_status"] = "uninstalled"
        save_config(config_path, cfg)
        if current:
            write_manage_command(config_path, current[0])
        manage = shlex.quote(str(manage_command_path(config_path)))
        print(
            f"已停止并移除 Runtime 服务；节点身份、会话与日志保留在 {data_dir}。\n"
            f"  恢复服务：{manage} --register\n"
            f"  彻底删除：{manage} --uninstall --purge"
        )


def read_config_leniently(config_path: Path) -> dict:
    try:
        cfg = json.loads(config_path.read_text())
    except (OSError, ValueError):
        return {}
    return cfg if isinstance(cfg, dict) else {}


def stop_runtime(config_path: Path, cfg: dict) -> None:
    """Stop and unregister the service; the caller holds the install lock."""
    data_dir = config_path.parent
    for kind in installed_kinds(config_path, cfg):
        with contextlib.suppress(InstallError):
            stop_service(kind, config_path)
        remove_service(kind, config_path)
    if lock_held(data_dir / "daemon.lock"):
        raise InstallError("Runtime 进程仍在运行（可能由宿主机托管）；请先停止后重试")
    if cfg.get("node_id"):
        remove_socket_dirs(data_dir, str(cfg["node_id"]))


def retire(config_path: Path, backup: Path) -> None:
    """``install.sh --replace``: stop the installed runtime and move its files into ``backup``.

    install.sh holds the install lock and runs this from the new bundle, so an old or broken
    release does not matter. The backup is created before the service is touched: renames
    only work within one filesystem, and a data directory bind-mounted under a read-only
    ``~/.local/share`` has no writable sibling. The lock and install.sh's stage directories
    stay; config.json moves last, so an interrupted move still reads as an installed runtime.
    """
    data_dir = config_path.parent
    unchanged = (
        "未改动现有 Runtime；请先用 coreman-runtime --uninstall --purge 卸载，再不带 --replace 安装"
    )
    try:
        backup.mkdir(mode=0o700)
    except OSError as exc:
        raise InstallError(f"无法创建备份目录 {backup}（{describe(exc)}），{unchanged}") from exc
    try:
        if backup.stat().st_dev != data_dir.stat().st_dev:
            raise InstallError(f"备份目录 {backup} 与安装目录不在同一文件系统，{unchanged}")
        stop_runtime(config_path, read_config_leniently(config_path))
    except BaseException:
        backup.rmdir()
        raise
    try:
        for child in sorted(data_dir.iterdir(), key=lambda path: path == config_path):
            if child.name != "install.lock" and not child.name.startswith("stage-"):
                child.rename(backup / child.name)
    except OSError as exc:
        raise InstallError(
            f"备份现有 Runtime 失败（{describe(exc)}）；服务已停止，已移动的文件在 {backup}"
        ) from exc


MAIN_EPILOG = """示例：
  coreman-runtime --upgrade ./coreman-runtime-darwin-arm64.tar.gz   升级并保留节点身份
  coreman-runtime --prepare ./coreman-runtime-darwin-arm64.tar.gz   只准备新版本，不重启服务
  coreman-runtime --activate             安排在空闲时切换到最后准备好的版本，马上返回
  coreman-runtime --status               查看当前版本、准备好的版本与等待情况
  coreman-runtime --uninstall            停止并移除服务，保留节点身份、会话与日志
  coreman-runtime --uninstall --purge    同时删除节点身份、会话与日志
  coreman-runtime --register             卸载服务后，按保留的身份重新注册
改连其他平台或换新身份：把安装命令末尾的 | sh 换成 | sh -s -- --replace"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="CoreMan Runtime 管理命令：升级、卸载与重新注册服务",
        epilog=MAIN_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--config", type=Path, help="config.json 路径，默认为用户安装目录")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--upgrade", type=Path, metavar="BUNDLE", help="发布包 .tar.gz")
    action.add_argument(
        "--prepare", type=Path, metavar="BUNDLE", help="准备新版本但不重启；多次准备只保留最后一个"
    )
    action.add_argument(
        "--activate",
        action="store_true",
        help="安排在没有在途任务时切换到准备好的版本，马上返回；已在等待时不重复安排",
    )
    action.add_argument("--status", action="store_true", help="查看版本、等待与上次切换的结果")
    action.add_argument("--await-idle", action="store_true", help=argparse.SUPPRESS)
    action.add_argument("--uninstall", action="store_true", help="停止并移除服务")
    action.add_argument(
        "--register", action="store_true", help="按现有配置注册并启动服务（--uninstall 之后恢复）"
    )
    action.add_argument("--retire", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--sha256", help="发布包校验值；缺省读取同目录 <BUNDLE>.sha256")
    parser.add_argument("--purge", action="store_true", help="卸载时同时删除身份与数据")
    parser.add_argument("--staged-config", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.purge and not args.uninstall:
        parser.error("--purge 只能与 --uninstall 一起使用")
    if args.sha256 and not (args.upgrade or args.prepare):
        parser.error("--sha256 只能与 --upgrade 或 --prepare 一起使用")
    config_path = (args.config or default_data_dir() / "config.json").absolute()
    try:
        if args.upgrade:
            upgrade(config_path, args.upgrade.absolute(), args.sha256)
        elif args.prepare:
            prepare(config_path, args.prepare.absolute(), args.sha256)
        elif args.activate:
            return activate(config_path)
        elif args.status:
            print_status(config_path)
        elif args.await_idle:
            return wait_to_switch(config_path)
        elif args.uninstall:
            uninstall(config_path, purge=args.purge)
        elif args.retire:
            retire(config_path, args.retire.absolute())
        else:
            return install(config_path, args.staged_config)
    except InstallError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
