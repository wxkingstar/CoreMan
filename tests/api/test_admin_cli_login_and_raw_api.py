"""命令入口：在自己电脑上登录与注销，以及没有专用命令时直接调接口的 `api` 命令。"""

from __future__ import annotations

import asyncio
import http.client
import io
import json
import re
import threading
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
from sqlalchemy import select

from coreman.admin_cli import remote
from coreman.admin_cli.client import ACTOR_ENV
from coreman.cli import main
from coreman.core.db.models import Setting, Team
from tests.api.test_admin_cli import add_user

SERVER = "https://coreman.example.com"


class RemoteServer:
    """代替远程 CoreMan：只实现登录和注销用到的接口。"""

    def __init__(self) -> None:
        self.servers: list[str] = []
        self.revoked: list[dict[str, str]] = []
        # 浏览器里点了「拒绝」时，回调带回来的是错误而不是授权码。
        self.callback: dict[str, str] = {"code": "auth-code"}
        self.down = False

    def client(self, server: str, **kw: Any) -> httpx.AsyncClient:
        self.servers.append(server)
        return httpx.AsyncClient(base_url=server, transport=httpx.MockTransport(self.handle), **kw)

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        path = request.url.path
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if path == "/.well-known/oauth-authorization-server":
            return httpx.Response(
                200,
                json={
                    "issuer": SERVER,
                    "registration_endpoint": f"{SERVER}/api/oauth/register",
                    "authorization_endpoint": f"{SERVER}/api/oauth/authorize",
                    "token_endpoint": f"{SERVER}/api/oauth/token",
                },
            )
        if path == "/api/oauth/register":
            return httpx.Response(201, json={"client_id": "c1"})
        if path == "/api/oauth/token" and form.get("code") == "auth-code":
            return httpx.Response(
                200, json={"access_token": "at", "refresh_token": "rt", "expires_in": 3600}
            )
        if path == "/api/admin/auth/me" and request.headers["Authorization"] == "Bearer at":
            me = {"login_name": "zhang", "display_name": "张三"}
            return httpx.Response(200, json={"code": 0, "data": me})
        if path == "/api/oauth/revoke":
            self.revoked.append(form)
            return httpx.Response(200, json={})
        return httpx.Response(404, json={"error": "not_found"})

    def approve(self, url: str) -> None:
        """成员在浏览器里处理完授权页，浏览器跳回本机的回调地址。"""
        query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        target = urlsplit(query["redirect_uri"])
        back = urlencode({**self.callback, "state": query["state"]})
        conn = http.client.HTTPConnection(target.hostname or "", target.port, timeout=10)
        conn.request("GET", f"{target.path}?{back}")
        conn.getresponse().read()
        conn.close()


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> RemoteServer:
    monkeypatch.setenv(remote.CONFIG_ENV, str(tmp_path / "cfg"))
    monkeypatch.delenv(ACTOR_ENV, raising=False)
    monkeypatch.delenv(remote.SERVER_ENV, raising=False)
    # 浏览器没打开时尽快结束，不等满五分钟。
    monkeypatch.setattr(remote, "LOGIN_TIMEOUT", 10)
    fake = RemoteServer()
    monkeypatch.setattr(remote, "_http", fake.client)
    return fake


