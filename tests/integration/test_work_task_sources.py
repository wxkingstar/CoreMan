"""群里的事依据的消息被撤回、改过：暂停 + 复盘、按改后的交回员工（见 work_tasks.sources）。"""

from __future__ import annotations

import asyncio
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
    WorkTaskEvent,
    WorkTaskMessage,
)
from coreman.core.db.session import make_session_factory
from coreman.core.work_tasks import sources
from coreman.runtime.worker import work_task_control_cards
from coreman.runtime.worker.chat.opening import OpenStage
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
    async def fake(bot, cipher, message_id, clients=None):  # type: ignore[no-untyped-def]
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


async def _more(db_session, row, origin, now, count):  # type: ignore[no-untyped-def]
    """同一件事再补 `count` 条群消息。"""
    for n in range(count):
        event = InboundEvent(
            bot_id=origin.bot_id,
            platform="feishu",
            platform_msg_id=f"om_{n}",
            kind="message",
            chat_type="group",
            chat_id=CHAT,
            sender_platform_user_id="u1",
            sender_open_id="ou_u1",
            payload={"parts": [{"type": "text", "text": f"补充 {n}"}]},
            reply_context={"chat_id": CHAT, "message_id": f"om_{n}"},
            received_at=now - timedelta(minutes=3),
        )
        db_session.add(event)
        await db_session.flush()
        await sources.remember(db_session, row, event)
    await db_session.commit()


async def test_messages_are_read_together_with_one_client_per_bot(db_session, monkeypatch):
    """一条一条读太慢：最多 8 条一起读；同一个机器人只建一个客户端，不必每条重取令牌。"""
    now = datetime.now(UTC)
    row, origin, _ = await _setup(db_session, now)
    await _more(db_session, row, origin, now, 19)
    made, closed, reading, most = [], [], 0, 0

    class Client:
        def __init__(self, app_id: str, secret: str) -> None:
            made.append(app_id)

        async def call(self, method: str, path: str, **kwargs):  # type: ignore[no-untyped-def]
            nonlocal reading, most
            reading += 1
            most = max(most, reading)
            await asyncio.sleep(0.01)
            reading -= 1
            return {}

        async def aclose(self) -> None:
            closed.append(True)

    monkeypatch.setattr(
        sources, "credentials", lambda bot, cipher: {"app_id": str(bot.id), "app_secret": "s"}
    )
    monkeypatch.setattr(sources, "FeishuClient", Client)
    assert await sources.tick(db_session, now, CIPHER, "") == 0
    await db_session.commit()
    assert made == [str(origin.bot_id)] and closed == [True]
    assert most == 8
    marks = await db_session.scalars(
        select(WorkTaskMessage).execution_options(populate_existing=True)
    )
    assert {mark.checked_at for mark in marks} == {now}


async def test_no_transaction_is_held_while_reading(db_session, monkeypatch):
    now = datetime.now(UTC)
    await _setup(db_session, now)

    async def fake(bot, cipher, message_id, clients=None):  # type: ignore[no-untyped-def]
        assert not db_session.in_transaction()
        return None

    monkeypatch.setattr(sources, "probe", fake)
    await sources.tick(db_session, now, CIPHER, "")


async def test_one_bad_message_does_not_stop_the_others(db_session, monkeypatch):
    """一条读着出错、一条写回时出错：别的照常处理，已经处理的不回滚。"""
    now = datetime.now(UTC)
    row, origin, worker = await _setup(db_session, now)
    await _more(db_session, row, origin, now, 2)

    async def fake(bot, cipher, message_id, clients=None):  # type: ignore[no-untyped-def]
        if message_id == "om_0":
            raise RuntimeError("bug")
        return sources.Probe(False, True, f"改过的 {message_id}")

    monkeypatch.setattr(sources, "probe", fake)
    real = sources.edited

    async def edited(session, root, mark, new, base_url):  # type: ignore[no-untyped-def]
        await real(session, root, mark, new, base_url)
        if mark.message_id == "om_1":
            raise RuntimeError("bug")

    monkeypatch.setattr(sources, "edited", edited)
    assert await sources.tick(db_session, now, CIPHER, "") == 1
    await db_session.refresh(worker)
    (turn,) = await _queued(db_session, worker)
    assert "改过的 om_ask" in turn.payload["work_note"]
    marks = {
        mark.message_id: mark.content
        for mark in await db_session.scalars(
            select(WorkTaskMessage).execution_options(populate_existing=True)
        )
    }
    assert marks == {"om_ask": "改过的 om_ask", "om_0": "补充 0", "om_1": "补充 1"}


