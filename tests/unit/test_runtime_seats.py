"""席位：同一节点上同一种 AI 的多个登录账号，配置目录分开、会话共用，切换时换驱动。

CLI 用假脚本：Claude 打印授权链接后从终端读认证码，Codex 打印设备码后等浏览器那边完成。
"""

import base64
import errno
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
from pathlib import Path

import pytest

import runtime_daemon.daemon as module
import runtime_daemon.seats as seats_module
from runtime_daemon.agent import Agent, OperationError
from runtime_daemon.seats import DEFAULT, SeatLogins, Seats, cli_env
from tests.unit.runtime_daemon_support import make_daemon


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    # 席位写的是进程环境；monkeypatch 记下原值，用例结束还原。
    for key in (
        "CLAUDE_CONFIG_DIR",
        "CODEX_HOME",
        "OPENCODE_SEAT_HOME",
        "XDG_DATA_HOME",
        "CLAUDE_CODE_OAUTH_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)


def make_seats(tmp_path: Path) -> tuple[Seats, dict]:
    config: dict = {}
    return Seats(tmp_path / "data", config, lambda: None, home=tmp_path / "home"), config


def test_new_seat_has_its_own_config_dir_but_shares_conversations(tmp_path):
    seats, config = make_seats(tmp_path)
    default = tmp_path / "home/.claude"
    default.mkdir(parents=True)
    (default / "settings.json").write_text("{}")
    seat = seats.create("claude", " 张三 ")
    directory = seats.directory("claude", seat)
    assert directory is not None and directory.is_dir()
    assert config["seats"]["claude"]["items"][seat] == {"label": "张三"}
    assert (directory / "projects").resolve() == (default / "projects").resolve()
    assert (directory / "settings.json").resolve() == (default / "settings.json").resolve()
    # 没有的文件不建链接，凭据与账号状态各席位自己的。
    assert not (directory / "CLAUDE.md").exists() and not (directory / ".credentials.json").exists()
    assert seats.env("claude", seat)["CLAUDE_CONFIG_DIR"] == str(directory)
    assert "CLAUDE_CONFIG_DIR" not in seats.env("claude", DEFAULT)


def test_activate_writes_the_seat_into_the_process_environment(tmp_path):
    seats, _ = make_seats(tmp_path)
    seat = seats.create("codex", "B")
    seats.activate("codex", seat)
    assert os.environ["CODEX_HOME"] == str(seats.directory("codex", seat))
    assert (Path(os.environ["CODEX_HOME"]) / "sessions").resolve() == (
        tmp_path / "home/.codex/sessions"
    ).resolve()
    seats.activate("codex", DEFAULT)
    assert "CODEX_HOME" not in os.environ


def test_default_seat_keeps_a_directory_given_by_the_service(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "custom"))
    seats, _ = make_seats(tmp_path)
    seat = seats.create("claude", "B")
    assert (seats.directory("claude", seat) / "projects").resolve() == (
        tmp_path / "custom/projects"
    ).resolve()
    seats.activate("claude", seat)
    seats.activate("claude", DEFAULT)
    assert os.environ["CLAUDE_CONFIG_DIR"] == str(tmp_path / "custom")


