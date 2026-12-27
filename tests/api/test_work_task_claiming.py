"""AI 员工用工具领任务：定时任务里只领自己的、一次最多几件、认不出是谁叫的不领；列出手上全部。"""

from __future__ import annotations

import json
from typing import Any

import httpx
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Bot, Task, UserIdentity, WorkTask
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import service, tools
from tests.api.test_work_task_tools import _call, _setup


async def _use(
    client: httpx.AsyncClient, app: FastAPI, name: str, arguments: dict[str, Any], **who: Any
) -> dict[str, Any]:
    token = tools.issue_capability(app.state.cipher, **{"kind": "chat", **who})
    response = await client.post(
        tools.API_PATH, json=_call(name, arguments), headers={"Authorization": f"Bearer {token}"}
    )
    assert response.status_code == 200, response.text
    return json.loads(response.json()["result"]["content"][0]["text"])


async def _codes_started(db_session: AsyncSession) -> set[str]:
    """排上了回合的任务。"""
    keys = await db_session.scalars(
        select(Task.session_key).where(Task.session_key.startswith("work:"))
    )
    return {key.removeprefix("work:") for key in keys}


async def _another(db_session: AsyncSession, bot: Bot) -> Bot:
    other = Bot(
        bot_key="ops_bot",
        platform="feishu",
        name="运维助手",
        created_by=bot.created_by,
        relay_server_id=bot.relay_server_id,
        model=bot.model,
        working_dir="/data/skills/ops_bot",
        system_prompt="你是运维助手",
        merged_system_prompt="你是运维助手",
        credentials_enc=bot.credentials_enc,
        env_vars_enc=bot.env_vars_enc,
    )
    db_session.add(other)
    await db_session.flush()
    return other


async def test_a_scheduled_run_cannot_take_another_employees_task(
    client: httpx.AsyncClient, app: FastAPI, db_session: AsyncSession
) -> None:
    """定时任务里没有人在场：写错编号时不能把派给别人的抢过来、以创建人的身份去做。"""
    bot, alice, turn, theirs, mine = await _setup(db_session)
    db_session.add(UserIdentity(user_id=alice.id, platform="feishu", platform_user_id="ou_a"))
    other = await _another(db_session, bot)
    theirs.assignee_bot_id = other.id
    # 还没指派给谁的也不能自己揽下来。
    nobodys = await service.create(db_session, alice, title="订场地")
    await db_session.commit()
    before = (theirs.principal_user_id, theirs.start_mode, theirs.updated_at)

    result = await _use(
        client,
        app,
        "start_task",
        {"codes": [theirs.code, nobodys.code, mine.code]},
        task_id=turn.id,
        bot_id=bot.id,
        actor_id=alice.id,
        kind="cron",
    )
    *refused, started = result["results"]
    assert [r["code"] for r in refused] == [theirs.code, nobodys.code]
    for one in refused:
        assert one["started"] is False and "没有指派给你" in one["reason"]
    assert started["started"] is True  # 同一次里自己的照样领
    await db_session.refresh(theirs)
    assert (theirs.assignee_bot_id, theirs.status, theirs.claimed_at) == (other.id, "todo", None)
    assert (theirs.principal_user_id, theirs.start_mode, theirs.updated_at) == before
    await db_session.refresh(nobodys)
    assert (nobodys.assignee_bot_id, nobodys.status) == (None, "todo")
    assert await _codes_started(db_session) == {mine.code}


async def test_one_call_starts_at_most_five_tasks(
    client: httpx.AsyncClient, app: FastAPI, db_session: AsyncSession
) -> None:
    """「把我的任务都做了」不能一下子开几十轮；同一个编号写两遍只算一件。"""
    bot, alice, turn, first, second = await _setup(db_session)
    db_session.add(UserIdentity(user_id=alice.id, platform="feishu", platform_user_id="ou_a"))
    more = [
        await service.create(
            db_session, alice, title=f"第 {n} 件", assignee=service.Assignee("bot", bot.id)
        )
        for n in range(3, 7)
    ]
    await db_session.commit()
    codes = [first.code, second.code, *(row.code for row in more)]
    assert len(codes) == tools.START_LIMIT + 1

    result = await _use(
        client,
        app,
        "start_task",
        {"codes": [codes[0], *codes]},
        task_id=turn.id,
        bot_id=bot.id,
        actor_id=alice.id,
    )
    assert [(r["code"], r["started"]) for r in result["results"]] == [(c, True) for c in codes[:5]]
    assert await _codes_started(db_session) == set(codes[:5])
    await db_session.refresh(more[-1])
    assert more[-1].status == "todo" and more[-1].claimed_at is None


async def test_nothing_starts_when_nobody_can_be_named_as_the_one_asking(
    client: httpx.AsyncClient, app: FastAPI, db_session: AsyncSession
) -> None:
    bot, alice, turn, first, _ = await _setup(db_session)
    db_session.add(UserIdentity(user_id=alice.id, platform="feishu", platform_user_id="ou_a"))
    await db_session.commit()

    async def start(actor_id: Any) -> dict[str, Any]:
        return await _use(
            client,
            app,
            "start_task",
            {"codes": [first.code]},
            task_id=turn.id,
            bot_id=bot.id,
            actor_id=actor_id,
        )

    assert (await start(None))["error"] == "actor_unknown"
    # 停用的成员也不能再以他的身份开工。
    alice.status = "disabled"
    await db_session.commit()
    assert (await start(alice.id))["error"] == "actor_unknown"
    assert await _codes_started(db_session) == set()
    await db_session.refresh(first)
    assert first.status == "todo" and first.claimed_at is None

    alice.status = "active"
    await db_session.commit()
    assert (await start(alice.id))["results"][0]["started"] is True


async def test_open_lists_everything_the_employee_still_has(
    client: httpx.AsyncClient, app: FastAPI, db_session: AsyncSession
) -> None:
    bot, alice, turn, _, _ = await _setup(db_session)
    other = await _another(db_session, bot)
    hers = {"assignee_bot_id": bot.id, "principal_user_id": alice.id, "claimed_at": utcnow()}
    rows = {
        name: WorkTask(title=name, **{**hers, **extra})
        for name, extra in {
            "在做": {"status": "in_progress"},
            "等人": {
                "status": "waiting",
                "waiting_on": {"kind": "human", "user_id": str(alice.id), "human_text": "等确认"},
            },
            "等子任务": {"status": "waiting", "waiting_on": {"kind": "task", "codes": ["T-1"]}},
            "待验收": {"status": "review"},
            "做完了": {"status": "done"},
            "取消了": {"status": "cancelled"},
            "别人在做": {"status": "in_progress", "assignee_bot_id": other.id},
        }.items()
    }
    db_session.add_all(rows.values())
    await db_session.commit()

    async def listed(**args: str) -> dict[str, str]:
        found = await _use(
            client,
            app,
            "list_my_tasks",
            args,
            task_id=turn.id,
            bot_id=bot.id,
            actor_id=alice.id,
        )
        return {t["title"]: t["status"] for t in found["tasks"]}

    not_started = {"查上周退货率": "todo", "整理退款原因": "todo"}
    assert await listed(status="open") == {
        **not_started,
        "在做": "in_progress",
        "等人": "waiting",
        "等子任务": "waiting",
        "待验收": "review",
    }
    # 默认只列等着领的：在做的混进来，会被它再领一遍。
    assert await listed() == not_started
