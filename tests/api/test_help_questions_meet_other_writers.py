"""向同事求助时撞上别处同时在写：附件、答复、正在发出的提问都不丢，该告诉的人一个不漏。"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Coroutine
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import Delete, delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import Escalation, PlatformApp, Task, User
from coreman.core.db.session import make_session_factory
from coreman.core.escalations.media_recovery import recover
from coreman.core.escalations.service import add_reply
from coreman.core.platforms.wecom import WeComClient
from coreman.runtime.scheduler.notifications import deliver_one
from coreman.runtime.worker.escalation_media import EscalationMediaHandler
from tests.api.test_answers_and_secrets_settle_once import (
    media_of,
    replied_with_files,
    serve_files,
)
from tests.api.test_escalation_closing_and_timeouts import BASE, Desk, desk
from tests.api.test_escalations import callback_body
from tests.integration.lockstep import TIMEOUT, at_once, waiting_on_locks
from tests.integration.overlap import alongside, uncommitted
from tests.integration.worker_helpers import build_ctx

# 沿用那个文件的夹具。
__all__ = ["desk"]


async def behind(db_engine: AsyncEngine, change: Delete, call: Coroutine[Any, Any, Any]) -> Any:
    """`change` 已写下、还没提交时开始 `call`，等它停在锁上再提交；返回 `call` 的结果。"""
    async with asyncio.timeout(TIMEOUT), make_session_factory(db_engine)() as gate:
        await gate.execute(change)
        running = asyncio.create_task(call)
        try:
            await waiting_on_locks(db_engine, [running])
            await gate.commit()
            return await running
        finally:
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)


# ---- 附件答复 ---------------------------------------------------------------


async def test_a_reply_sent_while_an_attachment_finishes_keeps_the_attachment(
    client: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """附件正要记成已收到，同事又补了一句：两条都在，附件不会退回「处理中」。"""
    serve_files(monkeypatch)
    [job] = await replied_with_files(client, db_session, monkeypatch, tmp_path, "one")
    app = (await db_session.scalars(select(PlatformApp))).one()
    query, raw = callback_body(app, msg_id="two", content="补充一句")
    _, answered = await at_once(
        db_engine,
        select(Task.id).where(Task.id == job.id),
        EscalationMediaHandler().run(build_ctx(db_engine, job)),
        client.post(f"/api/callbacks/wecom/{app.id}", params=query, content=raw),
    )
    assert answered.status_code == 200, answered.text
    row = await db_session.scalar(select(Escalation).execution_options(populate_existing=True))
    assert row is not None
    assert [(r["message_id"], r.get("media", {}).get("status")) for r in row.replies] == [
        ("one", "ready"),
        ("two", None),
    ]
    assert row.replies[1]["content"] == "补充一句"


async def test_marking_a_lost_attachment_leaves_a_reply_being_recorded_alone(
    client: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """附件下载断了、同事正好又回了一句：看护跳过这条，下一轮再补记，那句话还在。"""
    serve_files(monkeypatch)
    received, lost = await replied_with_files(
        client, db_session, monkeypatch, tmp_path, "zero", "one"
    )
    await EscalationMediaHandler().run(build_ctx(db_engine, received))
    received.status, lost.status = "succeeded", "failed"
    await db_session.commit()
    app = (await db_session.scalars(select(PlatformApp))).one()
    colleague = (await db_session.scalars(select(User).where(User.login_name == "recipient"))).one()
    now = datetime.now(UTC)

    async def watch(session: AsyncSession) -> int:
        return await recover(session, now)

    async with uncommitted(db_engine) as first:
        recorded = await add_reply(
            first,
            user=colleague,
            app=app,
            content="补充一句",
            msg_id="two",
            created_at=now,
            now=now,
            media={"type": "file", "status": "ready"},
        )
        assert recorded is not None
        # 跳过别人占着的行，不停下来等：后面还有别的求助要看护。
        assert await alongside(db_engine, first, watch) == (0, False)
    assert await media_of(db_session) == {"zero": "ready", "one": "pending", "two": "ready"}

    assert await watch(db_session) == 1
    await db_session.commit()
    # 只有断了的那份记成失败，先前收好的不受牵连。
    assert await media_of(db_session) == {"zero": "ready", "one": "failed", "two": "ready"}


# ---- 提问正在发出 -----------------------------------------------------------


class Sending:
    """企业微信那一头；设了 `slow` 时，发给他的第一条停在路上，直到放行。"""

    def __init__(self) -> None:
        self.slow = ""
        self.entered, self.release = asyncio.Event(), asyncio.Event()
        self.received: list[tuple[str, str]] = []

    async def send(self, user_id: str, content: str) -> None:
        if user_id == self.slow and not self.entered.is_set():
            self.entered.set()
            await self.release.wait()
        self.received.append((user_id, content))


@pytest.fixture
async def sending(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Sending]:
    phone = Sending()

    async def send_message(_: WeComClient, *, user_id: str, content: str, **__: Any) -> None:
        await phone.send(user_id, content)

    monkeypatch.setattr(WeComClient, "send_message", send_message)
    yield phone
    phone.release.set()


async def drain(desk: Desk) -> None:
    """把排着的通知都发出去。"""
    while await deliver_one(desk.factory, desk.cipher):
        pass


async def while_being_sent(
    db_engine: AsyncEngine, desk: Desk, sending: Sending, call: Coroutine[Any, Any, Any]
) -> None:
    """给 recipient 的提问还在路上（其余的已送到）时做 `call`，再放行，把后面排着的都发完。"""
    sending.slow = "recipient"
    running = [asyncio.create_task(drain(desk))]
    try:
        async with asyncio.timeout(TIMEOUT):
            await sending.entered.wait()
            await drain(desk)
            running.append(asyncio.create_task(call))
            await waiting_on_locks(db_engine, running[1:])
            sending.release.set()
            await asyncio.gather(*running)
            await drain(desk)
    finally:
        sending.release.set()
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)


async def test_a_colleague_hears_about_a_question_called_off_while_it_was_being_sent(
    desk: Desk, db_engine: AsyncEngine, sending: Sending
) -> None:
    asked = await desk.ask("周报数据对吗")
    await while_being_sent(
        db_engine, desk, sending, desk.client.post(f"{BASE}/{asked['escalation_id']}/cancel")
    )
    assert (await desk.row(asked)).status == "cancelled"
    question, note = [content for _, content in sending.received]
    assert "周报数据对吗" in question and "周报数据对吗" not in note


async def test_a_colleague_hears_that_another_answered_while_the_question_was_being_sent(
    desk: Desk, db_engine: AsyncEngine, sending: Sending
) -> None:
    await desk.ask("谁知道退货怎么走", "recipient", "other")
    await while_being_sent(db_engine, desk, sending, desk.reply("走退货单", sender="other"))
    rows = await desk.session.scalars(select(Escalation))
    assert Counter(row.status for row in rows) == {"replied": 1, "cancelled": 1}
    # 先答的那位不用再收通知；还在收提问的那位随后被告知不用回了。
    assert Counter(person for person, _ in sending.received) == {"recipient": 2, "other": 1}


# ---- 同一时刻收场 -----------------------------------------------------------


@pytest.mark.parametrize("first", ["answered", "called_off"])
async def test_what_happens_first_settles_a_question_put_to_two_colleagues(
    desk: Desk, db_engine: AsyncEngine, sending: Sending, first: str
) -> None:
    """一位答复（或员工取消）的同时另一位也答了：先到的算数，后到的不记，谁都不报错。"""
    group = (await desk.ask("谁知道退货怎么走", "recipient", "other"))["group_id"]
    await drain(desk)
    ahead, second = list(await desk.session.scalars(select(Escalation).order_by(Escalation.id)))
    await desk.session.commit()
    ending = (
        desk.reply("我先说", sender=ahead.to_platform_user_id)
        if first == "answered"
        else desk.client.post(f"{BASE}/{group}/cancel")
    )
    await at_once(
        db_engine,
        select(Escalation.id).where(Escalation.id == ahead.id),
        ending,
        desk.reply("我也说", sender=second.to_platform_user_id),
    )
    for row in (ahead, second):
        await desk.session.refresh(row)
    assert [[reply["content"] for reply in row.replies] for row in (ahead, second)] == [
        ["我先说"] if first == "answered" else [],
        [],
    ]
    assert (ahead.status, second.status) == (
        "replied" if first == "answered" else "cancelled",
        "cancelled",
    )


# ---- 求助正被清掉 -----------------------------------------------------------


async def test_the_next_question_is_asked_even_if_one_ahead_is_being_removed(
    desk: Desk, db_engine: AsyncEngine, sending: Sending
) -> None:
    """排在前面的那条正随它的员工一起清掉：同事的答复照样记下，问的是再下一条。"""
    others = [await desk.ask(q, "other") for q in ("别人的甲", "别人的乙")]
    first, removed, last = [await desk.ask(q) for q in ("第一件", "第二件", "第三件")]
    await drain(desk)
    await behind(
        db_engine,
        delete(Escalation).where(Escalation.escalation_id == removed["escalation_id"]),
        desk.reply("完成"),
    )
    assert (await desk.row(first)).status == "completed"
    assert (await desk.row(last)).status == "pending"
    # 问另一位同事的还照他自己的顺序排着。
    assert [(await desk.row(asked)).status for asked in others] == ["pending", "queued"]
    await drain(desk)
    # 第一件收到答复后先道谢，再问第三件。
    asked = [text for who, text in sending.received if who == "recipient" and "件" in text]
    assert [("第一件" in text, "第三件" in text) for text in asked] == [
        (True, False),
        (False, True),
    ]


async def test_asking_about_a_question_being_removed_says_it_is_gone(
    desk: Desk, db_engine: AsyncEngine
) -> None:
    asked = await desk.ask("第一件")
    answer = await behind(
        db_engine,
        delete(Escalation).where(Escalation.escalation_id == asked["escalation_id"]),
        desk.client.get(f"{BASE}/{asked['escalation_id']}"),
    )
    # 明确说不存在，员工才不会当成改动冲突一直重查。
    assert answer.status_code == 404, answer.text


# ---- 通知 -------------------------------------------------------------------


async def test_each_part_of_each_question_goes_out_once(desk: Desk, sending: Sending) -> None:
    """长问题分几条发，两个人各收一整份；看护再走几遍也不多发。"""
    await desk.ask("请核对这一段。" * 500, "recipient", "other")
    await drain(desk)
    got = {
        person: [content for who, content in sending.received if who == person]
        for person in ("recipient", "other")
    }
    for parts in got.values():
        assert len(parts) > 1 and "".join(parts).count("核对") == 500
    for _ in range(2):
        await desk.tick()
        await drain(desk)
    assert len(sending.received) == sum(map(len, got.values()))
