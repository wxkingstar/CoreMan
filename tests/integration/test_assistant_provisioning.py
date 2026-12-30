"""开通：登记 → 开通卡片 → 本人点开通 → 建记录与密钥、选节点、建目录 → 飞书授权 → 才可用。"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from coreman.core.assistants import keys, lifecycle, provisioning, runtime
from coreman.core.db.models import (
    AssistantKey,
    AssistantLifecycle,
    AssistantRetiredDir,
    AssistantSettings,
    Bot,
    FeishuPersonalGrant,
    PlatformApp,
    Setting,
    UserIdentity,
)
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_personal import service as personal
from coreman.core.platforms.feishu import FeishuClient
from tests.integration import lifecycle_helpers
from tests.integration.lifecycle_helpers import (
    CHAT,
    CIPHER,
    OWNER_OPEN_ID,
    OWNER_PID,
    TENANT,
    FakeFeishuAuth,
    FakeMessenger,
    FakeNode,
    assistant_app,
    click_event,
    flow_of,
    member,
    message_event,
    pool_relay,
    tick,
)

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")


def install(monkeypatch: pytest.MonkeyPatch) -> tuple[FakeNode, FakeFeishuAuth]:
    """公共的替身之外，开通对节点的调用也落到同一个节点替身上。"""
    node, auth = lifecycle_helpers.install(monkeypatch)
    monkeypatch.setattr(provisioning, "call_agent", node)
    return node, auth


class Door:
    """开通的两个入口（私聊登记、点开通卡片），按网关的做法调用：认人只看事件里的发送人或操作人。

    网关本身（`AssistantInbound.on_unprovisioned`）的用例见 test_assistant_gateway_provisioning。
    """

    def __init__(self, factory: async_sessionmaker[AsyncSession], app_id: uuid.UUID) -> None:
        self.factory, self.app_id = factory, app_id

    async def accept(self, raw: dict[str, Any]) -> str | None:
        event = raw["event"]
        click = raw["header"]["event_type"] == "card.action.trigger"
        pid = event["operator"]["user_id"] if click else event["sender"]["sender_id"]["user_id"]
        async with self.factory() as session:
            user_id = await session.scalar(
                select(UserIdentity.user_id).where(
                    UserIdentity.platform == "feishu", UserIdentity.platform_user_id == pid
                )
            )
            if user_id is None:
                return None
            outcome: str | None = None
            if click:
                outcome = await provisioning.accept_offer(
                    session, app_id=self.app_id, owner_id=user_id, raw=raw
                )
            else:
                await provisioning.request_offer(
                    session, app_id=self.app_id, owner_id=user_id, platform_user_id=pid
                )
            await session.commit()
        return outcome


async def poll_now(session: AsyncSession) -> None:
    """跳过飞书要求的查询间隔（授权查询按真实时间限速）。"""
    await session.execute(update(FeishuPersonalGrant).values(next_poll_at=None))
    await session.commit()


async def offered(db_engine: AsyncEngine, db_session: AsyncSession):  # type: ignore[no-untyped-def]
    """张三私聊了助理应用、收到了开通卡片。"""
    app = await assistant_app(db_session)
    owner = await member(db_session)
    await pool_relay(db_session)
    await db_session.commit()
    inbound = Door(make_session_factory(db_engine), app.id)
    assert await inbound.accept(message_event()) is None
    messenger = FakeMessenger()
    await tick(make_session_factory(db_engine), messenger)
    return app, owner, inbound, messenger


async def test_the_whole_way_from_a_message_to_a_usable_assistant(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    node, auth = install(monkeypatch)
    app, owner, inbound, messenger = await offered(db_engine, db_session)
    factory = make_session_factory(db_engine)
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.step == "offered" and flow.offer_chat_id == CHAT
    token = messenger.token()
    # 令牌只存摘要。
    assert flow.offer_hash == lifecycle.token_hash(token) and token not in str(flow.offer_hash)
    assert await inbound.accept(click_event(token, flow.offer_message_id)) == "provision_started"
    await tick(factory, messenger)  # 建记录与密钥
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.step == "init_workspace" and flow.bot_id is not None
    bot = await db_session.get(Bot, flow.bot_id, populate_existing=True)
    assert bot is not None and bot.assistant_state == "provisioning" and bot.enabled
    assert bot.working_dir == f"/srv/pa/assistant-{bot.id.hex}"
    assert await runtime.turn_blocker(db_session, bot) == "provisioning"
    key = await db_session.get(AssistantKey, owner.id)
    assert key is not None and key.dek_enc and key.destroyed_at is None
    await tick(factory, messenger)  # 节点上建目录
    assert node.calls == [
        (
            "workspace-init",
            {
                "working_dir": bot.working_dir,
                "bot_id": str(bot.id),
                "content": node.calls[0][1]["content"],
            },
        )
    ]
    await tick(factory, messenger)  # 发起授权
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.step == "await_grant" and flow.issued == 1
    assert "一键授权" in str(messenger.cards[-1][1])
    await tick(factory, messenger, later=6)  # 还没点同意
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.step == "await_grant" and flow.finished_at is None
    # 授权完成之前不记身份：平台来源的轮次还用不了。
    assert await db_session.get(AssistantSettings, bot.id) is None
    auth.approve()
    await poll_now(db_session)
    await tick(factory, messenger, later=12)
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.outcome == "done" and flow.finished_at is not None
    bot = await db_session.get(Bot, bot.id, populate_existing=True)
    assert bot is not None and bot.assistant_state == "active"
    grant = await db_session.get(FeishuPersonalGrant, (bot.id, owner.id), populate_existing=True)
    assert grant is not None and grant.status == "connected" and grant.authorization_level == "all"
    assert grant.open_id == OWNER_OPEN_ID
    assert messenger.texts[-1][1] == provisioning.welcome_text()
    # 授权完成后，授权卡片换成没有按钮的。
    assert [card for _, card in messenger.updates] == [provisioning.granted_card()]
    assert "button" not in str(provisioning.granted_card())
    # 授权不代表同意盯消息，冷启动也要等本人打开开关。
    prefs = await db_session.get(AssistantSettings, bot.id, populate_existing=True)
    assert prefs is not None and not prefs.watch_enabled and prefs.cold_start_step is None
    assert prefs.cold_start_started_at is None and prefs.cold_start_next_at is None
    assert prefs.cold_start_done_at is None
    # 开通好的同时记下所有者的身份：点开通时飞书给的操作人、开通卡片所在的私聊。
    identity = await db_session.get(AssistantSettings, bot.id, populate_existing=True)
    assert identity is not None
    assert (
        identity.open_id,
        identity.tenant_key,
        identity.platform_user_id,
        identity.chat_id,
    ) == (OWNER_OPEN_ID, TENANT, OWNER_PID, CHAT)


async def test_a_card_can_be_used_once_by_its_owner_in_its_own_chat(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch)
    app, owner, inbound, messenger = await offered(db_engine, db_session)
    flow = await flow_of(db_session, owner.id)
    assert flow is not None
    token, message_id = messenger.token(), flow.offer_message_id
    assert message_id is not None
    # 转发出去的卡片是另一条消息；换了会话也不行；令牌不对不行。
    assert await inbound.accept(click_event(token, "om_forwarded")) == "provision_expired"
    assert await inbound.accept(click_event(token, message_id, chat_id="oc_group")) == (
        "provision_expired"
    )
    assert await inbound.accept(click_event("guess", message_id)) == "provision_expired"
    # 别人点：按点的人找他自己的流程，没有，作废。
    other = await member(db_session, login="lisi", pid="lisi")
    await db_session.commit()
    assert await inbound.accept(click_event(token, message_id, pid="lisi")) == "provision_expired"
    assert await flow_of(db_session, other.id) is None
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.step == "offered"
    assert await inbound.accept(click_event(token, message_id)) == "provision_started"
    # 点过即作废：重放不会再开一次。
    assert await inbound.accept(click_event(token, message_id)) == "provision_started"
    count = await db_session.scalar(select(func.count()).select_from(AssistantLifecycle))
    assert count == 1


async def test_an_expired_card_does_nothing_and_a_new_message_brings_a_new_one(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch)
    app, owner, inbound, messenger = await offered(db_engine, db_session)
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.offer_message_id is not None
    token, message_id = messenger.token(), flow.offer_message_id
    later = provisioning.OFFER_TTL.total_seconds() + 1
    await tick(make_session_factory(db_engine), messenger, later=later)
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.outcome == "expired" and flow.offer_hash is None
    assert await inbound.accept(click_event(token, message_id)) == "provision_expired"
    await inbound.accept(message_event())
    await tick(make_session_factory(db_engine), messenger, later=later)
    assert messenger.token() != token


async def test_messages_within_ten_minutes_do_not_resend_the_card(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch)
    app, owner, inbound, messenger = await offered(db_engine, db_session)
    for _ in range(3):
        await inbound.accept(message_event())
        await tick(make_session_factory(db_engine), messenger)
    assert len(messenger.cards) == 1


async def test_people_outside_the_scope_are_told_once(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch)
    app = await assistant_app(db_session)
    owner = await member(db_session)
    db_session.add(
        Setting(
            key="assistant_eligibility",
            value={"mode": "listed", "department_ids": [], "user_ids": []},
        )
    )
    await db_session.commit()
    inbound, messenger = Door(make_session_factory(db_engine), app.id), FakeMessenger()
    for _ in range(2):
        await inbound.accept(message_event())
        await tick(make_session_factory(db_engine), messenger)
    assert messenger.cards == []
    assert [text for _, text in messenger.texts] == [
        "你暂时不在个人助理的开通范围内，如需开通请联系管理员。"
    ]
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.outcome == "ineligible" and flow.error_code == "not_listed"


async def test_no_pool_runtime_retries_then_gives_up_without_leaving_anything(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch)
    app = await assistant_app(db_session)
    owner = await member(db_session)
    await db_session.commit()
    inbound, messenger = Door(make_session_factory(db_engine), app.id), FakeMessenger()
    factory = make_session_factory(db_engine)
    await inbound.accept(message_event())
    await tick(factory, messenger)
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.offer_message_id is not None
    await inbound.accept(click_event(messenger.token(), flow.offer_message_id))
    for attempt in range(lifecycle.PROVISION_MAX_ATTEMPTS):
        await tick(factory, messenger, later=700 * (attempt + 1))
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.outcome == "failed" and flow.error_code == "no_pool_runtime"
    assert await db_session.scalar(select(func.count()).select_from(Bot)) == 0
    assert await db_session.get(AssistantKey, owner.id) is None
    assert messenger.texts[-1][1] == provisioning.FAILURES["no_pool_runtime"]


async def test_a_node_that_stays_down_abandons_and_cleans_up(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    node, _ = install(monkeypatch)
    app, owner, inbound, messenger = await offered(db_engine, db_session)
    factory = make_session_factory(db_engine)
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.offer_message_id is not None
    await inbound.accept(click_event(messenger.token(), flow.offer_message_id))
    await tick(factory, messenger)
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.bot_id is not None
    bot_id = flow.bot_id
    node.down = True
    for attempt in range(lifecycle.PROVISION_MAX_ATTEMPTS):
        await tick(factory, messenger, later=700 * (attempt + 1))
    # 放弃开通 → 走一遍停用：记录停用、密钥销毁、目录登记待删。
    node.down = False
    for step in range(8):
        await tick(factory, messenger, later=700 * (lifecycle.PROVISION_MAX_ATTEMPTS + step + 1))
    bot = await db_session.get(Bot, bot_id, populate_existing=True)
    assert bot is not None and bot.assistant_state == "deprovisioned" and not bot.enabled
    key = await db_session.get(AssistantKey, owner.id, populate_existing=True)
    assert key is not None and key.dek_enc is None and key.destroyed_at is not None
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.action == "deprovision" and flow.trigger == "abandoned"
    assert flow.outcome == "done"
    assert "workspace-remove" in node.ops()
    assert await db_session.scalar(select(func.count()).select_from(AssistantRetiredDir)) == 0
    with pytest.raises(keys.KeyDestroyed):
        keys.forget()
        await keys.data_cipher(db_session, CIPHER, owner.id)


async def test_a_grant_that_is_never_completed_is_abandoned_after_three_links(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch)
    app, owner, inbound, messenger = await offered(db_engine, db_session)
    factory = make_session_factory(db_engine)
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.offer_message_id is not None
    await inbound.accept(click_event(messenger.token(), flow.offer_message_id))
    later = 0.0
    for _ in range(3 + 2 * provisioning.GRANT_ROUNDS):
        later += 700
        await tick(factory, messenger, later=later)
        # 本人一直没点：每发一次授权链接，就让它过期。
        await db_session.execute(
            update(FeishuPersonalGrant).values(
                pending_expires_at=func.now() - text("interval '1 second'")
            )
        )
        await db_session.commit()
    grants = [card for _, card in messenger.cards if "一键授权" in str(card)]
    assert len(grants) == provisioning.GRANT_ROUNDS
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.action == "deprovision" and flow.trigger == "abandoned"
    assert provisioning.FAILURES["grant_not_completed"] in [text for _, text in messenger.texts]
    # 用不上了的卡片都去掉按钮：前两张换成「点最新的」，最后一张说明已取消。
    assert "请在 10 分钟内完成" in str(grants[0])
    closed = [card for _, card in messenger.updates]
    assert closed == [provisioning.replaced_card()] * 2 + [provisioning.cancelled_card()]
    assert "button" not in str(closed) and len({mid for mid, _ in messenger.updates}) == 3
    # 停用收拾完，本人再发消息马上能重新开通，不受失败后的静默限制。
    for _ in range(8):
        later += 700
        await tick(factory, messenger, later=later)
    failed = await flow_of(db_session, owner.id)
    assert failed is not None and failed.outcome == "done"
    async with factory() as session:  # 只是打开私聊：仍然静默。
        await provisioning.request_offer(
            session, app_id=app.id, owner_id=owner.id, platform_user_id=OWNER_PID, spoke=False
        )
        await session.commit()
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.id == failed.id
    await inbound.accept(message_event())
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and (flow.action, flow.step) == ("provision", "offered")


async def test_other_failures_still_stay_quiet_after_a_message(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch)
    app, owner, inbound, _ = await offered(db_engine, db_session)
    flow = await flow_of(db_session, owner.id)
    assert flow is not None
    lifecycle.finish(flow, "failed", "no_model")
    await db_session.commit()
    await inbound.accept(message_event())
    again = await flow_of(db_session, owner.id)
    assert again is not None and again.id == flow.id


async def test_a_message_while_waiting_brings_the_valid_grant_card_again(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """等授权时发消息：同一个链接再发一张、不占次数，旧卡片去掉按钮；授权后照常开通。"""
    _, auth = install(monkeypatch)
    owner, messenger = await _clicked(db_engine, db_session)
    factory = make_session_factory(db_engine)
    for _ in range(3):  # 建记录、建目录、发授权卡片
        await tick(factory, messenger)
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.step == "await_grant" and flow.issued == 1
    first = flow.offer_message_id
    await provisioning.resend_grant(db_session, owner.id)
    await db_session.commit()
    await tick(factory, messenger)
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.step == "await_grant" and flow.issued == 1
    assert flow.offer_message_id != first and auth.issued == 1
    grants = [card for _, card in messenger.cards if "一键授权" in str(card)]
    assert len(grants) == 2 and grants[0] == grants[1]
    assert messenger.updates == [(first, provisioning.replaced_card())]
    auth.approve()
    await poll_now(db_session)
    await tick(factory, messenger, later=60)
    assert messenger.updates[-1] == (flow.offer_message_id, provisioning.granted_card())
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.outcome == "done"


async def test_resending_does_nothing_outside_the_grant_step(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch)
    owner, _ = await _clicked(db_engine, db_session)
    await provisioning.resend_grant(db_session, owner.id)
    await db_session.commit()
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.step == "create"


async def _clicked(db_engine: AsyncEngine, db_session: AsyncSession) -> tuple[Any, FakeMessenger]:
    app, owner, inbound, messenger = await offered(db_engine, db_session)
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.offer_message_id is not None
    assert await inbound.accept(click_event(messenger.token(), flow.offer_message_id)) == (
        "provision_started"
    )
    return owner, messenger


async def test_no_backend_configured_fails_at_once(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch)
    owner, messenger = await _clicked(db_engine, db_session)
    db_session.add(Setting(key="assistant_backends", value=[]))
    await db_session.commit()
    await tick(make_session_factory(db_engine), messenger)
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.outcome == "failed" and flow.error_code == "no_pool_runtime"
    assert flow.attempts == 1
    assert messenger.texts[-1][1] == provisioning.FAILURES["no_pool_runtime"]


async def test_the_owner_is_told_when_the_app_was_disabled_midway(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """点了开通之后管理员停用助理应用：流程放弃，本人照样收到说明；停用的应用不再发别的。"""
    install(monkeypatch)
    owner, _ = await _clicked(db_engine, db_session)
    owner_id = owner.id
    await db_session.execute(update(PlatformApp).values(enabled=False))
    await db_session.commit()
    sent: list[str] = []

    async def call(self: FeishuClient, method: str, path: str, **kw: Any) -> dict[str, Any]:
        sent.append(json.loads(kw["json"]["content"])["text"])
        return {"code": 0, "data": {"message_id": "om_1", "chat_id": CHAT}}

    monkeypatch.setattr(FeishuClient, "call", call)
    # 用真的 Messenger：替身不看应用是否启用。
    messenger = lifecycle.Messenger(CIPHER)
    await tick(make_session_factory(db_engine), messenger)
    db_session.expire_all()
    flow = await flow_of(db_session, owner_id)
    assert flow is not None and (flow.outcome, flow.error_code) == ("failed", "app_unavailable")
    assert sent == [provisioning.FAILURES["app_unavailable"]]
    with pytest.raises(lifecycle.StepFailed, match="app_unavailable"):
        await messenger.card(db_session, flow.platform_app_id, "zhangsan", {}, "k")
    await messenger.aclose()


async def test_an_unreadable_app_secret_is_retried_not_abandoned(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """应用密钥暂时解不开（例如主密钥轮换没做完）：建记录这一步稍后再试，不放弃开通。"""
    from coreman.core.assistants.apps import SECRET_AAD
    from coreman.core.crypto import Cipher

    install(monkeypatch)
    owner, messenger = await _clicked(db_engine, db_session)
    await db_session.execute(
        update(PlatformApp).values(
            secret_enc=Cipher(b"\x01" * 32).encrypt("app-secret", SECRET_AAD)
        )
    )
    await db_session.commit()
    owner_id = owner.id
    await tick(make_session_factory(db_engine), messenger)
    db_session.expire_all()
    flow = await flow_of(db_session, owner_id)
    assert flow is not None and flow.outcome is None and flow.step == "create"
    assert flow.error_code == "app_secret_unreadable" and flow.attempts == 1
    assert await db_session.scalar(select(func.count()).select_from(Bot)) == 0


async def test_a_rate_limited_grant_step_is_retried_not_abandoned(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """飞书限频时发起授权与查询授权都稍后再试：不当成应用缺权限，也不多发一张授权卡片。"""
    from coreman.core.feishu_personal import ratelimit
    from coreman.core.feishu_personal import service as personal

    _, auth = install(monkeypatch)
    owner, messenger = await _clicked(db_engine, db_session)
    factory = make_session_factory(db_engine)
    owner_id = owner.id
    await tick(factory, messenger)  # 建记录与密钥
    await tick(factory, messenger)  # 节点上建目录
    limited = True

    async def http(method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        if limited:
            raise ratelimit.RateLimited(5)
        return await auth.http(method, url, **kwargs)

    monkeypatch.setattr(personal, "_http", http)
    await tick(factory, messenger)  # 发起授权：被限频
    db_session.expire_all()
    flow = await flow_of(db_session, owner_id)
    assert flow is not None and flow.outcome is None and flow.step == "start_grant"
    assert (flow.error_code, flow.issued) == ("rate_limited", 0)
    limited = False
    await tick(factory, messenger, later=3600)
    db_session.expire_all()
    flow = await flow_of(db_session, owner_id)
    assert flow is not None and flow.step == "await_grant" and flow.issued == 1
    cards = len(messenger.cards)
    limited = True
    await poll_now(db_session)
    await tick(factory, messenger, later=3600 + 6)  # 查询授权：被限频
    db_session.expire_all()
    flow = await flow_of(db_session, owner_id)
    assert flow is not None and flow.outcome is None and flow.step == "await_grant"
    assert flow.issued == 1 and len(messenger.cards) == cards


async def test_a_switched_off_assistant_still_counts_as_one(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.integration.assistant_helpers import into_assistant, seed_standard

    install(monkeypatch)
    owner, messenger = await _clicked(db_engine, db_session)
    existing = await seed_standard(db_session)
    await into_assistant(db_session, existing, owner)
    existing.enabled, existing.assistant_state = False, "active"
    await db_session.commit()
    await tick(make_session_factory(db_engine), messenger)
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.outcome == "failed"
    assert flow.error_code == "already_provisioned"
    assert await db_session.scalar(select(func.count()).select_from(Bot)) == 1


async def test_a_grant_completed_by_someone_else_never_activates_the_record(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, auth = install(monkeypatch)
    owner, messenger = await _clicked(db_engine, db_session)
    factory = make_session_factory(db_engine)
    for _ in range(3):  # 建记录 → 建目录 → 发起授权
        await tick(factory, messenger)
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.step == "await_grant" and flow.bot_id is not None
    # 打开授权链接、点同意的是另一个飞书身份。
    auth.identity = {"user_id": "lisi", "open_id": "ou_li", "tenant_key": "tenant-example"}
    auth.approve()
    for second in range(1, 4):
        await poll_now(db_session)
        await tick(factory, messenger, later=6 * second)
    bot = await db_session.get(Bot, flow.bot_id, populate_existing=True)
    assert bot is not None and bot.assistant_state == "provisioning"
    grant = await db_session.get(FeishuPersonalGrant, (bot.id, owner.id), populate_existing=True)
    assert grant is None or grant.status != "connected"
    assert provisioning.welcome_text() not in [text for _, text in messenger.texts]


async def test_two_clicks_at_once_advance_the_flow_once(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    install(monkeypatch)
    app, owner, inbound, messenger = await offered(db_engine, db_session)
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.offer_message_id is not None
    advanced: list[str] = []
    real = provisioning.advance

    def counting(row: AssistantLifecycle, step: str, **kw: Any) -> None:
        advanced.append(step)
        real(row, step, **kw)

    monkeypatch.setattr(provisioning, "advance", counting)
    click = click_event(messenger.token(), flow.offer_message_id)
    results = await asyncio.gather(inbound.accept(click), inbound.accept(click))
    assert results == ["provision_started", "provision_started"]
    assert advanced == ["create"]
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.step == "create" and flow.offer_hash is None


@pytest.mark.parametrize("enabled", [False, True])
async def test_a_standard_bot_holding_the_key_is_never_touched(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    """普通员工的 bot_key 恰好是助理要用的名字：不改它的名字，开通以单独的原因失败。"""
    from tests.integration.assistant_helpers import seed_standard

    install(monkeypatch)
    owner, messenger = await _clicked(db_engine, db_session)
    other = await seed_standard(db_session)
    key = f"assistant-{owner.id.hex[:16]}"
    other.bot_key, other.enabled = key, enabled
    await db_session.commit()
    await tick(make_session_factory(db_engine), messenger)
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.outcome == "failed" and flow.error_code == "bot_key_taken"
    assert messenger.texts[-1][1] == provisioning.FAILURES["bot_key_taken"]
    assert messenger.texts[-1][1] != provisioning.GENERIC_FAILURE
    other = await db_session.get(Bot, other.id, populate_existing=True)
    assert other is not None and other.bot_key == key and other.enabled is enabled
    assert other.kind == "standard"
    assert await db_session.scalar(select(func.count()).select_from(Bot)) == 1


async def test_a_key_destroyed_moments_ago_waits_for_every_cache_to_expire(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """刚停用就重新开通：别的进程可能还缓存着刚销毁的那把密钥，等它们都过期再建记录。"""
    install(monkeypatch)
    owner, messenger = await _clicked(db_engine, db_session)
    await keys.ensure_key(db_session, CIPHER, owner.id)
    await keys.destroy_key(db_session, owner.id)
    await db_session.commit()
    owner_id = owner.id
    factory = make_session_factory(db_engine)
    await tick(factory, messenger)
    db_session.expire_all()
    flow = await flow_of(db_session, owner_id)
    assert flow is not None and flow.outcome is None and flow.step == "create"
    assert flow.error_code == "key_cooling"
    assert await db_session.scalar(select(func.count()).select_from(Bot)) == 0
    await db_session.execute(
        update(AssistantKey)
        .where(AssistantKey.user_id == owner_id)
        .values(destroyed_at=func.now() - text("interval '2 minutes'"))
    )
    await db_session.commit()
    await tick(factory, messenger, later=600)
    flow = await flow_of(db_session, owner_id)
    assert flow is not None and flow.step == "init_workspace"


async def test_a_step_cancelled_midway_finishes_and_keeps_the_new_tokens(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """scheduler 停止时会取消循环：查授权的这一步刚用设备码换到令牌，要等它提交完再退。"""
    _, auth = install(monkeypatch)
    app, owner, inbound, messenger = await offered(db_engine, db_session)
    factory = make_session_factory(db_engine)
    flow = await flow_of(db_session, owner.id)
    assert flow is not None
    await inbound.accept(click_event(messenger.token(), flow.offer_message_id))
    for _ in range(3):  # 建记录与密钥、节点上建目录、发起授权
        await tick(factory, messenger)
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.step == "await_grant" and flow.bot_id is not None
    auth.approve()
    await poll_now(db_session)
    reached, release = asyncio.Event(), asyncio.Event()
    exchanged = 0

    async def http(method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        nonlocal exchanged
        out = await auth.http(method, url, **kwargs)
        if url == personal.TOKEN_URL and "access_token" in out:
            exchanged += 1
        elif exchanged:
            # 令牌已经换到（设备码用掉了），这一步还在往下调飞书：这时循环被取消。
            reached.set()
            await release.wait()
        return out

    monkeypatch.setattr(personal, "_http", http)
    job = asyncio.create_task(tick(factory, messenger, later=12))
    await asyncio.wait_for(reached.wait(), 5)
    assert exchanged == 1
    job.cancel()
    await asyncio.sleep(0.05)
    assert not job.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(job, 5)
    # 这一步的事务照常提交了：令牌落库，记录开通好。
    grant = await db_session.get(
        FeishuPersonalGrant, (flow.bot_id, owner.id), populate_existing=True
    )
    assert grant is not None and grant.status == "connected" and grant.token_enc
    bot = await db_session.get(Bot, flow.bot_id, populate_existing=True)
    assert bot is not None and bot.assistant_state == "active"
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.outcome == "done"
