"""停用与彻底清空的保护：宽限期里什么都不销毁，清空只动本人的数据，删不掉飞书菜单也不挡。"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import bot_menu, deprovisioning, keys
from coreman.core.assistants.records import new_assistant_bot
from coreman.core.db.models import (
    ApiClient,
    AssistantKey,
    AssistantLifecycle,
    AssistantSettings,
    Bot,
    Escalation,
    FeishuPersonalGrant,
    PlatformApp,
    User,
)
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_apps import management
from coreman.core.platforms.feishu import FeishuError
from coreman.core.timeutils import utcnow
from tests.integration.assistant_helpers import seed_assistant, seed_standard
from tests.integration.lifecycle_helpers import (
    CIPHER,
    FakeMessenger,
    active_assistant,
    flow_of,
    install,
    tick,
)

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")


class MenuMessenger(FakeMessenger):
    """菜单接口按 `error` 报错；`attempts` 记下每一次调用，成功失败都算。"""

    def __init__(self, error: Exception | None = None) -> None:
        super().__init__()
        self.error = error
        self.attempts: list[tuple[str, str]] = []

    async def set_bot_menu(
        self, session: AsyncSession, app_id: uuid.UUID, user_id: str, items: list[dict[str, Any]]
    ) -> None:
        self.attempts.append(("set", user_id))
        if self.error is not None:
            raise self.error
        await super().set_bot_menu(session, app_id, user_id, items)

    async def delete_bot_menu(self, session: AsyncSession, app_id: uuid.UUID, user_id: str) -> None:
        self.attempts.append(("delete", user_id))
        if self.error is not None:
            raise self.error
        await super().delete_bot_menu(session, app_id, user_id)


def at(monkeypatch: pytest.MonkeyPatch, shift: timedelta) -> float:
    """把停用流程看到的时间拨到 `shift` 之后；返回同一时刻给 `tick(later=…)` 用的秒数。"""
    monkeypatch.setattr(deprovisioning, "utcnow", lambda: utcnow() + shift)
    return shift.total_seconds()


# ---- 宽限期 ------------------------------------------------------------------------------------


async def test_nothing_is_destroyed_while_the_grace_period_runs(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """账号一直停着也要等满 24 小时；最后几分钟才恢复，助理和加密内容照样完好。"""
    node, auth = install(monkeypatch)
    bot, owner, _ = await active_assistant(db_session)
    bot_id, owner_id = bot.id, owner.id
    sealed_text = (await keys.data_cipher(db_session, CIPHER, owner_id)).encrypt("正文", "demo")
    owner.status = "disabled"
    await db_session.commit()
    factory, messenger = make_session_factory(db_engine), FakeMessenger()
    started = utcnow()
    await tick(factory, messenger)
    flow = await flow_of(db_session, owner_id)
    assert flow is not None and flow.step == "grace" and flow.deadline is not None
    deadline = flow.deadline
    assert abs(deadline - started - timedelta(hours=24)) < timedelta(minutes=1)

    for shift in (timedelta(minutes=11), timedelta(hours=12), timedelta(hours=23, minutes=55)):
        await tick(factory, messenger, later=at(monkeypatch, shift))
        flow = await flow_of(db_session, owner_id)
        assert flow is not None and (flow.step, flow.finished_at) == ("grace", None)
        assert flow.deadline == deadline and flow.next_attempt_at is not None
        # 隔一小段就再看一次账号（恢复了要很快能用），但不会拖过截止时刻。
        assert started + shift < flow.next_attempt_at <= deadline
        assert flow.next_attempt_at < started + shift + timedelta(minutes=30)
        key = await db_session.get(AssistantKey, owner_id, populate_existing=True)
        assert key is not None and key.dek_enc is not None and key.destroyed_at is None
        grant = await db_session.get(
            FeishuPersonalGrant, (bot_id, owner_id), populate_existing=True
        )
        assert grant is not None and grant.status == "connected" and grant.token_enc
    assert flow.next_attempt_at == deadline
    assert auth.revoked == [] and "workspace-remove" not in node.ops()

    owner = await db_session.get(User, owner_id, populate_existing=True)
    assert owner is not None
    owner.status = "active"
    await db_session.commit()
    await tick(factory, messenger, later=at(monkeypatch, timedelta(hours=24, minutes=1)))
    flow = await flow_of(db_session, owner_id)
    assert flow is not None and flow.outcome == "cancelled"
    bot = await db_session.get(Bot, bot_id, populate_existing=True)
    assert bot is not None and bot.assistant_state == "active" and bot.enabled
    keys.forget()
    reopened = await keys.data_cipher(db_session, CIPHER, owner_id)
    assert reopened.decrypt(sealed_text, "demo") == "正文"


# ---- 彻底清空 ----------------------------------------------------------------------------------


async def purge(
    engine: AsyncEngine, session: AsyncSession, bot: Bot, owner_id: uuid.UUID, messenger: Any
) -> AssistantLifecycle:
    """本人点彻底清空，看护进程一路推进；返回这条流程。"""
    await deprovisioning.request(session, bot, trigger="owner", actor_id=owner_id, purge=True)
    await session.commit()
    factory = make_session_factory(engine)
    for _ in range(6):
        await tick(factory, messenger)
    session.expunge_all()
    flow = await flow_of(session, owner_id)
    assert flow is not None
    return flow


def closed_flow(bot: Bot) -> AssistantLifecycle:
    return AssistantLifecycle(
        owner_id=bot.owner_id,
        platform_app_id=bot.platform_app_id,
        bot_id=bot.id,
        action="deprovision",
        step="destroy",
        outcome="done",
        finished_at=utcnow(),
    )


async def test_purging_leaves_everyone_else_alone(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch)
    bot, owner, _ = await active_assistant(db_session)
    # 同事在同一个应用下停用过的助理和流水，以及本人建的一位普通员工。
    theirs, _ = await seed_assistant(db_session)
    theirs.platform_app_id = bot.platform_app_id
    theirs.assistant_state, theirs.enabled = "deprovisioned", False
    prefs = AssistantSettings(bot_id=theirs.id, timezone="Asia/Tokyo")
    flow_kept = closed_flow(theirs)
    standard = await seed_standard(db_session)
    standard.created_by = owner.id
    db_session.add_all([prefs, flow_kept])
    await db_session.commit()
    bot_id, owner_id, theirs_id = bot.id, owner.id, theirs.id
    flow_id, standard_id = flow_kept.id, standard.id

    flow = await purge(db_engine, db_session, bot, owner_id, FakeMessenger())

    assert flow.outcome == "done" and await db_session.get(Bot, bot_id) is None
    kept = await db_session.get(Bot, theirs_id)
    assert kept is not None and kept.assistant_state == "deprovisioned"
    kept_prefs = await db_session.get(AssistantSettings, theirs_id)
    assert kept_prefs is not None and kept_prefs.timezone == "Asia/Tokyo"
    history = await db_session.get(AssistantLifecycle, flow_id)
    assert history is not None and history.bot_id == theirs_id
    mine = await db_session.get(Bot, standard_id)
    assert mine is not None and mine.enabled


async def test_purging_removes_an_assistant_that_has_escalations(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """转人工记录引用着助理又不随它一起删：清空要先删它们，别的员工的记录不动。"""
    install(monkeypatch)
    bot, owner, _ = await active_assistant(db_session)
    # 本人以前停用的那条旧记录也一并清空，它名下同样可能有转人工记录。
    app = await db_session.get(PlatformApp, bot.platform_app_id)
    assert app is not None
    old = new_assistant_bot(
        owner, app, relay_server_id=None, model="m", working_dir="/w0", credentials_enc=""
    )
    old.assistant_state, old.enabled, old.bot_key = "deprovisioned", False, "demo-retired"
    db_session.add(old)
    other = await seed_standard(db_session)
    db_session.add(
        ApiClient(
            app_key="skill",
            name="技能",
            scopes=["escalations"],
            secret_enc=CIPHER.encrypt("s", "api_clients.secret_enc"),
        )
    )
    await db_session.flush()
    for name, about in (("mine", bot), ("mine_before", old), ("other", other)):
        db_session.add(
            Escalation(
                escalation_id=name,
                owner_client_key="skill",
                request_fingerprint=name,
                to_platform_user_id="ou_a",
                bot_id=about.id,
                to_user_id=owner.id,
                notify_platform="feishu_bot",
                question="要不要继续？",
                status="completed",
                expires_at=utcnow() + timedelta(minutes=30),
            )
        )
    await db_session.commit()
    bot_id, old_id, owner_id = bot.id, old.id, owner.id
    messenger = FakeMessenger()

    flow = await purge(db_engine, db_session, bot, owner_id, messenger)

    assert (flow.outcome, flow.error_code) == ("done", None)
    assert await db_session.get(Bot, bot_id) is None
    assert await db_session.get(Bot, old_id) is None
    assert list(await db_session.scalars(select(Escalation.escalation_id))) == ["other"]
    assert messenger.texts[-1] == ("owner_pid", deprovisioning.PURGED_TEXT)


@pytest.mark.parametrize(
    "error",
    [FeishuError(management.BOT_MENU_USER_INVISIBLE), RuntimeError("connection reset")],
    ids=["feishu", "unexpected"],
)
async def test_a_menu_that_cannot_be_deleted_does_not_hold_up_the_purge(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    install(monkeypatch)
    bot, owner, _ = await active_assistant(db_session)
    bot_id, owner_id = bot.id, owner.id
    messenger = MenuMessenger(error)

    flow = await purge(db_engine, db_session, bot, owner_id, messenger)

    assert messenger.attempts == [("delete", "owner_pid")]
    assert (flow.outcome, flow.error_code) == ("done", None)
    assert await db_session.get(Bot, bot_id) is None
    key = await db_session.get(AssistantKey, owner_id)
    assert key is not None and key.dek_enc is None and key.destroyed_at is not None
    assert messenger.texts[-1] == ("owner_pid", deprovisioning.PURGED_TEXT)


@pytest.mark.parametrize("state", ["provisioning", "active"])
async def test_clearing_the_menu_spares_the_one_of_a_newer_assistant(
    db_session: AsyncSession, state: str
) -> None:
    """菜单按人不按助理：本人在同一个应用下已有新助理时，删菜单会把新助理的删掉。"""
    old, owner = await seed_assistant(db_session)
    old.assistant_state, old.enabled = "deprovisioned", False
    old.bot_key = deprovisioning.retired_key(old)
    await db_session.flush()
    app = await db_session.get(PlatformApp, old.platform_app_id)
    assert app is not None
    messenger = MenuMessenger()

    async def clear() -> None:
        await bot_menu.clear_user_menu(
            db_session,
            messenger,
            owner_id=owner.id,
            platform_app_id=app.id,
            platform_user_id="u_owner",
            exclude_bot_id=old.id,
        )

    newer = new_assistant_bot(
        owner, app, relay_server_id=None, model="m", working_dir="/w2", credentials_enc=""
    )
    newer.assistant_state = state
    db_session.add(newer)
    await db_session.commit()
    await clear()
    assert messenger.attempts == []
    # 新助理也停用完了，才删。
    newer.assistant_state = "deprovisioned"
    await db_session.commit()
    await clear()
    assert messenger.menus == [("delete", "u_owner", None)]


async def test_unrelated_assistants_do_not_keep_the_menu(db_session: AsyncSession) -> None:
    """同事在同一个应用下的助理、本人在别的应用下的助理，都用不着这份菜单：照样删。"""
    old, owner = await seed_assistant(db_session)
    old.assistant_state, old.enabled = "deprovisioned", False
    colleague, _ = await seed_assistant(db_session)
    colleague.platform_app_id = old.platform_app_id
    elsewhere, _ = await seed_assistant(db_session)
    elsewhere.owner_id = elsewhere.created_by = owner.id
    await db_session.commit()
    assert old.platform_app_id is not None
    messenger = MenuMessenger()
    await bot_menu.clear_user_menu(
        db_session,
        messenger,
        owner_id=owner.id,
        platform_app_id=old.platform_app_id,
        platform_user_id="u_owner",
        exclude_bot_id=old.id,
    )
    assert messenger.menus == [("delete", "u_owner", None)]


# ---- 停用后删菜单 ------------------------------------------------------------------------------


async def with_menu(
    session: AsyncSession, state: str, synced: str | None, pid: str
) -> AssistantSettings:
    """一位处于 `state` 的助理，菜单上次同步成 `synced`。"""
    bot, _ = await seed_assistant(session)
    bot.assistant_state, bot.enabled = state, state != "deprovisioned"
    prefs = AssistantSettings(bot_id=bot.id, platform_user_id=pid, bot_menu_synced=synced)
    session.add(prefs)
    await session.commit()
    return prefs


@pytest.mark.parametrize(
    ("state", "synced", "op"),
    [("deprovisioned", "v1:old", "delete"), ("active", None, "set")],
    ids=["delete", "set"],
)
@pytest.mark.parametrize(
    ("error", "wait"),
    [
        # 本人不在应用可用范围：短时间内重试也不会成，隔久一点。
        (FeishuError(management.BOT_MENU_USER_INVISIBLE), timedelta(hours=1)),
        (FeishuError(99991400), timedelta(minutes=5)),
        (RuntimeError("connection reset"), timedelta(minutes=5)),
    ],
    ids=["invisible", "rate_limited", "unexpected"],
)
async def test_a_failed_menu_change_waits_before_it_is_tried_again(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    state: str,
    synced: str | None,
    op: str,
    error: Exception,
    wait: timedelta,
) -> None:
    prefs = await with_menu(db_session, state, synced, "u_owner")
    factory, messenger, now = make_session_factory(db_engine), MenuMessenger(error), utcnow()

    async def run(after: timedelta) -> int:
        out = await bot_menu.tick(factory, CIPHER, now + after, messenger=messenger)
        await db_session.refresh(prefs)
        return out["assistant_bot_menus_synced"]

    assert await run(timedelta(0)) == 0
    assert (prefs.bot_menu_synced, prefs.bot_menu_retry_at) == (synced, now + wait)
    # 没到点不去碰飞书。
    assert await run(wait - timedelta(seconds=1)) == 0
    assert messenger.attempts == [(op, "u_owner")]
    # 到点再试，这次成了，之后不再动它。
    messenger.error = None
    assert await run(wait) == 1
    assert messenger.attempts == [(op, "u_owner")] * 2
    assert prefs.bot_menu_retry_at is None and prefs.bot_menu_synced != synced
    assert (prefs.bot_menu_synced == bot_menu.CLEARED) == (op == "delete")
    assert await run(timedelta(days=1)) == 0
    assert len(messenger.attempts) == 2


@pytest.mark.parametrize("synced", [None, bot_menu.CLEARED])
async def test_a_menu_already_gone_is_not_deleted_again(
    db_session: AsyncSession, synced: str | None
) -> None:
    """排队期间别处已经清掉：轮到它时不再调飞书，留着的重试时间也一并去掉。"""
    prefs = await with_menu(db_session, "deprovisioned", synced, "u_owner")
    prefs.bot_menu_retry_at = utcnow()
    await db_session.commit()
    messenger = MenuMessenger()
    assert not await bot_menu.sync_bot(db_session, messenger, prefs.bot_id)
    await db_session.commit()
    await db_session.refresh(prefs)
    assert messenger.attempts == []
    assert (prefs.bot_menu_synced, prefs.bot_menu_retry_at) == (synced, None)


async def test_one_assistant_whose_menu_breaks_the_transaction_does_not_block_the_next(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    first = await with_menu(db_session, "active", None, "u_first")
    second = await with_menu(db_session, "active", None, "u_second")
    # 出错的那一位排在前面。
    first.updated_at = second.updated_at - timedelta(hours=1)
    await db_session.commit()

    class BrokenDatabase(MenuMessenger):
        async def set_bot_menu(
            self,
            session: AsyncSession,
            app_id: uuid.UUID,
            user_id: str,
            items: list[dict[str, Any]],
        ) -> None:
            if user_id == "u_first":
                # 取应用凭证时数据库出错：这一位的事务已作废，连重试时间都记不下来。
                await session.execute(text("SELECT 1 / 0"))
            await super().set_bot_menu(session, app_id, user_id, items)

    messenger = BrokenDatabase()
    out = await bot_menu.tick(
        make_session_factory(db_engine), CIPHER, utcnow(), messenger=messenger
    )
    assert out == {"assistant_bot_menus_synced": 1}
    assert [(op, user) for op, user, _ in messenger.menus] == [("set", "u_second")]
    await db_session.refresh(first)
    await db_session.refresh(second)
    assert first.bot_menu_synced is None and second.bot_menu_synced is not None