def test_remove_keeps_shared_content_and_refuses_default_or_active(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")  # 没有 CLI 时退出登录失败也照样删
    seats, config = make_seats(tmp_path)
    seat = seats.create("claude", "B")
    shared = tmp_path / "home/.claude/projects/keep.jsonl"
    shared.write_text("x")
    with pytest.raises(OperationError, match="默认席位"):
        seats.remove("claude", DEFAULT)
    seats.activate("claude", seat)
    with pytest.raises(OperationError, match="当前席位"):
        seats.remove("claude", seat)
    seats.activate("claude", DEFAULT)
    seats.remove("claude", seat)
    assert not seats.directory("claude", seat).exists()
    assert shared.read_text() == "x" and config["seats"]["claude"]["items"] == {}


def test_unknown_or_malformed_seat_ids_are_rejected(tmp_path):
    seats, _ = make_seats(tmp_path)
    for value in ("../x", "abc", None, "0" * 12):
        with pytest.raises(OperationError):
            seats.require("claude", value)
    with pytest.raises(OperationError, match="名称"):
        seats.create("claude", "  ")


FAKE_CLI = textwrap.dedent(
    """\
    #!{python}
    import os, sys, time
    args = sys.argv[1:]
    home = os.environ.get("CLAUDE_CONFIG_DIR") or os.environ.get("CODEX_HOME") or ""
    if os.path.basename(sys.argv[0]) == "claude" and args[:2] == ["auth", "login"]:
        print("Opening browser to sign in...", flush=True)
        print("If the browser didn't open, visit: https://claude.com/cai/oauth/authorize"
              "?code=true&state=abc", flush=True)
        print("Paste code here if prompted > ", end="", flush=True)
        code = sys.stdin.readline().strip()
        if code != "good-code-123#state":
            print("Invalid code", flush=True)
            sys.exit(1)
        open(os.path.join(home, ".credentials.json"), "w").write("{{}}")
        print("Login successful", flush=True)
        sys.exit(0)
    if os.path.basename(sys.argv[0]) == "claude" and args[:1] == ["setup-token"]:
        if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
            print("already has a token", flush=True)
            sys.exit(2)
        print("Browser didn't open? Use the url below to sign in", flush=True)
        print("https://claude.com/cai/oauth/authorize?code=true&scope=user%3Ainference", flush=True)
        print("Paste code here if prompted > ", end="", flush=True)
        code = sys.stdin.readline().strip()
        if code != "good-code-123#state":
            print("OAuth error: invalid code", flush=True)
            sys.exit(1)
        print("Long-lived authentication token created successfully!", flush=True)
        print("Your OAuth token (valid for 1 year):", flush=True)
        print("\x1b[1msk-ant-oat01-" + "A" * 60 + "_b-9\x1b[0m", flush=True)
        print("Store this token securely.", flush=True)
        sys.exit(0)
    if os.path.basename(sys.argv[0]) == "codex" and args[:2] == ["login", "--device-auth"]:
        print("1. Open this link in your browser and sign in to your account", flush=True)
        print("   \\x1b[94mhttps://auth.openai.com/codex/device\\x1b[0m", flush=True)
        print("2. Enter this one-time code", flush=True)
        print("   \\x1b[94mT4RE-EK8H2\\x1b[0m", flush=True)
        done = os.path.join(home, "browser-done")
        while not os.path.exists(done):
            time.sleep(0.1)
        open(os.path.join(home, "auth.json"), "w").write("{{}}")
        sys.exit(0)
    sys.exit(0)
    """
)


@pytest.fixture
def cli(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("codex", "claude"):
        script = bin_dir / name
        script.write_text(FAKE_CLI.format(python=sys.executable))
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


def test_claude_login_hands_out_the_link_and_feeds_the_code_back(tmp_path, cli):
    seats, _ = make_seats(tmp_path)
    seat = seats.create("claude", "B")
    logins = SeatLogins()
    started = logins.start("claude", seat, seats.env("claude", seat), tmp_path)
    assert started["authorization_url"] == (
        "https://claude.com/cai/oauth/authorize?code=true&state=abc"
    )
    assert started["needs_code"] is True and started["user_code"] == ""
    with pytest.raises(OperationError, match="格式"):
        logins.complete(started["session_id"], "claude", seat, "bad code with spaces")
    with pytest.raises(OperationError, match="过期"):
        logins.complete(started["session_id"], "claude", DEFAULT, "good-code-123#state")
    result = logins.complete(started["session_id"], "claude", seat, " good-code-123#state\n")
    assert result["success"] is True
    assert (seats.directory("claude", seat) / ".credentials.json").exists()
    with pytest.raises(OperationError, match="过期"):
        logins.complete(started["session_id"], "claude", seat, "good-code-123#state")


TOKEN = "sk-ant-oat01-" + "A" * 60 + "_b-9"


def test_claude_setup_token_login_saves_the_token_on_the_seat(tmp_path, cli):
    seats, _ = make_seats(tmp_path)
    seat = seats.create("claude", "B")
    saved: list = []

    def on_token(token):
        saved.append(token)
        seats.save_claude_token(seat, token)

    logins = SeatLogins()
    started = logins.start(
        "claude", seat, seats.env("claude", seat), tmp_path, method="token", on_token=on_token
    )
    assert "scope=user%3Ainference" in started["authorization_url"]
    assert started["needs_code"] is True
    result = logins.complete(started["session_id"], "claude", seat, "good-code-123#state")
    assert result["success"] is True and saved == [TOKEN]
    path = seats.directory("claude", seat) / "coreman-oauth-token.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert seats.env("claude", seat)["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in seats.env("claude", DEFAULT)
    assert seats.claude_token_expires(seat) == json.loads(path.read_text())["created_at"] + (
        365 * 86400
    )
    # 已有令牌的席位还能重新登录：令牌不带进登录命令。浏览器登录成功后删掉长期令牌。
    again = logins.start("claude", seat, seats.env("claude", seat), tmp_path, on_token=on_token)
    logins.complete(again["session_id"], "claude", seat, "good-code-123#state")
    assert saved[-1] is None and not path.exists()
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in seats.env("claude", seat)


def test_claude_setup_token_with_a_wrong_code_saves_nothing(tmp_path, cli):
    seats, _ = make_seats(tmp_path)
    seat = seats.create("claude", "B")
    saved: list = []
    logins = SeatLogins()
    started = logins.start(
        "claude", seat, seats.env("claude", seat), tmp_path, method="token", on_token=saved.append
    )
    with pytest.raises(OperationError, match="长期令牌"):
        logins.complete(started["session_id"], "claude", seat, "wrong-code-999")
    assert saved == []


def test_token_login_is_claude_only(tmp_path, cli):
    seats, _ = make_seats(tmp_path)
    seat = seats.create("codex", "B")
    with pytest.raises(OperationError, match="登录方式"):
        SeatLogins().start("codex", seat, seats.env("codex", seat), tmp_path, method="token")


def test_active_seat_token_goes_into_the_process_environment(tmp_path, monkeypatch):
    # 服务环境原来给的令牌（节点整体用令牌登录）在没有自己令牌的席位上照旧。
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "service-token")
    seats, _ = make_seats(tmp_path)
    seat = seats.create("claude", "B")
    seats.save_claude_token(seat, TOKEN)
    assert os.environ["CLAUDE_CODE_OAUTH_TOKEN"] == "service-token"  # 不是当前席位，不动
    seats.activate("claude", seat)
    assert os.environ["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN
    seats.activate("claude", DEFAULT)
    assert os.environ["CLAUDE_CODE_OAUTH_TOKEN"] == "service-token"
    seats.save_claude_token(DEFAULT, TOKEN)  # 当前席位存令牌立刻生效
    assert os.environ["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN
    seats.save_claude_token(DEFAULT, None)
    assert os.environ["CLAUDE_CODE_OAUTH_TOKEN"] == "service-token"


def test_unreadable_token_file_counts_as_no_token(tmp_path):
    seats, _ = make_seats(tmp_path)
    seat = seats.create("claude", "B")
    path = seats.directory("claude", seat) / "coreman-oauth-token.json"
    for content in ("not json", '{"token": "x", "created_at": 1}', json.dumps({"token": TOKEN})):
        path.write_text(content)
        assert seats.claude_token(seat) is None and seats.claude_token_expires(seat) is None


def test_claude_login_with_a_wrong_code_fails(tmp_path, cli):
    seats, _ = make_seats(tmp_path)
    seat = seats.create("claude", "B")
    logins = SeatLogins()
    started = logins.start("claude", seat, seats.env("claude", seat), tmp_path)
    with pytest.raises(OperationError, match="未能完成"):
        logins.complete(started["session_id"], "claude", seat, "wrong-code-999")


@pytest.fixture
def launched(monkeypatch):
    """登录期间起过的进程；用例结束时都收掉。"""
    procs = []
    popen = subprocess.Popen

    def record(*args, **kwargs):
        procs.append(popen(*args, **kwargs))
        return procs[-1]

    monkeypatch.setattr(seats_module.subprocess, "Popen", record)
    yield procs
    for proc in procs:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(10)


def test_a_second_login_of_the_same_seat_replaces_the_first(tmp_path, cli, launched):
    seats, _ = make_seats(tmp_path)
    seat = seats.create("claude", "B")
    logins = SeatLogins()
    first = logins.start("claude", seat, seats.env("claude", seat), tmp_path)
    second = logins.start("claude", seat, seats.env("claude", seat), tmp_path)
    assert [proc.poll() is None for proc in launched] == [False, True]
    with pytest.raises(OperationError, match="过期"):
        logins.complete(first["session_id"], "claude", seat, "good-code-123#state")
    assert logins.complete(second["session_id"], "claude", seat, "good-code-123#state")["success"]


def test_simultaneous_logins_of_one_seat_leave_a_single_process(tmp_path, cli, launched):
    seats, _ = make_seats(tmp_path)
    seat = seats.create("claude", "B")
    logins = SeatLogins()
    barrier = threading.Barrier(4)
    started, failed = [], []

    def login():
        barrier.wait()
        try:
            started.append(logins.start("claude", seat, seats.env("claude", seat), tmp_path))
        except OperationError as exc:
            failed.append(str(exc))

    threads = [threading.Thread(target=login) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert sum(proc.poll() is None for proc in launched) == 1 and len(logins.sessions) == 1
    # 被顶掉的请求说清原因，不怪 CLI；最后那次的链接能用。
    assert all("最新的登录链接" in message for message in failed)
    (key,) = logins.sessions
    assert key in [result["session_id"] for result in started]
    assert logins.complete(key, "claude", seat, "good-code-123#state")["success"] is True


def test_codex_device_login_waits_for_the_browser(tmp_path, cli):
    seats, _ = make_seats(tmp_path)
    seat = seats.create("codex", "B")
    logins = SeatLogins()
    started = logins.start("codex", seat, seats.env("codex", seat), tmp_path)
    assert started["authorization_url"] == "https://auth.openai.com/codex/device"
    assert started["user_code"] == "T4RE-EK8H2" and started["needs_code"] is False
    with pytest.raises(OperationError, match="还没有"):
        logins.complete(started["session_id"], "codex", seat, None)
    (seats.directory("codex", seat) / "browser-done").write_text("")
    assert logins.complete(started["session_id"], "codex", seat, None)["success"] is True
    assert (seats.directory("codex", seat) / "auth.json").exists()


def test_codex_device_login_completes_after_the_cli_has_already_exited(tmp_path, cli):
    seats, _ = make_seats(tmp_path)
    seat = seats.create("codex", "B")
    logins = SeatLogins()
    started = logins.start("codex", seat, seats.env("codex", seat), tmp_path)
    (seats.directory("codex", seat) / "browser-done").write_text("")
    logins.sessions[started["session_id"]].proc.wait(timeout=10)
    assert logins.complete(started["session_id"], "codex", seat, None)["success"] is True
    with pytest.raises(OperationError, match="过期"):
        logins.complete(started["session_id"], "codex", seat, None)


def test_opencode_2_credentials_in_its_database_count_as_logged_in(tmp_path, monkeypatch):
    # OpenCode 2.x 把凭据存进 opencode.db、不再写 auth.json；没有 auth.json 时
    # 按 `opencode auth list` 里标 stored 的服务商判断（环境变量提供的不算登录）。
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cli = tmp_path / "opencode"
    listing = tmp_path / "listing.txt"
    cli.write_text(f'#!/bin/sh\n[ "$1 $2" = "auth list" ] && cat "{listing}"\n')
    cli.chmod(0o755)
    monkeypatch.setattr(module.shutil, "which", lambda name: str(cli))
    listing.write_text(
        "\x1b[1mOpenCode Go\x1b[0m      OpenCode Go 2      stored\n"
        "OpenCode Go      OpenCode Go        stored\n"
        "Google           GEMINI_API_KEY     environment\n"
    )
    status = module.cli_status("opencode", {"HOME": str(tmp_path / "home")})
    assert status["login"] == "ready" and status["account"] == "OpenCode Go"
    listing.write_text("Google           GEMINI_API_KEY     environment\n")
    assert module.cli_status("opencode", {"HOME": str(tmp_path / "home")})["login"] == "required"
    # 2.5.1：来源（邮箱）超过 28 字符时和 stored 之间没有空格。
    listing.write_text(
        "Google AI Ultra plan  someone.with.a.long.name@example.comstored\n"
        "Google                GEMINI_API_KEY              environment\n"
    )
    status = module.cli_status("opencode", {"HOME": str(tmp_path / "home")})
    assert status["login"] == "ready" and status["account"] == "Google AI Ultra plan"


def test_opencode_seat_logs_in_with_an_api_key_kept_on_the_node(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    seats, _ = make_seats(tmp_path)
    seat = seats.create("opencode", "Go 套餐")
    directory = seats.directory("opencode", seat)
    env = seats.env("opencode", seat)
    assert env["OPENCODE_SEAT_HOME"] == str(directory) and "XDG_DATA_HOME" not in env
    # opencode 只在运行时把席位目录当数据目录，会话库仍在默认位置，各席位共用。
    run = cli_env(env)
    assert run["XDG_DATA_HOME"] == str(directory) and "OPENCODE_SEAT_HOME" not in run
    assert run["OPENCODE_DB"] == str(tmp_path / "home/.local/share/opencode/opencode.db")
    # 不跑本机真装的 opencode（它会在席位目录里建数据目录）。
    monkeypatch.setattr(module.shutil, "which", lambda name: None)
    assert module.cli_status("opencode", env)["login"] in {"required", "unknown"}

    logins = SeatLogins()
    started = logins.start("opencode", seat, env, tmp_path)
    assert started["needs_code"] is True and started["authorization_url"].startswith("https://")
    with pytest.raises(OperationError, match="格式"):
        logins.complete(started["session_id"], "opencode", seat, "short")
    with pytest.raises(OperationError, match="过期"):
        logins.complete("other", "opencode", seat, "sk-go-1234567890")
    (directory / "opencode").mkdir()
    (directory / "opencode/auth.json").write_text('{"openrouter": {"type": "api", "key": "x"}}')
    assert logins.complete(started["session_id"], "opencode", seat, " sk-go-1234567890 ")["success"]
    auth = directory / "opencode/auth.json"
    assert json.loads(auth.read_text()) == {
        "openrouter": {"type": "api", "key": "x"},
        "opencode-go": {"type": "api", "key": "sk-go-1234567890"},
    }
    assert stat.S_IMODE(auth.stat().st_mode) == 0o600
    with pytest.raises(OperationError, match="过期"):
        logins.complete(started["session_id"], "opencode", seat, "sk-go-1234567890")
    # 默认席位不受影响；登录状态按席位读 auth.json。
    assert not (tmp_path / "home/.local/share/opencode/auth.json").exists()
    monkeypatch.setattr(module.shutil, "which", lambda name: "/bin/echo")
    status = module.cli_status("opencode", env)
    assert status["login"] == "ready" and status["account"] == "opencode-go, openrouter"
    seats.remove("opencode", seat)
    assert not directory.exists()


def sleeping_process() -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])


@pytest.fixture
def daemon(tmp_path, monkeypatch):
    instance = make_daemon(tmp_path)
    instance.socket_dir = Path(tempfile.mkdtemp(prefix="cm-", dir="/tmp"))
    started: list[str] = []

    def fake_start(provider):
        started.append(provider)
        instance.drivers[provider] = sleeping_process()

    monkeypatch.setattr(instance, "_start_driver", fake_start)
    instance.started = started
    yield instance
    for process in [*instance.drivers.values(), *(p for _, _, p in instance.retired)]:
        if process.poll() is None:
            process.kill()
            process.wait()
    shutil.rmtree(instance.socket_dir, ignore_errors=True)


def test_rotation_keeps_the_old_driver_until_its_requests_finish(daemon):
    old = sleeping_process()
    daemon.drivers["claude"] = old
    daemon.task_info["chat-1"] = {"provider": "claude", "driver_gen": 0}
    # 节点操作（技能安装等）不经驱动，不拖住旧驱动。
    daemon.task_info["op-1"] = {"provider": "claude"}
    daemon.rotate_driver("claude")
    assert daemon.driver_gen["claude"] == 1 and daemon.started == ["claude"]
    assert daemon.drivers["claude"] is not old and old.poll() is None
    assert daemon.socket_path("claude").name == "claude-1.sock"
    assert daemon.socket_path("claude", 0).name == "claude.sock"
    daemon.task_info.pop("chat-1")
    daemon.reap_retired()
    assert daemon.retired == []
    old.wait(timeout=10)


def test_retired_codex_driver_is_told_to_keep_no_processes(daemon, monkeypatch):
    signals = []
    for provider in ("claude", "codex"):
        daemon.drivers[provider] = old = sleeping_process()
        monkeypatch.setattr(
            old, "send_signal", lambda sig, name=provider: signals.append((name, sig))
        )
        daemon.task_info[provider] = {"provider": provider, "driver_gen": 0}
        daemon.rotate_driver(provider)
    assert signals == [("codex", signal.SIGUSR1)]


@pytest.mark.parametrize(
    ("provider", "config", "extra"),
    [
        ("codex", {}, []),
        ("codex", {"codex_keep_idle": False}, ["--keep-idle", "0"]),
        ("claude", {"codex_keep_idle": False}, []),
    ],
)
def test_keeping_codex_processes_can_be_switched_off(
    tmp_path, monkeypatch, provider, config, extra
):
    instance = make_daemon(tmp_path)
    instance.socket_dir = tmp_path / "run"
    instance.config.update(config)
    commands = []
    monkeypatch.setattr(
        module.subprocess, "Popen", lambda command, **_: commands.append(command) or object()
    )
    instance._start_driver(provider)
    assert commands[0][commands[0].index("--log-file") :] == ["--log-file", "-", *extra]


def test_activating_a_seat_switches_the_driver_and_reports_seats(daemon, monkeypatch):
    statuses = {}

    def fake_status(provider, env=None):
        home = (env or {}).get("CLAUDE_CONFIG_DIR", "default")
        return {"installed": True, "login": statuses.get(home, "ready"), "account": home}

    monkeypatch.setattr(module, "cli_status", fake_status)
    daemon.capabilities["claude"] = {
        "installed": True,
        "login": "ready",
        "account": "a@example.com",
    }
    agent = module.RuntimeAgent(daemon, "claude", "relay-claude")
    created = agent.dispatch({"type": "seat-create", "label": "张三"})
    seat = created["seat_id"]
    assert [s["id"] for s in created["seats"]] == [DEFAULT, seat]
    assert created["seats"][0] == {
        "id": DEFAULT,
        "label": "",
        "account": "a@example.com",
        "login": "ready",
        "active": True,
    }
    statuses[str(daemon.seats.directory("claude", seat))] = "required"
    with pytest.raises(OperationError, match="未登录"):
        agent.dispatch({"type": "seat-activate", "seat_id": seat})
    statuses.clear()
    switched = agent.dispatch({"type": "seat-activate", "seat_id": seat})
    assert [s["active"] for s in switched["seats"]] == [False, True]
    # 当前席位的账号立刻是新席位的，不用等下一次发现。
    seat_dir = str(daemon.seats.directory("claude", seat))
    assert switched["seats"][1]["account"] == seat_dir
    assert switched["seats"][0]["account"] == "default"
    assert daemon.capabilities["claude"]["account"] == seat_dir
    assert os.environ["CLAUDE_CONFIG_DIR"] == str(daemon.seats.directory("claude", seat))
    assert daemon.started == ["claude"] and daemon.driver_gen["claude"] == 1
    saved = json.loads(daemon.config_path.read_text())
    assert saved["seats"]["claude"]["active"] == seat
    # 已是当前席位：不再换驱动。
    agent.dispatch({"type": "seat-activate", "seat_id": seat})
    assert daemon.driver_gen["claude"] == 1
    with pytest.raises(OperationError, match="当前席位"):
        agent.dispatch({"type": "seat-remove", "seat_id": seat})
    agent.stop.set()


def test_codex_periodic_probe_reads_every_signed_in_seat(daemon, monkeypatch):
    agent = module.RuntimeAgent(daemon, "codex", "relay-codex")
    ready = daemon.seats.create("codex", "B")
    signed_out = daemon.seats.create("codex", "C")
    daemon.capabilities["codex"] = {
        "installed": True,
        "login": "ready",
        "plan_type": "pro",
        "seats": [
            {"id": DEFAULT, "login": "ready", "active": True},
            {"id": ready, "login": "ready", "active": False},
            {"id": signed_out, "login": "required", "active": False},
        ],
    }
    homes = []

    def limits(env=None):
        homes.append((env or {}).get("CODEX_HOME"))
        return {"seven_day": {"used_percentage": len(homes)}}

    reports = []
    monkeypatch.setattr(agent, "codex_limits", limits)
    monkeypatch.setattr(agent, "report", lambda endpoint, body: reports.append(body["rate_limits"]))
    agent.probe_rate_limits()
    # 当前席位照旧（带套餐）；备用席位只读已登录的，带自己的席位号。
    assert homes == [None, str(daemon.seats.directory("codex", ready))]
    assert reports == [
        {
            "seat_id": DEFAULT,
            "plan_type": "pro",
            "seven_day": {"used_percentage": 1},
            "source": "probe",
        },
        {"seven_day": {"used_percentage": 2}, "seat_id": ready, "source": "probe"},
    ]
    agent.stop.set()


def test_standby_seat_read_failure_is_not_reported(daemon, monkeypatch):
    agent = module.RuntimeAgent(daemon, "codex", "relay-codex")
    seat = daemon.seats.create("codex", "B")
    daemon.capabilities["codex"] = {
        "installed": True,
        "login": "ready",
        "seats": [
            {"id": DEFAULT, "login": "ready", "active": True},
            {"id": seat, "login": "ready", "active": False},
        ],
    }

    def limits(env=None):
        if (env or {}).get("CODEX_HOME"):
            raise OperationError("Codex 未返回额度数据")
        return {"seven_day": {"used_percentage": 9}}

    reports = []
    monkeypatch.setattr(agent, "codex_limits", limits)
    monkeypatch.setattr(agent, "report", lambda endpoint, body: reports.append(body["rate_limits"]))
    agent.probe_rate_limits()
    assert [r["seat_id"] for r in reports] == [DEFAULT]
    agent.stop.set()


def fake_claude(tmp_path, monkeypatch, output: str = "", code: int = 0) -> Path:
    """假的 claude：把收到的参数、CLAUDE_CONFIG_DIR 与当前目录记进文件，再输出 output。"""
    record = tmp_path / "claude-call.json"
    canned = tmp_path / "claude-output.txt"
    canned.write_text(output)
    script = tmp_path / "fake-claude"
    script.write_text(
        "#!"
        + sys.executable
        + "\n"
        + textwrap.dedent(
            f"""
            import json, os, sys
            call = {{"argv": sys.argv[1:], "home": os.environ.get("CLAUDE_CONFIG_DIR")}}
            call["cwd"] = os.getcwd()
            json.dump(call, open({str(record)!r}, "w"))
            sys.stdout.write(open({str(canned)!r}).read())
            sys.exit({code})
            """
        )
    )
    script.chmod(0o700)
    monkeypatch.setattr(module.shutil, "which", lambda name: str(script))
    return record


def signed_in(monkeypatch, login: str = "ready"):
    """读额度前会先查席位登录状态；假的 claude 回不出登录状态，这里直接指定。"""
    monkeypatch.setattr(module, "cli_status", lambda provider, env=None: {"login": login})


def test_claude_seat_quota_probe_sends_one_minimal_request_as_that_seat(
    daemon, monkeypatch, tmp_path
):
    signed_in(monkeypatch)
    events = [
        {"type": "system", "subtype": "init"},
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "rateLimitType": "five_hour",
                "utilization": 0.425,
                "resetsAt": 1792468800,
                "unifiedWindows": {"seven_day": {"utilization": 0.07, "resetsAt": 1792900000}},
            },
        },
        {"type": "result", "result": "OK"},
    ]
    output = "not json\n" + "\n".join(json.dumps(e) for e in events) + "\n"
    record = fake_claude(tmp_path, monkeypatch, output)
    agent = module.RuntimeAgent(daemon, "claude", "relay-claude")
    seat = daemon.seats.create("claude", "张三")
    result = agent.dispatch({"type": "seat-quota-probe", "seat_id": seat})
    limits = result["rate_limits"]
    assert result["success"] is True and result["seat_id"] == seat
    assert limits["five_hour"] == {"used_percentage": 42.5, "resets_at": 1792468800}
    assert limits["seven_day"] == {"used_percentage": 7.0, "resets_at": 1792900000}
    assert limits["seat_id"] == seat and limits["source"] == "probe" and limits["observed_at"]
    call = json.loads(record.read_text())
    # 用的是这个席位的配置目录，请求与健康检查同一种：只回 OK、不用工具、一轮。
    assert call["home"] == str(daemon.seats.directory("claude", seat))
    assert call["argv"] == [
        "-p",
        "Reply OK. Do not use any tools.",
        "--verbose",
        "--output-format",
        "stream-json",
        "--max-turns",
        "1",
        "--permission-mode",
        "plan",
    ]
    assert Path(call["cwd"]).name == ".coreman-health"
    # 不换当前席位、不换驱动。
    assert daemon.seats.active("claude") == DEFAULT and daemon.driver_gen["claude"] == 0
    with pytest.raises(OperationError, match="席位不存在"):
        agent.dispatch({"type": "seat-quota-probe", "seat_id": "bbbbbbbbbbbb"})
    agent.stop.set()


def test_claude_seat_quota_probe_refuses_a_signed_out_seat_before_any_request(
    daemon, monkeypatch, tmp_path
):
    record = fake_claude(tmp_path, monkeypatch, json.dumps({"type": "result", "result": "OK"}))
    signed_in(monkeypatch, "required")
    agent = module.RuntimeAgent(daemon, "claude", "relay-claude")
    seat = daemon.seats.create("claude", "张三")
    with pytest.raises(OperationError, match="该席位未登录"):
        agent.dispatch({"type": "seat-quota-probe", "seat_id": seat})
    assert not record.exists()
    agent.stop.set()


def test_claude_seat_quota_probe_without_quota_events(daemon, monkeypatch, tmp_path):
    signed_in(monkeypatch)
    fake_claude(tmp_path, monkeypatch, json.dumps({"type": "result", "result": "OK"}) + "\n")
    agent = module.RuntimeAgent(daemon, "claude", "relay-claude")
    result = agent.dispatch({"type": "seat-quota-probe", "seat_id": DEFAULT})
    assert result["rate_limits"] == {
        "read_status": "no_data",
        "seat_id": DEFAULT,
        "source": "probe",
    }
    fake_claude(tmp_path, monkeypatch, "", code=1)
    with pytest.raises(OperationError, match="已登录"):
        agent.dispatch({"type": "seat-quota-probe", "seat_id": DEFAULT})
    opencode = module.RuntimeAgent(daemon, "opencode", "relay-opencode")
    with pytest.raises(OperationError, match="没有 OpenCode Go 的 API Key"):
        opencode.dispatch({"type": "seat-quota-probe", "seat_id": DEFAULT})
    agent.stop.set()
    opencode.stop.set()


def test_codex_seat_quota_probe_reads_limits_with_the_seat_environment(daemon, monkeypatch):
    agent = module.RuntimeAgent(daemon, "codex", "relay-codex")
    seat = daemon.seats.create("codex", "B")
    homes = []

    def limits(env=None):
        homes.append((env or {}).get("CODEX_HOME"))
        return {"plan_type": "pro", "five_hour": {"used_percentage": 3}}

    monkeypatch.setattr(agent, "codex_limits", limits)
    result = agent.dispatch({"type": "seat-quota-probe", "seat_id": seat})
    assert homes == [str(daemon.seats.directory("codex", seat))]
    assert result["rate_limits"] == {
        "plan_type": "pro",
        "five_hour": {"used_percentage": 3},
        "seat_id": seat,
        "source": "probe",
    }
    agent.stop.set()


def test_codex_limits_carry_the_account_signed_in_on_that_seat(daemon, monkeypatch):
    agent = module.RuntimeAgent(daemon, "codex", "relay-codex")
    seat = daemon.seats.create("codex", "B")
    env = daemon.seats.env("codex", seat)
    window = {"seven_day": {"used_percentage": 3}}
    monkeypatch.setattr(Agent, "codex_limits", lambda self, env=None: dict(window))
    # 读不到账号：不带这个字段，平台按心跳认。
    assert agent.codex_limits(env) == window
    claims = base64.urlsafe_b64encode(json.dumps({"email": "b@example.com"}).encode()).decode()
    auth = {"tokens": {"id_token": f"x.{claims.rstrip('=')}.x"}}
    (Path(env["CODEX_HOME"]) / "auth.json").write_text(json.dumps(auth))
    assert agent.codex_limits(env) == {**window, "account": "b@example.com"}
    agent.stop.set()


def test_opencode_quota_is_read_with_the_seat_environment(daemon, monkeypatch):
    agent = module.RuntimeAgent(daemon, "opencode", "relay-opencode")
    seat = daemon.seats.create("opencode", "B")
    homes, reported = [], []

    def limits(env):
        homes.append(env.get("OPENCODE_SEAT_HOME"))
        return {"five_hour": {"used_percentage": 3}}

    monkeypatch.setattr("runtime_daemon.opencode_usage.opencode_go_limits", limits)
    monkeypatch.setattr(agent, "report", lambda path, body: reported.append((path, body)))
    result = agent.dispatch({"type": "seat-quota-probe", "seat_id": seat})
    assert homes == [str(daemon.seats.directory("opencode", seat))]
    assert result["rate_limits"] == {
        "five_hour": {"used_percentage": 3},
        "seat_id": seat,
        "source": "probe",
    }
    # 定时兜底读当前席位，同样按「probe」上报，不再报「未接入」。
    agent.probe_rate_limits()
    assert reported[-1][0] == "relay/rate-limits"
    assert reported[-1][1]["rate_limits"]["source"] == "probe"
    assert reported[-1][1]["rate_limits"]["five_hour"] == {"used_percentage": 3}
    agent.stop.set()


def test_claude_seat_quota_probe_timeout_kills_the_whole_process_group(
    daemon, monkeypatch, tmp_path
):
    signed_in(monkeypatch)
    fake_claude(tmp_path, monkeypatch)
    killed = []

    class Hung:
        pid = 4242

        def __init__(self, *args, **kwargs):
            pass

        def communicate(self, timeout=None):
            raise subprocess.TimeoutExpired("claude", timeout)

        def wait(self):
            killed.append("waited")

    monkeypatch.setattr(module.subprocess, "Popen", Hung)
    monkeypatch.setattr(module.os, "killpg", lambda pid, sig: killed.append((pid, sig)))
    agent = module.RuntimeAgent(daemon, "claude", "relay-claude")
    with pytest.raises(OperationError, match="额度请求没有完成"):
        agent.dispatch({"type": "seat-quota-probe", "seat_id": DEFAULT})
    assert killed == [(4242, module.signal.SIGKILL), "waited"]
    agent.stop.set()


def test_standby_seat_os_error_does_not_stop_the_other_seats(daemon, monkeypatch):
    agent = module.RuntimeAgent(daemon, "codex", "relay-codex")
    broken = daemon.seats.create("codex", "B")
    fine = daemon.seats.create("codex", "C")
    daemon.capabilities["codex"] = {
        "installed": True,
        "login": "ready",
        "seats": [
            {"id": DEFAULT, "login": "ready", "active": True},
            {"id": broken, "login": "ready", "active": False},
            {"id": fine, "login": "ready", "active": False},
        ],
    }

    def limits(env=None):
        home = (env or {}).get("CODEX_HOME")
        if home == str(daemon.seats.directory("codex", broken)):
            raise FileNotFoundError("codex")
        return {"seven_day": {"used_percentage": 5}}

    reports = []
    monkeypatch.setattr(agent, "codex_limits", limits)
    monkeypatch.setattr(agent, "report", lambda endpoint, body: reports.append(body["rate_limits"]))
    agent.probe_rate_limits()
    assert [r["seat_id"] for r in reports] == [DEFAULT, fine]
    agent.stop.set()


def test_antigravity_has_no_seat_quota_probe(daemon):
    agent = module.RuntimeAgent(daemon, "antigravity", "relay-antigravity")
    with pytest.raises(OperationError, match="没有额度数据"):
        agent.dispatch({"type": "seat-quota-probe", "seat_id": DEFAULT})
    agent.stop.set()


FAKE_AGY = textwrap.dedent(
    """\
    #!{python}
    import json, os, sys, time
    assert os.environ["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "true"
    print("Welcome to the Antigravity CLI. You are currently not signed in.", flush=True)
    print("Select login method:\\n > 1. Google OAuth\\n   2. Use a project", flush=True)
    sys.stdin.readline()
    print("\\x1b[2J Open the URL below in your browser:", flush=True)
    print(" https://accounts.google.com/o/oauth2/auth?client_id=abc&state=xyz", flush=True)
    print(" After authenticating, copy the code displayed in the browser and paste it below:")
    print(" authorization code...", flush=True)
    code = sys.stdin.readline().strip()
    if code != "4/good-code":
        print('Got an error: token exchange failed: oauth2: "invalid_grant"', flush=True)
        time.sleep(60)
    path = os.path.join(os.environ["HOME"], ".gemini/antigravity-cli/antigravity-oauth-token")
    os.makedirs(os.path.dirname(path))
    json.dump({{"id_token_email": "b@example.com", "token": {{}}}}, open(path, "w"))
    print("? for shortcuts", flush=True)
    time.sleep(60)
    """
)


@pytest.fixture
def agy(tmp_path, monkeypatch):
    bin_dir = tmp_path / "agy-bin"
    bin_dir.mkdir()
    script = bin_dir / "agy"
    script.write_text(FAKE_AGY.format(python=sys.executable))
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


def agy_token(home: Path) -> Path:
    return home / ".gemini/antigravity-cli/antigravity-oauth-token"


def write_token(path: Path, email: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"id_token_email": email}))


