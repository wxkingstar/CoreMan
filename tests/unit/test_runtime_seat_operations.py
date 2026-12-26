"""席位操作经节点走完整条路（登录、检查、移除、导入令牌），以及 CLI 登录状态怎么读。

CLI 用假脚本：命令行、环境与令牌文件的位置都和真的一样。
"""

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from unittest import mock

import pytest

import runtime_daemon.daemon as module
from runtime_daemon.agent import OperationError
from runtime_daemon.antigravity import ANTIGRAVITY_TOKEN, forget_antigravity_usage
from runtime_daemon.seats import CLAUDE_TOKEN_FILE, DEFAULT
from tests.unit.runtime_daemon_support import make_daemon

TOKEN = "sk-ant-oat01-" + "A" * 60 + "_b-9"

FAKE_AGY = """\
import json, os, sys
token = os.path.join(os.environ["HOME"], ".gemini/antigravity-cli/antigravity-oauth-token")
args = sys.argv[1:]
if args == ["--version"]:
    print("1.5.19")
elif args[:2] == ["-p", "/usage"]:
    if os.path.exists(os.path.join(os.environ["HOME"], "broken")):
        print("panic: unexpected end of JSON input")
    elif os.path.exists(token):
        print('{"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": []}}}')
    else:
        print("Authentication required. Please visit the URL")
else:
    print("Open the URL below in your browser:", flush=True)
    print(" https://accounts.google.com/o/oauth2/auth?client_id=abc&state=xyz", flush=True)
    print(" paste the authorization code:", flush=True)
    if sys.stdin.readline().strip() == "4/good-code":
        os.makedirs(os.path.dirname(token))
        with open(token, "w") as handle:
            json.dump({"id_token_email": "b@example.com", "token": {}}, handle)
"""

# 登录状态取自席位目录里的 auth-status.json，没有就用默认席位的；每次调用的参数与席位目录名记进
# calls.txt。默认的都在用例的假用户目录下
# （验证令牌时 HOME 是临时目录，所以把路径写死在脚本里）。
FAKE_CLAUDE = """\
import os, sys
home = "@HOME@"
args = sys.argv[1:]
seat = os.environ.get("CLAUDE_CONFIG_DIR", "")
with open(os.path.join(home, "calls.txt"), "a") as handle:
    print(" ".join(args), "@" + os.path.basename(seat), file=handle)
if args == ["--version"]:
    print("2.0 (Claude Code)")
elif args[:2] == ["auth", "status"]:
    own = os.path.join(seat, "auth-status.json")
    print(open(own if os.path.exists(own) else os.path.join(home, "auth-status.json")).read())
elif args != ["auth", "logout"]:
    print('{"type": "result", "subtype": "success", "result": "OK"}')
"""


@pytest.fixture
def home(tmp_path):
    """假的用户目录与 PATH；席位操作会改进程环境，用例结束整个还原。"""
    path, bindir = tmp_path / "home", tmp_path / "bin"
    path.mkdir()
    bindir.mkdir()
    for name, source in (("agy", FAKE_AGY), ("claude", FAKE_CLAUDE)):
        script = bindir / name
        script.write_text(f"#!{sys.executable}\n" + source.replace("@HOME@", str(path)))
        script.chmod(0o755)
    with mock.patch.dict(os.environ, {"HOME": str(path), "PATH": f"{bindir}:/usr/bin:/bin"}):
        for key in ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN", "CODEX_HOME"):
            os.environ.pop(key, None)
        yield path


@pytest.fixture
def daemon(tmp_path, home, monkeypatch):
    instance = make_daemon(tmp_path, home=str(home))
    instance.socket_dir = Path(tempfile.mkdtemp(prefix="cm-", dir="/tmp"))
    instance.started = []
    monkeypatch.setattr(instance, "_start_driver", instance.started.append)
    yield instance
    shutil.rmtree(instance.socket_dir, ignore_errors=True)


def agent_for(daemon, provider, **capability):
    seats = [{"id": DEFAULT, "active": True, "login": "ready", "account": ""}]
    cap = {"installed": True, "login": "ready", "seats": seats, **capability}
    daemon.capabilities[provider] = cap
    return module.RuntimeAgent(daemon, provider, "relay-" + provider)


