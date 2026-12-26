"""给 AI 读的任务全文：在等谁回答、交付了什么、之后怎么安排、什么时候截止，一样都不能少。"""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Bot, User, WorkTask, WorkTaskEvent, WorkTaskRun
from coreman.core.work_tasks import service
from tests.api.conftest import login_as
from tests.integration.worker_helpers import seed_bot


async def _people(session: AsyncSession) -> tuple[Bot, User]:
    bot, _, _ = await seed_bot(session)
    asked = User(login_name="hmm", display_name="韩梅梅")
    session.add(asked)
    await session.flush()
    return bot, asked


async def _read(client: httpx.AsyncClient, session: AsyncSession, row: WorkTask) -> list[str]:
    await session.commit()
    await login_as(client, session, role="member")
    reply = await client.get(f"/api/admin/work-tasks/{row.code}", params={"format": "md"})
    assert reply.status_code == 200, reply.text
    return reply.text.split("\n")


def _section(lines: list[str], title: str) -> list[str]:
    """一段的正文：标题下面隔一个空行，到下一段（或全文结尾）为止。"""
    start = lines.index(f"## {title}") + 2
    rest = lines[start:]
    end = next((i for i, line in enumerate(rest) if line.startswith("## ")), len(rest))
    return [line for line in rest[:end] if line]


async def test_an_open_task_shows_the_pending_question_the_deadline_and_past_runs(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, asked = await _people(db_session)
    parent = WorkTask(title="上线新报表", status="in_progress")
    db_session.add(parent)
    await db_session.flush()
    row = WorkTask(
        title="定结算口径",
        status="waiting",
        parent_id=parent.id,
        root_id=parent.id,
        depth=1,
        assignee_bot_id=bot.id,
        priority="urgent",
        due_at=datetime(2099, 1, 5, 10, 0, tzinfo=UTC),
        related_codes=["T-901", "T-902"],
        ask=service.make_ask(
            kind="question",
            to_user_id=asked.id,
            question="按签收还是按发货算？",
            why="两边差 3 天",
            options=[{"key": "a", "label": "按签收"}, {"key": "b", "label": "按发货"}],
        ),
        waiting_on={"kind": "human", "user_id": str(asked.id), "human_text": "定口径"},
    )
    db_session.add(row)
    await db_session.flush()
    started = datetime(2026, 1, 5, 2, 30, tzinfo=UTC)
    db_session.add_all(
        WorkTaskRun(
            work_task_id=row.id,
            bot_id=bot.id,
            chat_task_id=chat_task_id,
            session_key=f"work:{row.code}",
            trigger=trigger,
            status=status,
            outcome=outcome,
            started_at=started,
        )
        for chat_task_id, trigger, status, outcome in (
            (1, "web", "waiting", "查完了，\n缺口径"),
            (2, "chat", "running", ""),
        )
    )
    lines = await _read(client, db_session, row)

    assert _section(lines, "待回答") == [
        "问韩梅梅：按签收还是按发货算？",
        "原因：两边差 3 天",
        "- a：按签收",
        "- b：按发货",
    ]
    for meta in (
        "- 优先级：urgent",
        "- 截止：2099-01-05 10:00 UTC",
        f"- 父任务：{parent.code} 上线新报表",
        "- 相关任务：T-901、T-902",
    ):
        assert meta in lines
    assert not any(line.startswith("- 结束：") for line in lines)
    assert _section(lines, "AI 员工运行记录") == [
        "- 2026-01-05 02:30 UTC 销售 web waiting：查完了， 缺口径",
        "- 2026-01-05 02:30 UTC 销售 chat running",
    ]


async def test_an_open_question_without_reason_or_options_has_only_the_question(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    _, asked = await _people(db_session)
    row = WorkTask(
        title="定名字",
        status="waiting",
        ask=service.make_ask(kind="question", to_user_id=asked.id, question="叫什么？", options=[]),
        waiting_on={"kind": "human", "user_id": str(asked.id), "human_text": "定名字"},
    )
    db_session.add(row)
    lines = await _read(client, db_session, row)
    assert _section(lines, "待回答") == ["问韩梅梅：叫什么？"]


async def test_a_delivered_task_shows_what_it_produced_and_what_comes_next(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, _ = await _people(db_session)
    follow = WorkTask(title="配告警群", status="todo")
    row = WorkTask(
        title="对接仓储系统",
        status="done",
        summary="已上线",
        assignee_bot_id=bot.id,
        closed_at=datetime(2026, 1, 6, 3, 5, tzinfo=UTC),
        artifacts=[
            {"title": "接口说明", "url": "https://example.com/doc/1"},
            {"title": "PR #12", "url": "https://example.com/pr/12"},
        ],
    )
    db_session.add_all([follow, row])
    await db_session.flush()
    db_session.add_all(
        WorkTaskEvent(
            work_task_id=row.id,
            kind="aftercare",
            actor_type="bot",
            human_text="",
            agent_detail=item,
        )
        for item in (
            {"kind": "todo", "to_name": "韩梅梅", "text": "配好告警群", "code": follow.code},
            {"kind": "notice", "to_name": "李雷", "text": "已经\n上线", "code": ""},
        )
    )
    lines = await _read(client, db_session, row)

    assert _section(lines, "产出物") == [
        "- [接口说明](https://example.com/doc/1)",
        "- [PR #12](https://example.com/pr/12)",
    ]
    assert _section(lines, "交付后的安排") == [
        f"- 待办：韩梅梅 配好告警群（{follow.code} 待开始）",
        "- 知会：李雷 已经 上线",
    ]
    assert "- 结束：2026-01-06 03:05 UTC" in lines
    # 没有的不写空标题；普通优先级也不写。
    assert "## 待回答" not in lines and "## AI 员工运行记录" not in lines
    assert not any(line.startswith(("- 优先级：", "- 截止：")) for line in lines)