def test_antigravity_login_runs_in_a_scratch_home_and_keeps_the_token_with_the_seat(tmp_path, agy):
    seats, _ = make_seats(tmp_path)
    seat = seats.create("antigravity", "B")
    logins = SeatLogins()

    def deliver(token: Path) -> None:
        seats.save_antigravity_token(seat, token)

    started = logins.start("antigravity", seat, seats.env("antigravity", seat), tmp_path, deliver)
    assert started["authorization_url"] == (
        "https://accounts.google.com/o/oauth2/auth?client_id=abc&state=xyz"
    )
    assert started["needs_code"] is True
    scratch = logins.sessions[started["session_id"]].scratch
    assert scratch is not None and scratch.is_dir()
    with pytest.raises(OperationError, match="格式"):
        logins.complete(started["session_id"], "antigravity", seat, "bad code")
    assert logins.complete(started["session_id"], "antigravity", seat, "4/good-code")["success"]
    # 不是当前席位：令牌收在席位目录里，默认位置不动；临时 HOME 已清掉，CLI 进程已结束。
    assert module.antigravity_account(seats.env("antigravity", seat)) == "b@example.com"
    assert not agy_token(tmp_path / "home").exists() and not scratch.exists()
    assert not logins.sessions


def test_antigravity_login_with_a_wrong_code_fails(tmp_path, agy):
    seats, _ = make_seats(tmp_path)
    logins = SeatLogins()
    started = logins.start(
        "antigravity", DEFAULT, seats.env("antigravity", DEFAULT), tmp_path, lambda token: None
    )
    with pytest.raises(OperationError, match="失效"):
        logins.complete(started["session_id"], "antigravity", DEFAULT, "4/wrong-code")
    assert not logins.sessions


