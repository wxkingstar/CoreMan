"""电脑上设了 SOCKS 代理（ALL_PROXY=socks5://…）时，命令行也要能建连接，不能一运行就报缺包。"""

from __future__ import annotations

import pytest

from coreman.admin_cli import remote


async def test_http_client_accepts_socks_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:1080")
    monkeypatch.setenv("all_proxy", "socks5://127.0.0.1:1080")
    async with remote._http("https://coreman.example.com"):
        pass
