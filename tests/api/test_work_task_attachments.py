"""任务附件：群里发给这件事的文件收成附件、任务页上传、AI 员工取限时链接、保留期跟着任务走。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.db.models import (
    InboundEvent,
    StoredObject,
    Task,
    UserIdentity,
    WorkTask,
    WorkTaskAttachment,
    WorkTaskEvent,
)
from coreman.core.work_tasks import agent_tools, attachments
from tests.api.conftest import login_as
from tests.api.my_assistant_helpers import as_cli
from tests.integration.worker_helpers import seed_bot

CHAT = "oc_files"


@pytest.fixture(autouse=True)
def local_store(app: FastAPI, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(app.state.settings, "object_storage_root", str(tmp_path))


async def _task(db_session: AsyncSession, **fields) -> WorkTask:  # type: ignore[no-untyped-def]
    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    row = WorkTask(
        title="分析收费表",
        status="in_progress",
        platform="feishu",
        chat_id=CHAT,
        assignee_bot_id=bot.id,
        dispatcher_bot_id=bot.id,
        **fields,
    )
    db_session.add(row)
    await db_session.flush()
    row.root_id = row.id
    await db_session.commit()
    return row


def _event(bot_id, mid: str, sender: str, at: datetime, parts: list[dict]) -> InboundEvent:  # type: ignore[no-untyped-def]
    return InboundEvent(
        bot_id=bot_id,
        platform="feishu",
        platform_msg_id=mid,
        kind="message",
        chat_type="group",
        chat_id=CHAT,
        sender_platform_user_id=sender,
        sender_open_id=f"ou_{sender}",
        payload={"parts": parts},
        reply_context={"chat_id": CHAT, "message_id": mid},
        received_at=at,
    )


def _file(mid: str, key: str, name: str) -> dict:  # type: ignore[type-arg]
    return {
        "type": "file",
        "ref": {"message_id": mid, "file_key": key, "type": "file"},
        "filename": name,
    }


async def test_group_files_of_the_same_person_become_attachments_once(
    app: FastAPI, db_engine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = await _task(db_session)
    now = datetime.now(UTC)
    bot_id = row.assignee_bot_id
    earlier = _event(
        bot_id,
        "om_pdf",
        "u1",
        now - timedelta(minutes=2),
        [_file("om_pdf", "fk_pdf", "价目表.pdf")],
    )
    other = _event(
        bot_id,
        "om_other",
        "u2",
        now - timedelta(minutes=1),
        [_file("om_other", "fk_o", "别人.pdf")],
    )
    old = _event(
        bot_id, "om_old", "u1", now - timedelta(hours=2), [_file("om_old", "fk_old", "旧.pdf")]
    )
    trigger = _event(
        bot_id,
        "om_xlsx",
        "u1",
        now,
        [{"type": "text", "text": "分析这几份文件"}, _file("om_xlsx", "fk_x", "收费表.xlsx")],
    )
    db_session.add_all([earlier, other, old, trigger])
    await db_session.commit()

    fetched: list[str] = []

    async def fake_download(bot, cipher, item):  # type: ignore[no-untyped-def]
        fetched.append(item.message_id)
        return f"bytes of {item.file_key}".encode(), "application/pdf", item.filename

    monkeypatch.setattr(attachments, "_download", fake_download)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    args = dict(code=row.code, event_id=trigger.id)
    saved = await attachments.collect(factory, lambda: app.state.settings, app.state.cipher, **args)
    assert saved == 2 and sorted(fetched) == ["om_pdf", "om_xlsx"]
    names = [a.filename for a in await attachments.listed(db_session, row.id)]
    assert sorted(names) == ["价目表.pdf", "收费表.xlsx"]

    # 再来一轮：收过的不再下载。
    fetched.clear()
    assert (
        await attachments.collect(factory, lambda: app.state.settings, app.state.cipher, **args)
        == 0
    )
    assert fetched == []

    # 本轮提示里列出附件，并说用 read_attachment 取。
    note = await attachments.note(db_session, row)
    assert note is not None and "价目表.pdf" in note and "read_attachment" in note


async def test_agent_reads_an_attachment_through_a_short_link(
    app: FastAPI, client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    row = await _task(db_session)
    added = await attachments.add(
        db_session,
        app.state.settings,
        row,
        b"%PDF-1.7 fees",
        filename="价目表.pdf",
        content_type="application/pdf",
        source="feishu",
    )
    await db_session.commit()
    from coreman.core.db.models import Bot

    me = await db_session.get(Bot, row.assignee_bot_id)
    listed = await agent_tools.invoke(
        db_session, row, me, "list_attachments", {}, chat_task_id=1, base_url="http://testserver"
    )
    assert [a["filename"] for a in listed["attachments"]] == ["价目表.pdf"]
    got = await agent_tools.invoke(
        db_session,
        row,
        me,
        "read_attachment",
        {"id": added.id},
        chat_task_id=1,
        base_url="http://testserver",
        cipher=app.state.cipher,
    )
    url = got["download_url"]
    assert url.startswith("http://testserver" + attachments.DOWNLOAD_PATH)
    response = await client.get(url.removeprefix("http://testserver"))
    assert response.status_code == 200 and response.content == b"%PDF-1.7 fees"

    # 伪造、过期的链接一律 404。
    assert (await client.get(attachments.DOWNLOAD_PATH + "?token=forged")).status_code == 404
    stale = attachments.link(
        app.state.cipher, "", added.id, datetime.now(UTC) - attachments.LINK_TTL * 2
    )
    assert (await client.get(stale)).status_code == 404
    wrong = await agent_tools.invoke(
        db_session,
        row,
        me,
        "read_attachment",
        {"id": added.id + 99},
        chat_task_id=1,
        base_url="http://testserver",
        cipher=app.state.cipher,
    )
    assert wrong["error"] == "invalid_arguments"


async def test_task_page_uploads_lists_and_downloads(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    row = await _task(db_session)
    await login_as(client, db_session, role="member", display_name="王五")
    path = f"/api/admin/work-tasks/{row.code}/attachments"
    files = {"file": ("报价.pdf", b"%PDF quote", "application/pdf")}
    first = await client.post(path, files=files)
    assert first.status_code == 200, first.text
    again = await client.post(path, files=files)  # 内容相同的只存一份
    assert again.json()["data"]["id"] == first.json()["data"]["id"]
    listed = (await client.get(path)).json()["data"]
    assert [(a["filename"], a["from"]) for a in listed] == [("报价.pdf", "王五")]
    body = await client.get(f"{path}/{listed[0]['id']}/download")
    assert body.status_code == 200 and body.content == b"%PDF quote"
    texts = list(
        await db_session.scalars(
            select(WorkTaskEvent.human_text).where(WorkTaskEvent.work_task_id == row.id)
        )
    )
    assert "加了附件：报价.pdf" in texts


async def test_an_uploaded_file_is_told_to_the_agent_once(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    alice = await login_as(client, db_session, display_name="alice")
    db_session.add(UserIdentity(user_id=alice.id, platform="feishu", platform_user_id="ou_alice"))
    row = await _task(db_session, principal_user_id=alice.id, claimed_at=datetime.now(UTC))
    path = f"/api/admin/work-tasks/{row.code}/attachments"
    files = {"file": ("报价.pdf", b"%PDF quote", "application/pdf")}
    for _ in range(2):  # 同样的内容再传一次：没有新东西，不再说一遍
        sent = await client.post(path, files=files)
        assert sent.status_code == 200, sent.text
    turn = (await db_session.scalars(select(Task))).one()
    assert turn.session_key == f"work:{row.code}" and turn.payload["work_trigger"] == "edited"
    assert turn.payload["work_note"].count("报价.pdf") == 1


async def test_a_file_the_agent_uploads_itself_wakes_nobody(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    alice = await login_as(client, db_session, display_name="alice")
    db_session.add(UserIdentity(user_id=alice.id, platform="feishu", platform_user_id="ou_alice"))
    row = await _task(db_session, principal_user_id=alice.id, claimed_at=datetime.now(UTC))
    db_session.add(
        Task(
            bot_id=row.assignee_bot_id,
            kind="chat",
            user_id=alice.id,
            session_key=f"work:{row.code}",
            status="running",
            payload={"work_task_id": row.id},
        )
    )
    await db_session.commit()
    await as_cli(client, db_session, alice)
    files = {"file": ("结果.pdf", b"%PDF result", "application/pdf")}
    sent = await client.post(f"/api/admin/work-tasks/{row.code}/attachments", files=files)
    assert sent.status_code == 200, sent.text
    assert [turn.status for turn in await db_session.scalars(select(Task))] == ["running"]


async def test_attachments_are_kept_90_days_after_the_task_closes(
    app: FastAPI, db_session: AsyncSession
) -> None:
    row = await _task(db_session)
    added = await attachments.add(
        db_session,
        app.state.settings,
        row,
        b"x",
        filename="a.txt",
        content_type="text/plain",
        source="web",
    )
    await db_session.commit()
    stored = await db_session.get(StoredObject, added.object_id)
    assert stored is not None and stored.expires_at > datetime.now(UTC) + timedelta(days=3000)

    closed_at = datetime.now(UTC) - timedelta(days=1)
    row.status, row.closed_at = "done", closed_at
    added.created_at = closed_at - timedelta(days=1)
    await db_session.commit()
    await attachments.sweep(db_session, datetime.now(UTC))
    await db_session.commit()
    await db_session.refresh(stored)
    assert abs(stored.expires_at - (closed_at + attachments.CLOSED_KEEP)) < timedelta(seconds=1)

    row.status, row.closed_at = "in_progress", None
    await db_session.commit()
    await attachments.sweep(db_session, datetime.now(UTC))
    await db_session.commit()
    await db_session.refresh(stored)
    assert stored.expires_at > datetime.now(UTC) + timedelta(days=3000)
    assert await db_session.scalar(select(WorkTaskAttachment.id)) == added.id


async def test_uploader_or_task_manager_can_delete_and_others_cannot(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    row = await _task(db_session)
    task_id, path = row.id, f"/api/admin/work-tasks/{row.code}/attachments"
    await login_as(client, db_session, role="member", display_name="王五")
    added = (await client.post(path, files={"file": ("a.txt", b"aaa", "text/plain")})).json()
    attachment_id = added["data"]["id"]
    kept = (await client.post(path, files={"file": ("b.txt", b"bbb", "text/plain")})).json()
    assert [a["can_delete"] for a in (await client.get(path)).json()["data"]] == [True, True]

    found = await db_session.get(WorkTaskAttachment, attachment_id)
    assert found is not None
    stored_id = found.object_id
    gone = await client.delete(f"{path}/{attachment_id}")
    assert gone.status_code == 200, gone.text
    assert [a["filename"] for a in (await client.get(path)).json()["data"]] == ["b.txt"]
    assert (await client.get(f"{path}/{attachment_id}/download")).status_code == 404
    assert (await client.delete(f"{path}/{attachment_id}")).status_code == 404
    db_session.expire_all()
    stored = await db_session.get(StoredObject, stored_id)
    assert stored is not None and stored.expires_at <= datetime.now(UTC)
    texts = list(
        await db_session.scalars(
            select(WorkTaskEvent.human_text).where(WorkTaskEvent.work_task_id == task_id)
        )
    )
    assert "删了附件：a.txt" in texts

    # 删掉后同样的内容可以再传。
    again = await client.post(path, files={"file": ("a.txt", b"aaa", "text/plain")})
    assert again.status_code == 200 and again.json()["data"]["id"] != attachment_id

    # 不是上传的人、也管不了这件事：看得到但删不了。
    await login_as(client, db_session, role="member", display_name="赵六")
    assert [a["can_delete"] for a in (await client.get(path)).json()["data"]] == [False, False]
    denied = await client.delete(f"{path}/{kept['data']['id']}")
    assert denied.status_code == 403


async def test_deleted_group_file_is_not_collected_again(
    app: FastAPI, db_engine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.db.models import User

    row = await _task(db_session)
    now = datetime.now(UTC)
    trigger = _event(row.assignee_bot_id, "om_x", "u1", now, [_file("om_x", "fk_x", "错发.pdf")])
    db_session.add(trigger)
    await db_session.commit()

    async def fake_download(bot, cipher, item):  # type: ignore[no-untyped-def]
        return b"oops", "application/pdf", item.filename

    monkeypatch.setattr(attachments, "_download", fake_download)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    args = dict(code=row.code, event_id=trigger.id)

    async def collect() -> int:
        return await attachments.collect(
            factory, lambda: app.state.settings, app.state.cipher, **args
        )

    assert await collect() == 1

    admin = User(login_name="boss", display_name="老板", role="platform_admin")
    db_session.add(admin)
    await db_session.flush()
    (found,) = await attachments.listed(db_session, row.id)
    await attachments.remove(db_session, row, found, admin, now)
    await db_session.commit()

    assert await collect() == 0
    assert await attachments.listed(db_session, row.id) == []


@pytest.mark.parametrize("days", [1, 100])
async def test_files_added_after_the_task_closed_are_still_kept_90_days(
    client: httpx.AsyncClient, db_session: AsyncSession, days: int
) -> None:
    """结束后补传的从传的那天算起，定期清理时也不提前。"""
    row = await _task(db_session)
    row.status, row.closed_at = "done", datetime.now(UTC) - timedelta(days=days)
    await db_session.commit()
    await login_as(client, db_session, display_name="alice")
    before = datetime.now(UTC)
    path = f"/api/admin/work-tasks/{row.code}/attachments"
    sent = await client.post(path, files={"file": ("a.txt", b"aaa", "text/plain")})
    assert sent.status_code == 200, sent.text
    added = await db_session.get(WorkTaskAttachment, sent.json()["data"]["id"])
    assert added is not None
    stored = await db_session.get(StoredObject, added.object_id)
    assert stored is not None
    for _ in range(2):
        assert abs(stored.expires_at - before - attachments.CLOSED_KEEP) < timedelta(minutes=1)
        await attachments.sweep(db_session, datetime.now(UTC))
        await db_session.commit()
        await db_session.refresh(stored)