def test_new_antigravity_seat_is_reported_without_waiting_for_cli(daemon, monkeypatch):
    daemon.capabilities["antigravity"] = {"installed": True, "login": "ready"}
    agent = module.RuntimeAgent(daemon, "antigravity", "relay-antigravity")
    monkeypatch.setattr(module, "cli_status", lambda *_: pytest.fail("empty seat ran agy"))
    created = agent.dispatch({"type": "seat-create", "label": "B"})
    spare = created["seats"][1]
    assert spare["id"] == created["seat_id"] and spare["login"] == "required"
    write_token(daemon.seats.antigravity_token(spare["id"]), "b@example.com")
    monkeypatch.setattr(module, "cli_status", lambda *_: {"login": "unknown"})
    pending = daemon.seat_states("antigravity")[1]
    assert pending["account"] == "b@example.com" and pending["login"] == "unknown"
    agent.stop.set()


def test_antigravity_seats_swap_the_token_file_and_leave_home_alone(tmp_path):
    seats, _ = make_seats(tmp_path)
    home = tmp_path / "home"
    write_token(agy_token(home), "a@example.com")
    seat = seats.create("antigravity", "B")
    with pytest.raises(OperationError, match="未登录"):
        seats.activate("antigravity", seat)
    assert seats.active("antigravity") == DEFAULT
    write_token(seats.antigravity_token(seat), "b@example.com")
    # 当前席位用原来的 HOME；别的席位查状态时才把 HOME 指到席位目录。
    assert seats.env("antigravity", DEFAULT).get("HOME") == os.environ.get("HOME")
    assert seats.env("antigravity", seat)["HOME"] == str(seats.antigravity_home(seat))

    seats.activate("antigravity", seat)
    assert module.antigravity_account({"HOME": str(home)}) == "b@example.com"
    assert module.antigravity_account(seats.env("antigravity", DEFAULT)) == "a@example.com"
    assert seats.env("antigravity", seat).get("HOME") == os.environ.get("HOME")

    seats.activate("antigravity", DEFAULT)
    assert module.antigravity_account({"HOME": str(home)}) == "a@example.com"
    assert module.antigravity_account(seats.env("antigravity", seat)) == "b@example.com"
    seats.remove("antigravity", seat)
    assert not seats.antigravity_home(seat).exists()


