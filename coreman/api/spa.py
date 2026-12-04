"""托管 Vue 构建产物：/assets 静态文件，其余非 API 路径回退 index.html。"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

RESERVED_PREFIXES = ("api", "health", "callbacks", "metrics", "docs", "openapi.json")

# Vite 产物文件名带内容 hash，内容变了文件名就变，可以让浏览器永久缓存；
# index.html 引用这些文件名，必须每次回源校验，否则发版后浏览器还拿旧入口。
ASSETS_CACHE_CONTROL = "public, max-age=31536000, immutable"
INDEX_CACHE_CONTROL = "no-cache"


class _CacheControl:
    """给成功响应加 Cache-Control。"""

    def __init__(self, app: ASGIApp, value: str) -> None:
        self.app = app
        self.value = value.encode("latin-1")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def send_with_header(message: Message) -> None:
            if message["type"] == "http.response.start" and message["status"] in (200, 304):
                message["headers"] = [
                    *message.get("headers", []),
                    (b"cache-control", self.value),
                ]
            await send(message)

        await self.app(scope, receive, send_with_header)


def mount_spa(app: FastAPI, dist_dir: Path) -> None:
    index = dist_dir / "index.html"
    resolved_dist_dir = dist_dir.resolve()
    if (dist_dir / "assets").is_dir():
        # 只压缩静态资源，不在全局加 GZipMiddleware：API 里有流式响应，整体压缩会被缓冲。
        # 主 JS 未压缩约 1.4MB，gzip 后约 460KB；带宽小的链路上体积直接决定首屏时间。
        assets = GZipMiddleware(StaticFiles(directory=dist_dir / "assets"), compresslevel=6)
        app.mount("/assets", _CacheControl(assets, ASSETS_CACHE_CONTROL), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def _spa(full_path: str, request: Request) -> Response:
        first = full_path.split("/", 1)[0]
        if first in RESERVED_PREFIXES:
            return JSONResponse(status_code=404, content={"code": 404, "message": "接口不存在"})
        candidate = (dist_dir / full_path).resolve() if full_path else index
        if full_path and candidate.is_file() and resolved_dist_dir in candidate.parents:
            return FileResponse(candidate)
        if _looks_like_file(full_path):
            # 前端路由不含点号；隐藏路径（/.git/config、/.env）与带扩展名的路径回退首页会返回 200，
            # 扫描器会误报为敏感文件可读，这里直接 404。
            return JSONResponse(status_code=404, content={"code": 404, "message": "文件不存在"})
        if index.is_file():
            return FileResponse(index, headers={"Cache-Control": INDEX_CACHE_CONTROL})
        return JSONResponse(status_code=404, content={"code": 404, "message": "管理台未构建"})


def _looks_like_file(full_path: str) -> bool:
    segments = [segment for segment in full_path.split("/") if segment]
    return any(segment.startswith(".") for segment in segments) or (
        bool(segments) and "." in segments[-1]
    )
