"""远程模式：登录、续期、退出出错时，用户看到的是该怎么办，本机的登录信息也不会被改坏。

授权服务器是本机上的假服务（真的走 HTTP），浏览器由另一个线程扮演；命令从 `coreman` 入口跑。
"""

from __future__ import annotations

import asyncio
import json
import socket
import socketserver
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest

from coreman.admin_cli import client as admin_client
from coreman.admin_cli import remote
from coreman.cli import main

METADATA = "/.well-known/oauth-authorization-server"
GOOD_CODE = "code-from-browser"


class FakeServer:
    """授权服务器：默认一切正常，`fail` 里写了哪个接口就让哪个接口回那个错误。"""

    def __init__(self) -> None:
        self.url = ""
        self.fail: dict[str, tuple[int, dict[str, Any]]] = {}
        # 换令牌、续期、吊销收到的表单，按先后。
        self.forms: list[dict[str, str]] = []

    def answer(self, path: str, headers: Any, raw: bytes) -> tuple[int, dict[str, Any]]:
        if path in self.fail:
            return self.fail[path]
        if path == METADATA:
            return 200, {
                "issuer": self.url,
                "registration_endpoint": f"{self.url}/register",
                "authorization_endpoint": f"{self.url}/authorize",
                "token_endpoint": f"{self.url}/api/oauth/token",
            }
        if path == "/register":
            return 201, {"client_id": "cli-1"}
        if path == "/api/oauth/token":
            form = {k: v[0] for k, v in parse_qs(raw.decode()).items()}
            self.forms.append(form)
            if form["grant_type"] == "authorization_code" and form.get("code") != GOOD_CODE:
                return 400, {"error": "invalid_grant", "error_description": "授权码无效"}
            return 200, {"access_token": "at-1", "refresh_token": "rt-1", "expires_in": 3600}
        if path == "/api/admin/auth/me":
            if headers.get("Authorization") != "Bearer at-1":
                return 401, {"code": 401, "message": "未登录"}
            me = {"login_name": "alice", "display_name": "爱丽丝", "role": "member"}
            return 200, {"code": 0, "data": me}
        return 404, {"error": "not_found"}


@pytest.fixture(autouse=True)
def local_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    # 本机地址不走代理（开发机上可能设了系统代理）。
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setenv(remote.CONFIG_ENV, str(tmp_path / "cfg"))
    monkeypatch.delenv(admin_client.ACTOR_ENV, raising=False)
    monkeypatch.delenv(remote.SERVER_ENV, raising=False)
    # 没换上浏览器替身的用例不该打开浏览器；登录卡住时也尽快失败，不等满五分钟。
    monkeypatch.setattr(remote.webbrowser, "open", lambda url: pytest.fail("不该打开浏览器"))
    monkeypatch.setattr(remote, "LOGIN_TIMEOUT", 20)


def serve(server: socketserver.BaseServer) -> None:
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()


@pytest.fixture
def server() -> Iterator[FakeServer]:
    fake = FakeServer()

    class Handler(BaseHTTPRequestHandler):
        def _reply(self) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            status, body = fake.answer(self.path, self.headers, raw)
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = _reply

        def log_message(self, format: str, *args: object) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    serve(httpd)
    fake.url = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        yield fake
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture(params=["dropped", "refused"])
def unreachable(request: pytest.FixtureRequest) -> Iterator[str]:
    """连不上的两种样子：接上就断开、什么都不回；端口上没有服务，直接被拒绝。

    端口一直占着，不会被别的程序拿去用。
    """
    if request.param == "refused":
        # 用一条已有连接的客户端那头占住端口：没有人监听，新连接当场被拒绝。
        with socket.create_server(("127.0.0.1", 0)) as peer:
            with socket.create_connection(peer.getsockname()) as idle:
                yield f"http://127.0.0.1:{idle.getsockname()[1]}"
        return
    dead = socketserver.TCPServer(("127.0.0.1", 0), socketserver.BaseRequestHandler)
    serve(dead)
    try:
        yield f"http://127.0.0.1:{dead.server_address[1]}"
    finally:
        dead.shutdown()
        dead.server_close()