@pytest.fixture
def opened(server: RemoteServer, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """命令自动打开过的地址；打开后成员随即在浏览器里完成授权。"""
    urls: list[str] = []

    def open_url(url: str) -> bool:
        urls.append(url)
        threading.Thread(target=server.approve, args=(url,), daemon=True).start()
        return True

    monkeypatch.setattr(remote.webbrowser, "open", open_url)
    return urls


def test_login_opens_the_browser_and_says_who_logged_in(server, opened, capsys):
    assert main(["login", "--server", f"{SERVER}/bots?tab=1"]) == 0
    out, _ = capsys.readouterr()
    assert "已登录为 张三（zhang）" in out and str(remote.config_path()) in out
    assert len(opened) == 1 and opened[0].startswith(f"{SERVER}/api/oauth/authorize?")
    saved = json.loads(remote.config_path().read_text(encoding="utf-8"))
    assert (saved["server"], saved["access_token"], saved["refresh_token"]) == (SERVER, "at", "rt")


async def test_no_browser_only_prints_the_address(server, opened, capsys):
    running = asyncio.create_task(
        asyncio.to_thread(main, ["login", "--server", SERVER, "--no-browser"])
    )
    printed = ""
    url = None
    for _ in range(1000):
        printed += capsys.readouterr().err
        url = re.search(rf"{re.escape(SERVER)}/api/oauth/authorize\?\S+\n", printed)
        if url or running.done():
            break
        await asyncio.sleep(0.01)
    assert url is not None, printed
    assert opened == []
    # 成员自己把地址贴进浏览器，同样能登录成功。
    await asyncio.to_thread(server.approve, url.group(0).strip())
    assert await running == 0
    assert "已登录为 张三（zhang）" in capsys.readouterr().out
    assert opened == []


def test_login_takes_the_address_from_the_environment_or_asks_for_it(
    server, opened, capsys, monkeypatch
):
    assert main(["login"]) == 2
    out, err = capsys.readouterr()
    assert "--server" in err and remote.SERVER_ENV in err and out == ""
    assert server.servers == [] and opened == []
    monkeypatch.setenv(remote.SERVER_ENV, SERVER)
    assert main(["login"]) == 0
    assert "已登录为 张三" in capsys.readouterr().out


def test_login_failures_give_the_reason_and_a_failing_exit_code(server, opened, capsys):
    """拒绝授权、连不上、地址不对：说清原因、退出码 1，不留下半份登录信息。"""
    server.callback = {"error": "access_denied", "error_description": "你拒绝了授权"}
    assert main(["login", "--server", SERVER]) == 1
    out, err = capsys.readouterr()
    assert "你拒绝了授权" in err and "已登录" not in out
    server.down = True
    assert main(["login", "--server", SERVER]) == 1
    out, err = capsys.readouterr()
    assert "connection refused" in err and "已登录" not in out
    assert main(["login", "--server", "http://coreman.example.com"]) == 1
    assert "https" in capsys.readouterr().err
    assert not remote.config_path().exists()


def test_logout_revokes_the_login_and_is_safe_to_repeat(server, opened, capsys):
    assert main(["login", "--server", SERVER]) == 0
    capsys.readouterr()
    assert main(["logout"]) == 0
    assert "已退出登录" in capsys.readouterr().out
    assert server.revoked == [{"token": "rt", "client_id": "c1"}]
    assert not remote.config_path().exists()
    assert main(["logout"]) == 0
    assert "没有登录过" in capsys.readouterr().out
    assert len(server.revoked) == 1


def test_logout_works_while_the_server_is_unreachable(server, opened, capsys):
    """连不上服务端也要能退出：本机不能留着还有效的令牌。"""
    assert main(["login", "--server", SERVER]) == 0
    capsys.readouterr()
    server.down = True
    assert main(["logout"]) == 0
    assert "已退出登录" in capsys.readouterr().out
    assert not remote.config_path().exists()


@pytest.fixture
def cli(api_settings, db_engine, capsys):  # type: ignore[no-untyped-def]
    """同 test_admin_cli：在另一个线程里跑命令，返回退出码与输出。"""

    async def run(*argv: str) -> tuple[int, str, str]:
        capsys.readouterr()
        code = await asyncio.to_thread(main, list(argv))
        out, err = capsys.readouterr()
        return code, out, err

    return run


async def test_raw_api_filters_with_query_params(cli, db_session):
    await add_user(db_session, "ops", "platform_admin")
    await add_user(db_session, "alice", display_name="甲=乙")
    await add_user(db_session, "bob")
    await add_user(db_session, "carol", "ai_committee", display_name="甲=乙")

    async def names(*argv: str) -> list[str]:
        # 路径开头漏写斜杠也照样能用。
        code, out, err = await cli("api", "get", "api/admin/users", *argv, "--as", "ops")
        assert code == 0, err
        return sorted(u["login_name"] for u in json.loads(out)["items"])

    assert await names() == ["alice", "bob", "carol", "ops"]
    # 值里可以有等号；多个条件同时生效。
    assert await names("--param", "keyword=甲=乙") == ["alice", "carol"]
    assert await names("--param", "keyword=甲=乙", "--param", "role=member") == ["alice"]


async def test_raw_api_sends_file_bodies_and_the_expected_version(cli, db_session, tmp_path):
    await add_user(db_session, "ops", "platform_admin")
    body = tmp_path / "body.json"
    put = ("api", "put", "/api/admin/batch-alert", "--data", f"@{body}", "--as", "ops")

    async def threshold() -> int | None:
        db_session.expire_all()
        row = await db_session.scalar(select(Setting).where(Setting.key == "batch_alert"))
        return row.value["threshold"] if row else None

    body.write_text('{"threshold": 11}', encoding="utf-8")
    code, _, err = await cli(*put)
    assert code == 1 and "版本号" in err and await threshold() is None
    code, out, err = await cli(*put, "--if-match", "0")
    assert code == 0 and json.loads(out)["version"] == 1, err
    assert await threshold() == 11

    # 拿着旧版本号写：别人已经改过，不覆盖。
    body.write_text('{"threshold": 12}', encoding="utf-8")
    code, _, err = await cli(*put, "--if-match", "0")
    assert code == 1 and "已被他人修改" in err and await threshold() == 11
    code, _, err = await cli(*put, "--if-match", "1")
    assert code == 0 and await threshold() == 12, err


async def test_raw_api_reads_the_body_from_stdin_and_rejects_bad_json(cli, db_session, monkeypatch):
    await add_user(db_session, "ops", "platform_admin")
    post = ("api", "post", "/api/admin/teams", "--data")

    async def slugs() -> list[str]:
        return list(await db_session.scalars(select(Team.slug)))

    # 请求体写坏了：说清楚是 --data 的问题，不把空内容发出去。
    code, _, err = await cli(*post, '{"slug": ', "--as", "ops")
    assert code == 1 and "--data 不是合法 JSON" in err and await slugs() == []
    monkeypatch.setattr("sys.stdin", io.StringIO('{"slug": "piped", "name_zh": "管道"}'))
    code, _, err = await cli(*post, "@-", "--as", "ops")
    assert code == 0 and await slugs() == ["piped"], err


async def test_raw_api_deletes(cli, db_session):
    await add_user(db_session, "ops", "platform_admin")
    team = Team(slug="old", name_zh="旧团队")
    keep = Team(slug="keep", name_zh="保留")
    db_session.add_all([team, keep])
    await db_session.commit()
    code, _, err = await cli("api", "delete", f"/api/admin/teams/{team.id}", "--as", "ops")
    assert code == 0, err
    assert list(await db_session.scalars(select(Team.slug))) == ["keep"]
