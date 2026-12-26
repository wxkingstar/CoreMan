"""飞书不登录就会来访问的两个地址：链接预览回调、消息流卡片跳转。不该理的请求要挡住，旧链接要能打开。"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core import feishu_link_preview, feishu_open
from coreman.core.db.models import OutboxItem, User, UserIdentity, WorkTask
from tests.api.test_feishu_link_preview import APP, TOKEN, encrypt, event
from tests.integration.worker_helpers import seed_bot

PREVIEW = feishu_link_preview.PATH
MAX_BODY = 65_536


@pytest.fixture
def configure(app: FastAPI) -> Callable[..., None]:
    """按部署的样子配好预览回调；用例可以改掉其中几项。"""

    def apply(**over: object) -> None:
        values: dict[str, object] = {
            "feishu_preview_app_id": APP,
            "feishu_preview_verification_token": SecretStr(TOKEN),
            "feishu_preview_encrypt_key": None,
        }
        app.state.settings = app.state.settings.model_copy(update={**values, **over})

    apply()
    return apply


@pytest.fixture
async def task(db_session: AsyncSession) -> WorkTask:
    """一个任务和一位能看到它标题的在职成员（飞书 ID 是 fs_owner）。"""
    owner = User(login_name="owner1", display_name="甲")
    row = WorkTask(title="整理上周退款", status="todo", platform="feishu", chat_id="oc1")
    db_session.add_all([owner, row])
    await db_session.flush()
    db_session.add(UserIdentity(user_id=owner.id, platform="feishu", platform_user_id="fs_owner"))
    await db_session.commit()
    await db_session.refresh(row)
    return row


def _url(task: WorkTask) -> str:
    return f"http://testserver/work-tasks/{task.code}"


def _title(task: WorkTask) -> dict[str, Any]:
    return {"inline": {"title": f"任务 {task.code} · 整理上周退款 · 待开始"}}


async def test_preview_only_answers_the_registered_app(
    client: httpx.AsyncClient, configure: Callable[..., None], task: WorkTask
) -> None:
    body = event(_url(task))
    assert (await client.post(PREVIEW, json=body)).json() == _title(task)
    # 校验令牌对，但不是登记的那个应用。
    for header in ({**body["header"], "app_id": "cli_other"}, {"token": TOKEN}, "x"):
        r = await client.post(PREVIEW, json={**body, "header": header})
        assert r.status_code == 403, header
        assert task.title not in r.text


@pytest.mark.parametrize(
    "missing",
    [
        pytest.param({"feishu_preview_app_id": ""}, id="no-app"),
        pytest.param({"feishu_preview_verification_token": None}, id="no-token"),
        pytest.param({"feishu_preview_verification_token": SecretStr("")}, id="empty-token"),
    ],
)
async def test_preview_says_nothing_until_fully_configured(
    client: httpx.AsyncClient,
    configure: Callable[..., None],
    task: WorkTask,
    missing: dict[str, object],
) -> None:
    configure(**missing)
    body = event(_url(task))
    # 没配的那项留空也不能算对上。
    if "feishu_preview_app_id" in missing:
        body["header"]["app_id"] = ""
    else:
        body["header"]["token"] = ""
    r = await client.post(PREVIEW, json=body)
    assert (r.status_code, r.json()) == (200, {})


async def test_preview_refuses_oversized_bodies(
    client: httpx.AsyncClient, configure: Callable[..., None]
) -> None:
    body = json.dumps({"type": "url_verification", "token": TOKEN, "challenge": "c1"}).encode()
    r = await client.post(PREVIEW, content=body.ljust(MAX_BODY))
    assert (r.status_code, r.json()) == (200, {"challenge": "c1"})
    r = await client.post(PREVIEW, content=body.ljust(MAX_BODY + 1))
    assert (r.status_code, r.json()) == (413, {"error": "too_large"})


@pytest.mark.parametrize("key", [None, SecretStr("")], ids=["unset", "empty"])
async def test_preview_refuses_encrypted_bodies_without_a_key(
    client: httpx.AsyncClient,
    configure: Callable[..., None],
    task: WorkTask,
    key: SecretStr | None,
) -> None:
    configure(feishu_preview_encrypt_key=key)
    r = await client.post(PREVIEW, json=encrypt(event(_url(task)), key=""))
    assert (r.status_code, r.json()) == (400, {"error": "bad_request"})


async def test_preview_refuses_bodies_that_are_not_objects(
    client: httpx.AsyncClient, configure: Callable[..., None]
) -> None:
    for content in (b"[]", b'"x"', b"null", b"{", b"\xff"):
        r = await client.post(PREVIEW, content=content)
        assert (r.status_code, r.json()) == (400, {"error": "bad_request"}), content


async def test_preview_ignores_other_events_and_missing_links(
    client: httpx.AsyncClient, configure: Callable[..., None], task: WorkTask
) -> None:
    good = event(_url(task))
    other = {**good, "header": {**good["header"], "event_type": "im.message.receive_v1"}}
    operator = good["event"]["operator"]
    bodies = [other, {"header": good["header"]}, {**good, "event": {"operator": operator}}]
    # 链接不是字符串，或长得离谱：不去查库，飞书照原样显示。
    for url in (None, 123, f"{_url(task)}?x={'a' * 2048}"):
        bodies.append({**good, "event": {"operator": operator, "context": {"url": url}}})
    for body in bodies:
        r = await client.post(PREVIEW, json=body)
        assert (r.status_code, r.json()) == (200, {}), body
    # 长度正好到上限的链接照常展开。
    longest = f"{_url(task)}?x=".ljust(2048, "a")
    assert (await client.post(PREVIEW, json=event(longest))).json() == _title(task)


async def test_preview_hides_titles_from_disabled_and_unmatched_viewers(
    client: httpx.AsyncClient,
    configure: Callable[..., None],
    task: WorkTask,
    db_session: AsyncSession,
) -> None:
    left = User(login_name="left1", display_name="乙", status="disabled")
    colleague = User(login_name="wecom1", display_name="丙")
    db_session.add_all([left, colleague])
    await db_session.flush()
    db_session.add_all(
        [
            UserIdentity(user_id=left.id, platform="feishu", platform_user_id="fs_left"),
            # 别的平台上编号恰好相同，不能当成这个飞书用户。
            UserIdentity(user_id=colleague.id, platform="wecom", platform_user_id="same_id"),
        ]
    )
    await db_session.commit()
    for viewer in ("fs_left", "same_id", ""):
        r = await client.post(PREVIEW, json=event(_url(task), user_id=viewer))
        assert r.json() == {"inline": {"title": f"CoreMan 任务 {task.code}"}}, viewer
    assert (await client.post(PREVIEW, json=event(_url(task)))).json() == _title(task)


# ---- 消息流卡片跳转 -------------------------------------------------------------

CHAT = "https://applink.feishu.cn/client/chat/open?openChatId=oc_1"


async def test_old_card_links_still_open_the_chat_after_the_bot_is_deleted(
    client: httpx.AsyncClient, app: FastAPI, db_session: AsyncSession
) -> None:
    bot, _, _ = await seed_bot(db_session)
    await db_session.commit()
    clear = (app.state.settings.master_key_bytes, str(bot.id), 7, "u1")
    url = feishu_open.link("http://testserver", chat_id="oc_1", clear=clear)
    await db_session.delete(bot)
    await db_session.commit()

    r = await client.get(
        feishu_open.PATH, params=dict(parse_qsl(urlsplit(url).query)), follow_redirects=False
    )
    assert (r.status_code, r.headers.get("location")) == (302, CHAT)
    assert list(await db_session.scalars(select(OutboxItem))) == []


async def test_card_links_with_a_garbled_bot_still_open_the_chat(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    params = {"chat": "oc_1", "b": "abc", "d": "7", "u": "u1", "s": "0" * 32}
    r = await client.get(feishu_open.PATH, params=params, follow_redirects=False)
    assert (r.status_code, r.headers.get("location")) == (302, CHAT)
    assert list(await db_session.scalars(select(OutboxItem))) == []
