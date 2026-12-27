"""飞书子进程主循环：真的跑 `run_child` / `run_app`，只把飞书接口和长连接换成假的。

事件经 SDK 的事件分发器进来、落库后才应答，出站从库里取，租约、应用锁、唤醒通知都是真的。
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import os
import signal
from collections.abc import AsyncIterator, Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from lark_oapi.channel import BotIdentity
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql.asyncpg import AsyncAdapt_asyncpg_connection
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.util import await_only

from coreman.core.assistants import keys, sealed
from coreman.core.assistants.apps import SECRET_AAD
from coreman.core.assistants.records import new_assistant_bot
from coreman.core.bots.secrets import CREDENTIALS_AAD, encrypt_json
from coreman.core.bus import app_leases, instances, leases, outbox
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    AppLease,
    Bot,
    BotLease,
    FeishuSentMessage,
    InboundEvent,
    OutboxItem,
    PlatformApp,
    Task,
    User,
    UserIdentity,
)
from coreman.core.db.session import make_session_factory
from coreman.core.platforms.feishu import FeishuError
from coreman.runtime.gateway_feishu import app_child, child
from coreman.runtime.gateway_feishu.app_outbound import AppOutbound
from coreman.runtime.gateway_feishu.channel import DurableChannel
from coreman.runtime.gateway_feishu.transport import OUTBOX_PER_ROUND, FeishuTransport
from tests.integration.test_feishu_transport import RICH_ANSWER, FakeAPI, tags_of
from tests.integration.worker_helpers import MASTER

pytestmark = pytest.mark.usefixtures("runtime_settings", "assistant_master")

APP = "cli_example"
USER = "u_zhang"
LIMIT = 10.0
both = pytest.mark.parametrize("kind", ["bot", "app"])


class Platform(FakeAPI):
    """假飞书接口：每个群里只有一个真人。"""

    closed = False

    async def call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if path.endswith("/reactions") or (method == "GET" and "/im/v1/chats/" in path):
            self.calls.append((method, path, kwargs.get("json") or {}))
            return {"data": {"reaction_id": "reaction1", "user_count": 1}}
        return await super().call(method, path, **kwargs)

    async def aclose(self) -> None:
        self.closed = True

    def texts(self) -> list[str]:
        """发到会话里的文字，按发送先后。"""
        return [
            segment["text"]
            for _, path, body in self.calls
            if path == "/open-apis/im/v1/messages" and body["msg_type"] == "post"
            for line in json.loads(body["content"])["zh_cn"]["content"]
            for segment in line
        ]

    def head_counts(self) -> list[str]:
        """查过真人数的群：调度员决定要不要「收到即打」表情时才会查。"""
        return [p.rsplit("/", 1)[1] for m, p, _ in self.calls if m == "GET" and "/chats/" in p]


class LongConnection(DurableChannel):
    """只把 WebSocket 换掉。"""

    knows_itself = True
    connected = False

    async def start_background(self, *, timeout: float | None = None) -> None:  # noqa: ASYNC109
        if self.knows_itself:
            self.identify()
        self.connected = True

    def identify(self) -> None:
        self._store_bot_identity(BotIdentity(open_id="ou_bot"))

    async def disconnect(self) -> None:
        self.connected = False

    async def push(self, event: dict[str, Any]) -> None:
        """平台推来一个事件（和 SDK 一样在另一个线程里分发）；没落库会抛错，平台据此重推。"""
        assert self.connected
        payload = json.dumps({"schema": "2.0", **event}).encode()
        await asyncio.to_thread(self.dispatcher._do_without_validation, payload)


class World:
    """一个机器人（或一个助理应用）、它在 gw-a 上的租约，和把它的子进程跑起来的办法。"""

    def __init__(self, session: Any, engine: Any, kind: str) -> None:
        self.session, self.kind = session, kind
        self.factory = make_session_factory(engine)
        self.api = Platform()
        self.channels: list[LongConnection] = []
        self.supervisor = SimpleNamespace(alive=True)
        self.supervisor.is_alive = lambda: self.supervisor.alive
        self.task: asyncio.Task[None] | None = None
        self.numbers = itertools.count(1)

    async def seed(self, **bot: Any) -> World:
        session, cipher = self.session, Cipher(MASTER)
        owner = User(login_name="zhangsan", display_name="张三")
        session.add(owner)
        await session.flush()
        session.add(UserIdentity(user_id=owner.id, platform="feishu", platform_user_id=USER))
        for name in ("gw-a", "gw-b"):
            await instances.register(
                session, instance_id=name, service="gateway-feishu", version="dev", capacity=None
            )
        if self.kind == "app":
            app = PlatformApp(
                platform="feishu",
                name="个人助理",
                capabilities=["assistant"],
                app_id=APP,
                secret_enc=cipher.encrypt("synthetic", SECRET_AAD),
            )
            session.add(app)
            await session.flush()
            await session.refresh(app)
            await keys.ensure_key(session, sealed.master(), owner.id)
            self.bot = new_assistant_bot(
                owner, app, relay_server_id=None, model="m", working_dir="/w", credentials_enc="x"
            )
            self.bot.assistant_state = "active"
            session.add(self.bot)
            await app_leases.ensure_rows(session)
            self.key = app.id
        else:
            credentials = {"app_id": APP, "app_secret": "synthetic"}
            self.bot = Bot(
                bot_key="demo-bot",
                platform="feishu",
                name="demo-bot",
                created_by=owner.id,
                model="m",
                working_dir="/d",
                credentials_enc=encrypt_json(cipher, credentials, CREDENTIALS_AAD),
                **bot,
            )
            session.add(self.bot)
            await session.flush()
            await leases.ensure_rows(session, "feishu")
            self.key = self.bot.id
        self.generation = await self.acquire("gw-a")
        await session.commit()
        return self

    async def acquire(self, instance_id: str) -> int:
        if self.kind == "app":
            generation = await app_leases.acquire(self.session, self.key, instance_id)
            assert generation is not None
            return generation
        lease = await leases.acquire(
            self.session, bot_id=self.key, platform="feishu", instance_id=instance_id
        )
        assert lease is not None
        return lease.generation

    async def hand_over(self) -> int:
        """gw-a 要停机：标上交接，gw-b 认领。"""
        store = app_leases if self.kind == "app" else leases
        assert await store.request_handoff(self.session, "gw-a") == 1
        generation = await self.acquire("gw-b")
        await self.session.commit()
        return generation

    async def lease_state(self) -> str:
        row = await self.session.get(
            AppLease if self.kind == "app" else BotLease, self.key, populate_existing=True
        )
        return str(row.connection_state)

    def run(self) -> Awaitable[None]:
        run = app_child.run_app if self.kind == "app" else child.run_child
        return run(self.key, "gw-a", self.generation)

    @contextlib.asynccontextmanager
    async def running(self) -> AsyncIterator[LongConnection]:
        self.task = asyncio.ensure_future(self.run())
        try:
            await self.until(lambda: bool(self.channels) and self.channels[0].connected)
            yield self.channels[0]
        finally:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    async def until(self, check: Callable[[], Any]) -> None:
        """等到条件成立；子进程这期间退出了就当场失败。"""
        async with asyncio.timeout(LIMIT):
            while True:
                met = check()
                if await met if asyncio.iscoroutine(met) else met:
                    return
                assert self.task is not None and not self.task.done(), "子进程提前退出"
                await asyncio.sleep(0.01)

    async def exited(self) -> None:
        assert self.task is not None
        async with asyncio.timeout(LIMIT):
            await asyncio.shield(self.task)

    async def stop(self) -> None:
        """supervisor 停掉子进程用的就是 SIGTERM；处理函数只在主循环活着时才装着。"""
        assert self.task is not None and not self.task.done()
        os.kill(os.getpid(), signal.SIGTERM)
        await self.exited()

    async def notice(self, text: str, *, commit: bool = True, **payload: Any) -> None:
        await outbox.add(
            self.session,
            bot_id=self.bot.id,
            platform="feishu",
            kind="send",
            dedupe_key=f"notice:{text}",
            target={"chat_id": "oc_notice"},
            payload=payload or {"text": text},
        )
        if commit:
            await self.session.commit()

    async def count(self, model: Any, *where: Any) -> int:
        async with self.factory() as session:
            return await session.scalar(select(func.count()).select_from(model).where(*where)) or 0


@pytest.fixture
def world(db_session, db_engine, monkeypatch):
    worlds: list[World] = []

    def make(kind: str = "bot") -> World:
        made = World(db_session, db_engine, kind)
        worlds.append(made)
        return made

    def connect(**kwargs: Any) -> LongConnection:
        channel = LongConnection(**kwargs)
        worlds[-1].channels.append(channel)
        return channel

    monkeypatch.setattr("coreman.runtime.gateway_feishu.transport.CALL_SPACING_SECONDS", 0)
    # 子进程由 supervisor 拉起才有父进程哨兵；用例在本进程里直接跑它。
    monkeypatch.setattr("multiprocessing.parent_process", lambda: worlds[-1].supervisor)
    for module in (child, app_child):
        monkeypatch.setattr(module, "FeishuClient", lambda app_id, secret: worlds[-1].api)
        monkeypatch.setattr(module, "DurableChannel", connect)
        monkeypatch.setattr(module, "configure_logging", lambda **kwargs: None)
        monkeypatch.setattr(module, "IDLE_POLL_SECONDS", 0.02)
        monkeypatch.setattr(module, "ERROR_BACKOFF_SECONDS", 0.02)
    return make


@pytest.fixture
async def outsider(db_engine):
    """接手的网关用来拿应用锁的常驻连接。"""
    engine = create_async_engine(db_engine.url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    async with engine.connect() as connection:
        yield connection
    await engine.dispose()


def text_message(
    mid: str,
    *,
    chat_id: str = "oc_group",
    chat_type: str = "group",
    mention: bool = False,
    sender_type: str = "user",
) -> dict[str, Any]:
    mentions = [{"key": "@_user_1", "id": {"open_id": "ou_bot"}, "name": "demo-bot"}]
    return {
        "header": {"app_id": APP, "event_type": "im.message.receive_v1", "event_id": f"ev_{mid}"},
        "event": {
            "sender": {
                "sender_type": sender_type,
                "sender_id": {"user_id": USER, "open_id": "ou_zhang"},
            },
            "message": {
                "message_id": mid,
                "chat_id": chat_id,
                "chat_type": chat_type,
                "message_type": "text",
                "content": json.dumps({"text": "帮我看下订单"}),
                "mentions": mentions if mention else [],
            },
        },
    }


def private_message(mid: str) -> dict[str, Any]:
    return text_message(mid, chat_id="oc_private", chat_type="p2p")


def entered(event_type: str, event_id: str, chat_id: str) -> dict[str, Any]:
    return {
        "header": {"app_id": APP, "event_type": event_type, "event_id": event_id},
        "event": {"chat_id": chat_id, "operator_id": {"user_id": USER, "open_id": "ou_zhang"}},
    }


BOT_ADDED = "im.chat.member.bot.added_v1"
CHAT_OPENED = "im.chat.access_event.bot_p2p_chat_entered_v1"


# ---------------------------------------------------------------- 主循环


@both
async def test_connects_then_delivers_until_told_to_stop(world, outsider, monkeypatch, kind):
    seat = await world(kind).seed()
    # 兜底轮询拉到很长，等它睡下了再排第二条：只能靠出站通知唤醒主循环。
    module, name = (app_child, "wait_for_notice") if kind == "app" else (child, "wait_for_work")
    sleep, asleep = getattr(module, name), asyncio.Event()

    async def fall_asleep(*args: Any) -> None:
        asleep.set()
        await sleep(*args)

    monkeypatch.setattr(module, name, fall_asleep)
    monkeypatch.setattr(module, "IDLE_POLL_SECONDS", 600.0)
    await seat.notice("连上之前就排着的")
    async with seat.running() as channel:
        await seat.until(lambda: seat.api.texts() == ["连上之前就排着的"])
        # 交接要等这个状态：没标上，每次发布旧连接都会干等到超时。
        assert await seat.lease_state() == "subscribed"
        await seat.until(asleep.is_set)
        await seat.notice("连上之后才来的")
        await seat.until(lambda: seat.api.texts()[1:] == ["连上之后才来的"])
        assert not await child.take_app_lock(outsider, APP, wait=0)
        await seat.stop()
        assert not channel.connected and seat.api.closed
        # 应用锁随连接关闭放掉，下一个子进程马上能连。
        assert await child.take_app_lock(outsider, APP, wait=1, poll=0.02)
    assert await seat.count(OutboxItem, OutboxItem.status != "sent") == 0


@both
async def test_backlog_is_sent_without_waiting_between_rounds(world, monkeypatch, kind):
    """一轮最多发 20 条：没发完就接着来，不等通知或兜底轮询。"""
    seat = await world(kind).seed()
    for module in (child, app_child):
        monkeypatch.setattr(module, "IDLE_POLL_SECONDS", 600.0)
    wanted = [f"第{n}条" for n in range(OUTBOX_PER_ROUND + 2)]
    for text in wanted:
        await seat.notice(text, commit=False)
    await seat.session.commit()
    async with seat.running():
        await seat.until(lambda: seat.api.texts() == wanted)


@both
async def test_sending_goes_on_while_a_returned_connection_is_still_closing(
    world, monkeypatch, kind
):
    module = app_child if kind == "app" else child
    factories: list[Any] = []
    idle, closing, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    def make_factory(engine: Any) -> Any:
        factories.append(make_session_factory(engine))
        return factories[-1]

    async def wait_for_notice(*args: Any) -> None:
        idle.set()
        await child_wait(*args)

    def slow_close(conn: Any) -> None:
        closing.set()
        await_only(closed.wait())
        close(conn)

    child_wait = child.wait_for_notice
    close = AsyncAdapt_asyncpg_connection.close
    monkeypatch.setattr(module, "make_session_factory", make_factory)
    monkeypatch.setattr(module, "wait_for_notice", wait_for_notice)
    monkeypatch.setattr(module, "IDLE_POLL_SECONDS", 60)  # 只由下面那条通知唤醒
    seat = await world(kind).seed()
    async with seat.running():
        async with asyncio.timeout(LIMIT):
            await idle.wait()
        # 连接池此刻闲着。两条连接都借出再还回；要是还回时去关连接，就一直关不完。
        with monkeypatch.context() as patch:
            patch.setattr(AsyncAdapt_asyncpg_connection, "close", slow_close)
            first, second = factories[0](), factories[0]()
            await first.scalar(select(1))
            await second.scalar(select(1))
            await first.close()
            returning = asyncio.create_task(second.close())
            hanging = asyncio.create_task(closing.wait())
            await asyncio.wait([returning, hanging], return_when=asyncio.FIRST_COMPLETED)
            try:
                await seat.notice("照常发出")
                await seat.until(lambda: seat.count(OutboxItem, OutboxItem.status == "sent"))
                # 正文也存下了：以后有人引用这条消息时读得到。
                assert await seat.count(FeishuSentMessage) == 1
            finally:
                closed.set()
                hanging.cancel()
                await returning


@both
@pytest.mark.parametrize(
    "failure", [RuntimeError("synthetic"), FeishuError(99991400)], ids=["crash", "refused"]
)
async def test_a_failed_round_is_retried_instead_of_ending_the_child(
    world, monkeypatch, kind, failure
):
    seat = await world(kind).seed()
    module, name = (app_child, "AppOutbound") if kind == "app" else (child, "FeishuTransport")
    failures = iter([failure, failure])

    class Flaky(getattr(module, name)):
        async def round(self) -> bool:
            for exc in failures:
                raise exc
            return await super().round()

    monkeypatch.setattr(module, name, Flaky)
    await seat.notice("抖动过后照发")
    async with seat.running() as channel:
        await seat.until(lambda: seat.api.texts() == ["抖动过后照发"])
        assert channel.connected


@both
async def test_exits_to_reconnect_when_the_credentials_change(world, kind):
    seat = await world(kind).seed()
    async with seat.running() as channel:
        cipher = Cipher(MASTER)
        if kind == "app":
            values = {"secret_enc": cipher.encrypt("rotated", SECRET_AAD)}
            await seat.session.execute(update(PlatformApp).values(**values))
        else:
            enc = encrypt_json(cipher, {"app_id": APP, "app_secret": "rotated"}, CREDENTIALS_AAD)
            await seat.session.execute(update(Bot).values(credentials_enc=enc))
        await seat.session.commit()
        await seat.exited()
        assert not channel.connected


@both
async def test_exits_when_the_supervisor_is_gone(world, kind):
    seat = await world(kind).seed()
    async with seat.running() as channel:
        seat.supervisor.alive = False
        await seat.exited()
        assert not channel.connected


@both
async def test_does_not_connect_without_holding_the_lease(world, kind):
    seat = await world(kind).seed()
    seat.generation -= 1  # 启动途中租约已经换了一代
    async with asyncio.timeout(LIMIT):
        await seat.run()
    assert seat.channels == [] and await seat.lease_state() == "connecting"


@pytest.mark.parametrize("kind", ["bot", "app", "assistant"])
async def test_does_not_connect_for_a_record_it_should_not_serve(world, kind):
    """拉起途中被停用的不连；助理记录归应用子进程管，按普通机器人拉起也不连。"""
    seat = await world("app" if kind == "assistant" else kind).seed()
    if kind != "assistant":
        await seat.session.execute(
            update(Bot if kind == "bot" else PlatformApp).values(enabled=False)
        )
        await seat.session.commit()
    async with asyncio.timeout(LIMIT):
        if kind == "assistant":
            await child.run_child(seat.bot.id, "gw-a", seat.generation)
        else:
            await seat.run()
    assert seat.channels == [] and seat.api.calls == []
    assert await seat.lease_state() == "connecting"


@both
async def test_does_not_connect_while_the_app_is_connected_elsewhere(
    world, outsider, monkeypatch, kind
):
    seat = await world(kind).seed()
    assert await child.take_app_lock(outsider, APP, wait=0)
    monkeypatch.setitem(child.take_app_lock.__kwdefaults__, "wait", 0)
    with pytest.raises(RuntimeError, match="already connected"):
        async with asyncio.timeout(LIMIT):
            await seat.run()
    assert seat.channels == [] and seat.api.calls == []
    assert await seat.lease_state() == "connecting"


async def test_bot_settings_apply_without_reconnecting(world):
    """富卡片开关、名字、欢迎语、群聊旁听都在后台随时会改：下一轮就生效。"""
    seat = await world().seed()
    async with seat.running() as channel:
        await seat.session.execute(
            update(Bot).values(
                rich_cards=False, name="订单助手", welcome_message="你好", group_observe="shadow"
            )
        )
        await seat.session.commit()

        async def observed() -> bool:
            await channel.push(text_message(f"om_{next(seat.numbers)}"))
            return await seat.count(InboundEvent) > 0

        async def welcomed() -> bool:
            await channel.push(entered(BOT_ADDED, f"ev_{next(seat.numbers)}", "oc_new"))
            return "你好" in seat.api.texts()

        await seat.until(observed)
        await seat.until(welcomed)
        # 走到这里主循环已经按新设置转过一轮。
        await seat.notice("报表", markdown=RICH_ANSWER)
        done = {"group": True, "user": USER, "task_id": 1, "seconds": 70, "question": "查订单"}
        await seat.notice("完成提醒", _long_done=done, markdown="已完成")
        await seat.until(lambda: any("app_feed_card" in path for _, path, _ in seat.api.calls))
    [report] = [
        json.loads(body["content"])
        for _, path, body in seat.api.calls
        if path == "/open-apis/im/v1/messages" and body["msg_type"] == "interactive"
    ]
    assert "近 3 天" in json.dumps(report, ensure_ascii=False) and "chart" not in tags_of(report)
    [feed] = [body for _, path, body in seat.api.calls if "app_feed_card" in path]
    assert feed["feed_cards"][0]["app_feed_card"]["title"] == "订单助手：回复已生成"


# ---------------------------------------------------------------- 交接


@both
async def test_after_hand_over_it_stops_sending_but_keeps_receiving(world, outsider, kind):
    seat = await world(kind).seed()
    await seat.notice("交接之前")
    async with seat.running() as channel:
        await seat.until(lambda: seat.api.texts() == ["交接之前"])
        before = len(seat.api.calls)
        generation = await seat.hand_over()
        # 接手方要先拿到应用锁才能连：拿不到会一直等到超时退出。
        assert await child.take_app_lock(outsider, APP, wait=5, poll=0.02)
        # 出站锁也交出来了：交接之后的消息由接手方发。
        successor_api = Platform()
        successor: Any
        if kind == "app":
            successor = AppOutbound(
                seat.factory,
                successor_api,
                app=seat.key,
                instance_id="gw-b",
                generation=generation,
                guard=outsider,
            )
        else:
            successor = FeishuTransport(
                seat.factory,
                successor_api,
                bot_id=seat.key,
                instance_id="gw-b",
                generation=generation,
                guard=outsider,
            )
        await seat.notice("交接之后")
        await successor.round()
        assert successor_api.texts() == ["交接之后"]
        # 接手方连上之前，用户发来的消息还从旧连接进来，照样落库排队。
        await channel.push(private_message("om_between"))
        assert await seat.count(InboundEvent, InboundEvent.platform_msg_id == "om_between") == 1
        assert await seat.count(Task, Task.kind == "chat") == 1
        _, alive = await asyncio.wait({seat.task}, timeout=0.2)
        assert alive and channel.connected
        assert len(seat.api.calls) == before
        # supervisor 看到接手方连上之后才停掉它。
        await seat.stop()
        assert not channel.connected


@pytest.mark.parametrize(
    ("alive", "seconds"), [(False, 60.0), (True, 0.0)], ids=["orphan", "overdue"]
)
async def test_a_handed_over_connection_is_not_kept_forever(alive, seconds):
    supervisor = SimpleNamespace(is_alive=lambda: alive)
    async with asyncio.timeout(0.5):
        await child.linger(asyncio.Event(), supervisor, seconds)


# ---------------------------------------------------------------- 入站


async def test_group_messages_are_redelivered_until_the_bot_knows_itself(world, monkeypatch):
    """刚连上还没取到自己的身份：认不出群消息 @ 的是不是自己，不能应答，要平台重推。"""
    monkeypatch.setattr(LongConnection, "knows_itself", False)
    seat = await world().seed()
    mentioned = text_message("om_early", mention=True)
    async with seat.running() as channel:
        with pytest.raises(RuntimeError, match="redelivery required"):
            await channel.push(mentioned)
        assert await seat.count(InboundEvent) == 0
        # 私聊不用认 @：照常收下。
        await channel.push(private_message("om_private"))
        assert await seat.count(Task) == 1
        channel.identify()
        await channel.push(mentioned)
        stored = InboundEvent.platform_msg_id == "om_early"
        assert await seat.count(InboundEvent, stored) == 1 and await seat.count(Task) == 2


@pytest.mark.parametrize(
    ("role", "observe", "acked"),
    [
        ("dispatcher", "shadow", ["oc_plain"]),
        ("dispatcher", "on", ["oc_plain"]),
        ("member", "on", []),
        ("dispatcher", "off", []),
    ],
    ids=["shadow", "live", "member", "off"],
)
async def test_only_a_dispatcher_acknowledges_plain_group_messages(world, role, observe, acked):
    """单人群里收到就打「处理中」只给调度员、只给人说的没 @ 它的话；其余的各有各的反应。"""
    seat = await world().seed(group_role=role, group_observe=observe)
    async with seat.running() as channel:
        for event in (
            private_message("om_1"),
            text_message("om_2", chat_id="oc_mention", mention=True),
            text_message("om_3", chat_id="oc_robot", sender_type="bot"),
            entered(BOT_ADDED, "ev_added", "oc_added"),
            text_message("om_plain", chat_id="oc_plain"),
        ):
            await channel.push(event)
        path = "/open-apis/im/v1/messages/om_plain/reactions"
        if acked:
            await seat.until(lambda: any(p == path for _, p, _ in seat.api.calls))
        else:
            await seat.notice("前面的都处理完了")
            await seat.until(lambda: seat.api.texts() == ["前面的都处理完了"])
        assert seat.api.head_counts() == acked
        assert [m for m, p, _ in seat.api.calls if p == path] == ["POST"] * len(acked)


async def test_dispatcher_turning_live_acknowledges_without_reconnecting(world):
    seat = await world().seed(group_role="member", group_observe="on")
    async with seat.running() as channel:
        await seat.session.execute(update(Bot).values(group_role="dispatcher"))
        await seat.session.commit()

        async def acknowledged() -> bool:
            await channel.push(text_message(f"om_{next(seat.numbers)}", chat_id="oc_plain"))
            return seat.api.head_counts() == ["oc_plain"]

        await seat.until(acknowledged)


async def test_dispatcher_leaves_the_emoji_to_its_successor_after_hand_over(world, outsider):
    seat = await world().seed(group_role="dispatcher", group_observe="on")
    async with seat.running() as channel:
        await seat.hand_over()
        assert await child.take_app_lock(outsider, APP, wait=5, poll=0.02)
        await channel.push(text_message("om_plain", chat_id="oc_plain"))
        await channel.push(private_message("om_private"))
        assert await seat.count(InboundEvent) == 2
        assert seat.api.calls == []


async def test_welcome_is_sent_once_per_entry_event(world):
    seat = await world().seed(welcome_message="你好，我是订单助手")
    async with seat.running() as channel:
        added = entered(BOT_ADDED, "ev_added", "oc_group")
        await channel.push(added)
        await channel.push(entered(CHAT_OPENED, "ev_opened", "oc_private"))
        await channel.push(added)  # 平台重推同一个事件
        await seat.notice("排在后面的")
        await seat.until(lambda: "排在后面的" in seat.api.texts())
        assert seat.api.texts() == ["你好，我是订单助手"] * 2 + ["排在后面的"]
        sent = [b for _, p, b in seat.api.calls if p == "/open-apis/im/v1/messages"]
        assert [b["receive_id"] for b in sent] == ["oc_group", "oc_private", "oc_notice"]
        # 只是进入会话，不算对它说了话。
        assert await seat.count(Task) == 0
