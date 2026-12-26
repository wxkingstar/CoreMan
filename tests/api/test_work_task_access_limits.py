"""任务里谁能动什么：无关的人改不了任务、删不了附件，但看得到；令牌、同意只在给它的那件事里算数。"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import StoredObject, User, WorkTask, WorkTaskAttachment
from coreman.core.s3_store import S3ObjectStore
from coreman.core.work_tasks import service, tools
from tests.api.conftest import login_as, login_existing
from tests.api.test_work_task_feishu_access import URL as DOCS_URL
from tests.api.test_work_task_feishu_access import granted, headers, rpc_list
from tests.api.test_work_task_page_actions import TASKS, _make, _row, _state, _to
from tests.api.test_work_task_turn_tools import LIST, _at_work
from tests.api.test_work_tasks import _member


@pytest.fixture(autouse=True)
def local_store(app: FastAPI, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(app.state.settings, "object_storage_root", str(tmp_path))


async def _upload(client: httpx.AsyncClient, code: str, name: str) -> int:
    files = {"file": (name, name.encode(), "image/png")}
    made = await client.post(f"{TASKS}/{code}/attachments", files=files)
    assert made.status_code == 200, made.text
    return made.json()["data"]["id"]


async def _files(client: httpx.AsyncClient, code: str) -> list[tuple[str, bool]]:
    listed = await client.get(f"{TASKS}/{code}/attachments")
    assert listed.status_code == 200, listed.text
    return [(item["filename"], item["can_delete"]) for item in listed.json()["data"]]


# ---- 改任务、重开 ----------------------------------------


@pytest.mark.parametrize("field", ["priority", "due_at", "summary", "reviewer_user_id"])
async def test_someone_outside_the_task_cannot_change_any_one_field(
    client: httpx.AsyncClient, db_session: AsyncSession, field: str
) -> None:
    """每次只改一项：换成自己验收，就能自己放行，比改标题更不能漏。"""
    await login_as(client, db_session, display_name="alice")
    code = await _make(client)
    row = await _row(db_session, code)
    service.to_review(row, "名单已放好")
    await db_session.commit()
    carol = await login_as(client, db_session, display_name="carol")
    before = (*await _state(db_session, code), (await _row(db_session, code)).due_at)
    value = {
        "priority": "urgent",
        "due_at": "2030-01-02T03:04:05Z",
        "summary": "不用做了",
        "reviewer_user_id": str(carol.id),
    }[field]
    refused = await client.patch(f"{TASKS}/{code}", json={field: value})
    assert refused.status_code == 403, refused.text
    after = (*await _state(db_session, code), (await _row(db_session, code)).due_at)
    assert after == before


async def test_someone_outside_the_task_cannot_reopen_a_cancelled_one(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    alice = await login_as(client, db_session, display_name="alice")
    code = await _make(client, **_to("human", alice))
    dropped = await client.post(f"{TASKS}/{code}/cancel", json={"text": "不办了"})
    assert dropped.json()["data"]["status"] == "cancelled"
    before = await _state(db_session, code)
    await login_as(client, db_session, display_name="carol")
    assert (await client.post(f"{TASKS}/{code}/reopen", json={"text": "重做"})).status_code == 403
    assert await _state(db_session, code) == before
    await login_existing(client, db_session, alice)
    assert (await client.post(f"{TASKS}/{code}/reopen", json={"text": "重做"})).status_code == 200


# ---- 附件 ----------------------------------------


async def _with_part(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> tuple[User, User, str, str]:
    """alice 的一件事，里面有一步派给了 bob。"""
    bob = await _member(db_session, "bob")
    alice = await login_as(client, db_session, display_name="alice")
    code = await _make(client)
    whole = await _row(db_session, code)
    part = WorkTask(
        title="核对名单",
        status="in_progress",
        parent_id=whole.id,
        root_id=whole.root_id or whole.id,
        assignee_user_id=bob.id,
    )
    db_session.add(part)
    await db_session.commit()
    return alice, bob, code, part.code


async def test_everyone_sees_the_files_from_the_whole_task_and_from_its_parts(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """附件都挂在整件事上；不相干的同事从哪一步点进来，看到的都是同一份，图也打得开。"""
    _, _, code, part = await _with_part(client, db_session)
    item = await _upload(client, part, "现场.png")
    (stored,) = await db_session.scalars(select(StoredObject))
    stored.backend = "s3"
    await db_session.commit()
    monkeypatch.setattr(app.state.settings, "s3_bucket", "test-bucket")
    monkeypatch.setattr(app.state.settings, "s3_access_key", SecretStr("synthetic"))
    monkeypatch.setattr(app.state.settings, "s3_secret_key", SecretStr("synthetic"))
    asked: list[Any] = []

    async def thumbnail(self: S3ObjectStore, row: StoredObject) -> bytes:
        asked.append(row.id)
        return b"small"

    monkeypatch.setattr(S3ObjectStore, "thumbnail", thumbnail)
    await login_as(client, db_session, display_name="carol")
    for at in (code, part):
        assert await _files(client, at) == [("现场.png", False)]
        small = await client.get(f"{TASKS}/{at}/attachments/{item}/thumbnail")
        assert (small.status_code, small.content) == (200, b"small"), small.text
    assert asked == [stored.id] * 2
    # 换成别的任务的地址就不是它的附件了。
    other = await _make(client, "订场地")
    for what in ("thumbnail", "download"):
        missing = await client.get(f"{TASKS}/{other}/attachments/{item}/{what}")
        assert missing.status_code == 404, what
    assert len(asked) == 2 and await _files(client, other) == []


async def test_having_one_step_does_not_let_him_delete_the_files_of_the_whole_task(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    alice, bob, code, part = await _with_part(client, db_session)
    item = await _upload(client, code, "合同.png")
    await login_existing(client, db_session, bob)
    assert await _files(client, part) == [("合同.png", False)]
    refused = await client.delete(f"{TASKS}/{part}/attachments/{item}")
    assert refused.status_code == 403, refused.text
    await login_existing(client, db_session, alice)
    assert await _files(client, code) == [("合同.png", True)]
    # 有权的人从那一步的页面上也删得掉。
    assert (await client.delete(f"{TASKS}/{part}/attachments/{item}")).status_code == 200
    assert await _files(client, code) == []


async def test_a_file_without_a_known_uploader_is_not_everyones_to_delete(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """群里没绑定账号的人发的文件，收进来时记不下是谁传的。"""
    alice = await login_as(client, db_session, display_name="alice")
    code = await _make(client)
    item = await _upload(client, code, "合同.png")
    row = await db_session.get(WorkTaskAttachment, item)
    assert row is not None
    row.added_by_user_id = None
    await db_session.commit()
    await login_as(client, db_session, display_name="carol")
    assert await _files(client, code) == [("合同.png", False)]
    assert (await client.delete(f"{TASKS}/{code}/attachments/{item}")).status_code == 403
    await login_existing(client, db_session, alice)
    assert await _files(client, code) == [("合同.png", True)]


async def test_files_of_an_automatic_record_are_not_deleted_from_the_task_page(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await login_as(client, db_session, display_name="alice")
    code = await _make(client)
    item = await _upload(client, code, "合同.png")
    (await _row(db_session, code)).origin_ref = "api_task:1"
    await db_session.commit()
    refused = await client.delete(f"{TASKS}/{code}/attachments/{item}")
    assert refused.status_code == 409 and "原处" in refused.json()["message"]
    assert [name for name, _ in await _files(client, code)] == ["合同.png"]


# ---- 员工那一轮的令牌 ----------------------------------------


async def test_a_turn_put_back_in_the_queue_cannot_use_the_token_it_had(
    client: httpx.AsyncClient, app: FastAPI, db_session: AsyncSession
) -> None:
    """节点断了，这一轮退回去重新排队：断掉的那个进程还拿着令牌，不能和重跑的那次一起动手。"""
    _, _, _, turn, auth = await _at_work(app, db_session)
    assert (await client.post(tools.API_PATH, json=LIST, headers=auth)).status_code == 200
    turn.status = "queued"
    await db_session.commit()
    assert (await client.post(tools.API_PATH, json=LIST, headers=auth)).status_code == 403


async def test_agreeing_for_one_task_does_not_cover_another(
    client: httpx.AsyncClient, app: FastAPI, db_session: AsyncSession, db_engine: Any
) -> None:
    """同一位员工、同一个人的两件事：他只同意了其中一件，另一件里不能以他的身份动飞书文档。"""
    bot, user, _, turn, grant = await granted(db_session, app, db_engine)
    sent = await headers(app, turn, grant)
    assert (await client.post(DOCS_URL, headers=sent, json=rpc_list())).status_code == 200
    another = WorkTask(
        title="另一件事",
        status="in_progress",
        requester_user_id=user.id,
        principal_user_id=user.id,
        assignee_bot_id=bot.id,
    )
    db_session.add(another)
    await db_session.flush()
    grant.root_id = another.id
    await db_session.commit()
    assert (await client.post(DOCS_URL, headers=sent, json=rpc_list())).status_code == 403
