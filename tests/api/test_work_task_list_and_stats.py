"""任务列表翻页、按群筛选（网页接口和命令行），统计页上的数字和造出来的数据对得上。"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import httpx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import User, WorkTask, WorkTaskEvent
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import service
from tests.api.conftest import login_as
from tests.api.test_admin_cli import add_user, cli  # noqa: F401
from tests.integration.worker_helpers import seed_bot

URL = "/api/admin/work-tasks"


async def _tasks(db_session: AsyncSession, *chats: str) -> list[str]:
    """每个群名建一件任务，返回标题；标题按建的先后编号。"""
    titles = [f"第 {i + 1} 件" for i in range(len(chats))]
    for title, chat_id in zip(titles, chats, strict=True):
        db_session.add(
            WorkTask(title=title, status="in_progress", platform="feishu", chat_id=chat_id)
        )
        await db_session.flush()
    await db_session.commit()
    return titles


def _id_of(code: str) -> Any:
    return select(WorkTask.id).where(WorkTask.code == code).scalar_subquery()


async def test_load_more_continues_after_the_last_one_shown(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await _tasks(db_session, *["oc_demo"] * 3)
    await login_as(client, db_session)

    async def page(before_id: int | None) -> dict:  # type: ignore[type-arg]
        params = {"limit": 2} if before_id is None else {"limit": 2, "before_id": before_id}
        response = await client.get(URL, params=params)
        assert response.status_code == 200, response.text
        return response.json()["data"]

    first = await page(None)
    assert [i["title"] for i in first["items"]] == ["第 3 件", "第 2 件"]
    more = await page(first["items"][-1]["id"])
    assert [i["title"] for i in more["items"]] == ["第 1 件"]
    # 页签上的件数是全部的，不随翻到哪一页变。
    assert first["counts"] == more["counts"] == {"in_progress": 3}
    assert (await page(more["items"][-1]["id"]))["items"] == []


async def test_only_the_tasks_of_one_group_are_listed(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await _tasks(db_session, "oc_sales", "oc_other")
    await login_as(client, db_session)
    data = (await client.get(URL, params={"chat_id": "oc_sales"})).json()["data"]
    assert [i["title"] for i in data["items"]] == ["第 1 件"]
    assert data["counts"] == {"in_progress": 1}


async def test_the_command_line_pages_and_filters_by_group(
    cli,  # noqa: F811
    db_session: AsyncSession,
) -> None:
    await add_user(db_session, "bob")
    await _tasks(db_session, "oc_sales", "oc_sales", "oc_other", "oc_sales")

    async def listed(*args: str) -> list[dict]:  # type: ignore[type-arg]
        code, out, err = await cli("tasks", "list", *args, "--json", "--as", "bob")
        assert code == 0, err
        return json.loads(out)["items"]

    first = await listed("--chat-id", "oc_sales", "--limit", "2")
    assert [i["title"] for i in first] == ["第 4 件", "第 2 件"]
    more = await listed("--chat-id", "oc_sales", "--before-id", str(first[-1]["id"]))
    assert [i["title"] for i in more] == ["第 1 件"]


async def test_stats_add_up_to_what_was_delivered(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    bob = User(login_name="bob", display_name="bob", email="bob@example.test")
    db_session.add(bob)
    await db_session.flush()
    agent, person = {"assignee_bot_id": bot.id}, {"assignee_user_id": bob.id}
    alice = await login_as(client, db_session, display_name="alice")
    now = utcnow()

    async def make(title: str, **fields: Any) -> str:
        base = {"status": "in_progress", "source": "web", "requester_user_id": alice.id}
        row = WorkTask(title=title, **{**base, **fields})
        db_session.add(row)
        await db_session.commit()
        await db_session.refresh(row)
        return row.code

    async def review(code: str, option: str) -> None:
        """执行人交付，alice 在任务页上验收。"""
        row = await db_session.scalar(
            select(WorkTask).where(WorkTask.code == code).execution_options(populate_existing=True)
        )
        service.to_review(row, "做好了")
        await db_session.commit()
        body = {"ask_id": row.ask["id"], "option": option, "text": "漏了两家"}
        answered = await client.post(f"{URL}/{code}/answer", json=body)
        assert answered.status_code == 200, answered.text

    async def took(code: str, hours: int, *, ago: int = 0, status: str = "done") -> None:
        """把这件事改成 `ago` 天前结束、做了 `hours` 小时。"""
        closed = now - timedelta(days=ago, minutes=5)
        await db_session.execute(
            update(WorkTask)
            .where(WorkTask.code == code)
            .values(status=status, created_at=closed - timedelta(hours=hours), closed_at=closed)
        )
        await db_session.commit()

    async def handed_over(code: str) -> None:
        db_session.add(
            WorkTaskEvent(
                work_task_id=await db_session.scalar(select(_id_of(code))),
                kind="handoff",
                actor_type="bot",
                human_text="数据助手 → 销售：不归我管",
                agent_detail={"from": "数据助手", "to": "销售"},
            )
        )
        await db_session.commit()

    # AI 员工做完三件：两件一次通过，一件退回过才通过；其中一件转交过。
    for title, hours in (("退货率", 1), ("库存", 2)):
        code = await make(title, **agent)
        await review(code, "pass")
        await took(code, hours)
    code = await make("供应商", **agent)
    await review(code, "reject")
    await review(code, "pass")
    await took(code, 3)
    await handed_over(code)
    # 人做完的一件：算进完成件数和用时，不算进 AI 员工的通过率。
    code = await make("合同", **person)
    await review(code, "pass")
    await took(code, 6)
    # 取消的不算完成，用时、转交也不算；上个月做完、验收的不在这 7 天里。
    code = await make("作废的", **agent)
    await handed_over(code)
    await took(code, 100, status="cancelled")
    code = await make("上个月的", **agent)
    await handed_over(code)
    await review(code, "pass")
    await db_session.execute(
        update(WorkTaskEvent)
        .where(WorkTaskEvent.kind == "review_pass", WorkTaskEvent.work_task_id == _id_of(code))
        .values(created_at=now - timedelta(days=30))
    )
    await took(code, 50, ago=30)
    # 接口自动记下的单独成行，不摊薄交接次数；还没确认要做的不算新建。
    await took(await make("接口任务", source="api", origin_ref="api:1", **person), 4)
    await make("还没确认的", status="shadow", **agent)
    # 还在手上的：AI 员工三件、两件过了截止、一件被退回还没改完，bob 一件。
    code = await make("对账", due_at=now - timedelta(hours=1), **agent)
    await review(code, "reject")
    await make("催款", due_at=now - timedelta(days=2), **agent)
    await make("排班", due_at=now + timedelta(days=1), **agent)
    await make("打印", **person)

    response = await client.get(f"{URL}/stats", params={"days": 7})
    assert response.status_code == 200, response.text
    stats = response.json()["data"]
    assert [(b["assignee"]["name"], b["open"], b["overdue"]) for b in stats["backlog"]] == [
        ("销售", 3, 2),
        ("bob", 1, 0),
    ]
    # 做完的四件用了 1、2、3、6 小时。
    assert sorted(stats["by_source"], key=lambda s: s["source"]) == [
        {"source": "api", "record": True, "created": 1, "done": 1, "avg_hours": 4.0},
        {"source": "web", "record": False, "created": 9, "done": 4, "avg_hours": 3.0},
    ]
    assert stats["handoffs_per_task"] == 0.25
    assert stats["agent_reviewed"] == 4 and stats["agent_first_pass_rate"] == 0.5
