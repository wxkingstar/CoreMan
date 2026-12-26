"""GitHub webhook 收到不对劲的请求：太大、缺请求头、内容读不懂的拒绝；没有仓库名的收下不处理。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from urllib.parse import urlencode

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.routers.github_webhook import DELIVERY_MAX, MAX_BODY, PATH, sign
from coreman.core.db.models import GithubWebhookEvent

SECRET = "s3cret-for-tests"
PUSH = {
    "ref": "refs/heads/main",
    "after": "a" * 40,
    "repository": {"full_name": "acme/shop", "default_branch": "main"},
}
FORM = "application/x-www-form-urlencoded"


@pytest.fixture(autouse=True)
def _webhook_on(app: FastAPI) -> None:
    app.state.settings.github_webhook_secret = SecretStr(SECRET)


def _headers(body: bytes, **more: str) -> dict[str, str]:
    return {
        "X-GitHub-Event": "push",
        "X-GitHub-Delivery": "d-1",
        "X-Hub-Signature-256": sign(SECRET, body),
        "Content-Type": "application/json",
        **more,
    }


async def _stored(db_session: AsyncSession) -> int:
    return int(await db_session.scalar(select(func.count(GithubWebhookEvent.id))) or 0)


async def test_an_oversized_body_is_refused_before_it_is_all_read(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """签名要读完内容才能验：没签名的人也能发，所以一超过上限就停，不接着往内存里读。"""
    chunk, sent = b"x" * (1024 * 1024), 0

    async def endless() -> AsyncIterator[bytes]:
        nonlocal sent
        for _ in range(40):
            sent += 1
            yield chunk

    response = await client.post(PATH, content=endless())
    assert (response.status_code, response.json()) == (413, {"error": "body_too_large"})
    assert sent <= MAX_BODY // len(chunk) + 2
    assert await _stored(db_session) == 0


async def test_a_request_right_at_the_limits_is_still_taken(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    body = json.dumps(PUSH).encode()
    body += b" " * (MAX_BODY - len(body))
    headers = _headers(body, **{"X-GitHub-Delivery": "d" * DELIVERY_MAX})
    assert (await client.post(PATH, content=body, headers=headers)).status_code == 202
    assert await _stored(db_session) == 1


@pytest.mark.parametrize(
    "header",
    [
        {"X-GitHub-Event": ""},
        {"X-GitHub-Delivery": ""},
        # 投递编号用来去重，存不下的不能收。
        {"X-GitHub-Delivery": "d" * (DELIVERY_MAX + 1)},
    ],
)
async def test_signed_requests_without_usable_headers_are_refused(
    client: httpx.AsyncClient, db_session: AsyncSession, header: dict[str, str]
) -> None:
    body = json.dumps(PUSH).encode()
    response = await client.post(PATH, content=body, headers=_headers(body, **header))
    assert (response.status_code, response.json()) == (400, {"error": "missing_headers"})
    assert await _stored(db_session) == 0


@pytest.mark.parametrize(
    ("body", "content_type"),
    [
        (b'{"ref": ', "application/json"),
        (b"", "application/json"),
        (b"\xff\xfe\xfa", "application/json"),
        (b"[1, 2]", "application/json"),
        (b"null", "application/json"),
        (b"other=1", FORM),
        (b"\xff\xfe", FORM),
        (urlencode({"payload": '["x"]'}).encode(), FORM),
    ],
)
async def test_signed_but_unreadable_content_is_a_bad_request(
    client: httpx.AsyncClient, db_session: AsyncSession, body: bytes, content_type: str
) -> None:
    """不能变成 500：那样 GitHub 上看到的是平台出错，不是内容不对。"""
    headers = _headers(body, **{"Content-Type": content_type})
    response = await client.post(PATH, content=body, headers=headers)
    assert (response.status_code, response.json()) == (400, {"error": "bad_body"})
    assert await _stored(db_session) == 0


@pytest.mark.parametrize(
    ("event", "payload"),
    [
        # 组织一级的推送没有仓库。
        ("push", {k: v for k, v in PUSH.items() if k != "repository"}),
        ("push", {**PUSH, "repository": {}}),
        # 普通 issue 下的评论，不是 PR 的。
        (
            "issue_comment",
            {
                "action": "created",
                "repository": PUSH["repository"],
                "issue": {"number": 3},
                "comment": {"body": "/merge", "user": {"login": "octo"}},
            },
        ),
    ],
)
async def test_events_that_belong_to_no_pr_are_accepted_and_dropped(
    client: httpx.AsyncClient, db_session: AsyncSession, event: str, payload: dict
) -> None:
    """回 2xx：不是投递失败，GitHub 不用标红。"""
    body = json.dumps(payload).encode()
    response = await client.post(
        PATH, content=body, headers=_headers(body, **{"X-GitHub-Event": event})
    )
    assert (response.status_code, response.json()) == (202, {"ignored": event})
    assert await _stored(db_session) == 0
