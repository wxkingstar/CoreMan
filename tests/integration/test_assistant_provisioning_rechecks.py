"""开通途中情况变了：卡片久等没点、本人被移出范围或停用、应用或模型不可用，各走各的结局。"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import lifecycle, provisioning
from coreman.core.db.models import (
    AssistantKey,
    AssistantLifecycle,
    AssistantRetiredDir,
    Bot,
    ModelCatalog,
    PlatformApp,
    RuntimeNode,
    Setting,
    User,
)
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_personal import permissions
from coreman.core.timeutils import utcnow
from tests.integration.assistant_helpers import into_assistant, seed_standard
from tests.integration.lifecycle_helpers import (
    OWNER_PID,
    FakeMessenger,
    FakeNode,
    click_event,
    flow_of,
    member,
    message_event,
    tick,
)
from tests.integration.test_assistant_provisioning import _clicked, install, offered

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")


async def _provision(session: AsyncSession, owner_id: uuid.UUID) -> AssistantLifecycle:
    """本人那条开通流程（放弃之后另有一条停用流程，不取它）。"""
    session.expire_all()
    row = await session.scalar(
        select(AssistantLifecycle).where(
            AssistantLifecycle.owner_id == owner_id, AssistantLifecycle.action == "provision"
        )
    )
    assert row is not None
    return row


async def _flows(session: AsyncSession) -> int:
    return int(await session.scalar(select(func.count()).select_from(AssistantLifecycle)) or 0)


async def _bots(session: AsyncSession) -> int:
    return int(await session.scalar(select(func.count()).select_from(Bot)) or 0)


async def _failed_at_once(
    session: AsyncSession, owner_id: uuid.UUID, messenger: FakeMessenger, code: str
) -> None:
    """推进了一次就放弃：原因记下、本人收到对应的说明，助理与密钥都没建。"""
    flow = await _provision(session, owner_id)
    assert (flow.outcome, flow.error_code, flow.attempts) == ("failed", code, 1)
    assert [text for _, text in messenger.texts] == [provisioning.FAILURES[code]]
    assert await _bots(session) == 0
    assert await session.get(AssistantKey, owner_id) is None


# ---- 卡片发出之后 ------------------------------------------------------------------------------


async def test_a_message_after_ten_minutes_brings_a_fresh_card(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch)
    keys: list[str] = []
    send = FakeMessenger._send

    async def sending(self: FakeMessenger, *args: Any) -> tuple[str, str]:
        keys.append(args[-1])
        return await send(self, *args)

    monkeypatch.setattr(FakeMessenger, "_send", sending)
    _, owner, inbound, messenger = await offered(db_engine, db_session)
    owner_id, factory = owner.id, make_session_factory(db_engine)
    flow = await _provision(db_session, owner_id)
    old_token, old_message = messenger.token(), flow.offer_message_id
    assert old_message is not None
    # 卡片是 11 分钟前发的。
    await db_session.execute(
        update(AssistantLifecycle).values(
            deadline=AssistantLifecycle.deadline - timedelta(minutes=11)
        )
    )
    await db_session.commit()
    await inbound.accept(message_event())
    await tick(factory, messenger)
    assert len(messenger.cards) == 2 and await _flows(db_session) == 1
    # 去重键也换了：飞书一小时内不发去重键相同的消息，不换的话本人看不到新卡片。
    assert len(set(keys)) == 2
    flow = await _provision(db_session, owner_id)
    token, message_id = messenger.token(), flow.offer_message_id
    assert token != old_token and message_id is not None and message_id != old_message
    # 有效期从新卡片发出时重新算。
    assert flow.deadline is not None and flow.deadline > utcnow() + timedelta(minutes=29)
    # 旧卡片作废，新卡片能开通。
    assert await inbound.accept(click_event(old_token, old_message)) == "provision_expired"
    assert await inbound.accept(click_event(old_token, message_id)) == "provision_expired"
    assert await inbound.accept(click_event(token, message_id)) == "provision_started"
    await tick(factory, messenger)
    assert (await _provision(db_session, owner_id)).step == "init_workspace"


@pytest.mark.parametrize(
    ("change", "code"), [("removed_from_scope", "not_listed"), ("disabled", "inactive")]
)
async def test_the_scope_is_checked_again_after_the_click(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
    code: str,
) -> None:
    """卡片发出时还在范围内，点的时候已经不在了：旧卡片开不出助理。"""
    install(monkeypatch)
    owner, messenger = await _clicked(db_engine, db_session)
    owner_id = owner.id
    if change == "disabled":
        owner.status = "disabled"
    else:
        db_session.add(
            Setting(
                key="assistant_eligibility",
                value={"mode": "listed", "department_ids": [], "user_ids": []},
            )
        )
    await db_session.commit()
    await tick(make_session_factory(db_engine), messenger)
    await _failed_at_once(db_session, owner_id, messenger, code)


# ---- 建助理这一步 ------------------------------------------------------------------------------


@pytest.mark.parametrize("change", [{"enabled": False}, {"capabilities": ["login"]}])
async def test_an_app_taken_out_of_service_ends_the_flow_at_once(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, Any],
) -> None:
    """点了开通之后助理应用被停用（或去掉助理能力）：再试也不会成，不反复重试。"""
    install(monkeypatch)
    owner, messenger = await _clicked(db_engine, db_session)
    owner_id = owner.id
    await db_session.execute(update(PlatformApp).values(**change))
    await db_session.commit()
    await tick(make_session_factory(db_engine), messenger)
    flow = await _provision(db_session, owner_id)
    assert (flow.outcome, flow.error_code, flow.attempts) == ("failed", "app_unavailable", 1)
    assert await _bots(db_session) == 0
    assert await db_session.get(AssistantKey, owner_id) is None


async def test_no_usable_model_ends_the_flow_at_once(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch)
    owner, messenger = await _clicked(db_engine, db_session)
    owner_id = owner.id
    await db_session.execute(delete(ModelCatalog).where(ModelCatalog.provider == "claude"))
    await db_session.commit()
    await tick(make_session_factory(db_engine), messenger)
    await _failed_at_once(db_session, owner_id, messenger, "no_model")


async def test_a_node_moving_its_root_directory_is_waited_for(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """节点正在改项目主目录，暂时分不出工作目录：等一等再试，不放弃，也不留下半条记录。"""
    install(monkeypatch)
    owner, messenger = await _clicked(db_engine, db_session)
    owner_id, factory = owner.id, make_session_factory(db_engine)
    await db_session.execute(update(RuntimeNode).values(root_change={"status": "pending"}))
    await db_session.commit()
    await tick(factory, messenger)
    flow = await _provision(db_session, owner_id)
    assert (flow.outcome, flow.step, flow.error_code) == (None, "create", "workspace_reserved")
    assert await _bots(db_session) == 0 and messenger.texts == []
    await db_session.execute(update(RuntimeNode).values(root_change=None))
    await db_session.commit()
    await tick(factory, messenger, later=60)
    assert (await _provision(db_session, owner_id)).step == "init_workspace"


@pytest.mark.parametrize("enabled", [False, True])
async def test_an_old_record_holding_the_name_gives_it_up_only_when_switched_off(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    """本人早年停用的助理记录还占着名字：让出来，照常开通；那条记录还开着就不动它。"""
    install(monkeypatch)
    owner, messenger = await _clicked(db_engine, db_session)
    owner_id, key = owner.id, f"assistant-{owner.id.hex[:16]}"
    old = await into_assistant(db_session, await seed_standard(db_session), owner)
    old.bot_key, old.enabled, old.assistant_state = key, enabled, "deprovisioned"
    await db_session.commit()
    old_id = old.id
    await tick(make_session_factory(db_engine), messenger)
    flow = await _provision(db_session, owner_id)
    kept = await db_session.get(Bot, old_id, populate_existing=True)
    assert kept is not None and kept.enabled is enabled
    if enabled:
        assert (flow.outcome, flow.error_code) == ("failed", "already_provisioned")
        assert kept.bot_key == key and await _bots(db_session) == 1
        assert messenger.texts[-1][1] == provisioning.FAILURES["already_provisioned"]
        return
    assert flow.step == "init_workspace" and flow.bot_id not in (None, old_id)
    new = await db_session.get(Bot, flow.bot_id)
    assert new is not None and new.bot_key == key
    assert kept.bot_key == f"{key}-x{old_id.hex[:8]}"


async def test_another_owners_record_holding_the_name_is_never_touched(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """占着名字的是别人的助理记录：停用了也不替他改名，这次开通失败。"""
    install(monkeypatch)
    owner, messenger = await _clicked(db_engine, db_session)
    owner_id, key = owner.id, f"assistant-{owner.id.hex[:16]}"
    other = await member(db_session, login="lisi", pid="lisi")
    old = await into_assistant(db_session, await seed_standard(db_session), other)
    old.bot_key, old.enabled, old.assistant_state = key, False, "deprovisioned"
    await db_session.commit()
    old_id = old.id
    await tick(make_session_factory(db_engine), messenger)
    flow = await _provision(db_session, owner_id)
    assert (flow.outcome, flow.error_code) == ("failed", "bot_key_taken")
    kept = await db_session.get(Bot, old_id, populate_existing=True)
    assert kept is not None and kept.bot_key == key and await _bots(db_session) == 1


# ---- 记录建好之后 ------------------------------------------------------------------------------


async def _collected(
    db_engine: AsyncEngine,
    session: AsyncSession,
    node: FakeNode,
    owner_id: uuid.UUID,
    bot_id: uuid.UUID | None,
) -> None:
    """放弃之后自动走完停用：记录停用、密钥销毁、目录登记过并已从节点上删掉。"""
    factory, messenger = make_session_factory(db_engine), FakeMessenger()
    for step in range(8):
        await tick(factory, messenger, later=700 * (step + 1))
    flow = await flow_of(session, owner_id)
    assert flow is not None and (flow.action, flow.trigger) == ("deprovision", "abandoned")
    assert flow.outcome == "done"
    bot = await session.get(Bot, bot_id, populate_existing=True)
    assert bot is not None and bot.assistant_state == "deprovisioned" and not bot.enabled
    key = await session.get(AssistantKey, owner_id, populate_existing=True)
    assert key is not None and key.dek_enc is None and key.destroyed_at is not None
    assert await session.scalar(select(func.count()).select_from(AssistantRetiredDir)) == 0
    assert "workspace-remove" in node.ops()


@pytest.mark.parametrize("step", ["init_workspace", "start_grant", "await_grant"])
async def test_an_account_disabled_midway_is_abandoned_and_cleaned_up(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    node, _ = install(monkeypatch)
    owner, messenger = await _clicked(db_engine, db_session)
    owner_id, factory = owner.id, make_session_factory(db_engine)
    for _ in range(["init_workspace", "start_grant", "await_grant"].index(step) + 1):
        await tick(factory, messenger)
    assert (await _provision(db_session, owner_id)).step == step
    cards, calls = len(messenger.cards), len(node.calls)
    await db_session.execute(update(User).where(User.id == owner_id).values(status="disabled"))
    await db_session.commit()
    await tick(factory, messenger, later=6)
    flow = await _provision(db_session, owner_id)
    assert (flow.outcome, flow.error_code, flow.attempts) == ("failed", "inactive", 1)
    # 不再替他往下做：没有新的授权卡片，也没有在节点上建目录。
    assert len(messenger.cards) == cards and len(node.calls) == calls
    await _collected(db_engine, db_session, node, owner_id, flow.bot_id)


async def test_an_app_without_the_needed_permissions_ends_the_flow(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """飞书应用没开通发消息等权限：重试没有用，当场放弃并告诉本人去找管理员。"""
    node, _ = install(monkeypatch)

    async def few(*_args: Any, **_kw: Any) -> list[str]:
        return ["offline_access", "im:chat:read"]

    monkeypatch.setattr(permissions, "app_user_scopes", few)
    owner, messenger = await _clicked(db_engine, db_session)
    owner_id, factory = owner.id, make_session_factory(db_engine)
    for _ in range(3):  # 建记录 → 建目录 → 发起授权
        await tick(factory, messenger)
    flow = await _provision(db_session, owner_id)
    assert (flow.outcome, flow.error_code) == ("failed", "app_permission_missing")
    assert (flow.attempts, flow.issued) == (1, 0)
    assert not [card for _, card in messenger.cards if "一键授权" in str(card)]
    assert [text for _, text in messenger.texts] == [
        provisioning.FAILURES["app_permission_missing"]
    ]
    bot = await db_session.get(Bot, flow.bot_id, populate_existing=True)
    assert bot is not None and bot.assistant_state == "deprovisioning"
    await _collected(db_engine, db_session, node, owner_id, flow.bot_id)


# ---- 失败之后 ----------------------------------------------------------------------------------


async def test_right_after_a_failure_messages_bring_no_new_card(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """开通刚失败：十分钟内再发消息不重新发卡片（点了多半还是失败），过了才重新来。"""
    install(monkeypatch)
    _, owner, inbound, messenger = await offered(db_engine, db_session)
    owner_id, factory = owner.id, make_session_factory(db_engine)
    flow = await flow_of(db_session, owner_id)
    assert flow is not None and flow.offer_message_id is not None
    await inbound.accept(click_event(messenger.token(), flow.offer_message_id))
    db_session.add(Setting(key="assistant_backends", value=[]))
    await db_session.commit()
    await tick(factory, messenger)
    failed = await _provision(db_session, owner_id)
    assert failed.outcome == "failed" and len(messenger.cards) == 1
    for minutes in (0, 9):
        await db_session.execute(
            update(AssistantLifecycle).values(finished_at=utcnow() - timedelta(minutes=minutes))
        )
        await db_session.commit()
        await inbound.accept(message_event())
        await tick(factory, messenger)
        assert await _flows(db_session) == 1 and len(messenger.cards) == 1
    # 只对他本人的开通安静：别人照常收到卡片，哪怕那个人刚有一次停用没做成。
    other = await member(db_session, login="lisi", pid="lisi")
    db_session.add(
        AssistantLifecycle(
            owner_id=other.id,
            platform_app_id=failed.platform_app_id,
            action="deprovision",
            step="destroy",
            trigger="owner",
            platform_user_id="lisi",
            finished_at=utcnow(),
            outcome="failed",
        )
    )
    await db_session.commit()
    other_id = other.id
    await inbound.accept(message_event("lisi"))
    await tick(factory, messenger)
    assert [who for who, _ in messenger.cards] == [OWNER_PID, "lisi"]
    await db_session.execute(
        update(AssistantLifecycle)
        .where(AssistantLifecycle.owner_id != other_id)
        .values(finished_at=utcnow() - timedelta(minutes=11))
    )
    await db_session.commit()
    await inbound.accept(message_event())
    await tick(factory, messenger)
    assert [who for who, _ in messenger.cards] == [OWNER_PID, "lisi", OWNER_PID]
    again = await lifecycle.live(db_session, owner_id, lock=False)
    assert again is not None and again.step == "offered" and again.offer_hash is not None
