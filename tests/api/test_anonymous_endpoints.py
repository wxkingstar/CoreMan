"""不用登录就能访问的两处：健康检查（负载均衡据它摘实例）与管理台静态文件。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import pytest

from coreman import __version__
from coreman.api.main import create_app
from coreman.core.config import Settings
from coreman.core.db.session import make_engine

DOWN = {"status": "degraded", "version": __version__, "db": "error"}


def local_url(server: asyncio.Server) -> str:
    return f"postgresql+asyncpg://demo:demo@127.0.0.1:{server.sockets[0].getsockname()[1]}/demo"


@contextmanager
def database_at(app: Any, url: str) -> Iterator[None]:
    """让健康检查去连另一个「数据库」；结束后换回来，应用照常收尾。"""
    healthy = app.state.engine
    app.state.engine = make_engine(url)
    try:
        yield
    finally:
        app.state.engine = healthy


async def test_health_is_503_while_the_database_drops_connections(
    app: Any, client: httpx.AsyncClient
) -> None:
    """数据库重启、主备切换时的样子：连上就被断开。"""

    async def hang_up(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.close()

    database = await asyncio.start_server(hang_up, "127.0.0.1", 0)
    try:
        with database_at(app, local_url(database)):
            r = await client.get("/health")
            assert (r.status_code, r.json()) == (503, DOWN)
    finally:
        database.close()
        await database.wait_closed()
    assert (await client.get("/health")).status_code == 200


async def test_health_is_503_when_the_database_refuses_the_session(
    app: Any, client: httpx.AsyncClient
) -> None:
    """数据库在应答，但不让进（这里用不存在的库名；正在启动、连接数满了也是这一类）。"""
    missing = app.state.engine.url.set(database="no_such_database")
    with database_at(app, missing.render_as_string(hide_password=False)):
        r = await client.get("/health")
        assert (r.status_code, r.json()) == (503, DOWN)


async def test_health_gives_up_on_a_database_that_never_answers(
    app: Any, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """数据库卡住时连得上但等不到回应：探活两秒就得有结论，不能跟着一直挂着。"""
    connected, hang_up = asyncio.Event(), asyncio.Event()

    async def silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        connected.set()
        await hang_up.wait()
        writer.close()

    loop = asyncio.get_running_loop()
    now = loop.time
    database = await asyncio.start_server(silent, "127.0.0.1", 0)
    try:
        with database_at(app, local_url(database)):
            probe = asyncio.create_task(client.get("/health"))
            await asyncio.wait_for(connected.wait(), 10)
            # 把事件循环的时钟拨快 3 秒，不真的等。
            with monkeypatch.context() as clock:
                clock.setattr(loop, "time", lambda: now() + 3)
                done, _ = await asyncio.wait({probe}, timeout=1.5)
            if not done:
                probe.cancel()
                await asyncio.gather(probe, return_exceptions=True)
            assert done, "数据库不回应时健康检查一直没有结论"
            assert (probe.result().status_code, probe.result().json()) == (503, DOWN)
    finally:
        hang_up.set()
        database.close()
        await database.wait_closed()


SECRET = "outside-the-build-directory"


@pytest.fixture
async def site(
    api_settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx.AsyncClient]:
    """构建目录是 tmp_path/web/dist，它外面放几个不该被读到的文件。"""
    dist = tmp_path / "web" / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html>coreman spa</html>", encoding="utf-8")
    (dist / "robots.txt").write_text("inside", encoding="utf-8")
    (tmp_path / "web" / "secret.txt").write_text(SECRET, encoding="utf-8")
    # 目录名以 dist 开头的邻居：按字符串前缀判断就会放过它。
    (tmp_path / "web" / "dist-old").mkdir()
    (tmp_path / "web" / "dist-old" / "secret.txt").write_text(SECRET, encoding="utf-8")
    (dist / "linked.txt").symlink_to(tmp_path / "web" / "secret.txt")
    monkeypatch.setenv("WEB_DIST_DIR", str(dist))
    app = create_app(Settings())  # type: ignore[call-arg]
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            yield client


async def test_static_files_never_leave_the_build_directory(
    site: httpx.AsyncClient, tmp_path: Path
) -> None:
    inside = await site.get("/robots.txt")
    assert (inside.status_code, inside.text) == (200, "inside")
    absolute = quote(str((tmp_path / "web" / "secret.txt").resolve()), safe="")
    for path in (
        "/%2e%2e/secret.txt",
        "/assets/%2e%2e/%2e%2e/secret.txt",
        "/nested/%2e%2e/%2e%2e/secret.txt",
        "/%2e%2e/dist-old/secret.txt",
        "/linked.txt",
        f"/{absolute}",
    ):
        r = await site.get(path)
        assert r.status_code == 404, path
        assert SECRET not in r.text, path
