"""开通与停用真正发到飞书的那几步，以及两个看护进程、一位出错时互不影响。

飞书只替换 HTTP 这一层：助理应用的凭证、取令牌、请求的方法与内容都由真的 `Messenger` 产生。
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from coreman.core.assistants import (
    bot_menu,
    eligibility,
    lifecycle,
    lifecycle_runner,
    provisioning,
    retired_dirs,
)
from coreman.core.assistants.apps import SECRET_AAD
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    AssistantLifecycle,
    AssistantRetiredDir,
    AssistantSettings,
    Bot,
    PlatformApp,
    Setting,
    User,
)
from coreman.core.db.session import make_session_factory
from coreman.core.platforms.feishu import FeishuClient
from coreman.core.timeutils import utcnow
from tests.integration.assistant_helpers import seed_assistant
from tests.integration.lifecycle_helpers import (
    APP_ID,
    CHAT,
    CIPHER,
    OWNER_PID,
    FakeMessenger,
    assistant_app,
    click_event,
    flow_of,
    member,
    message_event,
    pool_relay,
    tick,
)
from tests.integration.test_assistant_bot_menu import BASE, _attach_settings
from tests.integration.test_assistant_provisioning import Door, install, offered, poll_now

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")

MENU = "/open-apis/bot/v3/bot_menu"


class FeishuApi:
    """飞书开放平台的替身：记下每个业务请求；`refuse` 里的方法按给定的应答失败。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, str], dict[str, Any]]] = []
        self.refuse: dict[str, httpx.Response | Exception] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t", "expire": 7200})
        assert request.headers["Authorization"] == "Bearer t"
        self.calls.append(
            (
                request.method,
                request.url.path,
                dict(request.url.params),
                json.loads(request.content),
            )
        )
        refused = self.refuse.get(request.method)
        if isinstance(refused, Exception):
            raise refused
        if refused is not None:
            return refused
        return httpx.Response(
            200, json={"code": 0, "data": {"message_id": "om_sent", "chat_id": CHAT}}
        )

    def sent(self, method: str) -> list[tuple[str, dict[str, Any]]]:
        return [(path, body) for verb, path, _, body in self.calls if verb == method]


@pytest.fixture
def feishu(monkeypatch: pytest.MonkeyPatch) -> FeishuApi:
    api = FeishuApi()

    def client(app_id: str, secret: str) -> FeishuClient:
        assert (app_id, secret) == (APP_ID, "app-secret")
        http = httpx.AsyncClient(
            base_url="https://open.feishu.cn", transport=httpx.MockTransport(api)
        )
        return FeishuClient(app_id, secret, http=http)

    monkeypatch.setattr(lifecycle, "FeishuClient", client)
    return api


async def until(
    factory: Any, messenger: FakeMessenger, session: AsyncSession, owner: User, step: str
) -> AssistantLifecycle:
    """张三点了开通之后，推进到 `step` 为止。"""
    for _ in range(4):
        flow = await flow_of(session, owner.id)
        assert flow is not None
        if flow.step == step:
            return flow
        await tick(factory, messenger)
    raise AssertionError(f"没有走到 {step}")


async def accepted(  # type: ignore[no-untyped-def]
    db_engine: AsyncEngine, db_session: AsyncSession
):
    app, owner, inbound, messenger = await offered(db_engine, db_session)
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.offer_message_id is not None
    clicked = click_event(messenger.token(), flow.offer_message_id)
    assert await inbound.accept(clicked) == "provision_started"
    return app, owner, messenger


# 授权卡片与私聊菜单真的发出去 -------------------------------------------------------------------


@pytest.mark.parametrize(
    "case", ["replaced", "refused", "unreachable", "secret_unreadable", "app_disabled"]
)
async def test_the_authorization_card_is_replaced_without_holding_up_the_assistant(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    feishu: FeishuApi,
    case: str,
) -> None:
    """授权一完成就把卡片上的按钮换掉；换不成（飞书报错、连不上、应用凭证读不出）也照样开通好。"""
    _, auth = install(monkeypatch)
    app, owner, messenger = await accepted(db_engine, db_session)
    factory = make_session_factory(db_engine)
    flow = await until(factory, messenger, db_session, owner, "await_grant")
    message_id = flow.offer_message_id
    auth.approve()
    if case == "refused":
        body = {"code": 230001, "msg": "synthetic"}
        feishu.refuse["PATCH"] = httpx.Response(400, json=body)
    elif case == "unreachable":
        feishu.refuse["PATCH"] = httpx.ConnectError("synthetic")
    elif case == "secret_unreadable":
        app.secret_enc = Cipher(b"\x01" * 32).encrypt("app-secret", SECRET_AAD)
    elif case == "app_disabled":
        app.enabled = False
    await db_session.commit()
    await poll_now(db_session)

    await lifecycle_runner.tick(factory, CIPHER, utcnow() + timedelta(seconds=12))
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.outcome == "done", flow and flow.error_code
    bot = await db_session.get(Bot, flow.bot_id, populate_existing=True)
    assert bot is not None and bot.assistant_state == "active"
    if case == "secret_unreadable":
        assert feishu.calls == []
        return
    # 换卡片失败、员工应用停用了，都不影响后面的欢迎语。
    texts = [b for p, b in feishu.sent("POST") if p == "/open-apis/im/v1/messages"]
    assert [json.loads(b["content"]) for b in texts] == [{"text": provisioning.welcome_text()}]
    if case == "app_disabled":
        assert feishu.sent("PATCH") == []
        return
    [(path, sent)] = feishu.sent("PATCH")
    assert path == f"/open-apis/im/v1/messages/{message_id}"
    assert list(sent) == ["content"]
    assert json.loads(sent["content"]) == provisioning.granted_card()


