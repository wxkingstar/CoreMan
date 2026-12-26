"""页面和节点的请求到的时候，同一行正被别处改着、还没提交：等它写完，按改完的样子处理。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.api.system_grants import current_grants, lock_bot
from coreman.core.assistants import gaps
from coreman.core.bots import stale_copies
from coreman.core.db.models import (
    AuditLog,
    Bot,
    BotSystemGrant,
    BusinessSystem,
    User,
    WorkspaceArchive,
    WorkspaceCopy,
    WorkTask,
    WorkTaskAttachment,
    WorkTaskEvent,
)
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import attachments
from tests.api.conftest import login_as, login_existing
from tests.api.my_assistant_helpers import URL as MINE
from tests.api.test_my_assistant_gap_requests import _seed as _with_a_gap
from tests.api.test_workspace_archives import NODE, TOKEN
from tests.api.test_workspace_uploads_meet_completion import _merge, _uploading
from tests.integration.assistant_helpers import seed_assistant
from tests.integration.first_writer import meanwhile, uncommitted
from tests.integration.worker_helpers import seed_bot


async def test_a_task_being_cancelled_cannot_be_reported_done(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """发起人在取消，执行人在任务页点「已完成」：任务仍是取消，点的人得知已经不在进行中。"""
    me = await login_as(client, db_session)
    task = WorkTask(title="核对告警", status="in_progress", assignee_user_id=me.id)
    db_session.add(task)
    await db_session.commit()
    async with uncommitted(db_engine) as first:
        row = await first.get(WorkTask, task.id, with_for_update=True)
        assert row is not None
        row.status, row.closed_at = "cancelled", utcnow()
        await first.flush()
        response, _ = await meanwhile(
            db_engine,
            first,
            lambda _s: client.post(
                f"/api/admin/work-tasks/{task.code}/complete", json={"text": "核对完了"}
            ),
        )
    assert response.status_code == 409 and "不在进行中" in response.text
    await db_session.refresh(task)
    assert task.status == "cancelled"


async def _task_with_files(
    client: httpx.AsyncClient, session: AsyncSession, app: Any, folder: Any, patch: Any
) -> WorkTask:
    patch.setattr(app.state.settings, "object_storage_root", str(folder))
    me = await login_as(client, session)
    task = WorkTask(title="核对收费表", status="in_progress", assignee_user_id=me.id)
    session.add(task)
    await session.commit()
    return task


async def test_one_file_uploaded_twice_at_once_is_kept_once(
    client: httpx.AsyncClient,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一份文件正在别处传上来：后到的上传照样成功，拿到的就是先传好的那一个。"""
    task = await _task_with_files(client, db_session, app, tmp_path, monkeypatch)
    async with uncommitted(db_engine) as first:
        root = await first.get_one(WorkTask, task.id, with_for_update=True)
        kept = await attachments.add(
            first,
            app.state.settings,
            root,
            b"fees",
            filename="收费表.txt",
            content_type="text/plain",
            source="web",
        )
        response, _ = await meanwhile(
            db_engine,
            first,
            lambda _s: client.post(
                f"/api/admin/work-tasks/{task.code}/attachments",
                files={"file": ("副本.txt", b"fees", "text/plain")},
            ),
        )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["id"] == kept.id
    assert list(await db_session.scalars(select(WorkTaskAttachment.id))) == [kept.id]


