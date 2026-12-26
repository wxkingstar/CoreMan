from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from starlette.routing import BaseRoute

from coreman.api.main import create_app
from coreman.core.config import Settings


@pytest.fixture
def dist(tmp_path: Path) -> Path:
    d = tmp_path / "dist"
    (d / "assets").mkdir(parents=True)
    (d / "index.html").write_text("<html><body>coreman spa</body></html>", encoding="utf-8")
    (d / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
    return d


async def test_spa_served_with_fallback(
    api_settings: Settings, dist: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WEB_DIST_DIR", str(dist))
    app: FastAPI = create_app(Settings())  # type: ignore[call-arg]
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t"
        ) as c:
            assert "coreman spa" in (await c.get("/")).text
            assert "coreman spa" in (await c.get("/bots/123")).text
            assert (await c.get("/assets/app.js")).text == "console.log(1)"
            assert (await c.get("/api/x")).status_code == 404
            # 隐藏路径与不存在的文件不回退首页，避免被当成敏感文件可读。
            for path in ("/.git/config", "/.env", "/x/.ssh/id_rsa", "/pyproject.toml", "/a.php"):
                r = await c.get(path)
                assert r.status_code == 404, path
                assert "coreman spa" not in r.text


async def test_spa_assets_gzip_and_cache_headers(
    api_settings: Settings, dist: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """静态资源带 hash 可永久缓存并压缩传输；index.html 必须每次回源，否则发版后拿到旧入口。"""
    big = "console.log('coreman');\n" * 500
    (dist / "assets" / "index-abc123.js").write_text(big, encoding="utf-8")
    monkeypatch.setenv("WEB_DIST_DIR", str(dist))
    app: FastAPI = create_app(Settings())  # type: ignore[call-arg]
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t"
        ) as c:
            r = await c.get("/assets/index-abc123.js", headers={"Accept-Encoding": "gzip"})
            assert r.status_code == 200
            assert r.headers["content-encoding"] == "gzip"
            assert r.headers["cache-control"] == "public, max-age=31536000, immutable"
            assert r.text == big

            r = await c.get("/assets/missing.js")
            assert r.status_code == 404
            assert "cache-control" not in r.headers

            for path in ("/", "/work-tasks/T-130"):
                r = await c.get(path)
                assert r.headers["cache-control"] == "no-cache", path


async def test_spa_pages_cannot_be_framed(
    api_settings: Settings, dist: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """点一次卡片就会执行，页面被内嵌就可能被诱导点击；接口的响应不加这两个头。"""
    (dist / "intro.html").write_text("<html>intro</html>", encoding="utf-8")
    monkeypatch.setenv("WEB_DIST_DIR", str(dist))
    app: FastAPI = create_app(Settings())  # type: ignore[call-arg]
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t"
        ) as c:
            for path in ("/", "/work-tasks/T-130", "/index.html", "/intro.html"):
                r = await c.get(path)
                assert r.status_code == 200, path
                assert r.headers["content-security-policy"] == "frame-ancestors 'none'", path
                assert r.headers["x-frame-options"] == "DENY", path
            assert "x-frame-options" not in (await c.get("/api/x")).headers


async def test_spa_missing_dist_returns_json(client: httpx.AsyncClient) -> None:
    r = await client.get("/")
    assert r.status_code == 404
    assert r.json()["message"] == "管理台未构建"


def _api_routes(routes: list[BaseRoute]) -> Iterator[APIRoute]:
    """展平路由表（同 tests/api/test_csrf.py 的 _api_routes）：FastAPI 0.141 起
    include_router 不再把子路由摊进 app.routes，而是放一个包装对象，其
    original_router.routes 才是真正的 APIRoute。"""
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        nested = getattr(route, "routes", None) or getattr(
            getattr(route, "original_router", None), "routes", None
        )
        if nested:
            yield from _api_routes(nested)


async def test_spa_catchall_is_last_route(app: FastAPI) -> None:
    """main.py 里 mount_spa(app, ...) 必须排在所有 include_router(...) 之后：spa.py 手写的
    `@app.get("/{full_path:path}")` 兜底路由和普通路由一样按注册顺序 first-match-wins，
    排到前面就会抢先命中它之后所有路由器的 GET 请求（见 main.py 该调用上方的注释）。"""
    routes = list(_api_routes(app.router.routes))
    assert routes, "route table is empty"
    catchall_index = len(routes) - 1
    assert routes[catchall_index].path == "/{full_path:path}"
    for i, route in enumerate(routes):
        if i != catchall_index and "GET" in route.methods:
            assert i < catchall_index


@pytest.mark.parametrize(
    "path",
    ["/%00", "/" + "a" * 300, "/" + "a/" * 700, "/assets/%00", "/assets/" + "a" * 300],
    ids=["nul", "long-name", "long-path", "asset-nul", "asset-long-name"],
)
async def test_unusual_page_path_is_not_a_server_error(
    api_settings: Settings, dist: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    monkeypatch.setenv("WEB_DIST_DIR", str(dist))
    app: FastAPI = create_app(Settings())  # type: ignore[call-arg]
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            assert (await c.get(path)).status_code in (200, 404)
