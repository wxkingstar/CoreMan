"""交出去的密钥、同事的附件答复、确认后的续接：别处同时在收尾，也只算一次、谁的都不丢。"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
import respx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.config import reset_settings_cache
from coreman.core.db.models import (
    ChatSession,
    Escalation,
    InteractionState,
    OutboxItem,
    Task,
)
from coreman.core.escalations.service import add_reply
from coreman.core.personal_credentials import browser_secret, deliver, service
from coreman.runtime.worker import escalation_media
from coreman.runtime.worker.credential_deliver import CredentialDeliverHandler
from coreman.runtime.worker.credential_resume import CredentialResumeHandler
from coreman.runtime.worker.escalation_media import EscalationMediaHandler
from tests.api import test_browser_secret_deliver as from_browser
from tests.api import test_credential_deliver as delivery
from tests.api import test_escalations as escalations
from tests.api import test_feishu_group_write as group_write
from tests.api.test_browser_secret_deliver import bridge, business
from tests.api.test_credential_deliver import fake
from tests.fakes.fake_relay import FakeRelay
from tests.integration.held_back import Pause, hold_heartbeat, release, uncommitted
from tests.integration.lockstep import at_once
from tests.integration.test_credential_handoff import _submitted
from tests.integration.worker_helpers import build_ctx

# 沿用这几个文件的夹具。
__all__ = ["bridge", "business", "fake"]


# ---- 密钥投递与巡检同时收尾 -------------------------------------------------


async def started(db_session: AsyncSession) -> Task:
    """已被领走、开始执行的投递任务。"""
    job = await db_session.scalar(select(Task).where(Task.kind == service.DELIVER_KIND))
    assert job is not None
    job.status = "running"
    await db_session.commit()
    return job


async def reap(gate: AsyncSession, job: Task) -> None:
    """巡检判定投递任务失联，替它收尾（未提交）。"""
    await tasks.finish(gate, job.id, status="failed", error_code=tasks.LOST_ERROR_CODE)
    await service.lost_delivery(gate, job.id, job.payload)
    await gate.flush()


def start(db_engine: AsyncEngine, job: Task) -> asyncio.Task[None]:
    return asyncio.create_task(CredentialDeliverHandler().run(build_ctx(db_engine, job)))


async def test_a_delivery_already_written_off_is_not_sent(
    client: Any, app: Any, db_session: AsyncSession, db_engine: AsyncEngine, fake: Any
) -> None:
    _, _, _, row = await delivery.delivered_request(client, app, db_session, session=False)
    job = await started(db_session)

    async with uncommitted(db_engine) as gate:
        await reap(gate, job)
        assert await release(db_engine, gate, start(db_engine, job)) == [None]

    # 已经告诉本人「没有提交」，就不能再把密钥交出去。
    assert fake.received == []
    await db_session.refresh(row)
    assert row.deliver["outcome"]["error"] == "not_sent" and row.handoff_enc is None
    assert await delivery.delivered_count(db_session) == 1


async def test_a_delivery_written_off_while_sending_keeps_that_outcome(
    monkeypatch: pytest.MonkeyPatch,
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: Any,
) -> None:
    _, _, _, row = await delivery.delivered_request(client, app, db_session, session=False)
    job, pause = await started(db_session), Pause()
    monkeypatch.setattr(deliver, "run", pause.after(deliver.run))

    async with uncommitted(db_engine) as gate:
        sending = start(db_engine, job)
        await pause.reached.wait()
        await reap(gate, job)
        pause.go.set()
        assert await release(db_engine, gate, sending) == [None]

    assert len(fake.received) == 1
    # 「结果未知」已经告诉本人：不再改口，审计也只有一条。
    await db_session.refresh(row)
    assert row.deliver["outcome"]["error"] == "interrupted"
    assert await delivery.delivered_count(db_session) == 1
    assert "结果未知" in await delivery.notice_of(db_session, row)


async def test_a_redeemed_secret_is_not_sent_once_written_off(
    monkeypatch: pytest.MonkeyPatch,
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    business: Any,
    bridge: Any,
) -> None:
    _, user, _, row, _ = await from_browser.open_card(client, app, db_session)
    async with app.state.session_factory() as session:
        await service.confirm(session, row.id, actor_id=user.id, via_card=True)
        await session.commit()
    job, pause = await started(db_session), Pause()
    monkeypatch.setattr(browser_secret, "redeem", pause.after(browser_secret.redeem))

    async with uncommitted(db_engine) as gate:
        sending = start(db_engine, job)
        await pause.reached.wait()
        await reap(gate, job)
        pause.go.set()
        assert await release(db_engine, gate, sending) == [None]

    assert business.received == []
    await db_session.refresh(row)
    assert row.deliver["outcome"]["error"] == "not_sent" and "sending_at" not in row.deliver
    assert await delivery.delivered_count(db_session) == 1


async def test_a_resume_that_cannot_continue_is_explained_once(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, _, row, claimed = await _submitted(db_session)
    talk = await db_session.get(ChatSession, (bot.id, claimed.session_key))
    assert talk is not None
    talk.relay_session_id = uuid.uuid4()
    await db_session.commit()
    relay = FakeRelay("normal")
    # 同一次续接被放回队列又跑一遍。
    for _ in range(2):
        ctx = build_ctx(db_engine, claimed, relay_client_factory=lambda _: relay.client())
        await CredentialResumeHandler().run(ctx)
    assert relay.requests == []
    said = await db_session.scalars(
        select(OutboxItem.payload).where(OutboxItem.dedupe_key.contains(str(row.id)))
    )
    assert sum("对话已重置" in str(payload) for payload in said) == 1


# ---- 同事用附件答复 ---------------------------------------------------------


async def replied_with_files(
    client: Any, session: AsyncSession, monkeypatch: Any, tmp_path: Any, *names: str
) -> list[Task]:
    """同一条求助收到几份附件答复；返回各自已被领走的下载任务。"""
    hold_heartbeat(monkeypatch)
    monkeypatch.setenv("OBJECT_STORAGE_ROOT", str(tmp_path))
    reset_settings_cache()
    bot, recipient, app, _ = await escalations.setup(client, session)
    body = {"bot_key": bot.bot_key, "to_user_id": "recipient", "question": "请给附件"}
    created = await client.post("/api/infra/escalations", json=body)
    assert created.status_code == 200, created.text
    for item in await session.scalars(select(OutboxItem)):
        item.status = "sent"
    await session.commit()
    now = datetime.now(UTC)
    jobs = []
    for name in names:
        row = await add_reply(
            session,
            user=recipient,
            app=app,
            content="附件处理中",
            msg_id=name,
            created_at=now,
            now=now,
            media={"type": "file", "status": "pending"},
        )
        assert row is not None
        job = await tasks.enqueue(
            session,
            tasks.NewTask(
                bot_id=bot.id,
                user_id=recipient.id,
                kind="escalation_media",
                payload={
                    "platform_app_id": str(app.id),
                    "escalation_id": row.escalation_id,
                    "media_type": "file",
                    "media_id": name,
                    "message_id": name,
                },
            ),
        )
        assert job is not None
        job.status = "running"
        jobs.append(job)
    await session.commit()
    return jobs


def serve_files(monkeypatch: pytest.MonkeyPatch, *, broken: bool = False) -> None:
    class Media:
        def __init__(self, *_: Any) -> None:
            pass

        async def media_stream(self, media_id: str) -> Any:
            if broken:
                raise RuntimeError("download failed")
            yield media_id.encode()

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(escalation_media, "WeComClient", Media)


async def media_of(session: AsyncSession, field: str = "status") -> dict[str, Any]:
    row = await session.scalar(select(Escalation).execution_options(populate_existing=True))
    assert row is not None
    return {reply["message_id"]: reply["media"].get(field) for reply in row.replies}


@pytest.mark.parametrize(("broken", "status"), [(False, "ready"), (True, "failed")])
async def test_attachments_finishing_together_all_get_recorded(
    client: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    broken: bool,
    status: str,
) -> None:
    serve_files(monkeypatch, broken=broken)
    jobs = await replied_with_files(client, db_session, monkeypatch, tmp_path, "one", "two")
    await at_once(
        db_engine,
        select(Escalation.id),
        *(EscalationMediaHandler().run(build_ctx(db_engine, job)) for job in jobs),
    )
    assert await media_of(db_session) == {"one": status, "two": status}
    for job in jobs:
        await db_session.refresh(job)
        assert job.status == ("failed" if broken else "succeeded")
    if not broken:
        # 各自的附件挂在各自的答复上。
        assert await media_of(db_session, "object_id") == {
            job.payload["message_id"]: job.result["object_id"] for job in jobs if job.result
        }


async def test_a_download_cancelled_as_it_completes_counts_as_cancelled(
    client: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    serve_files(monkeypatch)
    job, _ = await replied_with_files(client, db_session, monkeypatch, tmp_path, "one", "two")
    async with uncommitted(db_engine) as gate:
        await tasks.request_cancel(gate, job.id, "user_stop")
        work = asyncio.create_task(EscalationMediaHandler().run(build_ctx(db_engine, job)))
        await release(db_engine, gate, work)
    await db_session.refresh(job)
    assert job.status == "cancelled"
    # 只取消这一份，另一份还在下载。
    assert await media_of(db_session) == {"one": "failed", "two": "pending"}


# ---- 群里确认后的续接 -------------------------------------------------------


async def test_each_confirmed_card_of_a_turn_resumes_the_conversation(
    client: Any, app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, _, task, first = await group_write.pending_delete(client, app, db_session)
    verb = group_write.press
    with respx.mock as mock:
        group_write.delete_route(mock)
        pressed = await verb(db_session, bot, task, first.id, "cancel")
        assert await group_write.run_click(db_session, db_engine, pressed) == (
            "feishu_group_write_cancelled"
        )
        # 同一轮里换了主意，又提了一次。
        name = "feishu_calendar_delete_event"
        await group_write.call(client, app, task, name, group_write.DELETE)
        second = await db_session.scalar(
            select(InteractionState).where(InteractionState.status == "open")
        )
        assert second is not None
        for expected in ("feishu_group_write_done", "expired"):
            pressed = await verb(db_session, bot, task, second.id)
            assert await group_write.run_click(db_session, db_engine, pressed) == expected
    told = [t.payload[group_write.confirm.RESULT_KEY] for t in await resumes(db_session)]
    assert ["取消" in told[0], "已成功执行" in told[1]] == [True, True] and len(told) == 2


async def resumes(session: AsyncSession) -> list[Task]:
    return sorted(await group_write.resumes(session), key=lambda task: task.id)