async def test_the_private_menu_is_set_and_removed_through_the_assistant_app(
    db_engine: AsyncEngine, db_session: AsyncSession, feishu: FeishuApi
) -> None:
    bot, _ = await seed_assistant(db_session)
    app = await db_session.get(PlatformApp, bot.platform_app_id)
    assert app is not None
    app.app_id, app.secret_enc = APP_ID, CIPHER.encrypt("app-secret", SECRET_AAD)
    await _attach_settings(db_session, bot, pid="u_owner", watch_enabled=True)
    factory, now = make_session_factory(db_engine), utcnow()

    async def sync() -> int:
        done = await bot_menu.tick(factory, CIPHER, now, public_base_url=BASE)
        return done["assistant_bot_menus_synced"]

    assert await sync() == 1
    items = bot_menu.build_items(show_shift=True, assistant_url=f"{BASE}/my-assistant")
    who = {"user_id_type": "user_id"}
    assert feishu.calls == [
        ("POST", MENU, who, {"user_id": "u_owner", "bot_menu": {"bot_menu_items": items}})
    ]
    feishu.calls.clear()
    bot.assistant_state, bot.enabled = "deprovisioned", False
    await db_session.commit()
    assert await sync() == 1
    assert feishu.calls == [("DELETE", MENU, who, {"user_id": "u_owner"})]
    prefs = await db_session.get(AssistantSettings, bot.id, populate_existing=True)
    assert prefs is not None and prefs.bot_menu_synced == bot_menu.CLEARED


# 两个看护进程同时在跑 ---------------------------------------------------------------------------


class SlowMessenger(FakeMessenger):
    """发卡片时停在半路，等用例放行：模拟换主时旧进程还没做完这一步。"""

    def __init__(self) -> None:
        super().__init__()
        self.sending, self.proceed = asyncio.Event(), asyncio.Event()

    async def _send(self, *args: Any, **kw: Any) -> tuple[str, str]:
        self.sending.set()
        await self.proceed.wait()
        return await super()._send(*args, **kw)


