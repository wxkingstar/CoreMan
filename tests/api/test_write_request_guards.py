"""写请求的两道门：按登录 cookie 认人的个人接口要 CSRF 头；业务系统的签名请求拒绝坏正文和坏时间。"""

from __future__ import annotations

import json
import re
import time
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.dependencies.models import Dependant
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import current_user
from coreman.api.infra_auth import signed_client
from coreman.api.security import CSRF_COOKIE
from coreman.core.auth.signatures import sign_request
from coreman.core.db.models import ApiClient, WorkTask
from tests.api.conftest import login_as
from tests.api.test_csrf import _api_routes

PUSH = "/api/infra/push"
UPLOADS = "/api/infra/tasks/uploads"
DENIED = {"code": 401, "message": "接口签名无效或已过期"}


def _calls(dependant: Dependant) -> Iterator[Any]:
    yield dependant.call
    for child in dependant.dependencies:
        yield from _calls(child)


async def test_personal_writes_need_the_csrf_header(
    app: FastAPI, client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """/api/admin/ 由 test_csrf 守着；其余认登录会话的写接口在这里逐个真的请求一遍。

    个人接口的前缀单列：换一种认人的写法也照样要过这道门。
    """
    await login_as(client, db_session, role="platform_admin")
    del client.headers["X-CSRF-Token"]
    checked: set[str] = set()
    missing: list[str] = []
    for route in _api_routes(app.routes):
        calls = set(_calls(route.dependant))
        # 同时要业务系统签名的接口先验签名：别的网站的页面签不出来。
        if route.path.startswith("/api/admin/") or signed_client in calls:
            continue
        personal = route.path.startswith(("/api/me/", "/api/self-reminders/"))
        if not personal and current_user not in calls:
            continue
        for method in sorted(route.methods - {"GET", "HEAD", "OPTIONS"}):
            path = re.sub(r"\{[^}]+\}", str(uuid.uuid4()), route.path)
            response = await client.request(method, path)
            checked.add(f"{method} {route.path}")
            if (response.status_code, response.json().get("message")) != (403, "CSRF 校验失败"):
                missing.append(f"{method} {route.path}: {response.status_code}")
    assert missing == []
    # 兜底：路由没展平时不能假装通过。
    assert {"POST /api/me/api-tokens", "POST /api/self-reminders/{job_id}/pause"} <= checked


@pytest.mark.parametrize("broken", ["another value", "no cookie"])
async def test_the_csrf_header_must_match_the_cookie(
    client: httpx.AsyncClient, db_session: AsyncSession, broken: str
) -> None:
    """光有头不算数：要和浏览器里那枚 cookie 是同一个值。"""
    user = await login_as(client, db_session)
    path = "/api/admin/work-tasks"
    body = {"title": "整理名单", "assignee": {"type": "human", "id": str(user.id)}}
    assert (await client.post(path, json=body)).status_code == 200
    if broken == "another value":
        client.headers["X-CSRF-Token"] += "x"
    else:
        client.cookies.delete(CSRF_COOKIE)
    refused = await client.post(path, json=body)
    assert refused.status_code == 403 and refused.json()["message"] == "CSRF 校验失败"
    assert await db_session.scalar(select(func.count()).select_from(WorkTask)) == 1


@pytest.fixture
async def secret(app: FastAPI, db_session: AsyncSession) -> str:
    """一个能推送、能传图的调用方，返回它的密钥。"""
    value = "client-secret"
    db_session.add(
        ApiClient(
            app_key="actions",
            name="业务系统",
            scopes=["push", "tasks"],
            secret_enc=app.state.cipher.encrypt(value, "api_clients.secret_enc"),
        )
    )
    await db_session.commit()
    return value


async def _send(
    client: httpx.AsyncClient,
    secret: str,
    content: bytes,
    signed: dict[str, Any],
    *,
    offset: int = 0,
    path: str = PUSH,
) -> httpx.Response:
    """按 `signed` 这份参数签名，正文发 `content`；`offset` 是时间戳比现在晚多少秒。"""
    ts = str(int(time.time()) + offset)
    return await client.post(
        path,
        content=content,
        headers={
            "Content-Type": "application/json",
            "X-App-Key": "actions",
            "X-Timestamp": ts,
            "X-Signature": sign_request("POST", path, signed, ts, "actions", secret),
        },
    )


@pytest.mark.parametrize(
    ("offset", "accepted"), [(-700, False), (-500, True), (500, True), (700, False)]
)
async def test_a_signature_is_good_for_ten_minutes_either_way(
    client: httpx.AsyncClient, secret: str, offset: int, accepted: bool
) -> None:
    """未来的时间戳同样拒绝：否则一份签名能一直用到那个时间之后。"""
    body = {"bot_key": "no-such-bot", "chat_id": "c1", "content": "提醒"}
    response = await _send(client, secret, json.dumps(body).encode(), body, offset=offset)
    if accepted:
        # 过了签名这一关，才走到「没有这位员工」。
        assert (response.status_code, response.json()["message"]) == (404, "机器人不存在")
    else:
        assert response.status_code == 401 and response.json() == DENIED


@pytest.mark.parametrize(
    ("content", "signed"),
    [
        (b"[]", {}),
        (b'[["bot_key", "x"]]', {"bot_key": "x"}),
        (b'"text"', {}),
        (b'{"content": NaN}', {}),
    ],
    ids=["empty array", "array of pairs", "string", "nan"],
)
async def test_an_unusable_signed_body_is_refused_not_a_crash(
    client: httpx.AsyncClient, secret: str, content: bytes, signed: dict[str, Any]
) -> None:
    """签名本身都对得上，拒绝只因为正文：对接方看到的是 401，不是 500。"""
    response = await _send(client, secret, content, signed)
    assert response.status_code == 401 and response.json() == DENIED


@pytest.mark.parametrize(
    "content", [b"{not json", b'{"user": "\xff"}'], ids=["broken", "not utf-8"]
)
async def test_broken_json_is_refused_not_a_crash(
    client: httpx.AsyncClient, secret: str, content: bytes
) -> None:
    # 收 JSON 的接口由框架先挡下；收表单的上传接口不会，坏正文一直走到验签这里。
    uploaded = await _send(client, secret, content, {}, path=UPLOADS)
    assert uploaded.status_code == 401 and uploaded.json() == DENIED


async def test_a_signed_body_over_one_megabyte_is_too_large(
    client: httpx.AsyncClient, secret: str
) -> None:
    limit = 1024 * 1024
    body = b'{"bot_key": "x"}'
    # 正好到上限的照常处理，这里缺必填字段，由参数校验挡下。
    exact = await _send(client, secret, body.ljust(limit), {"bot_key": "x"})
    assert exact.status_code == 422, exact.text
    over = await _send(client, secret, body.ljust(limit + 1), {"bot_key": "x"})
    assert over.status_code == 413
    assert over.json() == {"code": 413, "message": "请求体过大"}