def write_token(home: Path, email: str) -> None:
    path = home / ANTIGRAVITY_TOKEN
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"id_token_email": email}))


def token_email(home: Path) -> str:
    return json.loads((home / ANTIGRAVITY_TOKEN).read_text())["id_token_email"]


def calls(home: Path) -> list[str]:
    path = home / "calls.txt"
    return path.read_text().splitlines() if path.exists() else []


# --- Antigravity 登录 -----------------------------------------------------------------------


@pytest.mark.parametrize("standby", [True, False])
def test_an_antigravity_login_ends_up_on_the_seat_it_was_started_for(daemon, home, standby):
    write_token(home, "a@example.com")
    agent = agent_for(daemon, "antigravity", account="a@example.com")
    spare = agent.dispatch({"type": "seat-create", "label": "B"})["seat_id"]
    seat = spare if standby else DEFAULT

    started = agent.dispatch({"type": "seat-login-start", "seat_id": seat})
    assert started["authorization_url"].startswith("https://accounts.google.com/o/oauth2/")
    finished = agent.dispatch(
        {
            "type": "seat-login-complete",
            "seat_id": seat,
            "session_id": started["session_id"],
            "code": "4/good-code",
        }
    )

    assert finished["success"] is True
    spare_home = daemon.seats.antigravity_home(spare)
    if standby:
        # 备用席位：马上显示已登录，当前席位的令牌没有被动。
        assert token_email(spare_home) == "b@example.com"
        assert token_email(home) == "a@example.com"
        assert finished["seats"][1]["login"] == "ready"
        assert finished["seats"][1]["account"] == "b@example.com"
    else:
        assert token_email(home) == "b@example.com"
        assert not (spare_home / ANTIGRAVITY_TOKEN).exists()


# --- 检查与验证登录 ---------------------------------------------------------------------------


def test_a_login_check_is_dropped_when_the_seat_changed_meanwhile(daemon, monkeypatch):
    agent = agent_for(daemon, "claude", account="old@example.com")
    monkeypatch.setattr(module, "cli_status", lambda provider, env=None: {"login": "ready"})
    spare = agent.dispatch({"type": "seat-create", "label": "B"})["seat_id"]

    def status(provider, env=None):
        if env is not None:
            return {"login": "ready", "account": "new@example.com", "plan_type": "new"}
        # 正在检查旧席位，另一位管理员这时切到了新席位。
        agent.dispatch({"type": "seat-activate", "seat_id": spare})
        return {"login": "required", "account": "old@example.com", "plan_type": "old"}

    monkeypatch.setattr(module, "cli_status", status)
    with pytest.raises(OperationError, match="当前席位已切换"):
        agent.dispatch({"type": "seat-login-refresh"})
    cap = daemon.capabilities["claude"]
    assert (cap["login"], cap["account"]) == ("ready", "new@example.com")
    assert cap["plan_type"] == "new"
    assert [(s["id"], s["login"]) for s in cap["seats"]] == [(DEFAULT, "ready"), (spare, "ready")]


def test_an_inconclusive_login_check_changes_nothing(daemon, monkeypatch):
    seats = [{"id": DEFAULT, "active": True, "login": "ready", "account": "a@example.com"}]
    agent = agent_for(daemon, "claude", account="a@example.com", plan_type="max", seats=list(seats))
    before = dict(daemon.capabilities["claude"])
    monkeypatch.setattr(module, "cli_status", lambda provider: {"login": "unknown", "account": ""})
    with pytest.raises(OperationError, match="未能确认登录状态"):
        agent.dispatch({"type": "seat-login-refresh"})
    assert daemon.capabilities["claude"] == before


