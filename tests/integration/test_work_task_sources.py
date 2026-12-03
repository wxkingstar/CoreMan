"""群里的事依据的消息被撤回、改过：暂停 + 复盘、按改后的交回员工（见 work_tasks.sources）。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from coreman.core.db.models import (
    InboundEvent,
    OutboxItem,
    Task,
    User,
    UserIdentity,
    WorkTask,
    WorkTaskAttachment,
    WorkTaskMessage,
)
from coreman.core.work_tasks import sources
from coreman.runtime.worker import work_task_control_cards
from tests.integration.test_group_dispatch import another_bot
from tests.integration.test_group_observe import CHAT, observing_bot

CIPHER = object()


async def _setup(db_session, now):  # type: ignore[no-untyped-def]
    dispatcher = await observing_bot(db_session)
    dispatcher.group_role = "dispatcher"
    worker = await another_bot(db_session, dispatcher, "data_bot", "数据助手")
    person = User(login_name="alice", display_name="alice")
    db_session.add(person)
    await db_session.flush()
    db_session.add(UserIdentity(user_id=person.id, platform="feishu", platform_user_id="u1"))
    origin = InboundEvent(
        bot_id=dispatcher.id,
        platform="feishu",
        platform_msg_id="om_ask",
        kind="message",
        chat_type="group",
        chat_id=CHAT,
        sender_platform_user_id="u1",
        sender_open_id="ou_u1",
        payload={"parts": [{"type": "text", "text": "查一下上周退货率"}]},
        reply_context={"chat_id": CHAT, "message_id": "om_ask"},
        received_at=now - timedelta(minutes=3),
    )
    db_session.add(origin)
    await db_session.flush()
    row = WorkTask(
        title="查上周退货率",
        status="in_progress",
        platform="feishu",
        chat_id=CHAT,
        source="dispatch",
        tracked=True,
        assignee_bot_id=worker.id,
        dispatcher_bot_id=dispatcher.id,
        requester_user_id=person.id,
        principal_user_id=person.id,
        origin_event_id=origin.id,
    )
    db_session.add(row)
    await db_session.flush()
    row.root_id = row.id
    await sources.remember(db_session, row, origin)
    await db_session.commit()
    return row, origin, worker


def _probe(monkeypatch, result):  # type: ignore[no-untyped-def]
    async def fake(bot, cipher, message_id):  # type: ignore[no-untyped-def]
        return result

    monkeypatch.setattr(sources, "probe", fake)


async def _queued(db_session, worker):  # type: ignore[no-untyped-def]
    return list(
        await db_session.scalars(
            select(Task).where(Task.bot_id == worker.id, Task.status == "queued")
        )
    )


async def test_an_edited_request_goes_back_to_the_employee(db_session, monkeypatch):
    now = datetime.now(UTC)
    row, _, worker = await _setup(db_session, now)
    _probe(monkeypatch, sources.Probe(False, True, "查一下上上周退货率"))
    assert await sources.tick(db_session, now, CIPHER, "") == 1
    await db_session.commit()
    (turn,) = await _queued(db_session, worker)
    assert "以这版为准" in turn.payload["work_note"] and "上上周" in turn.payload["work_note"]
    mark = await db_session.scalar(select(WorkTaskMessage))
    assert mark.content == "查一下上上周退货率" and mark.state == "alive"

    # 下一轮看到的还是同一版：不再交回。
    assert await sources.tick(db_session, now + timedelta(minutes=2), CIPHER, "") == 0


async def test_recall_pauses_then_a_resend_carries_on_with_the_new_text(db_session, monkeypatch):
    now = datetime.now(UTC)
    row, _, worker = await _setup(db_session, now)
    # 那条消息带来的附件撤回时一并删掉。
    from coreman.core.db.models import StoredObject

    stored = StoredObject(
        id=__import__("uuid").uuid4(),
        backend="local",
        filename="a.pdf",
        content_type="application/pdf",
        size=1,
        sha256="x",
        expires_at=now + timedelta(days=30),
    )
    db_session.add(stored)
    await db_session.flush()
    db_session.add(
        WorkTaskAttachment(
            work_task_id=row.id,
            object_id=stored.id,
            filename="a.pdf",
            content_type="application/pdf",
            size=1,
            sha256="x",
            source="feishu",
            message_id="om_ask",
        )
    )
    await db_session.commit()

    _probe(monkeypatch, sources.Probe(True, False, ""))
    await sources.tick(db_session, now, CIPHER, "")
    await db_session.commit()
    await db_session.refresh(row)
    assert row.status == "waiting" and row.waiting_on["by"] == sources.RECALL_KIND
    assert await db_session.scalar(select(WorkTaskAttachment.id)) is None

    # 还不到 5 分钟：不复盘。
    await sources.tick(db_session, now + timedelta(minutes=2), CIPHER, "")
    assert (await db_session.scalar(select(WorkTaskMessage))).state == "recalled"

    db_session.add(
        InboundEvent(
            bot_id=row.dispatcher_bot_id,
            platform="feishu",
            platform_msg_id="om_new",
            kind="message",
            chat_type="group",
            chat_id=CHAT,
            sender_platform_user_id="u1",
            sender_open_id="ou_u1",
            payload={"parts": [{"type": "text", "text": "查一下上周的退款率"}]},
            reply_context={"chat_id": CHAT, "message_id": "om_new"},
            received_at=now + timedelta(minutes=1),
        )
    )
    await db_session.commit()
    await sources.tick(db_session, now + timedelta(minutes=6), CIPHER, "")
    await db_session.commit()
    states = {m.message_id: m.state for m in await db_session.scalars(select(WorkTaskMessage))}
    assert states == {"om_ask": "resent", "om_new": "alive"}
    (turn,) = await _queued(db_session, worker)
    assert "退款率" in turn.payload["work_note"] and "撤回" in turn.payload["work_note"]


async def test_recall_without_a_resend_asks_and_the_requester_decides(db_session, monkeypatch):
    now = datetime.now(UTC)
    row, _, worker = await _setup(db_session, now)
    _probe(monkeypatch, sources.Probe(True, False, ""))
    await sources.tick(db_session, now, CIPHER, "")
    await sources.tick(db_session, now + timedelta(minutes=6), CIPHER, "")
    await db_session.commit()
    (card,) = list(
        await db_session.scalars(
            select(OutboxItem).where(OutboxItem.dedupe_key.like(f"work-task:{row.id}:recall:%"))
        )
    )
    assert "还要继续吗" in str(card.payload["card"])
    person = await db_session.scalar(select(User).where(User.login_name == "alice"))
    ctx = SimpleNamespace(public_base_url="")
    result = await work_task_control_cards._after_recall(
        db_session, ctx, row, person, sources.CHOICE_KEEP
    )
    await db_session.commit()
    assert result == "work_task_resumed"
    (turn,) = await _queued(db_session, worker)
    assert "确认这件事继续做" in turn.payload["work_note"]


async def test_dropping_after_a_recall_cancels_the_task(db_session, monkeypatch):
    now = datetime.now(UTC)
    row, _, _ = await _setup(db_session, now)
    _probe(monkeypatch, sources.Probe(True, False, ""))
    await sources.tick(db_session, now, CIPHER, "")
    await sources.tick(db_session, now + timedelta(minutes=6), CIPHER, "")
    person = await db_session.scalar(select(User).where(User.login_name == "alice"))
    result = await work_task_control_cards._after_recall(
        db_session, SimpleNamespace(public_base_url=""), row, person, sources.CHOICE_DROP
    )
    await db_session.commit()
    assert result == "work_task_dropped_after_recall"
    await db_session.refresh(row)
    assert row.status == "cancelled"


@pytest.mark.parametrize("seen", [None, sources.Probe(False, False, "查一下上周退货率")])
async def test_unreadable_or_unchanged_messages_leave_the_task_alone(db_session, monkeypatch, seen):
    now = datetime.now(UTC)
    row, _, worker = await _setup(db_session, now)
    _probe(monkeypatch, seen)
    assert await sources.tick(db_session, now, CIPHER, "") == 0
    await db_session.commit()
    await db_session.refresh(row)
    assert row.status == "in_progress" and await _queued(db_session, worker) == []


@pytest.mark.parametrize(
    "seen",
    [
        # 发完再编辑补 @：飞书「获取消息」读到 @ 换成了名字。
        sources.Probe(False, True, "@数据助手 查一下上周退货率", ("数据助手",)),
        # 名字没换出来的 @_user_N、多了空白，也只是没动内容。
        sources.Probe(False, True, "@_user_1  查一下 上周退货率"),
    ],
)
async def test_an_edit_that_only_adds_a_mention_does_not_go_back(db_session, monkeypatch, seen):
    now = datetime.now(UTC)
    row, _, worker = await _setup(db_session, now)
    _probe(monkeypatch, seen)
    assert await sources.tick(db_session, now, CIPHER, "") == 0
    await db_session.commit()
    assert await _queued(db_session, worker) == []
    mark = await db_session.scalar(select(WorkTaskMessage))
    assert mark.content == "查一下上周退货率" and mark.state == "alive"


async def test_an_edit_that_adds_a_mention_and_changes_the_text_goes_back(db_session, monkeypatch):
    now = datetime.now(UTC)
    row, _, worker = await _setup(db_session, now)
    _probe(monkeypatch, sources.Probe(False, True, "@数据助手 查一下上上周退货率", ("数据助手",)))
    assert await sources.tick(db_session, now, CIPHER, "") == 1
    await db_session.commit()
    (turn,) = await _queued(db_session, worker)
    assert "上上周" in turn.payload["work_note"]


def _feishu_returns(monkeypatch, item):  # type: ignore[no-untyped-def]
    class Client:
        def __init__(self, *args):  # type: ignore[no-untyped-def]
            pass

        async def call(self, method, path):  # type: ignore[no-untyped-def]
            return {"data": {"items": [{"message_id": "om_ask", **item}]}}

        async def aclose(self):  # type: ignore[no-untyped-def]
            pass

    monkeypatch.setattr(
        sources, "credentials", lambda bot, cipher: {"app_id": "a", "app_secret": "s"}
    )
    monkeypatch.setattr(sources, "FeishuClient", Client)


async def test_probe_names_the_mentions(monkeypatch):
    """读回的消息把 @_user_N 换成名字，并带回名字，比较时一并去掉。"""
    import json

    _feishu_returns(
        monkeypatch,
        {
            "msg_type": "text",
            "updated": True,
            "create_time": "1796275015304",
            "update_time": "1796275075304",
            "body": {"content": json.dumps({"text": "@_user_1 查一下上周退货率"})},
            "mentions": [{"key": "@_user_1", "name": "Mika", "id": "ou_x"}],
        },
    )
    seen = await sources.probe(SimpleNamespace(), CIPHER, "om_ask")
    assert seen == sources.Probe(False, True, "@Mika 查一下上周退货率", ("Mika",))
    assert not sources.substantively_changed(" 查一下上周退货率 [图片]", seen)
    assert sources.substantively_changed(
        "查一下上周退货率", sources.Probe(False, True, "@Mika 查一下上上周", ("Mika",))
    )


@pytest.mark.parametrize(
    ("times", "edited"),
    [
        # 线上实例：带图的富文本，发出 118 毫秒后飞书就标了已更新，人没有编辑。
        ({"create_time": "1796275015304", "update_time": "1796275015422"}, False),
        ({"create_time": "1796275015304", "update_time": "1796275075304"}, True),
        # 时间读不出来：信飞书的标记。
        ({}, True),
    ],
)
async def test_an_update_right_after_sending_is_not_an_edit(monkeypatch, times, edited):
    import json

    content = {"content": [[{"tag": "text", "text": "查一下上周退货率"}]]}
    _feishu_returns(
        monkeypatch,
        {"msg_type": "post", "updated": True, "body": {"content": json.dumps(content)}, **times},
    )
    seen = await sources.probe(SimpleNamespace(), CIPHER, "om_ask")
    assert seen is not None and seen.updated is edited
