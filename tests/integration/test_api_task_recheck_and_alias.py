"""API 任务排队期间情况变了：开跑前按此刻的权限复核，不该做的不做；以及群别名命令的拒绝与审计。"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import delete, select, update

from coreman.core.api_tasks import service
from coreman.core.bus import tasks
from coreman.core.chat import human_collaboration
from coreman.core.db.models import (
    Announcement,
    ApiClientGroupRoute,
    AuditLog,
    BotAllowedUser,
    BotConversationAlias,
    ChatLog,
    OutboxItem,
    RelayServer,
    Task,
    TaskStream,
    User,
    UserIdentity,
)
from coreman.core.timeutils import utcnow
from coreman.runtime.worker.chat import api
from tests.integration import test_api_task_client_groups as group_client
from tests.integration.test_api_tasks import _claim, _create, _run, _setup, _trigger_sent
from tests.integration.test_chat_handler import chat_task

# ---- 开跑前复核 ----


async def _assert_refused(session, fake, row, reason):  # type: ignore[no-untyped-def]
    """没请求模型；调用方查得到原因；承接会话里说一句没有执行。"""
    assert fake.requests == []
    view = await service.view(session, row)
    assert (view["status"], view["error_code"]) == ("failed", "api_unavailable")
    assert view["error_message"] == reason
    said = await session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"api-task:{row.id}:refused")
    )
    assert said.target == {"chat_id": row.chat_id}
    assert said.payload == {"markdown": f"这条 API 任务没有执行：{reason}"}


# 排队期间变了什么 → 调用方看到的原因。
CHANGED = {
    "member_disabled": "发起人账号不可用",
    "bootstrap_account": "发起人账号不可用",
    "bot_disabled": "AI 员工已停用",
    "bot_closed": "AI 员工已关闭「允许 API 驱动」",
    "token_without_bot": "AI 员工已关闭「允许 API 驱动」",
    "off_the_list": "发起人不在 AI 员工的可用名单里",
    "identity_moved": "发起人的飞书身份已变更",
    "identity_removed": "发起人的飞书身份已变更",
    "runtime_disabled": "AI 员工的运行时不可用",
    "announced": "平台维护中。今晚维护，稍后再试",
    "runtime_announced": "平台维护中。今晚维护，稍后再试",
}


@pytest.mark.parametrize("change", CHANGED)
async def test_task_is_not_run_when_things_changed_while_it_was_queued(
    db_engine, db_session, change
):
    bot, owner, minted = await _setup(db_session)
    row, _ = await _create(db_session, minted, owner)
    await _trigger_sent(db_session, row)
    task = await _claim(db_session)
    other = await db_session.scalar(select(User).where(User.login_name == "creator"))
    notice = {"content": "今晚维护，稍后再试"}
    if change == "member_disabled":
        owner.status = "disabled"
    elif change == "bootstrap_account":
        # 引导账号只用来登录管理台，不能当执行身份。
        owner.source = "bootstrap"
    elif change == "bot_disabled":
        bot.enabled = False
    elif change == "bot_closed":
        bot.api_access = False
    elif change == "token_without_bot":
        minted.row.bot_ids = []
    elif change == "off_the_list":
        db_session.add(BotAllowedUser(bot_id=bot.id, user_id=other.id))
    elif change == "identity_moved":
        # 同一个飞书账号改绑到了别人身上：不能拿那个人的身份去做。
        await db_session.execute(
            update(UserIdentity)
            .where(UserIdentity.platform_user_id == "zs")
            .values(user_id=other.id)
        )
    elif change == "identity_removed":
        await db_session.execute(delete(UserIdentity).where(UserIdentity.user_id == owner.id))
    elif change == "runtime_disabled":
        (await db_session.get(RelayServer, bot.relay_server_id)).is_active = False
    elif change == "announced":
        db_session.add(Announcement(scope="bot", bot_id=bot.id, **notice))
    else:
        db_session.add(Announcement(scope="relay", relay_server_id=bot.relay_server_id, **notice))
    await db_session.commit()
    fake = await _run(db_engine, task)
    await _assert_refused(db_session, fake, row, CHANGED[change])


CLIENT_CHANGED = {
    "client_without_bot": "发起的业务系统不再允许驱动这个 AI 员工",
    "client_without_scope": "发起的业务系统已停用，或不再允许发起任务",
    "bot_disabled": "AI 员工已停用",
    "bot_closed": "AI 员工已关闭「允许 API 驱动」",
    "service_disabled": "承接配置的服务账号不可用",
    "not_a_service_account": "承接配置的服务账号不可用",
    "route_moved": "调用方的承接配置已删除或已改绑别的服务账号",
}


@pytest.mark.parametrize("change", CLIENT_CHANGED)
async def test_group_delivery_is_not_run_when_things_changed_while_it_was_queued(
    db_engine, db_session, change
):
    bot, svc, client = await group_client._setup(db_session)
    row, _ = await group_client._create(db_session, client)
    await _trigger_sent(db_session, row)
    task = await _claim(db_session)
    if change == "client_without_bot":
        client.bot_ids = []
    elif change == "client_without_scope":
        client.scopes = []
    elif change == "bot_disabled":
        bot.enabled = False
    elif change == "bot_closed":
        bot.api_access = False
    elif change == "service_disabled":
        svc.status = "disabled"
    elif change == "not_a_service_account":
        svc.source = "sync"
    else:
        another = User(login_name="svc-2", display_name="另一个服务账号", source="service")
        db_session.add(another)
        await db_session.flush()
        route = await db_session.scalar(select(ApiClientGroupRoute))
        route.service_user_id = another.id
    await db_session.commit()
    fake = await _run(db_engine, task)
    await _assert_refused(db_session, fake, row, CLIENT_CHANGED[change])


@pytest.mark.parametrize("change", ["unbound", "moved"])
async def test_group_task_is_not_run_after_its_alias_left_the_group(db_engine, db_session, change):
    bot, owner, minted = await _setup(db_session)
    alias = BotConversationAlias(bot_id=bot.id, alias="值班", chat_id="oc_old")
    db_session.add(alias)
    await db_session.commit()
    # 发起人一直在群里：拦下来的只能是别名本身。
    with patch.object(human_collaboration, "in_group", new=AsyncMock(return_value=True)):
        row, _ = await _create(
            db_session, minted, owner, conversation={"target": "chat", "alias": "值班"}
        )
        await _trigger_sent(db_session, row)
        task = await _claim(db_session)
        if change == "unbound":
            await db_session.delete(alias)
        else:
            alias.chat_id = "oc_new"
        await db_session.commit()
        fake = await _run(db_engine, task)
    assert row.chat_id == "oc_old"
    await _assert_refused(db_session, fake, row, "群别名「值班」已解绑")


async def test_turn_runs_anyway_once_the_trigger_has_been_waited_for_long_enough(
    db_engine, db_session
):
    """触发消息一直停在待发（比如网关长时间不在）：等满次数后照常开轮，不会永远放回队列。"""
    _, owner, minted = await _setup(db_session)
    row, _ = await _create(db_session, minted, owner)
    # 每次认领加一：下一次认领是第 WAIT-1 次，还差一次。
    await db_session.execute(
        update(Task).where(Task.id == row.task_id).values(attempts=api.TRIGGER_WAIT_ATTEMPTS - 2)
    )
    await db_session.commit()
    task = await _claim(db_session)
    fake = await _run(db_engine, task)
    waiting = await db_session.get(Task, task.id, populate_existing=True)
    assert fake.requests == [] and waiting.status == "queued"
    waiting.run_after = utcnow()
    await db_session.commit()
    again = await _claim(db_session)
    assert again.id == task.id and again.attempts == api.TRIGGER_WAIT_ATTEMPTS
    fake = await _run(db_engine, again)
    assert len(fake.requests) == 1
    trigger = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"api-task:{row.id}:trigger")
    )
    assert trigger.status == "pending"
    assert (await service.view(db_session, row))["status"] == "succeeded"


# ---- 群别名命令 ----


async def _say(  # type: ignore[no-untyped-def]
    db_engine, db_session, bot, text, *, sender="zs", chat_type="group", chat_id="oc_g"
):
    """在飞书里发一句命令，返回 AI 员工的回话；命令不进模型。"""
    task = await chat_task(
        db_session, bot, text, sender=sender, chat_type=chat_type, chat_id=chat_id
    )
    fake = await _run(db_engine, task)
    assert fake.requests == []
    done = await tasks.get(db_session, task.id)
    await db_session.refresh(done)
    assert done.status == "succeeded" and done.result == {"command": "api_alias"}
    return await db_session.scalar(
        select(TaskStream.final_text).where(TaskStream.task_id == task.id)
    )


async def _aliases(session) -> list[tuple[str, str]]:  # type: ignore[no-untyped-def]
    rows = await session.execute(
        select(BotConversationAlias.alias, BotConversationAlias.chat_id).order_by(
            BotConversationAlias.chat_id
        )
    )
    return [tuple(r) for r in rows]


async def _audits(session) -> list[AuditLog]:  # type: ignore[no-untyped-def]
    return list(
        await session.scalars(
            select(AuditLog).where(AuditLog.action.like("bot.api_alias.%")).order_by(AuditLog.id)
        )
    )


@pytest.mark.parametrize(
    ("said", "where", "answer"),
    [
        ("/api 绑定 订单", {"chat_type": "single", "chat_id": "p2p-zs"}, "群别名只能在群里绑定"),
        ("/api 绑定 订单", {"sender": "stranger"}, "没能确认你的身份，不能设置群别名"),
        ("/api 绑定 订单 异常", {}, "别名「订单 异常」不合法"),
        ("/api 解绑", {}, "本群还没有别名，不需要解绑"),
        ("/api", {}, "本群还没有别名"),
        ("/api 绑定 值班", {}, "别名「值班」已被另一个群使用，请换一个"),
    ],
    ids=["private_chat", "stranger", "bad_name", "nothing_to_unbind", "show", "taken"],
)
async def test_alias_command_that_changes_nothing_says_why(
    db_engine, db_session, said, where, answer
):
    bot, _, _ = await _setup(db_session)
    db_session.add(BotConversationAlias(bot_id=bot.id, alias="值班", chat_id="oc_other"))
    await db_session.commit()
    reply = await _say(db_engine, db_session, bot, said, **where)
    assert reply.startswith(answer) and "已绑定" not in reply
    # 别的群的别名原样还在，这个群没有绑上，也没有留下「绑过」的记录。
    assert await _aliases(db_session) == [("值班", "oc_other")]
    assert await _audits(db_session) == []


async def test_stranger_cannot_remove_an_alias(db_engine, db_session):
    bot, _, _ = await _setup(db_session)
    db_session.add(BotConversationAlias(bot_id=bot.id, alias="值班", chat_id="oc_g"))
    await db_session.commit()
    reply = await _say(db_engine, db_session, bot, "/api 解绑", sender="stranger")
    assert reply == "没能确认你的身份，不能设置群别名。"
    assert await _aliases(db_session) == [("值班", "oc_g")] and await _audits(db_session) == []


async def test_alias_changes_are_audited_with_who_and_where(db_engine, db_session):
    bot, owner, _ = await _setup(db_session)
    assert "已绑定" in await _say(db_engine, db_session, bot, "/api 绑定 订单")
    assert await db_session.scalar(select(BotConversationAlias.created_by)) == owner.id
    shown = await _say(db_engine, db_session, bot, "/api")
    # 只查看：说现在叫什么、怎么用；API 开着时不提醒去开。
    assert shown.startswith("本群的别名是「订单」。") and "/api 解绑" in shown
    assert "提醒：" not in shown
    assert "已解绑别名「订单」" in await _say(db_engine, db_session, bot, "/api 解绑")
    assert await _aliases(db_session) == []
    assert [
        (a.action, a.actor_id, a.actor_login, a.target_type, a.target_id, a.diff)
        for a in await _audits(db_session)
    ] == [
        (action, owner.id, "zs", "bot", str(bot.id), {"alias": "订单", "chat_id": "oc_g"})
        for action in ("bot.api_alias.bind", "bot.api_alias.unbind")
    ]
    # 命令不算一轮对话。
    assert await db_session.scalar(select(ChatLog.id)) is None


async def test_binding_reminds_that_api_driving_is_still_off(db_engine, db_session):
    bot, _, _ = await _setup(db_session, api_access=False)
    reply = await _say(db_engine, db_session, bot, "/api 绑定 订单")
    assert "已绑定" in reply and "我还没有开启「允许 API 驱动」" in reply
    assert await _aliases(db_session) == [("订单", "oc_g")]
    shown = await _say(db_engine, db_session, bot, "/api")
    assert shown.startswith("本群的别名是「订单」。") and "我还没有开启「允许 API 驱动」" in shown


async def test_alias_command_is_an_ordinary_message_outside_feishu(db_engine, db_session):
    """只有飞书会话能承接 API 任务：企业微信里发同一句，照常交给模型，不绑别名。"""
    bot, _, _ = await _setup(db_session)
    bot.platform = "wecom"
    await db_session.commit()
    task = await chat_task(
        db_session, bot, "/api 绑定 订单", sender="zs", chat_type="group", chat_id="oc_g"
    )
    fake = await _run(db_engine, task)
    assert len(fake.requests) == 1
    assert await _aliases(db_session) == [] and await _audits(db_session) == []
