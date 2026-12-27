"""群里问进展时平台直接回的那段清单：每件事现在怎样、在谁手里、多久前动过。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Bot, User, WorkTask, WorkTaskEvent
from coreman.core.work_tasks import board, service
from tests.integration.worker_helpers import seed_bot

CHAT = "oc_group"
BASE = "https://coreman.example.com"
EMPTY = "这个群现在没有在办的事。"


async def _people(session: AsyncSession) -> tuple[Bot, User]:
    bot, _, _ = await seed_bot(session)
    bot.platform = "feishu"
    person = User(login_name="hmm", display_name="韩梅梅")
    session.add(person)
    await session.flush()
    return bot, person


async def _task(session: AsyncSession, title: str, status: str, **fields: Any) -> WorkTask:
    row = WorkTask(
        **{
            "title": title,
            "status": status,
            "platform": "feishu",
            "chat_id": CHAT,
            "requester_name": "李雷",
            **fields,
        }
    )
    session.add(row)
    await session.flush()
    return row


def _head(row: WorkTask) -> str:
    return f"- [{row.code}]({BASE}/work-tasks/{row.code}) {row.title}"


async def test_every_open_task_says_who_has_it_what_it_waits_for_and_when_it_moved(
    db_session: AsyncSession,
) -> None:
    bot, person = await _people(db_session)
    now = datetime.now(UTC)

    def ago(**delta: int) -> dict[str, datetime]:
        return {"updated_at": now - timedelta(**delta)}

    running = await _task(
        db_session, "拉退货明细", "in_progress", assignee_bot_id=bot.id, updated_at=now
    )
    review = await _task(
        db_session, "核对账单", "review", assignee_bot_id=bot.id, **ago(minutes=20)
    )
    by_hand = await _task(
        db_session, "联系仓库", "in_progress", assignee_user_id=person.id, **ago(hours=3)
    )
    choice = await _task(
        db_session,
        "选结算口径",
        "waiting",
        assignee_bot_id=bot.id,
        waiting_on={"kind": "human", "user_id": str(person.id), "human_text": "定用哪种口径"},
        **ago(hours=4),
    )
    quota = await _task(
        db_session,
        "生成周报",
        "waiting",
        assignee_bot_id=bot.id,
        waiting_on={"kind": "quota", "human_text": "等运行时额度恢复"},
        **ago(hours=5),
    )
    unnamed = await _task(
        db_session,
        "补发票信息",
        "waiting",
        assignee_bot_id=bot.id,
        waiting_on={"kind": "human", "human_text": "等人补开票抬头"},
        **ago(hours=6),
    )
    idle = await _task(db_session, "整理素材", "todo", **ago(days=2))
    # 经过里有更新的动静：按最近那条算，不按任务行上的时间。
    db_session.add_all(
        WorkTaskEvent(
            work_task_id=review.id,
            kind="progress",
            actor_type="bot",
            human_text="在对",
            created_at=now - timedelta(minutes=minutes),
        )
        for minutes in (50, 5)
    )
    # 不该出现的：别的群的、拆出来的步骤、试运行记下的、取消了的。
    await _task(db_session, "别群的事", "in_progress", chat_id="oc_other")
    await _task(db_session, "拆出的步骤", "in_progress", parent_id=running.id)
    await _task(db_session, "旁听记下的", "shadow")
    await _task(db_session, "不做了的", "cancelled", closed_at=now)
    await db_session.commit()

    assert (await board.text(db_session, CHAT, BASE)).split("\n") == [
        "**这个群在办的事（7）**",
        f"{_head(running)}：销售 · ⏳ 进行中 · 刚刚",
        f"{_head(review)}：销售 · 🟡 等验收 · 5 分钟前",
        f"{_head(by_hand)}：韩梅梅 · ⏳ 进行中 · 3 小时前",
        f"{_head(choice)}：销售 · 🟡 韩梅梅：定用哪种口径 · 4 小时前",
        f"{_head(quota)}：销售 · ⏳ 等运行时额度恢复 · 5 小时前",
        # 在等人、但没记下是谁：照样写清在等什么。
        f"{_head(unnamed)}：销售 · 🟡 等人补开票抬头 · 6 小时前",
        # 还没指派：不写执行人。
        f"{_head(idle)}：⚪ 还没开工 · 2 天前",
    ]


async def test_waiting_on_subtasks_names_who_holds_each_one(db_session: AsyncSession) -> None:
    bot, person = await _people(db_session)
    now = datetime.now(UTC)
    lead = await _task(db_session, "上线新报表", "waiting", assignee_bot_id=bot.id, updated_at=now)
    approval = {
        "what": "发布审批",
        "checked_at": "2026-01-05T02:30:00+00:00",
        "next_at": (now + timedelta(hours=1)).isoformat(),
    }
    release = await _task(
        db_session,
        "发布到线上",
        "waiting",
        parent_id=lead.id,
        root_id=lead.id,
        assignee_bot_id=bot.id,
        waiting_on={"kind": service.APPROVAL, "human_text": "等发布审批", "approval": approval},
    )
    copy = await _task(
        db_session,
        "写说明",
        "in_progress",
        parent_id=lead.id,
        root_id=lead.id,
        assignee_user_id=person.id,
    )
    nobody = await _task(db_session, "测一遍", "todo", parent_id=lead.id, root_id=lead.id)
    done = await _task(db_session, "建表", "done", parent_id=lead.id, root_id=lead.id)
    # 不在等的那件（没列进编号里）不算。
    await _task(db_session, "顺手改的", "in_progress", parent_id=lead.id, root_id=lead.id)
    codes = [release.code, copy.code, nobody.code, done.code]
    lead.waiting_on = {"kind": "task", "codes": codes, "human_text": "等 4 件子任务"}
    await db_session.commit()

    async def state(**kwargs: bool) -> str:
        listed = (await board.text(db_session, CHAT, BASE, **kwargs)).split("\n")
        assert listed[0] == "**这个群在办的事（1）**"
        return listed[1].removeprefix(f"{_head(lead)}：销售 · ").removesuffix(" · 刚刚")

    held = "在等销售：等发布审批（01-05 10:30（北京时间） 查过{}）；在等韩梅梅：写说明；另有 1 件"
    assert await state() == "⏳ " + held.format("")
    # 有人来问：在等审批的那件这时起就算到了复查时间。
    assert await state(recheck=True) == "⏳ " + held.format("，正在复查")

    # 只剩一件：没有执行人的只写标题，不再写「另有几件」。
    lead.waiting_on = {**lead.waiting_on, "codes": [nobody.code]}
    await db_session.commit()
    assert await state() == "⏳ 测一遍"
    # 子任务都有结果了，还在等别的事件：写在等什么。
    lead.waiting_on = {
        "kind": "task",
        "codes": [done.code],
        "events": [{"kind": "pr"}],
        "human_text": "等 PR 合并",
    }
    await db_session.commit()
    assert await state() == "⏳ 等 PR 合并"
    lead.waiting_on = {"kind": "task", "codes": [done.code], "human_text": "等 1 件子任务"}
    await db_session.commit()
    assert await state() == "⏳ 在等拆出去的几件事"


async def test_what_finished_within_a_day_is_listed_with_its_result(
    db_session: AsyncSession,
) -> None:
    await _people(db_session)
    now = datetime.now(UTC)

    async def finished(title: str, status: str = "done", hours: int = 1, **fields: Any) -> WorkTask:
        closed = now - timedelta(hours=hours)
        return await _task(db_session, title, status, closed_at=closed, **fields)

    older = await finished("对平上月账", hours=20, summary="差额 0 元")
    bare = await finished("清理旧表", hours=2)
    await finished("前天的事", hours=30, summary="早就好了")
    await finished("没做成的事", status="cancelled", summary="不做了")
    await finished("别群办完的", chat_id="oc_other", summary="好了")
    await finished("拆出的步骤", parent_id=older.id, summary="好了")
    await db_session.commit()

    # 手里没有在办的，照样说清楚，再列刚办完的（最近的在前）。
    assert (await board.text(db_session, CHAT, BASE)).split("\n") == [
        EMPTY,
        "**过去一天办完的**",
        f"{_head(bare)}：✅ 已完成",
        f"{_head(older)}：✅ 差额 0 元",
    ]
    assert await board.text(db_session, "oc_quiet", BASE) == EMPTY


async def test_only_the_latest_three_finished_tasks_are_listed(db_session: AsyncSession) -> None:
    now = datetime.now(UTC)
    rows = [
        await _task(db_session, f"办完{i}", "done", closed_at=now - timedelta(hours=i))
        for i in range(1, 5)
    ]
    await db_session.commit()
    lines = (await board.text(db_session, CHAT, BASE)).split("\n")
    assert lines[2:] == [f"{_head(row)}：✅ 已完成" for row in rows[:3]]


@pytest.mark.parametrize(("count", "more"), [(8, False), (9, True)])
async def test_a_long_list_points_to_the_task_page(
    db_session: AsyncSession, count: int, more: bool
) -> None:
    now = datetime.now(UTC)
    rows = [
        await _task(db_session, f"第{i}件", "todo", updated_at=now - timedelta(minutes=i))
        for i in range(count)
    ]
    await db_session.commit()
    lines = (await board.text(db_session, CHAT, "")).split("\n")
    assert lines[0] == "**这个群在办的事（8）**"
    # 没配访问地址时只写编号。
    assert [line.split("：")[0] for line in lines[1:9]] == [
        f"- {row.code} {row.title}" for row in rows[:8]
    ]
    assert lines[9:] == (["更多见任务页"] if more else [])