@pytest.mark.parametrize("meanwhile", ["done", "recalled"])
async def test_what_changed_while_reading_is_respected(
    db_session, db_engine, monkeypatch, meanwhile
):
    """读消息这几秒里，事情结束了，或这条撤回已经由开工前的核对处理过了：不再处理一遍。"""
    now = datetime.now(UTC)
    row, _, worker = await _setup(db_session, now)

    async def fake(bot, cipher, message_id, clients=None):  # type: ignore[no-untyped-def]
        async with make_session_factory(db_engine)() as other:
            if meanwhile == "done":
                (await other.get(WorkTask, row.id)).status = "done"
            else:
                (await other.scalar(select(WorkTaskMessage))).state = "settled"
            await other.commit()
        return sources.Probe(True, False, "")

    monkeypatch.setattr(sources, "probe", fake)
    assert await sources.tick(db_session, now, CIPHER, "") == 0
    await db_session.commit()
    await db_session.refresh(row)
    mark = await db_session.scalar(
        select(WorkTaskMessage).execution_options(populate_existing=True)
    )
    if meanwhile == "done":
        assert (row.status, mark.state) == ("done", "alive")
    else:
        assert (row.status, mark.state) == ("in_progress", "settled")


async def test_the_check_before_a_turn_waits_for_the_task_first(db_session, db_engine, monkeypatch):
    """开工前的核对和读群消息的循环碰上同一条撤回：都是先锁任务再动依据的消息，不会互相等死；
    循环先处理完的，核对不再处理一遍，这一轮照样不做。"""
    now = datetime.now(UTC)
    row, origin, _ = await _setup(db_session, now)
    row.code = "T-1"
    await db_session.commit()
    read = asyncio.Event()

    async def fake(bot, cipher, message_id, clients=None):  # type: ignore[no-untyped-def]
        read.set()
        return sources.Probe(True, False, "")

    monkeypatch.setattr(sources, "probe", fake)
    factory = make_session_factory(db_engine)
    ctx = SimpleNamespace(
        task=SimpleNamespace(payload={}, inbound_event_id=origin.id),
        session_factory=factory,
        cipher=CIPHER,
        public_base_url="",
        log=SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: failed.append(k)),
        turn_notes=[],
    )
    failed: list[dict] = []
    intake = SimpleNamespace(
        session_key="work:T-1", bot=SimpleNamespace(platform="feishu"), chat_type="group"
    )
    async with factory() as loop:
        root = await loop.get(WorkTask, row.id, with_for_update=True)
        turn = asyncio.create_task(OpenStage._recheck_trigger(None, ctx, intake))  # type: ignore[arg-type]
        await read.wait()
        await asyncio.sleep(0.3)
        mark = await loop.scalar(select(WorkTaskMessage).with_for_update(skip_locked=True))
        assert mark is not None, "还没锁住任务就动了依据的消息"
        await sources.recalled(loop, root, mark, now, "")
        await loop.commit()
    assert await asyncio.wait_for(turn, 10) is False and failed == []
    said = await db_session.scalars(
        select(WorkTaskEvent.human_text).where(WorkTaskEvent.human_text.contains("撤回了一条消息"))
    )
    assert len(list(said)) == 1


async def test_an_edit_that_only_removes_a_mention_does_not_go_back(db_session, monkeypatch):
    """记下的那版里有 @ 到的人的名字，编辑只去掉了这个 @：内容没变。"""
    now = datetime.now(UTC)
    _, origin, worker = await _setup(db_session, now)
    origin.payload = {
        "parts": [{"type": "text", "text": "@张三 查一下上周退货率"}],
        "raw": {"event": {"message": {"mentions": [{"key": "@_user_2", "name": "张三"}]}}},
    }
    mark = await db_session.scalar(select(WorkTaskMessage))
    mark.content = "@张三 查一下上周退货率"
    await db_session.commit()
    _probe(monkeypatch, sources.Probe(False, True, "查一下上周退货率"))
    assert await sources.tick(db_session, now, CIPHER, "") == 0
    await db_session.commit()
    assert await _queued(db_session, worker) == []
