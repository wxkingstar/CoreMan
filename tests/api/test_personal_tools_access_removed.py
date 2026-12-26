"""员工停用、本人被移出可用名单之后，已经在跑的一轮和定时任务马上不能再以他的身份读写。

凭据在变动之前就签好了，有效期还长：每次调用都要按当下的状态重新判断。
"""

from __future__ import annotations

import copy
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
import respx

from coreman.core.db.models import (
    Bot,
    BotAllowedUser,
    BotMember,
    CronJob,
    InboundEvent,
    User,
    UserReached,
)
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_personal import policy as feishu_policy
from coreman.core.wecom_personal import policy as wecom_policy
from coreman.runtime.scheduler.cron import run_tick
from tests.api import test_feishu_group_docs as docs
from tests.api import test_feishu_personal as feishu
from tests.api import test_wecom_personal as wecom
from tests.api.test_personal_schedules import claim, personal_job

LIST_TOOLS = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
CHANGES = ["bot_disabled", "removed_from_the_list", "still_on_the_list"]


async def apply(session: Any, change: str, bot: Any, user: Any) -> None:
    if change == "bot_disabled":
        bot.enabled = False
    elif change == "owner_disabled":
        user.status = "disabled"
    else:
        colleague = User(login_name="colleague", display_name="同事", source="sync")
        session.add(colleague)
        await session.flush()
        session.add(BotAllowedUser(bot_id=bot.id, user_id=colleague.id))
        if change == "still_on_the_list":
            session.add(BotAllowedUser(bot_id=bot.id, user_id=user.id))
        else:
            # 名单各管各的：他在别的员工那里还有名额，不算这个员工的。
            other = Bot(
                id=uuid.uuid4(),
                bot_key="another_bot",
                platform=bot.platform,
                name="另一个员工",
                created_by=bot.created_by,
                model=bot.model,
                working_dir="/data/skills/another_bot",
                credentials_enc="enc:v1:x",
            )
            session.add(other)
            await session.flush()
            session.add(BotAllowedUser(bot_id=other.id, user_id=user.id))
    await session.commit()


async def status(client: Any, url: str, auth: dict[str, str]) -> int:
    # 不登记任何路由：放行了也不该去碰飞书或企业微信。
    with respx.mock:
        response = await client.post(url, headers=auth, json=LIST_TOOLS)
    if response.status_code == 200:
        assert "tools" in response.json()["result"]
    return response.status_code


@pytest.mark.parametrize("change", CHANGES)
@pytest.mark.parametrize("platform", ["feishu", "wecom"])
async def test_a_private_turn_loses_personal_tools(client, app, db_session, platform, change):
    kit = feishu if platform == "feishu" else wecom
    bot, user, task = await kit.setup(db_session, app)
    auth = await kit.headers(app, task, user)
    assert await status(client, kit.URL, auth) == 200
    await apply(db_session, change, bot, user)
    expected = 200 if change == "still_on_the_list" else 403
    assert await status(client, kit.URL, auth) == expected


@pytest.mark.parametrize("change", [*CHANGES, "owner_disabled"])
@pytest.mark.parametrize("platform", ["feishu", "wecom"])
async def test_a_running_schedule_loses_personal_tools(
    client, app, db_session, db_engine, platform, change
):
    kit = feishu if platform == "feishu" else wecom
    policy = feishu_policy if platform == "feishu" else wecom_policy
    bot, user, _ = await kit.setup(db_session, app)
    chat_id = "oc_private" if platform == "feishu" else wecom.SENDER
    db_session.add(BotMember(bot_id=bot.id, user_id=user.id))
    db_session.add(UserReached(bot_id=bot.id, user_id=user.id, platform_chat_id=chat_id))
    if platform == "feishu":
        row = await feishu.grant(db_session, app, bot, user)
        job = personal_job(bot, user)
        ttl = {"ttl_seconds": 1800}
    else:
        row = await wecom.bind(db_session, app, user)
        job = CronJob(
            bot_id=bot.id,
            created_by=user.id,
            name="待办汇总",
            cron_expression="* * * * *",
            prompt="汇总我的待办",
            next_run_at=datetime.now(UTC),
        )
        ttl = {}
    db_session.add(job)
    await db_session.commit()
    await run_tick(make_session_factory(db_engine), job.next_run_at)
    task = await claim(db_session)
    token = policy.issue_capability(
        app.state.cipher,
        task_id=task.id,
        user_id=str(user.id),
        context_epoch=row.context_epoch,
        base_session_id=None,
        **ttl,
    )
    auth = {"Authorization": "Bearer " + token}
    assert await status(client, kit.URL, auth) == 200
    await apply(db_session, change, bot, user)
    expected = 200 if change == "still_on_the_list" else 403
    assert await status(client, kit.URL, auth) == expected


@pytest.mark.parametrize("change", CHANGES)
async def test_a_group_document_is_no_longer_read_as_the_asker(client, app, db_session, change):
    bot, user, task = await docs.group(db_session, app)
    await docs.connected(db_session, app, bot, user)
    auth = await docs.headers(app, task)
    await apply(db_session, change, bot, user)
    # 本群看不到这篇文档，只有以提问人本人身份才读得到。
    with respx.mock(assert_all_called=False) as mock:
        docs.tenant(mock)
        docs.permissions(mock)
        fetched = docs.user_fetch(mock)
        response = await client.post(
            docs.URL, headers=auth, json=docs.rpc("feishu_doc_read", {"url": docs.DOC})
        )
    if change == "still_on_the_list":
        out = docs.value(response)
        assert out["read_as"] == "requester" and out["content"] == "# 方案"
        return
    assert not fetched.called and "# 方案" not in response.text
    if change == "bot_disabled":
        assert response.status_code == 403
    else:
        assert docs.value(response)["error"] == "no_access"


async def test_a_turn_recorded_as_private_is_refused_if_the_message_came_from_a_group(
    client, app, db_session
):
    """落库的会话类型记错成私聊时，还有原始事件自己写的会话类型把关。"""
    _, user, task = await feishu.setup(db_session, app)
    auth = await feishu.headers(app, task, user)
    assert await status(client, feishu.URL, auth) == 200
    event = await db_session.get(InboundEvent, task.inbound_event_id)
    payload = copy.deepcopy(event.payload)
    payload["raw"]["event"]["message"]["chat_type"] = "group"
    event.payload = payload
    await db_session.commit()
    assert event.chat_type == "single"
    assert await status(client, feishu.URL, auth) == 403
