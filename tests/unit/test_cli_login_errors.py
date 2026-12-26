"""命令行登录、登出和连不上服务时：给一句看得懂的话并退出 1，不抛堆栈。"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from coreman.admin_cli import client, remote
from coreman.cli import main

SERVER = "https://coreman.example.com"
PAGE = "<html><body>hello</body></html>"


@pytest.fixture
def serve(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Callable[[Callable[[httpx.Request], httpx.Response]], None]:
    monkeypatch.setenv(remote.CONFIG_ENV, str(tmp_path / "cfg"))
    monkeypatch.delenv(client.ACTOR_ENV, raising=False)

    def use(handler: Callable[[httpx.Request], httpx.Response]) -> None:
        monkeypatch.setattr(
            remote,
            "_http",
            lambda server, **kw: httpx.AsyncClient(
                base_url=server, transport=httpx.MockTransport(handler), **kw
            ),
        )

    return use


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(200, html=PAGE),
        httpx.Response(200, json=["not", "metadata"]),
        httpx.Response(200, json={"status": "ok"}),
        httpx.Response(404, html=PAGE),
    ],
)
def test_login_to_another_website_says_the_address_is_wrong(serve, capsys, reply) -> None:
    serve(lambda _: reply)
    assert main(["login", "--server", SERVER, "--no-browser"]) == 1
    assert "不是支持远程登录的 CoreMan" in capsys.readouterr().err


@pytest.mark.parametrize("error", [httpx.ReadError(""), httpx.ConnectTimeout("")])
def test_login_names_the_address_when_the_connection_drops(serve, capsys, error) -> None:
    def drop(_: httpx.Request) -> httpx.Response:
        raise error

    serve(drop)
    assert main(["login", "--server", SERVER, "--no-browser"]) == 1
    err = capsys.readouterr().err
    assert f"连不上 {SERVER}" in err and type(error).__name__ in err


def test_a_dropped_connection_names_the_kind_of_error(serve, capsys) -> None:
    def drop(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadError("")

    serve(drop)
    remote.save(remote.Credentials(SERVER, "cli-1", "at-1", "rt-1", 4e9))
    assert main(["whoami"]) == 1
    assert f"连不上 {SERVER}：ReadError" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("status", "command"),
    [
        (502, ("whoami",)),
        (200, ("whoami",)),
        (502, ("tasks", "attachments-download", "T-1", "2")),
        (502, ("tasks", "attachments-upload", "T-1", "FILE")),
        (200, ("tasks", "attachments-upload", "T-1", "FILE")),
    ],
)
def test_a_web_page_instead_of_json_fails_cleanly(serve, capsys, tmp_path, status, command) -> None:
    upload = tmp_path / "a.txt"
    upload.write_text("x", encoding="utf-8")
    serve(lambda _: httpx.Response(status, html=PAGE))
    remote.save(remote.Credentials(SERVER, "cli-1", "at-1", "rt-1", 4e9))
    assert main([str(upload) if part == "FILE" else part for part in command]) == 1
    err = capsys.readouterr().err
    assert f"HTTP {status}" in err and "<html>" not in err


def test_logout_deletes_a_damaged_login_file(serve, capsys) -> None:
    serve(lambda _: httpx.Response(200))
    path = remote.config_path()
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")
    assert main(["logout"]) == 0
    assert not path.exists()
    assert "已损坏" in capsys.readouterr().out
