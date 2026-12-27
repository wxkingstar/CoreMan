"""业务系统发起的任务要出写操作确认卡时重新核对配置和名单；私聊里的卡只有发起人本人点才算。"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import delete, select

from coreman.core.db.models import (
    ApiClientGroupRoute,
    BotAllowedUser,
    InteractionState,
    OutboxItem,
    User,
    UserIdentity,
)
from tests.api.test_api_task_client_group_writes import group_turn
from tests.api.test_api_task_client_writes import api_turn
from tests.api.test_systems_write_confirm import (  # noqa: F401  fixture
    batch,
    draft,
    fake,
    posts,
    press,
    release,
    run_click,
    stage,
)


async def _no_card(client: Any, app: Any, db_session: Any, task: Any, user: Any) -> None:
    """再提一个写操作：当场拒绝，什么都没暂存，这一轮结束也没有卡发出去。"""
    (out,) = await stage(client, app, task, user, draft("SKU-1"))
    assert out.get("error") == "confirmation_unavailable", out
    assert await db_session.scalar(select(InteractionState)) is None
    assert not await release(app, task)
    assert await db_session.scalar(select(OutboxItem)) is None


async def _card(client: Any, app: Any, db_session: Any, task: Any, user: Any) -> OutboxItem:
    (out,) = await stage(client, app, task, user, draft("SKU-1"))
    assert out.get("status") == "pending_confirmation", out
    assert await release(app, task)
    return (await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "send"))).one()


@pytest.mark.parametrize("change", ["removed", "other_account", "other_chat"])
async def test_group_route_changed_mid_run_sends_no_card(
    client,
    app,
    db_session,
    fake,  # noqa: F811
    change,
) -> None:
    """任务已经在跑，管理员撤掉了群承接，或把它改绑到别的服务账号、别的群。"""
    _, svc, _, _, task, _ = await group_turn(db_session, app)
    route = await db_session.scalar(select(ApiClientGroupRoute))
    kept = {key: getattr(route, key) for key in ("client_key", "bot_id", "chat_id")}
    if change == "removed":
        await db_session.delete(route)
    elif change == "other_chat":
        route.chat_id = "oc_other"
    else:
        other = User(login_name="svc-other", display_name="另一个服务账号", source="service")
        db_session.add(other)
        await db_session.flush()
        route.service_user_id = other.id
    await db_session.commit()
    await _no_card(client, app, db_session, task, svc)

    # 配置恢复原样就照常出卡：上面拒绝的原因只有这一处配置。
    await db_session.execute(delete(ApiClientGroupRoute))
    db_session.add(ApiClientGroupRoute(**kept, service_user_id=svc.id))
    await db_session.commit()
    card = await _card(client, app, db_session, task, svc)
    assert card.target == {"chat_id": "oc_group"}


async def test_execution_account_no_longer_a_service_account_sends_no_card(
    client,
    app,
    db_session,
    fake,  # noqa: F811
) -> None:
    _, svc, _, _, task, _ = await group_turn(db_session, app)
    svc.source = "manual"
    await db_session.commit()
    await _no_card(client, app, db_session, task, svc)
    svc.source = "service"
    await db_session.commit()
    assert (await _card(client, app, db_session, task, svc)).target == {"chat_id": "oc_group"}


async def test_member_dropped_from_the_allowlist_mid_run_gets_no_card(
    client,
    app,
    db_session,
    fake,  # noqa: F811
) -> None:
    bot, user, task, _ = await api_turn(db_session, app)
    someone = User(login_name="someone", display_name="别的同事", source="manual")
    db_session.add(someone)
    await db_session.flush()
    # 名单非空且没有本人：他已经不能用这个 AI 员工了。
    db_session.add(BotAllowedUser(bot_id=bot.id, user_id=someone.id))
    await db_session.commit()
    await _no_card(client, app, db_session, task, user)
    db_session.add(BotAllowedUser(bot_id=bot.id, user_id=user.id))
    await db_session.commit()
    assert (await _card(client, app, db_session, task, user)).target == {"chat_id": "oc_private"}


async def test_a_known_colleague_cannot_answer_the_members_card(
    client,
    app,
    db_session,
    db_engine,
    fake,  # noqa: F811
) -> None:
    """点卡的是平台认得的另一位同事：既不执行，也不能替发起人取消；本人之后照样能确认。"""
    bot, user, task, _ = await api_turn(db_session, app)
    colleague = User(login_name="someone", display_name="别的同事", source="manual")
    db_session.add(colleague)
    await db_session.flush()
    db_session.add(
        UserIdentity(
            user_id=colleague.id,
            platform="feishu",
            platform_user_id="someone",
            open_id="ou_someone",
        )
    )
    await db_session.commit()
    await _card(client, app, db_session, task, user)
    state = await batch(db_session)
    for verb in ("confirm", "cancel"):
        pressed = await press(
            db_session, bot, task, state.id, verb, user_id="someone", open_id="ou_someone"
        )
        assert await run_click(db_session, db_engine, pressed) == "ignored"
        assert posts(fake) == [] and (await batch(db_session)).status == "open"
    own = await press(db_session, bot, task, state.id)
    assert await run_click(db_session, db_engine, own) == "systems_write_done"
    assert posts(fake) == ["/api/stock/documents"]
