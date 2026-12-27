"""席位登录与 MCP 授权的失败一侧：退出登录、换席位、到期清理、数量上限、CLI 出错时的提示。

CLI 都用 PATH 里的假脚本：记下带着什么参数、以哪个席位的身份运行，再按用例的要求给链接、
不给链接、赖着不走或以错误码退出。
"""

import contextlib
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import textwrap
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from runtime_daemon import mcp_oauth
from runtime_daemon import seats as seats_module
from runtime_daemon.agent import Agent, OperationError
from runtime_daemon.antigravity import antigravity_account
from runtime_daemon.seats import DEFAULT, SeatLogins
from tests.unit import test_runtime_seats as seat_cases

clean_env, make_seats = seat_cases.clean_env, seat_cases.make_seats

CLAUDE_LINK = "https://claude.example/oauth/authorize?code=true"
CODEX_LINK = "https://codex.example/device"
AGY_LINK = "https://accounts.google.com/o/oauth2/auth?client_id=abc"
WAIT = "exec sleep 60"


@pytest.fixture
def cli(tmp_path, monkeypatch):
    """往 PATH 最前面放假 CLI；用例结束把还活着的都结束掉。"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log, pids = tmp_path / "cli.log", tmp_path / "cli.pids"

    class Cli:
        def add(self, name: str, body: str) -> None:
            path = bin_dir / name
            path.write_text(
                f'#!/bin/sh\necho $$ >> "{pids}"\n'
                f'printf "%s\\n" "{name} $*|$CLAUDE_CONFIG_DIR$CODEX_HOME'
                f'|$CLAUDE_CODE_OAUTH_TOKEN" >> "{log}"\n{body}\n'
            )
            path.chmod(path.stat().st_mode | stat.S_IEXEC)

        def only(self) -> None:
            """PATH 上只剩假 CLI：没放进来的就是没安装。"""
            monkeypatch.setenv("PATH", str(bin_dir))

        def calls(self) -> list[list[str]]:
            return (
                [line.split("|") for line in log.read_text().splitlines()] if log.exists() else []
            )

    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    yield Cli()
    for pid in pids.read_text().split() if pids.exists() else ():
        with contextlib.suppress(OSError):
            os.kill(int(pid), signal.SIGKILL)


@pytest.fixture
def terminals(monkeypatch):
    """登录时为 CLI 开的伪终端（两端的文件描述符）。"""
    opened: list[int] = []
    openpty = os.openpty

    def remembered():
        pair = openpty()
        opened.extend(pair)
        return pair

    monkeypatch.setattr(os, "openpty", remembered)
    return opened


def all_closed(descriptors: list[int]) -> bool:
    """都关掉了：反复点登录不会把守护进程的文件描述符耗光。"""
    for descriptor in descriptors:
        with contextlib.suppress(OSError):
            os.fstat(descriptor)
            return False
    return True


# ---------------------------------------------------------------------------
# 移除席位、切换席位
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("provider", "command"), [("claude", "claude auth logout"), ("codex", "codex logout")]
)
def test_removing_a_seat_signs_out_that_seat_not_the_one_in_use(tmp_path, cli, provider, command):
    cli.add(provider, f'cat "$CLAUDE_CONFIG_DIR$CODEX_HOME/account" >> "{tmp_path}/signed-out"')
    seats, config = make_seats(tmp_path)
    working, spare = seats.create(provider, "在用"), seats.create(provider, "备用")
    for seat in (working, spare):
        (seats.directory(provider, seat) / "account").write_text(seat)
    if provider == "claude":
        seats.save_claude_token(working, seat_cases.TOKEN)
    # 切换之后，守护进程自己的环境里就是在用席位的目录和令牌。
    seats.activate(provider, working)
    seats.remove(provider, spare)
    # 退出登录带的是被移除席位的目录，也不带在用席位的长期令牌；否则整台节点都要重新登录。
    assert cli.calls() == [[command, str(seats.directory(provider, spare)), ""]]
    # 先退出登录再删目录：目录先没了，CLI 读不到令牌，远端会话就退不掉。
    assert (tmp_path / "signed-out").read_text() == spare
    assert not seats.directory(provider, spare).exists()
    assert seats.directory(provider, working).is_dir() and seats.active(provider) == working
    assert list(config["seats"][provider]["items"]) == [working]


@pytest.mark.parametrize("hangs", [False, True], ids=["fails", "hangs"])
def test_a_seat_is_removed_even_when_signing_out_fails(tmp_path, cli, monkeypatch, hangs):
    cli.add("claude", WAIT if hangs else "exit 1")
    run, outcomes = subprocess.run, []

    def observed(*args, **options):
        # 卡住的 CLI 本来等 30 秒才放弃，这里不真等。
        try:
            result = run(*args, **{**options, "timeout": 0.3 if hangs else options["timeout"]})
        except subprocess.TimeoutExpired:
            outcomes.append("gave up")
            raise
        outcomes.append(result.returncode)
        return result

    monkeypatch.setattr(seats_module.subprocess, "run", observed)
    seats, config = make_seats(tmp_path)
    spare = seats.create("claude", "备用")
    seats.remove("claude", spare)
    assert outcomes == (["gave up"] if hangs else [1])
    assert not seats.directory("claude", spare).exists()
    assert config["seats"]["claude"]["items"] == {}


def test_a_seat_switch_that_fails_halfway_puts_the_token_back(tmp_path, monkeypatch):
    monkeypatch.delenv("COREMAN_ANTIGRAVITY_SEAT", raising=False)
    seats, config = make_seats(tmp_path)
    home = tmp_path / "home"
    seat_cases.write_token(seat_cases.agy_token(home), "a@example.com")
    spare = seats.create("antigravity", "备用")
    stored = seats.antigravity_token(spare)
    seat_cases.write_token(stored, "b@example.com")
    move = shutil.move

    def disk_error(source, target):
        if Path(source) == stored:
            raise OSError(5, "Input/output error")
        return move(source, target)

    # 在用席位的令牌已经收走，备用席位的令牌却搬不过来。
    monkeypatch.setattr(seats_module.shutil, "move", disk_error)
    with pytest.raises(OperationError, match="无法切换 Antigravity"):
        seats.activate("antigravity", spare)
    assert antigravity_account({"HOME": str(home)}) == "a@example.com"
    assert antigravity_account(seats.env("antigravity", spare)) == "b@example.com"
    assert seats.active("antigravity") == DEFAULT
    assert config["seats"]["antigravity"]["active"] == DEFAULT
    assert "COREMAN_ANTIGRAVITY_SEAT" not in os.environ

    # 磁盘恢复后照常能切。
    monkeypatch.setattr(seats_module.shutil, "move", move)
    seats.activate("antigravity", spare)
    assert antigravity_account({"HOME": str(home)}) == "b@example.com"


def test_the_number_of_seats_is_limited(tmp_path):
    seats, config = make_seats(tmp_path)
    created = [seats.create("opencode", f"席位 {n}") for n in range(20)]
    with pytest.raises(OperationError, match="席位数量已达上限"):
        seats.create("opencode", "再来一个")
    directories = tmp_path / "data/seats/opencode"
    assert {p.name for p in directories.iterdir()} == set(created)
    assert list(config["seats"]["opencode"]["items"]) == created
    # 别的 AI 各算各的；移除一个之后又能添加。
    seats.create("codex", "B")
    seats.remove("opencode", created[0])
    assert seats.create("opencode", "再来一个") in seats.ids("opencode")


# ---------------------------------------------------------------------------
# 席位登录：没人管的登录怎么结束
# ---------------------------------------------------------------------------


class HeldTimer:
    """到期由用例触发，不真等 15 分钟。"""

    made: list["HeldTimer"] = []

    def __init__(self, interval, function, args=()):
        self.interval, self.function, self.args, self.started = interval, function, args, False
        self.daemon = False
        self.made.append(self)

    def start(self):
        self.started = True

    def fire(self):
        assert self.started, "没有启动的定时器不会到期"
        self.function(*self.args)


def sign_in(logins: SeatLogins, seats, provider: str, seat: str, cwd: Path) -> dict:
    return logins.start(provider, seat, seats.env(provider, seat), cwd)


def test_an_abandoned_seat_login_ends_when_its_link_expires(tmp_path, cli, monkeypatch):
    monkeypatch.setattr(HeldTimer, "made", [])
    monkeypatch.setattr(seats_module.threading, "Timer", HeldTimer)
    cli.add("claude", f'echo "{CLAUDE_LINK}"\n{WAIT}')
    seats, _ = make_seats(tmp_path)
    seat = seats.create("claude", "B")
    logins = SeatLogins()
    started = sign_in(logins, seats, "claude", seat, tmp_path)
    process = logins.sessions[started["session_id"]].proc
    [timer] = HeldTimer.made
    assert timer.interval == started["expires_in"] == 900 and process.poll() is None
    assert timer.daemon, "节点停止时会被没到期的登录拖住"
    timer.fire()
    # 没人回来完成：CLI 不留在节点上，之后再交认证码要求重新开始。
    assert process.poll() is not None and logins.sessions == {}
    with pytest.raises(OperationError, match="登录已过期"):
        logins.complete(started["session_id"], "claude", seat, "good-code-123#state")
    timer.fire()  # 已经结束的登录到期时什么也不做


@pytest.mark.parametrize("next_step", ["another-login", "late-code"])
def test_an_expired_seat_login_is_cleared_by_the_next_step(tmp_path, cli, monkeypatch, next_step):
    # 定时器没赶上（例如机器休眠过）时，下一次登录或补交认证码顺带清掉过期的。
    monkeypatch.setattr(seats_module, "COMPLETE_TIMEOUT", 0.2)
    cli.add("claude", f'echo "{CLAUDE_LINK}"\n{WAIT}')
    seats, _ = make_seats(tmp_path)
    old, new = seats.create("claude", "B"), seats.create("claude", "C")
    logins = SeatLogins()
    started = sign_in(logins, seats, "claude", old, tmp_path)
    session = logins.sessions[started["session_id"]]
    session.created -= seats_module.SESSION_TTL + 1
    if next_step == "late-code":
        with pytest.raises(OperationError, match="登录已过期"):
            logins.complete(started["session_id"], "claude", old, "good-code-123#state")
        assert logins.sessions == {}
    else:
        later = sign_in(logins, seats, "claude", new, tmp_path)
        assert list(logins.sessions) == [later["session_id"]]
        logins.close(later["session_id"])
    assert session.proc.poll() is not None


def test_a_login_that_ignores_the_stop_signal_is_killed(tmp_path, cli, monkeypatch):
    cli.add("claude", f'trap "" TERM\necho "{CLAUDE_LINK}"\n{WAIT}')
    seats, _ = make_seats(tmp_path)
    seat = seats.create("claude", "B")
    logins = SeatLogins()
    started = sign_in(logins, seats, "claude", seat, tmp_path)
    process = logins.sessions[started["session_id"]].proc
    wait = process.wait
    monkeypatch.setattr(process, "wait", lambda timeout=None: wait(0.2))  # 不真等 3 秒
    logins.close(started["session_id"])
    assert wait(10) == -signal.SIGKILL
    assert logins.sessions == {}


def test_logins_in_progress_are_limited(tmp_path, cli, monkeypatch):
    monkeypatch.setattr(seats_module, "MAX_SESSIONS", 2)
    cli.add("claude", f'echo "{CLAUDE_LINK}"\n{WAIT}')
    seats, _ = make_seats(tmp_path)
    first, second, third = (seats.create("claude", name) for name in "ABC")
    logins = SeatLogins()
    sign_in(logins, seats, "claude", first, tmp_path)
    kept = sign_in(logins, seats, "claude", second, tmp_path)
    with pytest.raises(OperationError, match="进行中的登录过多"):
        sign_in(logins, seats, "claude", third, tmp_path)
    assert len(cli.calls()) == 2 and len(logins.sessions) == 2
    # 同一席位重新登录是换掉旧的，不算多出来的。
    again = sign_in(logins, seats, "claude", first, tmp_path)
    assert set(logins.sessions) == {kept["session_id"], again["session_id"]}
    for key in list(logins.sessions):
        logins.close(key)


def test_api_key_logins_in_progress_are_limited(tmp_path):
    # OpenCode 只等贴回 API Key，不起 CLI，单独计数。
    seats, _ = make_seats(tmp_path)
    created = [seats.create("opencode", f"席位 {n}") for n in range(11)]
    logins = SeatLogins()
    started = [sign_in(logins, seats, "opencode", seat, tmp_path) for seat in created[:10]]
    with pytest.raises(OperationError, match="进行中的登录过多"):
        sign_in(logins, seats, "opencode", created[10], tmp_path)
    # 同一席位重新开始是换掉旧的，不算多出来的。
    started[1] = sign_in(logins, seats, "opencode", created[1], tmp_path)
    assert len(logins.pending_keys) == 10 and started[1]["session_id"] in logins.pending_keys
    # 有一个过期了就腾出位置，过期的那个也不能再完成。
    key = started[0]["session_id"]
    seat, env, begun = logins.pending_keys[key]
    logins.pending_keys[key] = (seat, env, begun - seats_module.SESSION_TTL - 1)
    with pytest.raises(OperationError, match="登录已过期"):
        logins.complete(key, "opencode", seat, "sk-go-1234567890")
    sign_in(logins, seats, "opencode", created[10], tmp_path)
    assert key not in logins.pending_keys and len(logins.pending_keys) == 10


@pytest.mark.parametrize("provider", ["claude", "codex", "antigravity"])
def test_a_missing_cli_is_reported_and_leaves_nothing_open(
    tmp_path, cli, terminals, monkeypatch, provider
):
    cli.only()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(seats_module.tempfile, "tempdir", str(scratch))
    seats, _ = make_seats(tmp_path)
    seat = seats.create(provider, "B")
    logins = SeatLogins()
    with pytest.raises(OperationError, match="无法启动 CLI 登录"):
        sign_in(logins, seats, provider, seat, tmp_path)
    assert logins.sessions == {}
    assert list(scratch.glob("coreman-agy-login-*")) == []
    assert len(terminals) == 2 and all_closed(terminals)


@pytest.mark.parametrize(
    ("provider", "command", "body"),
    [
        ("claude", "claude", "echo 'unknown command'\nexit 1"),
        ("claude", "claude", f"echo 'please wait'\n{WAIT}"),
        ("codex", "codex", f"echo '{CODEX_LINK}'\nexit 1"),  # 有链接，没有一次性代码
        ("antigravity", "agy", "echo 'Select login method:'\nread choice\nexit 1"),
    ],
    ids=["exits", "silent", "no-device-code", "menu-only"],
)
def test_a_cli_without_a_login_link_is_reported(
    tmp_path, cli, terminals, monkeypatch, provider, command, body
):
    monkeypatch.setattr(seats_module, "START_TIMEOUT", 0.5 if WAIT in body else 20)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(seats_module.tempfile, "tempdir", str(scratch))
    processes: list[subprocess.Popen] = []
    popen = subprocess.Popen

    def launched(*args, **options):
        processes.append(popen(*args, **options))
        return processes[-1]

    monkeypatch.setattr(seats_module.subprocess, "Popen", launched)
    cli.add(command, body)
    seats, _ = make_seats(tmp_path)
    seat = seats.create(provider, "B")
    logins = SeatLogins()
    with pytest.raises(OperationError, match="没有给出登录链接"):
        sign_in(logins, seats, provider, seat, tmp_path)
    assert logins.sessions == {}
    assert [process.poll() is not None for process in processes] == [True]
    assert len(terminals) == 2 and all_closed(terminals)
    assert list(scratch.glob("coreman-agy-login-*")) == []


# ---------------------------------------------------------------------------
# MCP 授权
# ---------------------------------------------------------------------------

SERVER = "figma-1a2b3c4d"
OTHER = "notes-5e6f7a8b"
REMOTE = {"type": "http", "url": "https://mcp.example.com/mcp"}
# 打印授权链接、等一次回调，然后按 FAKE_END 结束：错误码，或 hang（一直不退出）。
MCP_CLI = textwrap.dedent(
    """\
    #!{python}
    import json, os, sys, time
    from http.server import BaseHTTPRequestHandler, HTTPServer

    call = {{"args": [os.path.basename(sys.argv[0]), *sys.argv[1:]], "cwd": os.getcwd()}}
    call["layer"] = json.loads(os.environ.get("OPENCODE_CONFIG_CONTENT", "{{}}"))
    with open(os.environ["FAKE_LOG"], "a") as log:
        log.write(json.dumps(call) + "\\n")
    end = os.environ.get("FAKE_END", "0")
    if sys.argv[1:3] not in (["mcp", "login"], ["mcp", "auth"]):
        sys.exit(int(end))

    class Callback(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Callback)
    print("https://auth.example.com/oauth?state=STATE-1&redirect_uri="
          f"http%3A%2F%2F127.0.0.1%3A{{server.server_address[1]}}%2Fcallback", flush=True)
    server.handle_request()
    if end == "hang":
        time.sleep(60)
    sys.exit(int(end))
    """
)


@pytest.fixture
def agent(tmp_path, monkeypatch):
    """装好两个远程 MCP 服务的员工目录；假 CLI 收到的命令见 mcp_calls。"""
    bin_dir = tmp_path / "mcp-bin"
    bin_dir.mkdir()
    for name in ("claude", "codex", "opencode"):
        path = bin_dir / name
        path.write_text(MCP_CLI.format(python=sys.executable))
        path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "mcp.log"))
    root = tmp_path / "workspaces"
    (root / "bot").mkdir(parents=True)
    (root / "bot/.mcp.json").write_text(json.dumps({"mcpServers": {SERVER: REMOTE, OTHER: REMOTE}}))
    instance = Agent(
        root=root,
        home=tmp_path / "home",
        api_url="https://coreman.example",
        token="synthetic-test-token-123456789",
        relay_id="test-relay",
        provider="codex",
    )
    yield instance
    if instance.mcp_logins is not None:
        for key in list(instance.mcp_logins.sessions):
            instance.mcp_logins.close(key)


def mcp_calls() -> list[dict]:
    log = Path(os.environ["FAKE_LOG"])
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def ask(agent, kind: str, name: str = SERVER, **extra) -> dict:
    return agent.dispatch(
        {"type": kind, "project_dir": str(agent.root / "bot"), "server_name": name, **extra}
    )


def finish(agent, started: dict) -> dict:
    query = parse_qs(urlsplit(started["authorization_url"]).query)
    return ask(
        agent,
        "mcp-login-complete",
        session_id=started["session_id"],
        callback_url=query["redirect_uri"][0] + "?code=abc&state=STATE-1",
    )


@pytest.mark.parametrize("end", ["1", "hang"], ids=["rejected", "never-finishes"])
def test_a_token_exchange_that_fails_is_not_reported_as_authorized(agent, monkeypatch, end):
    # 浏览器里授权成功了，但 CLI 没换到令牌：不能告诉员工「授权完成」。
    monkeypatch.setenv("FAKE_END", end)
    started = ask(agent, "mcp-login-start")
    process = agent.mcp_logins.sessions[started["session_id"]].proc
    if end == "hang":
        monkeypatch.setattr(mcp_oauth, "COMPLETE_TIMEOUT", 0.5)
    with pytest.raises(OperationError, match="CLI 未能完成授权"):
        finish(agent, started)
    assert agent.mcp_logins.sessions == {} and process.poll() is not None
    with pytest.raises(OperationError, match="授权已过期"):
        finish(agent, started)


LOGOUT = {
    "claude": ["claude", "mcp", "logout", SERVER],
    "codex": ["codex", "mcp", "logout", f"skill_{SERVER}"],
    "opencode": ["opencode", "mcp", "logout", f"skill_{SERVER}"],
}


@pytest.mark.parametrize("provider", list(LOGOUT))
def test_revoking_runs_the_cli_and_reports_its_failure(agent, monkeypatch, provider):
    agent.provider = provider
    assert ask(agent, "mcp-logout") == {"success": True, "message": "已撤销授权"}
    calls = mcp_calls()
    assert [call["args"][:4] for call in calls] == [LOGOUT[provider]]
    assert calls[0]["cwd"] == os.path.realpath(agent.root / "bot")
    if provider == "opencode":
        # OpenCode 只认配置层里登记过的服务，不带上就找不到要撤销的那个。
        assert calls[0]["layer"]["mcp"][f"skill_{SERVER}"]["url"] == REMOTE["url"]
    # 令牌还在就不能说「已撤销」。
    monkeypatch.setenv("FAKE_END", "1")
    agent.mcp_logins = None  # 重新读环境
    with pytest.raises(OperationError, match="CLI 未能撤销授权"):
        ask(agent, "mcp-logout")
    assert all(call["args"][:4] == LOGOUT[provider] for call in mcp_calls())


@pytest.mark.parametrize("provider", list(LOGOUT))
def test_revoking_without_the_cli_is_a_failure(agent, monkeypatch, tmp_path, provider):
    agent.provider = provider
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    with pytest.raises(OperationError, match="CLI 未能撤销授权"):
        ask(agent, "mcp-logout")


def test_claude_login_stops_when_the_server_cannot_be_registered(agent, monkeypatch):
    agent.provider = "claude"
    monkeypatch.setenv("FAKE_END", "1")
    with pytest.raises(OperationError, match="无法在 Claude Code 中登记"):
        ask(agent, "mcp-login-start")
    assert [call["args"][2] for call in mcp_calls()] == ["remove", "add-json"]
    assert agent.mcp_logins.sessions == {}


def test_a_missing_cli_cannot_start_an_mcp_login(agent, terminals, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    with pytest.raises(OperationError, match="无法启动 CLI 的 MCP 登录"):
        ask(agent, "mcp-login-start")
    assert agent.mcp_logins.sessions == {}
    assert len(terminals) == 2 and all_closed(terminals)


def test_authorizations_in_progress_are_limited(agent, monkeypatch):
    monkeypatch.setattr(mcp_oauth, "MAX_SESSIONS", 1)
    first = ask(agent, "mcp-login-start")
    with pytest.raises(OperationError, match="进行中的授权过多"):
        ask(agent, "mcp-login-start", OTHER)
    assert len(mcp_calls()) == 1
    # 先来的不受影响；它完成后就能再开始新的。
    assert finish(agent, first)["success"]
    assert ask(agent, "mcp-login-start", OTHER)["success"]


@pytest.mark.parametrize("kind", ["mcp-login-start", "mcp-logout"])
def test_antigravity_users_are_sent_to_the_node_for_mcp(agent, kind):
    # agy 只能在它自己的界面里授权：说清楚去哪里弄，而不是笼统地报失败。
    agent.provider = "antigravity"
    with pytest.raises(OperationError, match="/mcp 面板"):
        ask(agent, kind)
    assert mcp_calls() == []
