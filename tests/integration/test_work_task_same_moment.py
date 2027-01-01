"""同一件事上两处同时动手（点卡、报问题、取消、一轮收尾）：后到的看到先到的结果；
同一条通知只发一份，不同的人、不同的内容各有一份。"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    Bot,
    InboundEvent,
    InteractionState,
    OutboxItem,
    User,
    WorkTask,
)
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import aftercare, attachments, cards, group_manage, service
from coreman.runtime.worker import work_task_group_cards
from coreman.runtime.worker.chat import work
from coreman.runtime.worker.chat.models import Verdict
from tests.integration.lockstep import TIMEOUT, at_once
from tests.integration.test_work_task_acceptance import (  # noqa: F401  dev 是夹具
    NEXT,
    WEB,
    WEB_KEY,
    Dev,
    dev,
)
from tests.integration.test_work_task_aftercare_plans import _deliver
from tests.integration.test_work_task_batches import (
    DONE,
    LEFT,
    _by_batch,
    _count,
    _delivered,
    _get,
    _live,
    _reports,
    _turns,
)
from tests.integration.test_work_task_delivery import PR
from tests.integration.test_work_task_done_card import _made_on_the_web
from tests.integration.test_work_task_follow_up import _deliver as _hand_in
from tests.integration.test_work_task_follow_up import _items, _planned, _queued
from tests.integration.test_work_task_group_create import BASE, _person
from tests.integration.test_work_task_group_manage import _group, _use
from tests.integration.test_work_task_group_owners import _discussion
from tests.integration.test_work_task_notice import _notice
from tests.integration.test_work_task_patrol import _finish_runs
from tests.integration.test_work_task_progress import _mark_sent, _setup
from tests.integration.test_work_task_ship import _click
from tests.integration.worker_helpers import MASTER


def _row(row_id: int) -> Any:
    return select(WorkTask.id).where(WorkTask.id == row_id)


async def _clicks(engine: AsyncEngine, question_id: int, user_id: uuid.UUID, option: str) -> None:
    """他点卡片：用自己的会话，先锁卡再往下做，和处理点击的进程一样。"""
    async with make_session_factory(engine)() as session:
        question = await session.get(WorkTask, question_id, with_for_update=True)
        person = await session.get(User, user_id)
        assert question is not None and person is not None
        await _click(session, question, person, option)


async def _sent(db_session: AsyncSession, like: str) -> list[OutboxItem]:
    rows = await db_session.scalars(
        select(OutboxItem)
        .where(OutboxItem.kind == "send", OutboxItem.dedupe_key.like(like))
        .order_by(OutboxItem.id)
    )
    return list(rows)


# ---- 交付后的安排 ------------------------------------------------------------------------


async def test_a_follow_up_cancelled_at_that_moment_is_not_started(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """有人正在取消其中一件，另一位点了「按选的办」：取消的那件不开，别的照开。"""
    lead, helper, alice, root = await _setup(db_session)
    helper.enabled = True
    await _hand_in(db_session, root, lead, _items(helper, "补重试测试", "整理文档"))
    # 选过做、没开成的那种：已经有任务，还没开工。
    for one in await aftercare.unstarted(db_session, root):
        task = await aftercare._ai(db_session, root, one.item, "已上线")
        aftercare._relate(root, task.code)
        aftercare._mark(one, code=task.code)
    await db_session.commit()
    kept, dropped = await _planned(db_session, root)
    factory = make_session_factory(db_engine)

    async def cancel() -> None:
        async with factory() as session:
            row = await session.get(WorkTask, dropped.id, with_for_update=True)
            person = await session.get(User, alice.id)
            assert row is not None and person is not None
            await service.cancel(session, row, person, "先不整理")
            await session.commit()

    async def start_all() -> str:
        async with factory() as session:
            row, person = await session.get(WorkTask, root.id), await session.get(User, alice.id)
            assert row is not None and person is not None
            line = await aftercare.start_all(session, row, person)
            await session.commit()
            return line

    _, line = await at_once(db_engine, _row(dropped.id), cancel(), start_all())

    assert kept.code in line and dropped.code not in line
    kept, dropped = await _planned(db_session, root)
    assert kept.claimed_at is not None and len(await _queued(db_session, kept)) == 1
    assert (dropped.status, dropped.claimed_at) == ("cancelled", None)
    assert await _queued(db_session, dropped) == []


async def test_two_people_starting_everything_start_it_once(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """两位同时点了「按选的办」：每件只开一次，后点的那位没有要开的。"""
    lead, helper, alice, root = await _setup(db_session)
    helper.enabled = True
    bob = await _person(db_session, "bob")
    await _hand_in(db_session, root, lead, _items(helper, "补重试测试", "整理文档"))
    factory = make_session_factory(db_engine)

    async def start_all(who: uuid.UUID) -> str:
        async with factory() as session:
            # 网页、飞书上点的都先锁住这件事。
            row = await session.get(WorkTask, root.id, with_for_update=True)
            person = await session.get(User, who)
            assert row is not None and person is not None
            line = await aftercare.start_all(session, row, person)
            await session.commit()
            return line

    first, second = await at_once(db_engine, _row(root.id), start_all(alice.id), start_all(bob.id))

    planned = await _planned(db_session, root)
    assert len(planned) == 2
    assert all(task.code in first for task in planned) and "没开成" not in first
    assert second == ""
    for task in await _planned(db_session, root):
        assert len(await _queued(db_session, task)) == 1


async def test_each_notice_after_delivery_is_sent_once(db_session: AsyncSession) -> None:
    """交付时同一条知会写了两遍：只 @ 一次；换个人、换句话、换一件事的各发各的。"""
    lead, _, alice, root = await _setup(db_session)
    bob = await _person(db_session, "bob")
    await db_session.commit()
    amount, photos = "以后按拆单金额算", "照片下周补传"
    items = [
        {"kind": "notice", "to_id": str(who.id), "text": text}
        for who, text in ((alice, amount), (alice, amount), (alice, photos), (bob, amount))
    ]
    same = ("source", "platform", "chat_id", "principal_user_id", "assignee_bot_id")
    another = WorkTask(
        title="另一件事",
        status="in_progress",
        dispatcher_bot_id=lead.id,
        tracked=True,
        **{field: getattr(root, field) for field in same},
    )
    db_session.add(another)
    await db_session.flush()
    another.root_id = another.id
    await db_session.commit()

    async def told() -> list[tuple[str, str]]:
        sent = await db_session.scalars(select(OutboxItem.payload).where(OutboxItem.kind == "send"))
        return sorted(
            (one["_mention_user_id"], one["markdown"])
            for one in sent
            if str(one.get("markdown", "")).startswith("知会：")
        )

    await _deliver(db_session, root, lead, items)
    each = [
        ("ou_alice", f"知会：{amount}"),
        ("ou_alice", f"知会：{photos}"),
        ("ou_bob", f"知会：{amount}"),
    ]
    assert await told() == sorted(each)
    await _deliver(db_session, another, lead, items[:1])
    assert await told() == sorted([*each, each[0]])


# ---- 调度员的工具 ------------------------------------------------------------------------


async def test_every_progress_he_waits_for_reaches_him(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一件事先后有两次他在等的进展，字一样也算两次：各 @ 他一回。"""
    lead, cipher, alice, _, _, turn, _, row = await _group(db_session, monkeypatch)
    said = "对照报告更新了：https://example.com/report"
    args = {"detail": "报告已交回", "human_text": said, "notify_user_id": str(alice.id)}
    for count in (1, 2):
        done = await _use(db_session, row, lead, cipher, turn, "update_task", args)
        assert done.get("ok"), done
        sent = await _sent(db_session, f"work-task:{row.id}:notify:%")
        assert [item.payload["markdown"] for item in sent] == [said] * count
        assert {item.payload["_mention_user_id"] for item in sent} == {"ou_alice"}