@pytest.mark.parametrize("token,account", [(TOKEN, ""), (None, "old@example.com")])
def test_a_login_check_of_a_token_seat_reports_no_account(daemon, monkeypatch, token, account):
    """长期令牌读不到账号；配置目录里留下的旧账号不一定是它的，不能报。"""
    agent = agent_for(daemon, "claude", account="")
    daemon.seats.save_claude_token(DEFAULT, token)
    monkeypatch.setattr(
        module, "cli_status", lambda provider: {"login": "ready", "account": "old@example.com"}
    )
    checked = agent.dispatch({"type": "seat-login-refresh"})
    assert checked["seats"][0]["account"] == account
    assert daemon.capabilities["claude"]["account"] == account


@pytest.mark.parametrize("reason", ["switched", "signed-out"])
def test_verifying_a_login_that_has_changed_sends_no_request(daemon, monkeypatch, reason):
    agent = agent_for(daemon, "claude")
    monkeypatch.setattr(module, "cli_status", lambda provider, env=None: {"login": "ready"})
    spare = agent.dispatch({"type": "seat-create", "label": "B"})["seat_id"]
    # 验证要真的问一次模型，花的是这个席位的额度。
    asked = []
    monkeypatch.setattr(agent, "health_check", lambda: asked.append("model"))
    monkeypatch.setattr(agent, "probe_rate_limits", lambda **_: asked.append("limits"))
    if reason == "signed-out":
        daemon.capabilities["claude"]["login"] = "required"
    with pytest.raises(OperationError, match="当前席位登录状态已变化"):
        agent.dispatch(
            {"type": "seat-login-verify", "seat_id": spare if reason == "switched" else DEFAULT}
        )
    assert asked == []


# --- 移除席位 -------------------------------------------------------------------------------


def test_removing_a_spare_seat_signs_it_out_and_takes_it_off_the_list(daemon, home):
    (home / "auth-status.json").write_text('{"loggedIn": true, "email": "a@example.com"}')
    agent = agent_for(daemon, "claude", account="a@example.com")
    kept = agent.dispatch({"type": "seat-create", "label": "B"})["seat_id"]
    seat = agent.dispatch({"type": "seat-create", "label": "C"})["seat_id"]
    directory = daemon.seats.directory("claude", seat)

    removed = agent.dispatch({"type": "seat-remove", "seat_id": seat})

    assert removed["success"] is True and removed["message"] == "已移除"
    assert [s["id"] for s in removed["seats"]] == [DEFAULT, kept]
    assert daemon.heartbeat_body()["claude"]["seats"] == removed["seats"]
    assert list(json.loads(daemon.config_path.read_text())["seats"]["claude"]["items"]) == [kept]
    assert not directory.exists() and daemon.seats.directory("claude", kept).is_dir()
    # 注销的是被移除的那个席位，不能把正在用的登录也注销掉。
    logouts = [line for line in calls(home) if line.startswith("auth logout")]
    assert logouts == [f"auth logout @{directory.name}"]


# --- 导入长期令牌 -----------------------------------------------------------------------------


def import_token(agent, token, seat=DEFAULT):
    return agent.dispatch(
        {"type": "seat-login-complete", "method": "import_token", "seat_id": seat, "token": token}
    )


@pytest.mark.parametrize(
    "token", [TOKEN[:30], TOKEN + "\nexport", "sk-ant-api03-" + "A" * 60, "", None, 7]
)
def test_an_incomplete_token_is_refused_without_trying_it(daemon, home, token):
    agent = agent_for(daemon, "claude")
    daemon.seats.save_claude_token(DEFAULT, TOKEN)
    with pytest.raises(OperationError, match="完整长期令牌"):
        import_token(agent, token)
    assert calls(home) == []
    assert daemon.seats.claude_token(DEFAULT)["token"] == TOKEN and daemon.started == []


def test_token_import_is_for_claude_only(daemon, home):
    agent_for(daemon, "claude")
    agent = agent_for(daemon, "codex")
    with pytest.raises(OperationError, match="完整长期令牌"):
        import_token(agent, TOKEN)
    assert calls(home) == [] and daemon.seats.claude_token(DEFAULT) is None


def test_a_token_that_cannot_be_stored_is_reported(daemon, home):
    agent = agent_for(daemon, "claude", login="required")
    # 令牌文件的位置被一个目录占着：验证通过了也存不下去。
    (home / ".claude" / CLAUDE_TOKEN_FILE / "x").mkdir(parents=True)
    with pytest.raises(OperationError, match="无法保存长期令牌"):
        import_token(agent, TOKEN)
    assert daemon.capabilities["claude"]["login"] == "required" and daemon.started == []


