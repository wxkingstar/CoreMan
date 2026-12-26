"""助理查事时用的工具从 MCP 入口走全程：「处理中」表情、派子任务与追问、预算、表情何时撤。"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import func, select

from coreman.core.assistants import jobs, settings
from coreman.core.assistants.approvals import marks
from coreman.core.assistants.kinds import HANDOVER_KIND, SUBTASK_KIND
from coreman.core.bus import tasks
from coreman.core.db.models import AssistantApproval, AssistantJob, AssistantMark, Task
from coreman.core.timeutils import utcnow
from tests.api.test_assistant_approval_gate import FEISHU, ok
from tests.api.test_assistant_dispatch_tools import owner_session
from tests.api.test_assistant_job_tools import SPAWN
from tests.api.test_assistant_tool_groups import call, platform_turn
from tests.api.test_feishu_personal import headers
from tests.integration.approval_helpers import message
from tests.integration.delivery_helpers import spend
from tests.integration.dispatch_helpers import QUESTION, target_bot
from tests.integration.job_helpers import reloaded, take

ASK = {"text": "那上上周呢？"}


async def mark(client: httpx.AsyncClient, auth: dict[str, str], **extra: Any) -> Any:
    """助理给李四的 om_2 打（或撤）表情；返回（工具结果, 发给飞书的请求）。"""
    reactions = f"{FEISHU}/im/v1/messages/om_2/reactions"
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{FEISHU}/im/v1/messages/mget").mock(
            return_value=ok({"items": [message("om_2")]})
        )
        mock.post(reactions).mock(return_value=ok({"reaction_id": "r_1"}))
        mock.delete(f"{reactions}/r_1").mock(return_value=ok({}))
        out = await call(client, auth, "assistant_mark_processing", {"message_id": "om_2", **extra})
        writes = [
            (one.request.method, one.request.url.path.removeprefix("/open-apis"))
            for one in mock.calls
            if one.request.method != "GET"
        ]
        bodies = [
            json.loads(one.request.content) for one in mock.calls if one.request.method == "POST"
        ]
    return out, writes, bodies


async def marked(session: Any) -> AssistantMark | None:
    found: AssistantMark | None = await session.scalar(
        select(AssistantMark).execution_options(populate_existing=True)
    )
    return found


async def finished(session: Any, bot: Any, job_id: str, result: str = "报价 3 万") -> AssistantJob:
    """子任务在途的那一轮跑完、写下结论。"""
    row = await session.get(AssistantJob, uuid.UUID(job_id), populate_existing=True)
    turn = await take(session, row.last_task_id)
    await tasks.finish(session, turn.id, status="succeeded")
    done = await jobs.complete(session, bot, row.id, task_id=turn.id, ok=True, result=result)
    assert done is not None and done.status == "done"
    await session.commit()
    return done


async def rounds(session: Any) -> int:
    return int(
        await session.scalar(select(func.count(Task.id)).where(Task.kind == SUBTASK_KIND)) or 0
    )


# 「处理中」表情 ----------------------------------------------------------------------------------


async def test_the_processing_mark_goes_straight_to_feishu_and_comes_off(
    client: httpx.AsyncClient, app: Any, db_session: Any
) -> None:
    """唯一不用审批的飞书写：无人在场的一轮里也当场打上、当场撤掉。"""
    bot, user, turn = await platform_turn(db_session, app, HANDOVER_KIND)
    auth = await headers(app, turn, user)
    out, writes, bodies = await mark(client, auth)
    assert out == {"status": "marked"}
    assert writes == [("POST", "/im/v1/messages/om_2/reactions")]
    assert bodies == [{"reaction_type": {"emoji_type": "OnIt"}}]
    row = await marked(db_session)
    assert row is not None and (row.bot_id, row.reaction_id, row.task_id) == (
        bot.id,
        "r_1",
        turn.id,
    )
    out, writes, _ = await mark(client, auth, done=True)
    assert out == {"status": "unmarked"}
    assert writes == [("DELETE", "/im/v1/messages/om_2/reactions/r_1")]
    assert await marked(db_session) is None
    assert await db_session.scalar(select(AssistantApproval.id)) is None


# 追问子任务 --------------------------------------------------------------------------------------


async def test_a_finished_job_can_be_asked_a_follow_up(
    client: httpx.AsyncClient, app: Any, db_session: Any
) -> None:
    bot, user, task = await owner_session(db_session, app)
    auth = await headers(app, task, user)
    job = (await call(client, auth, "assistant_spawn", SPAWN))["job"]
    await finished(db_session, bot, job["id"])
    out = await call(client, auth, "assistant_job_message", {"id": job["id"], **ASK})
    assert (out["job"]["id"], out["job"]["status"], out["job"]["rounds"]) == (
        job["id"],
        "queued",
        2,
    )
    row = await db_session.get(AssistantJob, uuid.UUID(job["id"]), populate_existing=True)
    assert row.message_enc == ASK["text"]
    # 第二轮真的排上了，在子任务自己的会话里跑，看得到前面的上下文。
    queued = await db_session.get(Task, row.last_task_id)
    assert (queued.kind, queued.status, queued.session_key) == (
        SUBTASK_KIND,
        "queued",
        row.session_key,
    )
    assert await rounds(db_session) == 2


async def test_the_daily_job_limit_is_told_to_the_assistant(
    client: httpx.AsyncClient, app: Any, db_session: Any
) -> None:
    bot, user, task = await owner_session(db_session, app)
    # 五分钟后的那一份：跑用例时正好过了所有者的午夜，「今天」也照样是满的。
    now = utcnow()
    db_session.add_all(
        AssistantJob(
            bot_id=bot.id,
            title_enc="查过的",
            brief_enc="查过了",
            status="done",
            session_key=f"oc_private#job:{index}",
            origin_session_key="oc_private",
            deadline_at=now,
            created_at=at,
            reported_at=now,
        )
        for at in (now, now + timedelta(minutes=5))
        for index in range(jobs.MAX_DAILY)
    )
    await db_session.commit()
    auth = await headers(app, task, user)
    full = await call(client, auth, "assistant_spawn", SPAWN)
    assert full["error"] == "daily_job_limit" and full.get("limit") == jobs.MAX_DAILY
    assert "明天" in full["hint"] and await rounds(db_session) == 0


# 每日轮次预算 ------------------------------------------------------------------------------------


async def spent(session: Any, bot: Any) -> None:
    """今天的轮次预算已经用完（正好过了午夜也一样）。"""
    prefs = await settings.get(session, bot.id)
    prefs.daily_turn_budget = 10
    for at in (utcnow(), utcnow() + timedelta(minutes=5)):
        await spend(session, bot, 10, at)


async def test_unattended_turns_cannot_keep_spawning_once_the_budget_is_spent(
    client: httpx.AsyncClient, app: Any, db_session: Any
) -> None:
    bot, user, turn = await platform_turn(db_session, app, HANDOVER_KIND)
    auth = await headers(app, turn, user)
    # 预算还有时派得出去；做完之后留着给下面追问。
    job = (await call(client, auth, "assistant_spawn", SPAWN))["job"]
    await finished(db_session, bot, job["id"])
    await spent(db_session, bot)
    refused = await call(client, auth, "assistant_spawn", SPAWN)
    assert refused["error"] == "daily_budget_exhausted" and "待跟进" in refused["hint"]
    again = await call(client, auth, "assistant_job_message", {"id": job["id"], **ASK})
    assert again["error"] == "daily_budget_exhausted"
    # 没有多出子任务，也没有多排一轮。
    assert await db_session.scalar(select(func.count(AssistantJob.id))) == 1
    row = await db_session.get(AssistantJob, uuid.UUID(job["id"]), populate_existing=True)
    assert (row.status, row.rounds) == ("done", 1) and await rounds(db_session) == 1


async def test_the_owner_in_person_is_not_held_back_by_the_budget(
    client: httpx.AsyncClient, app: Any, db_session: Any
) -> None:
    bot, user, task = await owner_session(db_session, app)
    await spent(db_session, bot)
    auth = await headers(app, task, user)
    job = (await call(client, auth, "assistant_spawn", SPAWN))["job"]
    assert job["status"] == "queued"
    await finished(db_session, bot, job["id"])
    out = await call(client, auth, "assistant_job_message", {"id": job["id"], **ASK})
    assert out["job"]["rounds"] == 2


# 表情跟着这件事走 --------------------------------------------------------------------------------


async def due(session: Any, bot: Any) -> list[str]:
    """平台这时候会撤掉哪些表情。"""
    found = [row.message_id for row in await marks.due(session, bot.id)]
    await session.commit()
    return found


@pytest.mark.parametrize("how", ["spawn", "message", "ask_bot"])
async def test_the_mark_stays_until_the_answer_is_handed_back(
    client: httpx.AsyncClient, app: Any, db_session: Any, how: str
) -> None:
    """同事看到「处理中」：把事交给子任务、追问或公共员工之后，这一轮结束了也还在查，不能先撤。"""
    bot, user, task = await owner_session(db_session, app)
    auth = await headers(app, task, user)
    if how == "message":
        earlier = (await call(client, auth, "assistant_spawn", SPAWN))["job"]
        await finished(db_session, bot, earlier["id"])
    assert (await mark(client, auth))[0] == {"status": "marked"}
    if how == "spawn":
        out = await call(client, auth, "assistant_spawn", SPAWN)
    elif how == "message":
        out = await call(client, auth, "assistant_job_message", {"id": earlier["id"], **ASK})
    else:
        await target_bot(db_session)
        out = await call(
            client, auth, "assistant_ask_bot", {"bot": "demo-bot", "question": QUESTION}
        )
    job_id = uuid.UUID(out["job"]["id"])
    await tasks.finish(db_session, task.id, status="succeeded")
    await db_session.commit()
    assert await due(db_session, bot) == []
    row = await marked(db_session)
    assert row is not None and row.job_id == job_id
    # 结论交回之后才轮到平台撤。
    job = await reloaded(db_session, await db_session.get(AssistantJob, job_id))
    job.reported_at = utcnow()
    await db_session.commit()
    assert await due(db_session, bot) == ["om_2"]