async def test_a_new_conclusion_does_not_overwrite_the_one_he_is_agreeing_to(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """他正点着同意，讨论又汇总出新结论：点过的照记，新结论另发一张请他确认。"""
    lead, cipher, alice, _, _, _, _, row = await _group(db_session, monkeypatch)
    talk = await _discussion(db_session, row, alice, [alice])
    first = await _use(
        db_session,
        row,
        lead,
        cipher,
        talk,
        "propose_plan",
        {"summary": "页面改名", "plan": "派开发员工改", "reporter": str(alice.id)},
    )
    question = await _get(db_session, first["code"])

    async def propose() -> dict[str, Any]:
        async with make_session_factory(db_engine)() as session:
            root, me = await session.get(WorkTask, row.id), await session.get(Bot, lead.id)
            plan = {"summary": "图标也换掉", "plan": "一起改", "reporter": str(alice.id)}
            return await _use(session, root, me, cipher, talk, "propose_plan", plan)

    _, made = await at_once(
        db_engine,
        _row(question.id),
        _clicks(db_engine, question.id, alice.id, "o1"),
        propose(),
    )

    assert made["code"] != first["code"] and made["version"] == 1, made
    answered = await _get(db_session, first["code"])
    assert (answered.status, answered.ask) == ("done", None)
    asked = await _get(db_session, made["code"])
    assert asked.status == "todo" and "图标也换掉" in asked.ask["context"]


# ---- 群里发的文件 ------------------------------------------------------------------------


async def test_one_file_sent_by_two_people_is_kept_once(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """两个人在群里发了同一份文件，两轮同时在收：任务上只有一个附件。"""
    lead, _, _, root = await _setup(db_session)
    events = [
        InboundEvent(
            bot_id=lead.id,
            platform="feishu",
            platform_msg_id=f"om_{who}",
            kind="message",
            chat_type="group",
            chat_id=root.chat_id,
            sender_platform_user_id=f"ou_{who}",
            sender_open_id=f"ou_open_{who}",
            payload={
                "parts": [
                    {
                        "type": "file",
                        "ref": {"message_id": f"om_{who}", "file_key": f"fk_{who}", "type": "file"},
                        "filename": "明细.pdf",
                    }
                ]
            },
            reply_context={"chat_id": root.chat_id, "message_id": f"om_{who}"},
            received_at=datetime.now(UTC),
        )
        for who in ("alice", "bob")
    ]
    db_session.add_all(events)
    await db_session.commit()
    messages = [event.platform_msg_id for event in events]
    fetched, go = ({mid: asyncio.Event() for mid in messages} for _ in range(2))

    async def download(bot: Any, cipher: Any, item: Any) -> tuple[bytes, str, str]:
        fetched[item.message_id].set()
        await go[item.message_id].wait()
        return b"same bytes", "application/pdf", item.filename

    monkeypatch.setattr(attachments, "_download", download)
    settings: Any = SimpleNamespace(
        object_storage="local",
        object_storage_root=str(tmp_path),
        master_key_bytes=MASTER,
        public_base_url=BASE,
    )
    rounds = {
        event.platform_msg_id: asyncio.create_task(
            attachments.collect(
                make_session_factory(db_engine),
                lambda: settings,
                Cipher(MASTER),
                code=root.code,
                event_id=event.id,
            )
        )
        for event in events
    }

    async def store(mid: str) -> None:
        go[mid].set()
        await rounds[mid]

    try:
        async with asyncio.timeout(TIMEOUT):
            for each in fetched.values():
                await each.wait()  # 两轮都下载完了才去存
        await at_once(db_engine, _row(root.id), *(store(mid) for mid in messages))
    finally:
        for task in rounds.values():
            task.cancel()
        await asyncio.gather(*rounds.values(), return_exceptions=True)
    (kept,) = await attachments.listed(db_session, root.id)
    assert (kept.filename, kept.message_id) == ("明细.pdf", "om_alice")


# ---- 按批交付 ----------------------------------------------------------------------------


async def test_a_card_clicked_while_the_batch_is_delivered_goes_along(
    dev: Dev,  # noqa: F811
    db_engine: AsyncEngine,
) -> None:
    """这一批正在收尾时有人点了还没答的验收卡：两边都做成，他验过的记到新的一批上。"""
    carol = await _person(dev.db, "carol")
    await dev.opened(WEB, head=NEXT)
    question = await dev.ask(prs=[WEB], to_user_id=str(carol.id))
    await _live(dev, PR)
    old = dev.row
    made = await dev.use("submit_result", {**DONE, "next_batch": LEFT})
    assert "接着开下一批" in made.get("next", ""), made

    async def turn_ends() -> None:
        task = SimpleNamespace(id=dev.turn.id, payload={})
        said = Verdict("success", "succeeded", None, None, f"{old.code} 完成：已经上线")
        async with make_session_factory(db_engine)() as session:
            await work.final_transition(
                session,
                SimpleNamespace(task=task, public_base_url=BASE),  # type: ignore[arg-type]
                SimpleNamespace(session_key=f"work:{old.code}", bot=dev.lead),  # type: ignore[arg-type]
                said,
                "",
            )
            await session.commit()

    await at_once(
        db_engine,
        _row(question.id),
        _clicks(db_engine, question.id, carol.id, "accepted"),
        turn_ends(),
    )

    old = await _get(dev.db, old.code)
    assert old.status == "done"
    new = await _get(dev.db, old.delivery["next"])
    accepted = [h for h in new.delivery["history"] if h["stage"] == "accepted"]
    assert [(h["approver_id"], h["heads"]) for h in accepted] == [(str(carol.id), {WEB_KEY: NEXT})]
    assert (await _get(dev.db, question.code)).status == "done"


async def test_a_report_arriving_as_the_batch_is_finished_opens_another(
    dev: Dev,  # noqa: F811
    db_engine: AsyncEngine,
) -> None:
    """说的是旧编号、正开着的那一批恰好在这一刻完成：接着再开一批，不记进做完了的那件。"""
    old = await _delivered(dev)
    await _reports(dev, dev.alice, "alice：导出少一列")
    second = await _get(dev.db, old.delivery["next"])
    await _finish_runs(dev.db, second)
    carol = await _person(dev.db, "carol")
    await dev.db.commit()
    factory = make_session_factory(db_engine)

    async def finish() -> None:
        async with factory() as session:
            row = await session.get(WorkTask, second.id, with_for_update=True)
            assert row is not None
            row.status, row.closed_at, row.waiting_on = "done", utcnow(), None
            await session.commit()

    async def report() -> None:
        async with factory() as session:
            await _reports(dev, carol, "carol：打印也不对", code=old.code, db=session)

    await at_once(db_engine, _row(second.id), finish(), report())

    assert await _count(dev.db) == 3
    third = await _get(dev.db, (await _get(dev.db, second.code)).delivery["next"])
    assert third.status == "waiting" and "打印也不对" in third.brief
    assert len(await _turns(dev.db, third)) == 1


async def test_an_answered_dissolve_card_still_says_what_was_chosen(
    dev: Dev,  # noqa: F811
) -> None:
    """选过「先不解散」之后开了下一批：再点那张旧卡，说的还是他选的，不说成失效。"""
    asked = await _use(
        dev.db, dev.row, dev.lead, Cipher(MASTER), dev.turn, "dissolve_group", {"reason": "做完了"}
    )
    assert asked["ok"], asked
    state_id = await dev.db.scalar(
        select(InteractionState.id).where(InteractionState.kind == group_manage.DISSOLVE_KIND)
    )

    async def cancel_dissolving() -> tuple[str, str]:
        inbound = InboundEvent(
            bot_id=dev.lead.id,
            platform="feishu",
            platform_msg_id=f"action:{uuid.uuid4()}",
            kind="card_action",
            chat_type="group",
            chat_id=dev.row.chat_id,
            sender_platform_user_id="ou_alice",
            payload={},
            reply_context={"chat_id": dev.row.chat_id, "message_id": "om_dissolve"},
        )
        dev.db.add(inbound)
        await dev.db.flush()
        task = SimpleNamespace(kind="card_action", status="running", cancel_requested_at=None)
        action = {
            "task_id": f"personal:dissolve:{state_id}",
            "event_key": group_manage.DISSOLVE_EVENT,
            "level": f"cancel:{state_id}",
        }
        ctx: Any = SimpleNamespace(public_base_url=BASE, cipher=Cipher(MASTER), task=task)
        out = await work_task_group_cards.handle(dev.db, ctx, dev.lead, inbound, action)
        await dev.db.commit()
        shown = await dev.db.scalar(
            select(OutboxItem).where(OutboxItem.dedupe_key == f"{inbound.id}:card_update")
        )
        assert shown is not None
        return out, str(shown.payload["card"])

    out, shown = await cancel_dissolving()
    assert out == "work_task_group_dissolve_cancelled" and "先不解散，群保留" in shown
    await _live(dev, PR)
    await _by_batch(dev)
    out, shown = await cancel_dissolving()
    assert out == "expired" and "已选择先不解散" in shown


# ---- 发给人的卡 --------------------------------------------------------------------------


async def test_the_same_notice_goes_out_once_and_another_one_too(db_session: AsyncSession) -> None:
    """先定下的事发给他看：同一件重发一遍还是一张，另一件另发一张。"""
    lead, _, _, root = await _setup(db_session)
    first, card = await _notice(db_session, root, lead)
    await _card_again(db_session, first)
    assert [item.id for item in await _sent(db_session, f"work-task:{first.id}:%")] == [card.id]
    second, other = await _notice(db_session, root, lead, question="导出的两处细节")
    assert second.id != first.id and other.id != card.id
    assert "导出的两处细节" in str(other.payload["card"])


async def test_each_question_is_asked_once_in_private(db_session: AsyncSession) -> None:
    """问他的卡重发一遍还是一张；同一件事上换了问题、换了人问，另发一张。"""
    _, alice, bob, row = await _made_on_the_web(db_session, review_required=True)
    for _ in range(2):
        await _card_again(db_session, row)
    (card,) = await _sent(db_session, f"work-task:{row.id}:%")
    assert card.target["user_id"] == "ou_b"
    await _mark_sent(db_session, card, "om_ask")
    await _click(db_session, row, bob, service.DONE)
    assert row.status == "review"
    _, review = await _sent(db_session, f"work-task:{row.id}:ask:%")
    assert review.target["user_id"] == "ou_a" and "通过吗" in str(review.payload["card"])
    # 答过的那张原地改成结果。
    updated = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "card_update"))
    assert updated is not None and updated.target["message_id"] == "om_ask"


async def _card_again(db_session: AsyncSession, row: WorkTask) -> None:
    """同一个问题又走到发卡这一步（一次操作被重做）。"""
    await cards.sync(
        db_session,
        row,
        before_ask=None,
        before_status=row.status,
        actor_id=None,
        base_url=BASE,
    )
    await db_session.commit()