class Browser:
    """代替真浏览器：打开授权页后，按 `visits` 的先后访问本机回调地址，记下每次看到的结果。"""

    def __init__(self, visits: Callable[[str], list[tuple[str, dict[str, str]]]]) -> None:
        self.visits = visits
        self.seen: list[tuple[int, str]] = []
        self.thread: threading.Thread | None = None

    def open(self, url: str) -> bool:
        query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        callback = query["redirect_uri"]

        def drive() -> None:
            for path, params in self.visits(query["state"]):
                target = callback.removesuffix("/callback") + path + "?" + urlencode(params)
                try:
                    with httpx.Client(trust_env=False, timeout=10) as http:
                        r = http.get(target)
                except httpx.HTTPError:
                    self.seen.append((0, "连不上"))
                else:
                    self.seen.append((r.status_code, r.text))

        self.thread = threading.Thread(target=drive, daemon=True)
        self.thread.start()
        return True

    def wait(self) -> list[tuple[int, str]]:
        assert self.thread is not None
        self.thread.join(20)
        assert not self.thread.is_alive()
        return self.seen


def approve(state: str) -> list[tuple[str, dict[str, str]]]:
    return [("/callback", {"code": GOOD_CODE, "state": state})]


def use_browser(
    monkeypatch: pytest.MonkeyPatch,
    visits: Callable[[str], list[tuple[str, dict[str, str]]]] = approve,
) -> Browser:
    browser = Browser(visits)
    monkeypatch.setattr(remote.webbrowser, "open", browser.open)
    return browser


def save_login(url: str, *, expires_in: float = 3600) -> remote.Credentials:
    creds = remote.Credentials(url, "cli-1", "at-1", "rt-0", time.time() + expires_in)
    remote.save(creds)
    return creds


