"""托管 Vue 构建产物：/assets 静态文件，其余非 API 路径回退 index.html。"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

RESERVED_PREFIXES = ("api", "health", "callbacks", "metrics", "docs", "openapi.json")

# Vite 产物文件名带内容 hash，内容变了文件名就变，可以让浏览器永久缓存；
# index.html 引用这些文件名，必须每次回源校验，否则发版后浏览器还拿旧入口。
ASSETS_CACHE_CONTROL = "public, max-age=31536000, immutable"
INDEX_CACHE_CONTROL = "no-cache"

# 点一次卡片就会执行，页面不能被内嵌，免得诱导或代替本人点击。
# 只加在这里返回的页面上，接口返回的文件不受影响。
NO_FRAME_HEADERS = {
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
}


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
        # 压缩由 main.py 的全局 GZipMiddleware 负责。
        assets = StaticFiles(directory=dist_dir / "assets")
        app.mount("/assets", _CacheControl(assets, ASSETS_CACHE_CONTROL), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def _spa(full_path: str, request: Request) -> Response:
        first = full_path.split("/", 1)[0]
        if first in RESERVED_PREFIXES:
            return JSONResponse(status_code=404, content={"code": 404, "message": "接口不存在"})
        try:
            candidate = (dist_dir / full_path).resolve() if full_path else index
            found = bool(full_path) and candidate.is_file()
        except (OSError, ValueError):  # 路径过长或带空字符：不可能是构建产物
            found = False
        if found and resolved_dist_dir in candidate.parents:
            return FileResponse(candidate, headers=NO_FRAME_HEADERS)
        if _looks_like_file(full_path):
            # 前端路由不含点号；隐藏路径（/.git/config、/.env）与带扩展名的路径回退首页会返回 200，
            # 扫描器会误报为敏感文件可读，这里直接 404。
            return JSONResponse(status_code=404, content={"code": 404, "message": "文件不存在"})
        if index.is_file():
            return FileResponse(
                index, headers={"Cache-Control": INDEX_CACHE_CONTROL, **NO_FRAME_HEADERS}
            )
        return JSONResponse(status_code=404, content={"code": 404, "message": "管理台未构建"})


def _looks_like_file(full_path: str) -> bool:
    segments = [segment for segment in full_path.split("/") if segment]
    return any(segment.startswith(".") for segment in segments) or (
        bool(segments) and "." in segments[-1]
    )