# --- 读登录状态 -------------------------------------------------------------------------------


def seat_env(home: Path, directory: Path | None) -> dict:
    env = {"HOME": str(home), "PATH": os.environ["PATH"]}
    return env if directory is None else {**env, "CLAUDE_CONFIG_DIR": str(directory)}


@pytest.mark.parametrize("seat", [True, False])
@pytest.mark.parametrize(
    "state,account",
    [
        ('{"oauthAccount": {"emailAddress": "b@example.com"}}', "b@example.com"),
        ('{"oauthAccount": null}', ""),
        ('{"oauthAcc', ""),
        ("[]", ""),
        (None, ""),
    ],
)
def test_the_account_is_read_from_the_config_directory_of_that_seat(
    tmp_path, home, seat, state, account
):
    """有的 CLI 版本不在状态里给邮箱：从该席位自己的 .claude.json 取，读不到不影响登录状态。"""
    (home / "auth-status.json").write_text('{"loggedIn": true}')
    directory = tmp_path / "seat"
    directory.mkdir()
    mine, other = (directory, home) if seat else (home, directory)
    (other / ".claude.json").write_text('{"oauthAccount": {"emailAddress": "other@example.com"}}')
    if state is not None:
        (mine / ".claude.json").write_text(state)
    status = module.cli_status("claude", seat_env(home, directory if seat else None))
    assert status["login"] == "ready" and status["account"] == account
    assert status["detail"] == ""


@pytest.mark.parametrize(
    "extra,expected",
    [
        (
            {"subscriptionType": "max", "accountVerified": False},
            {"plan_type": "max", "account_verified": False},
        ),
        (
            {"subscriptionType": "team", "accountVerified": True},
            {"plan_type": "team", "account_verified": True},
        ),
        ({"subscriptionType": "<b>max</b>", "accountVerified": "yes"}, {}),
        ({"subscriptionType": None}, {}),
    ],
)
def test_plan_and_verification_are_reported_only_when_understood(home, extra, expected):
    (home / "auth-status.json").write_text(
        json.dumps({"loggedIn": True, "email": "a@example.com", **extra})
    )
    status = module.cli_status("claude", seat_env(home, None))
    assert status["account"] == "a@example.com"
    assert {k: status[k] for k in ("plan_type", "account_verified") if k in status} == expected


@pytest.mark.parametrize(
    "state,login,account",
    [
        ("signed-in", "ready", "a@example.com"),
        ("signed-out", "required", ""),
        ("broken", "unknown", ""),
    ],
)
def test_antigravity_login_is_read_from_the_usage_command(home, state, login, account):
    if state == "signed-in":
        write_token(home, "a@example.com")
    elif state == "broken":
        write_token(home, "a@example.com")
        (home / "broken").touch()
    status = module.cli_status("antigravity", seat_env(home, None))
    assert status["installed"] is True and status["version"] == "1.5.19"
    assert (status["login"], status["account"]) == (login, account)


@pytest.mark.parametrize("provider", ["claude", "antigravity"])
def test_a_seat_is_judged_by_its_own_login(tmp_path, home, provider):
    """默认席位登录着，不代表这个席位也登录着；反过来也一样。"""
    seat = tmp_path / "seat"
    seat.mkdir()
    write_token(home, "a@example.com")
    (home / "auth-status.json").write_text('{"loggedIn": true, "email": "a@example.com"}')
    (seat / "auth-status.json").write_text('{"loggedIn": false}')
    env = seat_env(home, seat) if provider == "claude" else seat_env(seat, None)
    assert module.cli_status(provider, env)["login"] == "required"

    write_token(seat, "b@example.com")
    (seat / "auth-status.json").write_text('{"loggedIn": true, "email": "b@example.com"}')
    forget_antigravity_usage()  # 登录状态会缓存几分钟
    status = module.cli_status(provider, env)
    assert (status["login"], status["account"]) == ("ready", "b@example.com")