def test_login_ignores_callbacks_it_did_not_ask_for(
    server: FakeServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """等授权期间，本机别的网页也能访问回调地址：state 对不上、路径不对的都不算数，接着等。"""
    browser = use_browser(
        monkeypatch,
        lambda state: [
            ("/callback", {"code": "forged", "state": "guess"}),
            ("/callback", {"code": "forged"}),
            ("/other", {"code": "forged", "state": state}),
            ("/callback", {"code": GOOD_CODE, "state": state, "iss": server.url}),
        ],
    )

    assert main(["login", "--server", server.url]) == 0

    assert "已登录为 爱丽丝（alice）" in capsys.readouterr().out
    seen = browser.wait()
    assert [status for status, _ in seen] == [400, 400, 400, 200]
    assert "无效的回调" in seen[0][1] and "登录完成" in seen[-1][1]
    # 不认的那几次连同它们带的授权码都没有用出去。
    assert [form["code"] for form in server.forms] == [GOOD_CODE]
    saved = remote.load()
    assert saved is not None and (saved.server, saved.access_token) == (server.url, "at-1")
    # 登录之后不用再指定身份，命令就以本人身份执行。
    assert main(["whoami"]) == 0
    out = capsys.readouterr().out
    assert "alice" in out and "爱丽丝" in out and "member" in out


def test_login_refuses_a_callback_from_another_issuer(
    server: FakeServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    use_browser(
        monkeypatch,
        lambda state: [
            ("/callback", {"code": GOOD_CODE, "state": state, "iss": "https://other.example.com"})
        ],
    )

    assert main(["login", "--server", server.url]) == 1

    assert "别的授权服务器" in capsys.readouterr().err
    assert server.forms == []
    assert remote.load() is None


@pytest.mark.parametrize(
    ("path", "status", "body", "shown"),
    [
        (METADATA, 404, {"detail": "Not Found"}, "不是支持远程登录的 CoreMan（404）"),
        (
            "/register",
            400,
            {"error": "invalid_client_metadata", "error_description": "回调地址不允许"},
            "注册客户端失败：回调地址不允许",
        ),
        # 没有说明文字时给出错误码，不能是空的。
        ("/api/oauth/token", 400, {"error": "invalid_grant"}, "换取令牌失败：invalid_grant"),
    ],
)
def test_login_says_which_step_was_refused(
    server: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    path: str,
    status: int,
    body: dict[str, Any],
    shown: str,
) -> None:
    server.fail[path] = (status, body)
    use_browser(monkeypatch)

    assert main(["login", "--server", server.url]) == 1

    assert shown in capsys.readouterr().err
    assert remote.load() is None


def test_login_gives_up_when_the_browser_never_comes_back(
    server: FakeServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(remote, "LOGIN_TIMEOUT", 0.05)

    assert main(["login", "--server", server.url, "--no-browser"]) == 1

    err = capsys.readouterr().err
    # 不自动打开浏览器时，地址要打印出来给人自己打开。
    assert f"{server.url}/authorize?" in err
    assert "等待浏览器授权超时，请重新 coreman login" in err
    assert remote.load() is None


def test_login_to_an_unreachable_address_fails_without_saving(unreachable: str) -> None:
    assert main(["login", "--server", unreachable, "--no-browser"]) == 1
    assert remote.load() is None


@pytest.mark.parametrize(
    "content",
    ["{not json", '{"server": "https://coreman.example.com"}', None],
    ids=["not-json", "missing-fields", "unreadable"],
)
def test_damaged_login_file_asks_to_log_in_again(
    content: str | None, capsys: pytest.CaptureFixture[str]
) -> None:
    path = remote.config_path()
    path.parent.mkdir(parents=True)
    if content is None:
        # 读不出来的情形：原位置上是个目录（改权限的办法对 root 不管用）。
        path.mkdir()
    else:
        path.write_text(content, encoding="utf-8")

    assert main(["whoami"]) == 1

    err = capsys.readouterr().err
    assert "登录信息损坏" in err and "请重新 coreman login" in err and str(path) in err


def test_expired_login_asks_to_log_in_again(
    server: FakeServer, capsys: pytest.CaptureFixture[str]
) -> None:
    save_login(server.url, expires_in=0)
    server.fail["/api/oauth/token"] = (
        400,
        {"error": "invalid_grant", "error_description": "续期令牌无效"},
    )

    assert main(["whoami"]) == 1

    out, err = capsys.readouterr()
    assert out == "" and "登录已失效（续期令牌无效），请重新 coreman login" in err


def test_command_against_a_stopped_server_says_it_cannot_connect(
    unreachable: str, capsys: pytest.CaptureFixture[str]
) -> None:
    save_login(unreachable)

    assert main(["whoami"]) == 1

    assert f"连不上 {unreachable}" in capsys.readouterr().err
    # 只是连不上：登录信息留着，服务恢复后接着用。
    assert remote.load() is not None


async def test_command_stops_when_the_computer_logged_in_elsewhere_meanwhile(
    server: FakeServer, unreachable: str
) -> None:
    """命令读到旧登录、还在等续期锁时，本机改登了另一台服务器：不能拿新登录的续期令牌去用。"""
    stale = save_login(unreachable, expires_in=0)

    async def command() -> None:
        async with remote.session(stale) as http:
            await http.get("/api/admin/auth/me")

    async with remote._refresh_lock():
        waiting = asyncio.create_task(command())
        await asyncio.sleep(0)
        # 新登录也快到期：没拦住的话会立刻被拿去续期。
        fresh = save_login(server.url, expires_in=0)
        assert not waiting.done()
    with pytest.raises(remote.RemoteError, match=f"本机已改为登录 {server.url}"):
        await waiting

    assert server.forms == []
    assert remote.load() == fresh


def test_logout_deletes_the_login_even_when_the_server_is_unreachable(
    unreachable: str, capsys: pytest.CaptureFixture[str]
) -> None:
    save_login(unreachable)

    assert main(["logout"]) == 0
    assert "已退出登录" in capsys.readouterr().out
    assert not remote.config_path().exists()

    assert main(["logout"]) == 0
    assert "本机没有登录过" in capsys.readouterr().out
