"""网页上传的确认卡：几个进程、几次点击撞在同一刻，只发一张卡，只认第一个决定，只续接一次。"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from coreman.core.db.models import BusinessSystem, InteractionState, OutboxItem, Task
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_personal import browser_files, browser_receipts, policy
from coreman.core.timeutils import utcnow
from tests.api.test_assistant_proxied_writes import issuance
from tests.api.test_private_file_workspace import ok, private_files, use
from tests.integration.overlap import alongside, uncommitted


def challenge(job: str) -> dict[str, Any]:
    return {
        "state": "awaiting_confirmation",
        "kind": "upload",
        "request_id": f"req-{job}",
        "expires_at_utc": (utcnow() + timedelta(minutes=5)).isoformat(),
        "job_id": job,
        "device": "Mac",
        "file_name": f"{job}.csv",
        "size": 9,
        "purpose": "预览",
        "origin": "https://merchant.example",
    }


class Uploads:
    """本人私聊里的一轮；`ask` 让员工请求上传，`asked` 记下平台去问过哪些结果。"""

    def __init__(self, app: Any, db_engine: Any, session: Any) -> None:
        self.app, self.engine, self.session = app, db_engine, session
        self.factory = make_session_factory(db_engine)
        self.job = "job"
        self.asked: list[str] = []
        self.answer = {"state": "attached", "decision": "allowed"}
        self.client: Any = None

    async def start(self, client: Any, monkeypatch: Any) -> None:
        def serve(name: str, params: dict[str, Any]) -> httpx.Response:
            if name == "browser_upload":
                return ok(challenge(self.job))
            self.asked.append(params["job_id"])
            return ok({"job_id": params["job_id"], **self.answer})

        self.client = client
        _, self.user, self.task, self.auth = await private_files(
            client, self.app, self.session, monkeypatch, serve
        )

    async def ask(self, job: str = "job") -> uuid.UUID:
        """确认卡已送到私聊。"""
        self.job = job
        out = await use(self.client, self.auth, "browser_upload")
        assert out["state"] == "awaiting_confirmation"
        sent = (await self.session.scalars(select(OutboxItem).order_by(OutboxItem.id))).all()[-1]
        sent.status, sent.payload = "sent", {**sent.payload, "_feishu_message_id": f"mid-{job}"}
        await self.session.commit()
        states = (await self.session.scalars(select(InteractionState))).all()
        return next(row.id for row in states if row.state["job_id"] == job)

    async def finish_turn(self) -> None:
        self.task.status = "succeeded"
        await self.session.commit()

    async def reconcile(self, session: Any, ref: uuid.UUID, decision: str = "") -> str:
        answer = {"kind": "upload", "job_id": "job", "state": decision} if decision else None
        return await browser_receipts.reconcile(session, ref, issuance(self.app), answer)

    async def check(self, _session: Any = None) -> int:
        return await browser_receipts.tick(self.factory, issuance(self.app))

    async def status(self, ref: uuid.UUID) -> str:
        row = await self.session.get(InteractionState, ref, populate_existing=True)
        return row.status

    async def resumed(self) -> list[Task]:
        query = select(Task).where(Task.kind == "chat", Task.id != self.task.id)
        return list(await self.session.scalars(query))

    async def shown(self) -> dict[str, str]:
        """每张卡片（按消息 ID）改成了什么；同一张改两次会让用例失败。"""
        rows = list(
            await self.session.scalars(select(OutboxItem).where(OutboxItem.kind == "card_update"))
        )
        out = {
            row.target["message_id"]: json.dumps(row.payload["card"], ensure_ascii=False)
            for row in rows
        }
        assert len(out) == len(rows)
        return out


@pytest.fixture
async def uploads(client, app, db_engine, db_session, monkeypatch) -> Uploads:
    item = Uploads(app, db_engine, db_session)
    await item.start(client, monkeypatch)
    return item


async def test_two_processes_asking_about_one_file_send_one_card(uploads, db_session, db_engine):
    snapshot, sid = challenge("job"), uuid.uuid4()

    async def stage(session: Any) -> dict[str, Any]:
        scope = await policy.task_scope(session, uploads.task.id, str(uploads.user.id))
        system = (await session.scalars(select(BusinessSystem))).one()
        return await browser_files.stage(
            session,
            uploads.app.state.cipher,
            scope,
            sid,
            system,
            "browser_upload",
            {},
            snapshot,
        )

    async with uncommitted(db_engine) as first:
        mine = await stage(first)
        theirs, _ = await alongside(db_engine, first, stage)
    # 后到的一样得到「去看确认卡」，不报错。
    assert mine == theirs and mine["state"] == "awaiting_confirmation"
    assert len((await db_session.scalars(select(InteractionState))).all()) == 1
    assert len((await db_session.scalars(select(OutboxItem))).all()) == 1


async def test_a_refusal_on_the_card_beats_an_approval_read_at_the_same_moment(uploads, db_engine):
    """卡片上点了拒绝，另一个进程正好查到「网页上已允许」：先到的拒绝算数，不把员工叫起来。"""
    ref = await uploads.ask()
    await uploads.finish_turn()
    async with uncommitted(db_engine) as first:
        assert await uploads.reconcile(first, ref, "declined") == "declined"
        await first.flush()
        later, _ = await alongside(db_engine, first, lambda s: uploads.reconcile(s, ref))
    assert uploads.asked == ["job"] and later == "ignored"
    assert await uploads.status(ref) == "cancelled"
    assert await uploads.resumed() == []
    assert "已拒绝本次上传" in (await uploads.shown())["mid-job"]


async def test_an_approval_seen_twice_at_once_continues_the_turn_once(uploads, db_engine):
    ref = await uploads.ask()
    await uploads.finish_turn()
    async with uncommitted(db_engine) as first:
        assert await uploads.reconcile(first, ref) == "allowed"
        await first.flush()
        await alongside(db_engine, first, lambda s: uploads.reconcile(s, ref))
    assert await uploads.status(ref) == "submitted"
    assert len(await uploads.resumed()) == 1
    assert "文件已交给网页" in (await uploads.shown())["mid-job"]


async def test_two_uploads_from_one_turn_each_get_their_result(uploads):
    refs = [await uploads.ask("job"), await uploads.ask("another")]
    await uploads.finish_turn()
    assert await uploads.check() == 2
    assert [await uploads.status(ref) for ref in refs] == ["submitted", "submitted"]
    results = [task.payload[browser_files.RESULT] for task in await uploads.resumed()]
    assert len(set(results)) == 2
    assert set(await uploads.shown()) == {"mid-job", "mid-another"}


async def test_a_sweep_passes_over_the_upload_another_process_is_checking(uploads, db_engine):
    """另一个进程正在记「我来问这一条」：这一轮跳过它、不等，也不去重复问；别的照常处理。"""
    busy, free = await uploads.ask("job"), await uploads.ask("another")
    await uploads.finish_turn()
    async with uncommitted(db_engine) as first:
        row = await first.get(InteractionState, busy, with_for_update=True)
        row.state = {**row.state, "receipt_after": utcnow().timestamp() + 600}
        await first.flush()
        done, waited = await alongside(db_engine, first, uploads.check)
    assert (done, waited) == (1, False)
    assert uploads.asked == ["another"]
    assert [await uploads.status(ref) for ref in (busy, free)] == ["open", "submitted"]
    # 锁放开了、那边还在等答复：看到它记下的「我来问」，这边仍不去重复问。
    assert await uploads.check() == 0 and uploads.asked == ["another"]


async def test_an_undecided_upload_is_not_asked_about_again_right_away(uploads, monkeypatch):
    """去问之前先把「刚问过」记下并提交：另一个进程紧接着扫到，不再问一遍；过一会儿才再问。"""
    ref, now = await uploads.ask(), utcnow()
    await uploads.finish_turn()
    monkeypatch.setattr(browser_receipts, "utcnow", lambda: now)
    uploads.answer = {"state": "running"}
    assert (await uploads.check(), await uploads.check()) == (0, 0)
    assert uploads.asked == ["job"] and await uploads.status(ref) == "open"
    now += timedelta(seconds=11)
    uploads.answer = {"state": "attached", "decision": "allowed"}
    assert await uploads.check() == 1 and uploads.asked == ["job", "job"]