async def test_two_schedulers_do_not_both_run_the_same_step(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧进程正在发授权卡片：新进程不等它、也不再发一张（后一张会让前一张失效）。"""
    install(monkeypatch)
    _, owner, messenger = await accepted(db_engine, db_session)
    factory = make_session_factory(db_engine)
    await until(factory, messenger, db_session, owner, "start_grant")
    slow, other = SlowMessenger(), FakeMessenger()
    first = asyncio.create_task(tick(factory, slow))
    second = None
    try:
        await asyncio.wait_for(slow.sending.wait(), 30)
        second = asyncio.create_task(tick(factory, other))
        done, _ = await asyncio.wait({second}, timeout=15)
    finally:
        slow.proceed.set()
        await asyncio.gather(first, *([second] if second else []))
    assert done == {second}, "新进程在等旧进程放锁"
    assert other.cards == [] and len(slow.cards) == 1
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and (flow.step, flow.issued, flow.attempts) == ("await_grant", 1, 0)


async def test_a_step_another_scheduler_just_handled_is_not_repeated(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧进程先读好了到期名单才卡在前一位身上：轮到后一位时，新进程已试过并排了重试，就不能马上再来一次。"""
    install(monkeypatch)
    app, owner, inbound, messenger = await offered(db_engine, db_session)
    factory = make_session_factory(db_engine)
    clicks = [(messenger.token(), OWNER_PID)]
    behind = await member(db_session, login="lisi", pid="lisi")
    await db_session.commit()
    await inbound.accept(message_event("lisi"))
    await tick(factory, messenger)
    clicks.append((messenger.token(), "lisi"))
    for person, (token, pid) in zip((owner, behind), clicks, strict=True):
        flow = await flow_of(db_session, person.id)
        assert flow is not None and flow.offer_message_id is not None
        click = click_event(token, flow.offer_message_id, pid=pid, open_id=f"ou_{pid}")
        assert await inbound.accept(click) == "provision_started"
    for person in (owner, behind):
        await until(factory, messenger, db_session, person, "start_grant")
    # 张三的先到期，排在前面。
    for minutes, person in ((10, owner), (9, behind)):
        await db_session.execute(
            update(AssistantLifecycle)
            .where(AssistantLifecycle.owner_id == person.id)
            .values(next_attempt_at=utcnow() - timedelta(minutes=minutes))
        )
    await db_session.commit()

    slow, other = SlowMessenger(), FakeMessenger()
    other.fail = True
    first = asyncio.create_task(tick(factory, slow))
    try:
        await asyncio.wait_for(slow.sending.wait(), 30)
        await asyncio.wait_for(tick(factory, other), 30)
    finally:
        slow.proceed.set()
        await first
    assert [pid for pid, _ in slow.cards] == [OWNER_PID]
    flow = await flow_of(db_session, behind.id)
    assert flow is not None and (flow.step, flow.attempts) == ("start_grant", 1)


# 一位出错不挡别人 -------------------------------------------------------------------------------


class UnreachableOwner(FakeMessenger):
    """给张三发消息总是失败（例如他已不在应用的可用范围里），别人照常。"""

    async def _send(
        self, session: AsyncSession, app_id: uuid.UUID, user_id: str, *rest: Any, **kw: Any
    ) -> tuple[str, str]:
        if user_id == OWNER_PID:
            raise lifecycle.StepRetry("feishu_230013")
        return await super()._send(session, app_id, user_id, *rest, **kw)


async def test_a_notice_that_cannot_be_sent_does_not_stop_the_round(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一轮里排在后面的人照常收到通知，之后的旧目录清理、菜单同步也照跑。"""
    node, _ = install(monkeypatch)
    app = await assistant_app(db_session)
    people = [
        await member(db_session),
        await member(db_session, login="lisi", pid="lisi"),
    ]
    nobody = {"mode": "listed", "department_ids": [], "user_ids": []}
    db_session.add(Setting(key="assistant_eligibility", value=nobody))
    bot, _ = await seed_assistant(db_session)
    await _attach_settings(db_session, bot, pid="u_other")
    relay = await pool_relay(db_session)
    await retired_dirs.retire(
        db_session, bot_id=bot.id, relay_id=relay.id, working_dir="/srv/pa/old"
    )
    await db_session.commit()
    factory = make_session_factory(db_engine)
    inbound = Door(factory, app.id)
    for minutes, person in enumerate(people):
        await inbound.accept(message_event("zhangsan" if minutes == 0 else "lisi"))
        # 张三的先到期，排在前面。
        await db_session.execute(
            update(AssistantLifecycle)
            .where(AssistantLifecycle.owner_id == person.id)
            .values(next_attempt_at=utcnow() - timedelta(minutes=10 - minutes))
        )
        await db_session.commit()

    messenger = UnreachableOwner()
    counts = await tick(factory, messenger)
    assert counts["assistant_lifecycle_steps"] == 2
    assert messenger.texts == [("lisi", eligibility.REASONS["not_listed"])]
    for person in people:
        flow = await flow_of(db_session, person.id)
        assert flow is not None and flow.outcome == "ineligible"
    assert ("workspace-remove", {"working_dir": "/srv/pa/old", "bot_id": str(bot.id)}) in node.calls
    assert await db_session.scalar(select(func.count()).select_from(AssistantRetiredDir)) == 0
    assert [(op, pid) for op, pid, _ in messenger.menus] == [("set", "u_other")]


@pytest.mark.parametrize("stuck_index", [0, 1], ids=["first_stuck", "second_stuck"])
async def test_one_departed_member_that_fails_does_not_stop_the_others(
    migrated_database: str, db_engine: AsyncEngine, db_session: AsyncSession, stuck_index: int
) -> None:
    """两位成员离职，其中一位的记录这一刻处理不了（被别的事务锁着，到时限报错）：另一位照常进宽限期。"""
    # 处理顺序不固定，两位轮流当出错的那一位。
    pair = [await seed_assistant(db_session) for _ in range(2)]
    stuck, stuck_owner = pair.pop(stuck_index)
    [(_, other_owner)] = pair
    stuck_owner.status = other_owner.status = "disabled"
    await db_session.commit()
    # 看护进程这边等锁最多 0.2 秒就报错，不必真的等。
    impatient = create_async_engine(
        migrated_database, connect_args={"server_settings": {"lock_timeout": "200ms"}}
    )
    factory = make_session_factory(impatient)
    try:
        async with make_session_factory(db_engine)() as holder:
            await holder.execute(select(Bot.id).where(Bot.id == stuck.id).with_for_update())
            counts = await tick(factory, FakeMessenger())
            assert counts["assistant_departures"] == 1
            flow = await flow_of(db_session, other_owner.id)
            assert flow is not None and (flow.step, flow.trigger) == ("grace", "member_left")
            assert await flow_of(db_session, stuck_owner.id) is None
        # 锁放开之后的下一轮，这一位也进宽限期。
        assert (await tick(factory, FakeMessenger()))["assistant_departures"] == 1
        flow = await flow_of(db_session, stuck_owner.id)
        assert flow is not None and flow.step == "grace"
    finally:
        await impatient.dispose()
