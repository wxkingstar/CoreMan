"""GitHub webhook 接口：没配密钥关闭、验签、按投递编号去重、只存裁剪过的载荷；GitHub 用户名。"""

from __future__ import annotations

import json
from urllib.parse import urlencode

import httpx
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.routers.github_webhook import PATH, sign
from coreman.core.db.models import GithubWebhookEvent, User
from tests.api.conftest import login_as

SECRET = "s3cret-for-tests"
PAYLOAD = {
    "action": "completed",
    "repository": {"full_name": "Acme/Shop", "default_branch": "main"},
    "sender": {"login": "octo"},
    "workflow_run": {
        "id": 11,
        "name": "tests",
        "status": "completed",
        "conclusion": "success",
        "html_url": "https://github.com/acme/shop/actions/runs/11",
        "head_sha": "a" * 40,
        "pull_requests": [{"number": 7}],
        "head_commit": {"message": "不该存下的内容"},
    },
}


def _headers(body: bytes, *, event: str = "workflow_run", delivery: str = "d-1") -> dict:
    return {
        "X-GitHub-Event": event,
        "X-GitHub-Delivery": delivery,
        "X-Hub-Signature-256": sign(SECRET, body),
        "Content-Type": "application/json",
    }


async def test_disabled_without_a_secret(client: httpx.AsyncClient) -> None:
    body = json.dumps(PAYLOAD).encode()
    response = await client.post(PATH, content=body, headers=_headers(body))
    assert response.status_code == 503


async def test_signed_events_are_stored_once(
    app: FastAPI, client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    app.state.settings.github_webhook_secret = SecretStr(SECRET)
    body = json.dumps(PAYLOAD).encode()
    unsigned = {k: v for k, v in _headers(body).items() if k != "X-Hub-Signature-256"}
    assert (await client.post(PATH, content=body, headers=unsigned)).status_code == 401
    forged = {**_headers(body), "X-Hub-Signature-256": sign("wrong", body)}
    assert (await client.post(PATH, content=body, headers=forged)).status_code == 401
    assert (await client.post(PATH, content=body + b" ", headers=_headers(body))).status_code == 401

    for _ in range(2):
        response = await client.post(PATH, content=body, headers=_headers(body))
        assert response.status_code == 202
    rows = list(await db_session.scalars(select(GithubWebhookEvent)))
    assert len(rows) == 1
    row = rows[0]
    assert (row.event, row.action, row.repo) == ("workflow_run", "completed", "acme/shop")
    assert row.head_sha == "a" * 40 and row.pr_numbers == [7] and row.sender == "octo"
    assert row.processed_at is None
    assert "head_commit" not in json.dumps(row.payload)

    ping = b'{"zen": "hi"}'
    assert (
        await client.post(PATH, content=ping, headers=_headers(ping, event="ping", delivery="p"))
    ).status_code == 200
    star = json.dumps({"repository": {"full_name": "acme/shop"}}).encode()
    ignored = await client.post(PATH, content=star, headers=_headers(star, event="star"))
    assert ignored.status_code == 202
    # 表单格式也认。
    form = urlencode({"payload": json.dumps(PAYLOAD)}).encode()
    headers = {
        **_headers(form, delivery="d-2"),
        "Content-Type": "application/x-www-form-urlencoded",
    }
    assert (await client.post(PATH, content=form, headers=headers)).status_code == 202
    assert len(list(await db_session.scalars(select(GithubWebhookEvent)))) == 2


async def test_github_login_on_users(client: httpx.AsyncClient, db_session: AsyncSession) -> None:
    alice = User(login_name="alice", display_name="Alice")
    bob = User(login_name="bob", display_name="Bob", github_login="bob-gh")
    db_session.add_all([alice, bob])
    await db_session.commit()
    await login_as(client, db_session, role="platform_admin")
    url = f"/api/admin/users/{alice.id}"
    assert (await client.patch(url, json={"github_login": "-bad"})).status_code == 422
    assert (await client.patch(url, json={"github_login": "BOB-gh"})).status_code == 409
    ok = await client.patch(url, json={"github_login": "@Alice-GH"})
    assert ok.status_code == 200 and ok.json()["data"]["github_login"] == "Alice-GH"
    cleared = await client.patch(url, json={"github_login": ""})
    assert cleared.status_code == 200 and cleared.json()["data"]["github_login"] is None