async def test_an_attachment_someone_else_is_deleting_is_no_longer_there(
    client: httpx.AsyncClient,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """两个人同时删一个附件：后点的人得知已经没有了，经过里也只记一次。"""
    task = await _task_with_files(client, db_session, app, tmp_path, monkeypatch)
    url = f"/api/admin/work-tasks/{task.code}/attachments"
    sent = await client.post(url, files={"file": ("收费表.txt", b"fees", "text/plain")})
    file_id = sent.json()["data"]["id"]
    async with uncommitted(db_engine) as first:
        root = await first.get_one(WorkTask, task.id, with_for_update=True)
        row = await first.get_one(WorkTaskAttachment, file_id)
        admin = await first.get_one(User, task.assignee_user_id)
        await attachments.remove(first, root, row, admin, utcnow())
        await first.flush()
        response, _ = await meanwhile(
            db_engine, first, lambda _s: client.delete(f"{url}/{file_id}")
        )
    assert response.status_code == 404 and "附件不存在" in response.text
    said = select(func.count()).where(WorkTaskEvent.human_text.startswith("删了附件"))
    assert await db_session.scalar(said) == 1


async def test_no_more_parts_are_sent_to_an_upload_that_is_merging(
    client: httpx.AsyncClient,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """这一份正在合并时节点又来要分片地址：等合并完，得知已经传好了，不再给它一个没用的地址。"""
    cfg, fake, bot, identity = await _uploading(app, db_session, monkeypatch)
    async with uncommitted(db_engine) as first:
        await first.get(WorkspaceArchive, identity, with_for_update=True)
        await _merge(first, cfg, identity)
        response, _ = await meanwhile(
            db_engine,
            first,
            lambda _s: client.post(
                f"{NODE}/{identity}/part",
                json={"server_id": str(bot.relay_server_id), "number": 2},
                headers={"Authorization": f"Bearer {TOKEN}"},
            ),
        )
    assert response.status_code == 409 and "已经完成" in response.text
    assert fake.presigned == []


async def _left_behind(client: httpx.AsyncClient, session: AsyncSession) -> tuple[Any, str]:
    """一份待确认的旧副本，管理员正看着它。"""
    bot, relay, _ = await seed_bot(session)
    copy = WorkspaceCopy(
        bot_id=bot.id,
        relay_server_id=relay.id,
        working_dir="/data/skills/left-behind",
        stage="found",
        source="node",
        left_at=utcnow() - timedelta(days=1),
    )
    session.add(copy)
    await session.commit()
    await login_as(client, session, role="platform_admin")
    return copy.id, f"/api/admin/workspace-copies/{copy.id}"


@pytest.mark.parametrize("method", ["confirm", "drop"])
async def test_a_copy_someone_else_is_dropping_is_no_longer_there(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine, method: str
) -> None:
    """另一位管理员正撤掉这条登记：后点的人得知已经没有了，也不留下没发生过的审计记录。"""
    identity, url = await _left_behind(client, db_session)

    async def click(_session: AsyncSession) -> httpx.Response:
        if method == "drop":
            return await client.delete(url)
        return await client.post(url + "/confirm", json={})

    async with uncommitted(db_engine) as first:
        await first.delete(await first.get_one(WorkspaceCopy, identity))
        await first.flush()
        response, _ = await meanwhile(db_engine, first, click)
    assert response.status_code == 404, response.text
    audited = select(func.count()).where(AuditLog.action.like("workspace_copy.%"))
    assert await db_session.scalar(audited) == 0


async def test_dropping_a_copy_someone_else_is_confirming_records_what_was_dropped(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """另一位管理员正确认它可以清理：等他确认好照样撤得掉，审计记的是确认之后的状态。"""
    identity, url = await _left_behind(client, db_session)
    async with uncommitted(db_engine) as first:
        copy = await first.get_one(WorkspaceCopy, identity)
        stale_copies.confirm(copy, left_at=copy.left_at, now=utcnow())
        await first.flush()
        response, _ = await meanwhile(db_engine, first, lambda _s: client.delete(url))
    assert response.status_code == 200, response.text
    dropped = select(AuditLog.diff).where(AuditLog.action == "workspace_copy.drop")
    assert [diff["stage"] for diff in await db_session.scalars(dropped)] == ["full"]
    assert await db_session.scalar(select(func.count()).select_from(WorkspaceCopy)) == 0


# ---- 业务系统授权 ----


async def _owner_on_the_page(client: httpx.AsyncClient, session: AsyncSession) -> tuple[Bot, int]:
    """所有者打开自己助理的授权页：两个系统都对它开放，还一个都没授权。"""
    bot, owner = await seed_assistant(session)
    session.add_all(BusinessSystem(key=k, name=k, allowed_bot_ids=None) for k in ("crm", "orders"))
    await session.commit()
    version = bot.version
    await login_existing(client, session, owner)
    return bot, version


def _save(client: httpx.AsyncClient, bot: Bot, version: int) -> Any:
    url = f"/api/admin/bots/{bot.id}/system-grants"

    async def act(_session: AsyncSession) -> httpx.Response:
        return await client.put(
            url, json={"system_keys": ["orders"]}, headers={"If-Match": str(version)}
        )

    return act


async def _granted(session: AsyncSession, bot: Bot) -> list[str]:
    await session.refresh(bot)
    return (await current_grants(session, bot.id))[0]


@pytest.mark.usefixtures("assistant_master")
async def test_opening_up_a_gap_waits_for_an_edit_being_saved(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """这位助理的配置正在别处保存，所有者点了一键开通：等它存好照样开通，不叫他刷新重来。"""
    bot, _ = await _with_a_gap(client, db_session, None)
    version = bot.version
    async with uncommitted(db_engine) as first:
        editing = await first.get_one(Bot, bot.id, with_for_update=True)
        editing.name = "改过的名字"
        await first.flush()
        response, _ = await meanwhile(
            db_engine, first, lambda _s: client.post(f"{MINE}/gaps/G001/grant")
        )
    assert response.status_code == 200, response.text
    assert await _granted(db_session, bot) == ["orders"]
    # 两次改动都在，版本各加一次。
    assert (bot.name, bot.version) == ("改过的名字", version + 2)


@pytest.mark.usefixtures("assistant_master")
async def test_grants_wait_for_a_gap_being_opened_up(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """正按缺口给它开通另一个系统：两边按同一个先后排队，不互相卡死，先开通的那个还在。"""
    bot, version = await _owner_on_the_page(client, db_session)

    async def open_up(session: AsyncSession) -> None:
        mine = await session.get_one(Bot, bot.id)
        await lock_bot(session, mine)
        session.add(BotSystemGrant(bot_id=bot.id, system_key="crm", allow_write=False))
        mine.version += 1

    async with uncommitted(db_engine) as first:
        await gaps.lock(first, bot.id)
        response, _ = await meanwhile(db_engine, first, _save(client, bot, version), finish=open_up)
    assert response.status_code == 409, response.text
    assert await _granted(db_session, bot) == ["crm"]


@pytest.mark.usefixtures("assistant_master")
@pytest.mark.parametrize("change", ["disabled", "not_for_this_bot"])
async def test_a_system_being_closed_is_not_granted(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine, change: str
) -> None:
    """管理员正停用这个系统、或正把它从名单里去掉：不能赶在中间授权出去。"""
    bot, version = await _owner_on_the_page(client, db_session)
    async with uncommitted(db_engine) as first:
        system = await first.get_one(BusinessSystem, "orders", with_for_update=True)
        if change == "disabled":
            system.enabled = False
        else:
            system.allowed_bot_ids = []
        await first.flush()
        response, _ = await meanwhile(db_engine, first, _save(client, bot, version))
    assert response.status_code == 403, response.text
    assert await _granted(db_session, bot) == []


@pytest.mark.usefixtures("assistant_master")
async def test_a_system_being_renamed_can_still_be_granted(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """管理员只是在改这个系统的名字：等他存好照样授权得出去，不说成没有对它开放。"""
    bot, version = await _owner_on_the_page(client, db_session)
    async with uncommitted(db_engine) as first:
        system = await first.get_one(BusinessSystem, "orders", with_for_update=True)
        system.name = "订单系统"
        await first.flush()
        response, _ = await meanwhile(db_engine, first, _save(client, bot, version))
    assert response.status_code == 200, response.text
    assert await _granted(db_session, bot) == ["orders"]
