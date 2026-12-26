"""做任务时派活：只能派给开着协作、启用着、代表人用得了的员工，找人时也只列这些，任务链最多三层。"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import (
    Bot,
    BotAllowedUser,
    PlatformApp,
    Task,
    User,
    UserIdentity,
    WorkTask,
)
from coreman.core.work_tasks import agent_tools, execute, service
from tests.integration.test_work_task_subtasks import BASE, _fresh, _setup


async def _employee(session: AsyncSession, like: Bot, key: str, name: str, **over: Any) -> Bot:
    fields: dict[str, Any] = {
        "bot_key": key,
        "platform": "feishu",
        "name": name,
        "created_by": like.created_by,
        "relay_server_id": like.relay_server_id,
        "model": like.model,
        "working_dir": f"/data/skills/{key}",
        "credentials_enc": like.credentials_enc,
        "env_vars_enc": like.env_vars_enc,
    }
    bot = Bot(**{**fields, **over})
    session.add(bot)
    await session.flush()
    return bot


async def _assistant(session: AsyncSession, like: Bot, owner: User) -> Bot:
    app = PlatformApp(
        platform="feishu",
        name="个人助理",
        capabilities=["assistant"],
        app_id="cli_example",
        secret_enc="x",
    )
    session.add(app)
    await session.flush()
    return await _employee(
        session,
        like,
        "assistant_bot",
        "助理",
        kind="assistant",
        owner_id=owner.id,
        platform_app_id=app.id,
        assistant_state="active",
    )


async def _colleague(session: AsyncSession, name: str, **over: Any) -> User:
    user = User(
        **{"login_name": name, "display_name": name, "email": f"{name}@example.test", **over}
    )
    session.add(user)
    await session.flush()
    session.add(UserIdentity(user_id=user.id, platform="feishu", platform_user_id=f"ou_{name}"))
    return user


async def _use(
    session: AsyncSession, row: WorkTask, me: Bot, turn: Task, name: str, args: dict[str, Any]
) -> dict[str, Any]:
    made = await agent_tools.invoke(
        session, row, me, name, args, chat_task_id=turn.id, base_url=BASE
    )
    await session.commit()
    return made


def _work_for(bot: Bot, title: str = "查退货率", **more: Any) -> dict[str, Any]:
    return {
        "title": title,
        "brief": "按渠道拆开",
        "assignee": {"type": "bot", "id": str(bot.id)},
        **more,
    }


async def _counts(session: AsyncSession) -> tuple[int, int]:
    """任务几件、排了几轮。"""
    tasks_count = await session.scalar(select(func.count()).select_from(WorkTask))
    turns = await session.scalar(select(func.count()).select_from(Task))
    return int(tasks_count or 0), int(turns or 0)


@pytest.mark.parametrize(
    ("why", "said"),
    [
        ("closed", "「数据助手」没有开启接受其他 AI 员工的协作"),
        ("disabled", "不存在、已停用或不能接任务"),
        ("wecom", "不存在、已停用或不能接任务"),
        ("assistant", "不存在、已停用或不能接任务"),
        ("not for alice", "代表人不在「数据助手」的可用名单里"),
        ("nobody", "代表人不在「数据助手」的可用名单里"),
    ],
    ids=["closed", "disabled", "wecom", "assistant", "not for alice", "nobody"],
)
async def test_work_is_not_handed_to_an_employee_that_cannot_take_it(
    db_session: AsyncSession, why: str, said: str
) -> None:
    lead, helper, alice, parent, turn = await _setup(db_session)
    if why == "closed":
        helper.accept_bot_help = False
    elif why == "disabled":
        helper.enabled = False
    elif why == "wecom":
        helper.platform = "wecom"
    elif why == "assistant":
        helper = await _assistant(db_session, lead, alice)
    elif why == "nobody":
        # 代表人的账号删掉了：没有人的身份可用，不能当成谁都能用。
        parent.principal_user_id = None
    else:
        bob = await _colleague(db_session, "bob")
        db_session.add(BotAllowedUser(bot_id=helper.id, user_id=bob.id))
    await db_session.commit()
    before = await _counts(db_session)

    split = await _use(db_session, parent, lead, turn, "create_task", _work_for(helper))
    whole = await _use(
        db_session,
        parent,
        lead,
        turn,
        "handoff_task",
        {"to_bot_id": str(helper.id), "reason": "它更熟", "handoff": "背景与进度"},
    )
    for refused in (split, whole):
        # 不用停下来：换一位就行。
        assert (refused["error"], refused["stop"]) == ("invalid_arguments", False)
        assert said in refused["message"]
    # 没有多出子任务，也没有给谁排一轮；事情还在原来那位手上。
    assert await _counts(db_session) == before
    assert (await _fresh(db_session, parent)).assignee_bot_id == lead.id


async def test_the_person_whose_access_is_used_has_to_be_on_the_list(
    db_session: AsyncSession,
) -> None:
    """名单看的是这件活以谁的身份做：替 bob 做的看 bob，不看这件事的代表人 alice。"""
    lead, helper, alice, parent, turn = await _setup(db_session)
    bob = await _colleague(db_session, "bob")
    second = await _employee(db_session, lead, "second_bot", "财务助手")
    db_session.add(BotAllowedUser(bot_id=helper.id, user_id=alice.id))
    db_session.add(BotAllowedUser(bot_id=second.id, user_id=bob.id))
    await db_session.commit()
    asked = await _use(
        db_session,
        parent,
        lead,
        turn,
        "ask_human",
        {"question": "按哪个口径？", "context": "两种算法", "to_user_id": str(bob.id)},
    )
    question = await db_session.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))
    await execute.answer(
        db_session,
        question,
        bob,
        ask_id=question.ask["id"],
        option="other",
        text="按签收算",
        channel="feishu",
    )
    await db_session.commit()

    for person, args, fits, other in (
        (bob, {"on_behalf_of": str(bob.id)}, second, helper),
        (alice, {}, helper, second),
    ):
        refused = await _use(
            db_session, parent, lead, turn, "create_task", _work_for(other, **args)
        )
        assert refused["error"] == "invalid_arguments" and "可用名单" in refused["message"]
        made = await _use(db_session, parent, lead, turn, "create_task", _work_for(fits, **args))
        child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
        assert child.assignee_bot_id == fits.id
        assert child.principal_user_id == person.id


async def test_a_chain_of_tasks_goes_three_levels_down_and_no_further(
    db_session: AsyncSession,
) -> None:
    """一层层往下派：第三层还能派到，第三层的员工不能再拆、再问、再派给人，但能自己接着做。"""
    lead, helper, alice, parent, turn = await _setup(db_session)
    chain = [
        helper,
        await _employee(db_session, lead, "second_bot", "财务助手"),
        await _employee(db_session, lead, "third_bot", "仓储助手"),
    ]
    spare = await _employee(db_session, lead, "spare_bot", "客服助手")
    row, me = parent, lead
    for level, bot in enumerate(chain, start=1):
        made = await _use(db_session, row, me, turn, "create_task", _work_for(bot, f"第{level}层"))
        assert "code" in made, made
        child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
        assert child.parent_id == row.id
        row, me = child, bot

    before = await _counts(db_session)
    question = {"question": "按哪个口径？", "context": "两种算法"}
    by_hand = {
        "title": "去仓库盘点",
        "brief": "盘点样品",
        "assignee": {"type": "human", "id": str(alice.id)},
        "human_only": "要到现场盘点",
        "human_reason": "offline",
    }
    for name, args in (
        ("create_task", _work_for(spare)),
        ("create_task", by_hand),
        ("ask_human", question),
    ):
        refused = await _use(db_session, row, me, turn, name, args)
        assert (refused["error"], refused["stop"]) == ("refused", True), refused
        assert "任务链最多 3 层" in refused["message"]
    assert await _counts(db_session) == before
    assert (await _use(db_session, row, me, turn, "update_task", {"detail": "查到一半"}))["ok"]


async def test_looking_for_someone_lists_only_who_can_take_it(db_session: AsyncSession) -> None:
    lead, helper, alice, parent, turn = await _setup(db_session)
    helper.description = "拉订单、退货明细"
    await _employee(db_session, lead, "closed_bot", "没开协作", accept_bot_help=False)
    await _employee(db_session, lead, "off_bot", "停用的", enabled=False)
    await _employee(db_session, lead, "wecom_bot", "企微的", platform="wecom")
    await _assistant(db_session, lead, alice)
    bob = await _colleague(db_session, "bob")
    private = await _employee(db_session, lead, "private_bot", "只给 bob 用")
    db_session.add(BotAllowedUser(bot_id=private.id, user_id=bob.id))
    finance = await _employee(db_session, lead, "finance_bot", "财务助手")
    db_session.add(BotAllowedUser(bot_id=finance.id, user_id=alice.id))
    await db_session.commit()

    async def found(row: WorkTask, me: Bot, **args: str) -> dict[str, Any]:
        return await _use(db_session, row, me, turn, "find_assignees", args)

    # 不写关键词：列出能派的员工（按名字排），不列同事。
    everyone = await found(parent, lead)
    assert {b["name"] for b in everyone["ai_employees"]} == {"数据助手", "财务助手"}
    assert everyone["people"] == []

    # 按名字、编号、职责都找得到。
    for query in ("数据", "DATA_BOT"):
        hits = (await found(parent, lead, query=query))["ai_employees"]
        assert [b["id"] for b in hits] == [str(helper.id)]
    by_duty = await found(parent, lead, query="退货")
    assert by_duty["ai_employees"] == [
        {"type": "bot", "id": str(helper.id), "name": "数据助手", "about": "拉订单、退货明细"}
    ]

    # 查到的编号能直接拿去派活；派过去以后，它往下找时看不到上级和自己（派回去会转圈）。
    picked = by_duty["ai_employees"][0]
    made = await _use(
        db_session,
        parent,
        lead,
        turn,
        "create_task",
        {**_work_for(helper), "assignee": {"type": picked["type"], "id": picked["id"]}},
    )
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    assert child.assignee_bot_id == helper.id
    below = await found(child, helper)
    assert [b["name"] for b in below["ai_employees"]] == ["财务助手"]
    # 再往下一层，隔了一级的上级也不列。
    made = await _use(db_session, child, helper, turn, "create_task", _work_for(finance))
    last = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    await _employee(db_session, lead, "spare_bot", "客服助手")
    below = await found(last, finance)
    assert [b["name"] for b in below["ai_employees"]] == ["客服助手"]


async def test_looking_for_a_colleague_gives_a_number_to_ask(db_session: AsyncSession) -> None:
    lead, _, _, parent, turn = await _setup(db_session)
    bob = await _colleague(db_session, "bob")
    await _colleague(db_session, "bobby", status="disabled")
    carol = await _colleague(db_session, "carol", display_name="小卡")
    await db_session.commit()
    found = await _use(db_session, parent, lead, turn, "find_assignees", {"query": "BOB"})
    assert found["people"] == [{"type": "human", "id": str(bob.id), "name": "bob"}]
    # 写显示的名字、写登录名都找得到。
    for query in ("小卡", "carol"):
        hits = await _use(db_session, parent, lead, turn, "find_assignees", {"query": query})
        assert [p["id"] for p in hits["people"]] == [str(carol.id)]
    asked = await _use(
        db_session,
        parent,
        lead,
        turn,
        "ask_human",
        {"question": "按哪个口径？", "context": "两种算法", "to_user_id": found["people"][0]["id"]},
    )
    question = await db_session.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))
    assert question.assignee_user_id == bob.id and service.ask_to(question) == bob.id
