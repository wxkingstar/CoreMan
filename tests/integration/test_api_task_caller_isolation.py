"""request_id 与同内容去重都只在发起方自己名下算：撞上别人的单号、别人的内容，各办各的。"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks import service, tokens
from coreman.core.api_tasks.tokens import TokenError
from coreman.core.db.models import (
    ApiClient,
    ApiClientGroupRoute,
    Bot,
    User,
    UserIdentity,
    UserReached,
)
from tests.integration.test_api_task_client_groups import GROUP
from tests.integration.test_api_task_client_groups import _create as create_in_group
from tests.integration.test_api_task_client_groups import _setup as group_setup
from tests.integration.test_api_task_clients import _create as create_as_client
from tests.integration.test_api_task_clients import _setup as client_setup
from tests.integration.test_api_tasks import _create as create_with_token
from tests.integration.test_api_tasks import _setup as token_setup


async def _another_client(session: AsyncSession, bot: Bot) -> ApiClient:
    """第二个业务系统，也能驱动同一位 AI 员工。"""
    client = ApiClient(
        app_key="helpdesk", name="客服工单", scopes=["tasks"], bot_ids=[bot.id], secret_enc="x"
    )
    session.add(client)
    await session.commit()
    return client


async def test_two_clients_may_use_the_same_request_id(db_session: AsyncSession) -> None:
    bot, _, intake = await client_setup(db_session)
    helpdesk = await _another_client(db_session, bot)
    first, created = await create_as_client(db_session, intake, request_id="form-1")
    second, also_created = await create_as_client(db_session, helpdesk, request_id="form-1")
    assert created and also_created and first.id != second.id
    assert (first.client_key, second.client_key) == ("intake", "helpdesk")
    # 各自重试，各自拿回自己的任务。
    for client, mine in ((intake, first), (helpdesk, second)):
        again, created = await create_as_client(db_session, client, request_id="form-1")
        assert not created and again.id == mine.id


async def test_another_clients_request_id_does_not_block_different_content(
    db_session: AsyncSession,
) -> None:
    bot, _, intake = await client_setup(db_session)
    helpdesk = await _another_client(db_session, bot)
    await create_as_client(db_session, intake, request_id="form-1", prompt="录入报名表")
    # 单号撞上了、内容不同：不能按「request_id 已用于内容不同的任务」拒绝。
    row, created = await create_as_client(
        db_session, helpdesk, request_id="form-1", prompt="查退款进度"
    )
    assert created and (row.client_key, row.prompt) == ("helpdesk", "查退款进度")
    with pytest.raises(TokenError) as own:
        await create_as_client(db_session, helpdesk, request_id="form-1", prompt="又换了内容")
    assert own.value.status == 409


async def test_same_content_from_two_clients_is_not_merged(db_session: AsyncSession) -> None:
    bot, _, intake = await client_setup(db_session)
    helpdesk = await _another_client(db_session, bot)
    first, _ = await create_as_client(db_session, intake)
    second, created = await create_as_client(db_session, helpdesk)
    assert created and second.id != first.id and second.client_key == "helpdesk"
    # 自己名下没结束的同样内容照旧合并到自己那条。
    again, created = await create_as_client(db_session, helpdesk)
    assert not created and again.id == second.id


@pytest.mark.parametrize("request_id", ["alert-1", None])
async def test_clients_sharing_a_group_and_service_account_stay_apart(
    db_session: AsyncSession, request_id: str | None
) -> None:
    """群承接的执行身份是配置里的服务账号：两个系统共用一个时，更容易整份内容都一样。"""
    bot, svc, monitor = await group_setup(db_session)
    helpdesk = await _another_client(db_session, bot)
    db_session.add(
        ApiClientGroupRoute(
            client_key=helpdesk.app_key, bot_id=bot.id, chat_id=GROUP, service_user_id=svc.id
        )
    )
    await db_session.commit()
    first, _ = await create_in_group(db_session, monitor, request_id=request_id)
    second, created = await create_in_group(db_session, helpdesk, request_id=request_id)
    assert created and first.id != second.id
    assert (first.client_key, second.client_key) == ("monitor", "helpdesk")
    assert first.user_id == second.user_id == svc.id


async def test_two_tokens_may_use_the_same_request_id(db_session: AsyncSession) -> None:
    bot, owner, script = await token_setup(db_session)
    colleague = User(login_name="ls", display_name="李四", email="ls@example.test")
    db_session.add(colleague)
    await db_session.flush()
    db_session.add_all(
        [
            UserIdentity(user_id=colleague.id, platform="feishu", platform_user_id="ls"),
            UserReached(bot_id=bot.id, user_id=colleague.id, platform_chat_id="p2p-ls"),
        ]
    )
    other = await tokens.mint(db_session, owner, name="另一个脚本", bot_ids=[bot.id], days=30)
    theirs = await tokens.mint(db_session, colleague, name="脚本", bot_ids=[bot.id], days=30)
    await db_session.commit()
    first, _ = await create_with_token(db_session, script, owner, request_id="daily-1")
    # 同一个人的另一枚令牌、同事的令牌：都是新任务，不会拿到第一枚令牌的任务与结果。
    second, created = await create_with_token(db_session, other, owner, request_id="daily-1")
    third, also_created = await create_with_token(
        db_session, theirs, colleague, request_id="daily-1"
    )
    assert created and also_created and len({first.id, second.id, third.id}) == 3
    assert (third.user_id, third.chat_id) == (colleague.id, "p2p-ls")
    assert (await service.view(db_session, third))["status"] == "queued"
    again, created = await create_with_token(db_session, theirs, colleague, request_id="daily-1")
    assert not created and again.id == third.id


async def test_another_tokens_request_id_does_not_block_different_content(
    db_session: AsyncSession,
) -> None:
    bot, owner, script = await token_setup(db_session)
    other = await tokens.mint(db_session, owner, name="另一个脚本", bot_ids=[bot.id], days=30)
    await db_session.commit()
    await create_with_token(db_session, script, owner, request_id="daily-1", prompt="整理告警")
    row, created = await create_with_token(
        db_session, other, owner, request_id="daily-1", prompt="汇总日报"
    )
    assert created and (row.token_id, row.prompt) == (other.row.id, "汇总日报")