def test_token_seat_reports_no_account_and_rotates_the_active_driver(daemon, cli, monkeypatch):
    def fake_status(provider, env=None):
        return {"installed": True, "login": "ready", "account": "old@example.com"}

    monkeypatch.setattr(module, "cli_status", fake_status)
    daemon.capabilities["claude"] = {"installed": True, "login": "ready", "account": "a@x.com"}
    agent = module.RuntimeAgent(daemon, "claude", "relay-claude")
    seat = agent.dispatch({"type": "seat-create", "label": "B"})["seat_id"]
    started = agent.dispatch({"type": "seat-login-start", "seat_id": seat, "method": "token"})
    assert "scope=user%3Ainference" in started["authorization_url"]
    done = agent.dispatch(
        {
            "type": "seat-login-complete",
            "seat_id": seat,
            "session_id": started["session_id"],
            "code": "good-code-123#state",
        }
    )
    state = done["seats"][1]
    # 配置目录里留下的旧账号不一定是这枚令牌的，不报。
    assert state["auth"] == "token" and state["account"] == ""
    assert state["token_expires_at"] == daemon.seats.claude_token_expires(seat)
    assert daemon.driver_gen["claude"] == 0  # 不是当前席位，不换驱动
    switched = agent.dispatch({"type": "seat-activate", "seat_id": seat})
    assert switched["seats"][1]["account"] == "" and daemon.capabilities["claude"]["account"] == ""
    assert os.environ["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN
    assert daemon.driver_gen["claude"] == 1
    # 当前席位改回浏览器登录：删掉令牌、换驱动。
    again = agent.dispatch({"type": "seat-login-start", "seat_id": seat})
    agent.dispatch(
        {
            "type": "seat-login-complete",
            "seat_id": seat,
            "session_id": again["session_id"],
            "code": "good-code-123#state",
        }
    )
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in os.environ
    assert daemon.driver_gen["claude"] == 2
    assert "auth" not in daemon.seat_states("claude")[1]
    agent.stop.set()


def test_login_refresh_only_checks_active_and_bypasses_cache(daemon, monkeypatch):
    from runtime_daemon import antigravity

    agent = module.RuntimeAgent(daemon, "antigravity", "relay-agy")
    standby = {"id": "bbbbbbbbbbbb", "active": False, "login": "required"}
    daemon.capabilities["antigravity"] = {
        "login": "required",
        "seats": [{"id": DEFAULT, "active": True}, standby],
    }
    calls = []
    monkeypatch.setattr(antigravity, "forget_antigravity_usage", lambda: calls.append("clear"))

    def status(provider):
        calls.append(provider)
        return {"login": "ready", "account": "new@example.com"}

    monkeypatch.setattr(module, "cli_status", status)
    monkeypatch.setattr(agent, "health_check", lambda: calls.append("verify") or "healthy")
    monkeypatch.setattr(agent, "probe_rate_limits", lambda *, standby: calls.append(standby))
    result = agent.dispatch({"type": "seat-login-refresh"})
    assert result["seats"][0]["login"] == "ready"
    assert result["seats"][1] == standby
    assert daemon.capabilities["antigravity"]["account"] == "new@example.com"
    assert calls == ["clear", "antigravity"]
    agent.dispatch({"type": "seat-login-verify", "seat_id": DEFAULT})
    assert calls[2:] == ["verify", False]


@pytest.mark.parametrize("active", [True, False])
def test_import_claude_token_verifies_before_replacing(daemon, monkeypatch, tmp_path, active, cli):
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    agent = module.RuntimeAgent(daemon, "claude", "relay-claude")
    daemon.capabilities["claude"] = {"installed": True, "login": "required"}
    spare = agent.dispatch({"type": "seat-create", "label": "B"})["seat_id"]
    seat = DEFAULT if active else spare
    session = agent.dispatch({"type": "seat-login-start", "seat_id": seat})["session_id"]
    request = {
        "type": "seat-login-complete",
        "method": "import_token",
        "seat_id": seat,
        "token": TOKEN,
    }
    fake_claude(tmp_path, monkeypatch, '{"type":"result","subtype":"error","is_error":true}')
    with pytest.raises(OperationError, match="验证未通过"):
        agent.dispatch(request)
    assert daemon.seats.claude_token(seat) is None
    assert daemon.started == []
    record = fake_claude(
        tmp_path, monkeypatch, '{"type":"result","subtype":"success","result":"OK"}'
    )
    result = agent.dispatch(request)
    state = next(row for row in result["seats"] if row["id"] == seat)
    assert state["auth"] == "token" and state["login"] == "ready"
    assert state["token_expires_at"] is None
    assert TOKEN not in repr(result) and TOKEN not in record.read_text()
    assert session not in daemon.seat_logins.sessions
    assert daemon.seats.env("claude", seat)["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN
    assert daemon.started == (["claude"] if active else [])
    assert daemon.capabilities["claude"]["login"] == ("ready" if active else "required")
    fake_claude(
        tmp_path, monkeypatch, '{"type":"result","subtype":"success","result":"OK"}', code=1
    )
    with pytest.raises(OperationError, match="验证未通过"):
        agent.dispatch({**request, "token": TOKEN + "B"})
    assert daemon.seats.env("claude", seat)["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN


def test_browser_login_rejects_token_without_consuming_code(tmp_path, cli):
    seats, _ = make_seats(tmp_path)
    logins = SeatLogins()
    started = logins.start("claude", DEFAULT, seats.env("claude", DEFAULT), tmp_path)
    with pytest.raises(OperationError, match="粘贴 Token"):
        logins.complete(started["session_id"], "claude", DEFAULT, TOKEN)
    assert logins.complete(started["session_id"], "claude", DEFAULT, "good-code-123#state")[
        "success"
    ]


def install_script(tmp_path, monkeypatch, name, body):
    path = tmp_path / "short-bin" / name
    path.parent.mkdir()
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{path.parent}{os.pathsep}{os.environ['PATH']}")


def test_antigravity_that_cannot_start_is_reported(tmp_path, monkeypatch):
    # macOS 上往对端已经退出的终端里写会报错，Linux 上写得进去；提示都要说得清。
    install_script(tmp_path, monkeypatch, "agy", "echo 'cannot start'\nexit 1")
    seats, _ = make_seats(tmp_path)
    seat = seats.create("antigravity", "B")
    logins = SeatLogins()
    with pytest.raises(OperationError, match="没有给出登录链接"):
        logins.start("antigravity", seat, seats.env("antigravity", seat), tmp_path)
    assert logins.sessions == {}


def test_a_code_for_a_cli_that_has_exited_is_reported(tmp_path, monkeypatch):
    link = "https://claude.example/oauth/authorize?x=1"
    install_script(tmp_path, monkeypatch, "claude", f"echo '{link}'\nexit 1")
    seats, _ = make_seats(tmp_path)
    seat = seats.create("claude", "B")
    logins = SeatLogins()
    started = logins.start("claude", seat, seats.env("claude", seat), tmp_path)
    logins.sessions[started["session_id"]].proc.wait(10)
    with pytest.raises(OperationError, match="未能完成登录"):
        logins.complete(started["session_id"], "claude", seat, "good-code-123#state")
    assert logins.sessions == {}


@pytest.fixture
def full_disk(monkeypatch):
    """跨文件系统的 move：先建目标文件、写到一半磁盘满。返回登记哪些来源会这样的集合。"""
    sources: set[Path] = set()
    move = shutil.move

    def half(source, target):
        if Path(source) in sources:
            Path(target).write_text("")
            raise OSError(errno.ENOSPC, "No space left on device")
        return move(source, target)

    monkeypatch.setattr(seats_module.shutil, "move", half)
    return sources


@pytest.mark.parametrize("restorable", [True, False])
def test_a_half_written_antigravity_switch_loses_no_token(tmp_path, full_disk, restorable):
    seats, _ = make_seats(tmp_path)
    home = {"HOME": str(tmp_path / "home")}
    write_token(agy_token(tmp_path / "home"), "a@example.com")
    spare = seats.create("antigravity", "B")
    write_token(seats.antigravity_token(spare), "b@example.com")
    parked = agy_token(seats.antigravity_home(DEFAULT))
    full_disk.add(seats.antigravity_token(spare))
    if not restorable:
        full_disk.add(parked)
    with pytest.raises(OperationError, match="无法切换"):
        seats.activate("antigravity", spare)
    assert seats.active("antigravity") == DEFAULT
    if restorable:
        assert module.antigravity_account(home) == "a@example.com"
    # 磁盘恢复后切过去再切回来，两份令牌都在。
    full_disk.clear()
    seats.activate("antigravity", spare)
    assert module.antigravity_account(home) == "b@example.com"
    seats.activate("antigravity", DEFAULT)
    assert module.antigravity_account(home) == "a@example.com"


def test_a_new_antigravity_login_that_cannot_be_saved_keeps_the_old_token(tmp_path, full_disk):
    seats, _ = make_seats(tmp_path)
    write_token(agy_token(tmp_path / "home"), "a@example.com")
    fresh = tmp_path / "scratch-token"
    write_token(fresh, "new@example.com")
    full_disk.add(fresh)
    with pytest.raises(OSError):
        seats.save_antigravity_token(DEFAULT, fresh)
    assert module.antigravity_account({"HOME": str(tmp_path / "home")}) == "a@example.com"
    assert [p.name for p in agy_token(tmp_path / "home").parent.iterdir()] == [
        "antigravity-oauth-token"
    ]
