"""本人在网页上（不是在飞书卡片上）处理上传确认：平台来问结果时，超时、被改动、答非所问怎么办。

结果只有明确的「允许」才把员工叫起来接着做；其余一律不续接。
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update

from coreman.core.db.models import (
    BusinessSystem,
    ChatSession,
    InteractionState,
    OutboxItem,
    Task,
)
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_personal import browser_receipts
from coreman.core.systems_catalog import confirm
from coreman.core.timeutils import utcnow
from tests.api.test_assistant_proxied_writes import issuance
from tests.api.test_private_file_workspace import ok, private_files, use

ALLOWED = {"job_id": "job", "state": "attached", "decision": "allowed"}


async def rewrite(session: Any, change: str, task_id: int) -> None:
    """等结果的这段时间里别处发生的变化，已经提交。"""
    if change == "task_cancelled":
        await session.execute(update(Task).where(Task.id == task_id).values(status="cancelled"))
    elif change == "system_disabled":
        await session.execute(update(BusinessSystem).values(enabled=False))
    elif change == "conversation_reset":
        await session.execute(update(ChatSession).values(relay_session_id=uuid.uuid4()))
    elif change in ("answered_on_the_card", "voided"):
        card = (await session.scalars(select(InteractionState))).one()
        card.status = "cancelled"
        if change == "answered_on_the_card":
            card.state = {k: v for k, v in card.state.items() if k != "enc"}
    await session.commit()


class Upload:
    """员工要传一个文件：确认卡已送到私聊，那一轮已经结束，`answer` 是服务对「结果如何」的回答。"""

    def __init__(self, db_engine: Any, app: Any, session: Any) -> None:
        self.factory = make_session_factory(db_engine)
        self.app, self.session = app, session
        self.answer: dict[str, Any] = ALLOWED
        self.meanwhile = ""
        self.asked = 0
        self.task: Any = None

    async def start(self, client: Any, monkeypatch: Any) -> None:
        def serve(name: str, params: dict[str, Any]) -> httpx.Response:
            if name == "browser_upload":
                return ok(
                    {
                        "state": "awaiting_confirmation",
                        "kind": "upload",
                        "request_id": "req1",
                        "expires_at_utc": (utcnow() + timedelta(minutes=5)).isoformat(),
                        "job_id": "job",
                        "device": "Mac",
                        "file_name": "test.csv",
                        "size": 9,
                        "purpose": "预览",
                        "origin": "https://merchant.example",
                    }
                )
            assert (name, params) == ("file_status", {"job_id": "job"})
            self.asked += 1
            return ok(self.answer)

        _, _, self.task, auth = await private_files(
            client, self.app, self.session, monkeypatch, serve
        )
        assert (await use(client, auth, "browser_upload"))["state"] == "awaiting_confirmation"
        sent = (await self.session.scalars(select(OutboxItem))).one()
        sent.status, sent.payload = "sent", {**sent.payload, "_feishu_message_id": "mid"}
        self.task.status = "succeeded"
        await self.session.commit()
        asking = browser_receipts.files.invoke

        async def invoke(*args: Any) -> dict[str, Any]:
            reply = await asking(*args)
            if self.meanwhile:
                # 服务已经答了、平台还没落库：别的进程抢先提交。
                async with self.factory() as other:
                    await rewrite(other, self.meanwhile, self.task.id)
            return reply

        monkeypatch.setattr(browser_receipts.files, "invoke", invoke)

    async def check(self) -> int:
        return await browser_receipts.tick(self.factory, issuance(self.app))

    async def card(self) -> InteractionState:
        query = select(InteractionState).execution_options(populate_existing=True)
        return (await self.session.scalars(query)).one()

    async def resumed(self) -> list[Task]:
        query = select(Task).where(Task.kind == "chat", Task.id != self.task.id)
        return list(await self.session.scalars(query))

    async def shown(self) -> list[str]:
        """卡片先后被改成了什么。"""
        query = select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id)
        return [
            json.dumps(item.payload["card"], ensure_ascii=False)
            for item in await self.session.scalars(query)
        ]


@pytest.fixture
async def upload(client, app, db_engine, db_session, monkeypatch) -> Upload:
    item = Upload(db_engine, app, db_session)
    await item.start(client, monkeypatch)
    return item


async def test_an_upload_that_timed_out_on_the_page_closes_its_card_once(upload, db_session):
    upload.answer = {"job_id": "job", "state": "expired", "decision": "expired"}
    assert await upload.check() == 1
    [text] = await upload.shown()
    assert "本次上传确认已过期" in text
    card = await upload.card()
    # 密封的上传参数随之删掉，谁也不能再拿它续接。
    assert card.status == "expired" and "enc" not in card.state
    assert await upload.resumed() == []
    assert await upload.check() == 0 and upload.asked == 1
    # 之后的到期清理只删记录：已经写明结果的卡片不再改成另一句话。
    late = card.expires_at + confirm.FILE_RECEIPT_GRACE + timedelta(seconds=1)
    assert await confirm.sweep(db_session, late) == 1
    await db_session.commit()
    assert await upload.shown() == [text]
    assert await db_session.scalar(select(InteractionState.id)) is None


@pytest.mark.parametrize("change", ["task_cancelled", "system_disabled", "conversation_reset"])
@pytest.mark.parametrize("when", ["before_asking", "while_asking"])
async def test_an_allowed_upload_is_not_continued_once_its_origin_is_gone(
    upload, db_session, change, when
):
    """网页上允许了，但那一轮被停掉、系统被停用或对话已重开：不把员工叫起来。

    问之前就变了的，连问都不去问；问的途中变的，拿到「允许」也作罢。
    """
    if when == "before_asking":
        await rewrite(db_session, change, upload.task.id)
    else:
        upload.meanwhile = change
    assert await upload.check() == 0
    assert upload.asked == (0 if when == "before_asking" else 1)
    assert await upload.resumed() == [] and await upload.shown() == []
    assert (await upload.card()).status == "open"


@pytest.mark.parametrize("closed", ["answered_on_the_card", "voided"])
async def test_a_card_closed_while_asking_stays_closed(upload, closed):
    """同一时刻本人在卡片上点了拒绝，或这张卡已经作废：先到的算数，迟到的「允许」不能翻案。"""
    upload.meanwhile = closed
    assert await upload.check() == 0
    assert upload.asked == 1
    assert (await upload.card()).status == "cancelled"
    assert await upload.resumed() == [] and await upload.shown() == []


@pytest.mark.parametrize(
    "answer",
    [
        {**ALLOWED, "job_id": "another"},
        {"job_id": "job", "state": "running"},
        {"job_id": "job", "state": "attached", "decision": "maybe"},
    ],
    ids=["another_job", "no_decision_yet", "unknown_decision"],
)
async def test_only_a_clear_answer_about_this_upload_counts(upload, answer):
    upload.answer = answer
    assert await upload.check() == 0
    assert upload.asked == 1
    card = await upload.card()
    # 还留着，下一轮再问。
    assert card.status == "open" and card.state["enc"]
    assert await upload.resumed() == [] and await upload.shown() == []


async def test_a_card_long_past_its_deadline_is_left_to_the_cleanup(upload, app, db_session):
    """到期两分钟之后点卡片：不再去问结果，更不会把几小时前的事接着做。"""
    card = await upload.card()
    card.expires_at = utcnow() - confirm.FILE_RECEIPT_GRACE - timedelta(seconds=1)
    await db_session.commit()
    async with upload.factory() as session:
        outcome = await browser_receipts.reconcile(session, card.id, issuance(app))
    assert outcome == "ignored" and upload.asked == 0
    assert await upload.resumed() == []
