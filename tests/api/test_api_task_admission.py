"""发起 API 任务时不该接的当场拒绝：返回说得清的错误，不建任务，会话里也不出现「发起」那句。

同一位员工的两种发起方式（自己的令牌、业务系统代他发起）各走一遍；原因消除后同样的请求照常受理，
证明拦下来的就是那一个原因。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from coreman.core.api_tasks import tokens
from coreman.core.db.models import (
    ApiTask,
    Bot,
    BotAllowedUser,
    InboundEvent,
    OutboxItem,
    PersonalAccessToken,
    Task,
    User,
    UserIdentity,
)
from tests.api.conftest import login_existing
from tests.api.test_api_task_clients_api import _setup


@pytest.fixture(params=["token", "client"])
async def caller(request, client, db_session):  # type: ignore[no-untyped-def]
    bot = await _setup(client, db_session)
    member = await db_session.scalar(select(User).where(User.login_name == "u-alice"))
    if request.param == "token":
        minted = await tokens.mint(db_session, member, name="脚本", bot_ids=[bot.id], days=30)
        await db_session.commit()
        client.auth = None
        path, who = "/api/infra/tasks", {}
        headers = {"Authorization": f"Bearer {minted.plaintext}"}
    else:
        path, who, headers = "/api/infra/tasks/run", {"user": "alice"}, {}

    async def start(prompt: str = "整理今天的告警"):  # type: ignore[no-untyped-def]
        body = {**who, "bot_key": "sales_bot", "prompt": prompt}
        return await client.post(path, json=body, headers=headers)

    return SimpleNamespace(bot=bot, member=member, start=start)


async def _assert_refused(session, response, status: int, reason: str) -> None:  # type: ignore[no-untyped-def]
    assert response.status_code == status, response.text
    assert reason in response.json()["message"]
    for model in (ApiTask, Task, InboundEvent, OutboxItem):
        assert await session.scalar(select(func.count()).select_from(model)) == 0


async def test_disabled_employee_takes_no_api_tasks(caller, db_session):
    caller.bot.enabled = False
    await db_session.commit()
    await _assert_refused(db_session, await caller.start(), 409, "AI 员工已停用")
    caller.bot.enabled = True
    await db_session.commit()
    assert (await caller.start()).status_code == 202


async def test_only_feishu_employees_take_api_tasks(caller, db_session):
    # 调用方授权员工时只看员工在不在，授权了企微员工要到这里才拦下。
    caller.bot.platform = "wecom"
    await db_session.commit()
    await _assert_refused(db_session, await caller.start(), 422, "只支持飞书 AI 员工")
    caller.bot.platform = "feishu"
    await db_session.commit()
    assert (await caller.start()).status_code == 202


async def test_member_off_the_allowed_list_cannot_start(caller, db_session):
    other = await db_session.scalar(select(User).where(User.login_name == "u-bob"))
    db_session.add(BotAllowedUser(bot_id=caller.bot.id, user_id=other.id))
    await db_session.commit()
    await _assert_refused(db_session, await caller.start(), 403, "不在该 AI 员工的可用名单里")
    db_session.add(BotAllowedUser(bot_id=caller.bot.id, user_id=caller.member.id))
    await db_session.commit()
    assert (await caller.start()).status_code == 202


async def test_member_without_a_feishu_identity_is_told_so(caller, db_session):
    # 只在企微登录过的人也算没绑：拿企微的编号当飞书身份，后面发消息会全部失败。
    identity = await db_session.scalar(
        select(UserIdentity).where(UserIdentity.user_id == caller.member.id)
    )
    identity.platform = "wecom"
    await db_session.commit()
    await _assert_refused(db_session, await caller.start(), 409, "没有绑定飞书身份")
    identity.platform = "feishu"
    await db_session.commit()
    assert (await caller.start()).status_code == 202


@pytest.mark.parametrize("prompt", [" ", " \n\t\n "], ids=["space", "blank_lines"])
async def test_blank_prompt_starts_nothing(caller, db_session, prompt):
    await _assert_refused(db_session, await caller.start(prompt), 422, "prompt 须非空")


async def test_token_only_covers_feishu_employees_the_member_may_use(client, db_session):
    bot = await _setup(client, db_session)
    client.auth = None
    people = {u.login_name: u for u in await db_session.scalars(select(User))}
    ops = Bot(
        bot_key="ops_bot",
        platform="feishu",
        name="运维",
        created_by=bot.created_by,
        relay_server_id=bot.relay_server_id,
        model=bot.model,
        working_dir="/data/skills/ops_bot",
        credentials_enc=bot.credentials_enc,
    )
    db_session.add(ops)
    await db_session.flush()
    # 每位员工各看各的名单：进了运维的名单，不等于能用销售。
    db_session.add_all(
        [
            BotAllowedUser(bot_id=bot.id, user_id=people["u-bob"].id),
            BotAllowedUser(bot_id=ops.id, user_id=people["u-alice"].id),
        ]
    )
    await db_session.commit()
    body = {"name": "脚本", "bot_ids": [str(bot.id)], "days": 30}

    await login_existing(client, db_session, people["u-alice"])
    # 候选里不出现；绕过页面直接提交编号也建不了。
    offered = (await client.get("/api/me/api-token-bots")).json()["data"]
    assert [o["bot_key"] for o in offered] == ["ops_bot"]
    # 夹在能用的后面一起选也不行。
    for bot_ids in ([str(bot.id)], [str(ops.id), str(bot.id)]):
        denied = await client.post("/api/me/api-tokens", json={**body, "bot_ids": bot_ids})
        assert denied.status_code == 403 and "「销售」的可用名单" in denied.json()["message"]
    assert await db_session.scalar(select(PersonalAccessToken.id)) is None

    await login_existing(client, db_session, people["u-bob"])
    offered = (await client.get("/api/me/api-token-bots")).json()["data"]
    assert [o["bot_key"] for o in offered] == ["sales_bot"]
    assert (await client.post("/api/me/api-tokens", json=body)).status_code == 201
    bot.platform = "wecom"
    await db_session.commit()
    wecom = await client.post("/api/me/api-tokens", json=body)
    assert wecom.status_code == 422 and "飞书" in wecom.json()["message"]
