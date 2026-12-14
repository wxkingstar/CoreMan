"""账号池授权：节点借 Claude Code 在临时配置目录里登录，令牌交回平台，本机不留。

用假的 claude 脚本：打印授权链接、在 127.0.0.1 上等回调，收到授权码后把 mcpOAuth 条目写进
CLAUDE_CONFIG_DIR/.credentials.json（与真实 Claude Code 在 Linux 上的位置一致）。
"""

import json
import os
import stat
import sys
import textwrap
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from runtime_daemon import agent as agent_module
from runtime_daemon import mcp_oauth

FAKE_CLAUDE = textwrap.dedent(
    """\
    #!{python}
    import json, os, sys, threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.parse import parse_qs, urlsplit

    args = sys.argv[1:]
    config = os.environ["CLAUDE_CONFIG_DIR"]
    with open(os.environ["FAKE_LOG"], "a") as log:
        log.write(json.dumps({{"args": args, "config": config}}) + "\\n")
    if args[:2] != ["mcp", "login"]:
        sys.exit(0)
    result = {{}}
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            result.update(parse_qs(urlsplit(self.path).query))
            self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
            done.set()

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    print("https://auth.example.com/oauth?client_id=c&state=STATE-1&redirect_uri="
          "http%3A%2F%2F127.0.0.1%3A" + str(port) + "%2Fcallback", flush=True)
    done.wait(20)
    if result.get("code") != ["good-code"]:
        sys.exit(2)
    entry = {{
        "serverName": args[2],
        "serverUrl": "https://mcp.example.com/mcp",
        "clientId": "client-1",
        "clientSecret": "secret-1",
        "accessToken": "access-1",
        "refreshToken": "refresh-1",
        "expiresAt": 1900000000000,
        "issuer": "https://auth.example.com",
        "scope": "mcp:connect",
    }}
    if os.environ.get("FAKE_NO_SECRET"):
        entry.pop("clientSecret")
    with open(os.path.join(config, ".credentials.json"), "w") as f:
        json.dump({{"mcpOAuth": {{args[2] + "|abc": entry}}}}, f)
    sys.exit(0)
    """
)


@pytest.fixture
def cli(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "claude"
    script.write_text(FAKE_CLAUDE.format(python=sys.executable))
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "cli.log"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_LOG", str(log))
    monkeypatch.setattr(mcp_oauth.sys, "platform", "linux")
    return log


@pytest.fixture
def agent(tmp_path):
    root = tmp_path / "workspaces"
    root.mkdir()
    return agent_module.Agent(
        root=root,
        home=tmp_path / "home",
        api_url="https://coreman.example",
        token="synthetic-test-token-123456789",
        relay_id="test-relay",
        provider="codex",
    )


def calls(log):
    return [json.loads(line) for line in log.read_text().splitlines()]


def callback(result, code="good-code"):
    redirect = parse_qs(urlsplit(result["authorization_url"]).query)["redirect_uri"][0]
    return f"{redirect}?code={code}&state=STATE-1"


def start(agent):
    return agent.dispatch({"type": "mcp-pool-login-start", "url": "https://mcp.example.com/mcp"})


def test_login_hands_the_tokens_back_and_leaves_nothing(agent, cli):
    # 实例本身是 Codex 也行：用的是节点上的 Claude Code。
    result = start(agent)
    commands = calls(cli)
    config = Path(commands[0]["config"])
    assert config.is_dir() and config.name == "config"
    assert [c["args"][:2] for c in commands] == [
        ["mcp", "remove"],
        ["mcp", "add-json"],
        ["mcp", "login"],
    ]
    assert commands[1]["args"][-1] == json.dumps(
        {"type": "http", "url": "https://mcp.example.com/mcp"}
    )
    done = agent.dispatch(
        {
            "type": "mcp-pool-login-complete",
            "session_id": result["session_id"],
            "callback_url": callback(result),
        }
    )
    assert done == {
        "success": True,
        "credentials": {
            "client_id": "client-1",
            "client_secret": "secret-1",
            "access_token": "access-1",
            "refresh_token": "refresh-1",
            "issuer": "https://auth.example.com",
            "expires_at": 1900000000.0,
            "scope": "mcp:connect",
        },
    }
    # 临时配置目录连同令牌一起删掉；会话也不能再用。
    assert not config.parent.exists()
    with pytest.raises(agent_module.OperationError, match="过期"):
        agent.dispatch(
            {
                "type": "mcp-pool-login-complete",
                "session_id": result["session_id"],
                "callback_url": callback(result),
            }
        )


def test_a_wrong_paste_can_be_retried(agent, cli):
    result = start(agent)
    with pytest.raises(agent_module.OperationError, match="不匹配"):
        agent.dispatch(
            {
                "type": "mcp-pool-login-complete",
                "session_id": result["session_id"],
                "callback_url": callback(result).replace("STATE-1", "STATE-2"),
            }
        )
    done = agent.dispatch(
        {
            "type": "mcp-pool-login-complete",
            "session_id": result["session_id"],
            "callback_url": callback(result),
        }
    )
    assert done["credentials"]["access_token"] == "access-1"


def test_tokens_without_a_client_secret_are_refused(agent, cli, monkeypatch):
    monkeypatch.setenv("FAKE_NO_SECRET", "1")
    result = start(agent)
    config = Path(calls(cli)[0]["config"])
    with pytest.raises(agent_module.OperationError, match="无法自行续期"):
        agent.dispatch(
            {
                "type": "mcp-pool-login-complete",
                "session_id": result["session_id"],
                "callback_url": callback(result),
            }
        )
    assert not config.parent.exists()


def test_expired_logins_remove_their_directory(agent, cli, monkeypatch):
    monkeypatch.setattr(mcp_oauth, "SESSION_TTL", 0.5)
    start(agent)
    config = Path(calls(cli)[0]["config"])
    exports = agent.mcp_exports
    for _ in range(50):
        if not config.parent.exists():
            break
        time.sleep(0.1)
    assert exports.sessions == {}
    assert not config.parent.exists()


def test_only_https_servers(agent, cli):
    with pytest.raises(agent_module.OperationError, match="HTTPS"):
        agent.dispatch({"type": "mcp-pool-login-start", "url": "http://mcp.example.com/mcp"})


def test_ping_announces_pool_login_only_on_linux_with_claude(agent, cli, monkeypatch):
    assert agent.dispatch({"type": "ping"})["mcp_pool_login"] == 1
    monkeypatch.setattr(mcp_oauth.sys, "platform", "darwin")
    assert agent.dispatch({"type": "ping"})["mcp_pool_login"] == 0
    with pytest.raises(agent_module.OperationError, match="Linux"):
        start(agent)


def test_install_removes_the_direct_entry_for_pooled_skills(agent):
    bot = agent.root / "bot"
    bot.mkdir()
    remote = {"type": "http", "url": "https://mcp.example.com/mcp"}
    (bot / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"figma": remote, "figma-1a2b3c4d": remote, "other": {}}})
    )
    agent.install_skill(
        {
            "project_dir": str(bot),
            "install_type": "mcp",
            "skill_name": "figma",
            "server_name": "figma-1a2b3c4d",
            "mcp_remove": True,
        }
    )
    assert json.loads((bot / ".mcp.json").read_text())["mcpServers"] == {"other": {}}
