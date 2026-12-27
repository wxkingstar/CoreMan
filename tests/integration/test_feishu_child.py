"""飞书子进程整条跑起来：收到事件先落库再应答，每轮重读配置，出错歇一会儿接着投递。

只换掉进程外的东西：飞书 HTTP 接口、长连接本身（事件由用例推）、supervisor 哨兵。
归一化、判权限、落库、租约、应用独占锁、出站都是真的。
"""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
import signal
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from lark_oapi.channel.bot_identity import BotIdentity
from sqlalchemy import func, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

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
    InboundEvent,
    OutboxItem,
    PlatformApp,
    Task,
    User,
)
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_cards.reply_buttons import reply_value
from coreman.core.personal_credentials.policy import card_task_id
from coreman.core.platforms.feishu import FeishuClient, FeishuError
from coreman.runtime.gateway_feishu import app_child
from coreman.runtime.gateway_feishu import child as feishu_child
from coreman.runtime.gateway_feishu.app_outbound import AppOutbound
from coreman.runtime.gateway_feishu.channel import DurableChannel
from coreman.runtime.gateway_feishu.transport import FeishuTransport
from tests.integration.test_feishu_transport import RICH_ANSWER
from tests.integration.worker_helpers import MASTER

pytestmark = pytest.mark.usefixtures("runtime_settings", "assistant_master")

APP, ME = "cli_example", "gw-a"
OPEN_ID = "ou_bot"
MESSAGES = "/open-apis/im/v1/messages"


async def until(ready: Callable[[], Any], what: str) -> Any:
    for _ in range(400):
        value = ready()
        if asyncio.iscoroutine(value):
            value = await value
        if value:
            return value
        await asyncio.sleep(0.02)
    raise AssertionError(f"没等到：{what}")


class Feishu:
    """飞书服务端：记下每次接口调用；群里都只有一位真人。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t", "expire": 7200})
        self.calls.append((request.method, path, json.loads(request.content or b"{}")))
        data = {"user_count": "1", "message_id": f"om_sent{len(self.calls)}"}
        return httpx.Response(200, json={"code": 0, "data": {**data, "reaction_id": "react1"}})

    def client(self, app_id: str, secret: str) -> FeishuClient:
        http = httpx.AsyncClient(
            base_url="https://open.feishu.cn", transport=httpx.MockTransport(self)
        )
        return FeishuClient(app_id, secret, http=http)

    def sent(self) -> list[str]:
        """发出去的消息内容，按先后。"""
        return [body["content"] for method, path, body in self.calls if path == MESSAGES]

    def reacted(self, message_id: str) -> int:
        path = f"{MESSAGES}/{message_id}/reactions"
        return len([1 for method, p, _ in self.calls if method == "POST" and p == path])


class Rounds:
    """每轮投递开始的时刻；`faults` 里还有异常时，这一轮先抛它。"""

    def __init__(self) -> None:
        self.started: list[float] = []
        self.faults: list[Exception] = []
        self.failed: list[int] = []  # 抛了错的是第几轮

    def wrap(self, base: Any) -> Any:
        rounds = self

        class Observed(base):  # type: ignore[misc]
            async def round(self) -> bool:
                rounds.started.append(time.monotonic())
                if rounds.faults:
                    rounds.failed.append(len(rounds.started) - 1)
                    raise rounds.faults.pop(0)
                return bool(await super().round())

        return Observed

    async def settle(self) -> None:
        """等到之后新开始的一轮：此前提交的配置改动已经读到了。"""
        seen = len(self.started)
        await until(lambda: len(self.started) >= seen + 2, "子进程没有继续跑下一轮")


class Running:
    """一个跑着的子进程（同进程内的协程）与它的外部世界。"""

    def __init__(self, factory: Any, feishu: Feishu, rounds: Rounds, target: Any) -> None:
        self.factory, self.feishu, self.rounds, self.target = factory, feishu, rounds, target
        self.supervisor = SimpleNamespace(alive=True)
        self.supervisor.is_alive = lambda: self.supervisor.alive
        self.channels: list[Any] = []
        self.task: asyncio.Task[None]

    @property
    def channel(self) -> Any:
        return self.channels[-1]

    async def push(self, raw: dict[str, Any]) -> Any:
        """长连接线程收到一条事件；返回就是应答了，抛错就是没应答、等飞书重推。"""
        handler = (
            self.channel._on_p2_card_action_trigger
            if raw["header"]["event_type"] == "card.action.trigger"
            else self.channel._persist_before_ack
        )
        return await asyncio.to_thread(handler, raw)

    async def stored(self, model: Any = InboundEvent) -> list[Any]:
        async with self.factory() as session:
            return list(await session.scalars(select(model).order_by(model.id)))

    async def edit(self, **values: Any) -> None:
        async with self.factory() as session:
            await session.execute(
                update(type(self.target)).filter_by(id=self.target.id).values(**values)
            )
            await session.commit()

    async def say(self, bot_id: uuid.UUID, key: str, **payload: Any) -> None:
        async with self.factory() as session:
            await outbox.add(
                session,
                bot_id=bot_id,
                platform="feishu",
                kind="send",
                dedupe_key=key,
                target={"chat_id": "oc1"},
                payload=payload,
            )
            await session.commit()


@pytest.fixture
def spawn(db_engine: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr("coreman.runtime.gateway_feishu.transport.CALL_SPACING_SECONDS", 0)
    factory = make_session_factory(db_engine)

    @asynccontextmanager
    async def start(target: Any, *, identity: str | None = OPEN_ID) -> AsyncIterator[Running]:
        feishu, rounds = Feishu(), Rounds()
        running = Running(factory, feishu, rounds, target)

        class Channel(DurableChannel):
            closed = False

            def __init__(self, **kwargs: Any) -> None:
                super().__init__(ack_timeout=20, **kwargs)  # 机器忙时也不误判成超时

            async def start_background(self, **_: Any) -> None:
                running.channels.append(self)

            async def disconnect(self) -> None:
                self.closed = True

            @property
            def bot_identity(self) -> BotIdentity | None:
                return BotIdentity(open_id=identity) if identity else None

        for module in (feishu_child, app_child):
            monkeypatch.setattr(module, "DurableChannel", Channel)
            monkeypatch.setattr(module, "FeishuClient", feishu.client)
            monkeypatch.setattr(module, "IDLE_POLL_SECONDS", 0.05)
            monkeypatch.setattr(module, "ERROR_BACKOFF_SECONDS", 0.05)
        monkeypatch.setattr(feishu_child, "FeishuTransport", rounds.wrap(FeishuTransport))
        monkeypatch.setattr(app_child, "AppOutbound", rounds.wrap(AppOutbound))
        monkeypatch.setattr(multiprocessing, "parent_process", lambda: running.supervisor)
        is_bot = isinstance(target, Bot)
        entry, lease = (
            (feishu_child.run_child, BotLease) if is_bot else (app_child.run_app, AppLease)
        )
        running.task = asyncio.create_task(entry(target.id, ME, 1))  # type: ignore[operator]

        async def subscribed() -> bool:
            if running.task.done():
                running.task.result()
            async with factory() as session:
                return (await session.get(lease, target.id)).connection_state == "subscribed"

        try:
            await until(subscribed, "子进程没连上")
            await until(lambda: rounds.started, "没有开始投递")
            yield running
        finally:
            running.supervisor.alive = False
            await asyncio.wait_for(asyncio.gather(running.task, return_exceptions=True), 5)

    return start


async def _bot(session: Any, **fields: Any) -> Bot:
    owner = User(display_name="张三")
    session.add(owner)
    await session.flush()
    credentials = {"app_id": APP, "app_secret": "synthetic"}
    bot = Bot(
        bot_key="demo-bot",
        platform="feishu",
        name="demo-bot",
        created_by=owner.id,
        model="m",
        working_dir="/d",
        credentials_enc=encrypt_json(Cipher(MASTER), credentials, CREDENTIALS_AAD),
        **fields,
    )
    session.add(bot)
    await instances.register(
        session, instance_id=ME, service="gateway-feishu", version="dev", capacity=None
    )
    await session.flush()
    await leases.ensure_rows(session, "feishu")
    lease = await leases.acquire(session, bot_id=bot.id, platform="feishu", instance_id=ME)
    assert lease is not None and lease.generation == 1
    await session.commit()
    return bot


async def _app(session: Any) -> tuple[PlatformApp, Bot]:
    app = PlatformApp(
        platform="feishu",
        name="个人助理",
        capabilities=["assistant"],
        app_id=APP,
        secret_enc=Cipher(MASTER).encrypt("synthetic", SECRET_AAD),
    )
    owner = User(login_name="zhangsan", display_name="张三")
    session.add_all([app, owner])
    await session.flush()
    await session.refresh(app)
    await keys.ensure_key(session, sealed.master(), owner.id)
    assistant = new_assistant_bot(
        owner, app, relay_server_id=None, model="m", working_dir="/w", credentials_enc="x"
    )
    session.add(assistant)
    await instances.register(
        session, instance_id=ME, service="gateway-feishu", version="dev", capacity=None
    )
    await app_leases.ensure_rows(session)
    assert await app_leases.acquire(session, app.id, ME) == 1
    await session.commit()
    return app, assistant


def message(
    mid: str, *, chat: str = "group", at: bool = False, sender: str = "user", text: str = "你好"
) -> dict[str, Any]:
    mentions = [{"key": "@_user_1", "id": {"open_id": OPEN_ID}}] if at else []
    return {
        "header": {"app_id": APP, "event_type": "im.message.receive_v1", "event_id": f"ev_{mid}"},
        "event": {
            "sender": {
                "sender_type": sender,
                "sender_id": {"user_id": "u_zhang", "open_id": "ou_zhang"},
            },
            "message": {
                "message_id": mid,
                "chat_id": f"oc_{chat}",
                "chat_type": chat,
                "message_type": "text",
                "content": json.dumps({"text": text}),
                "mentions": mentions,
            },
        },
    }


def click(event_id: str, value: dict[str, Any], *, user: str = "u_zhang", form: Any = None) -> Any:
    return {
        "header": {"app_id": APP, "event_type": "card.action.trigger", "event_id": event_id},
        "event": {
            "operator": {"user_id": user, "open_id": f"ou_{user}"},
            "context": {"open_chat_id": "oc_group", "open_message_id": "om_card"},
            "action": {"value": value, "form_value": form},
        },
    }


def entered(event_id: str) -> dict[str, Any]:
    """有人第一次点开和机器人的私聊。"""
    return {
        "header": {
            "app_id": APP,
            "event_type": "im.chat.access_event.bot_p2p_chat_entered_v1",
            "event_id": event_id,
        },
        "event": {"chat_id": "oc_p2p", "operator_id": {"user_id": "u_zhang"}},
    }


# ---- 收消息 ---------------------------------------------------------------


async def test_private_message_is_stored_before_the_ack_and_only_once(db_session, spawn):
    bot = await _bot(db_session)
    async with spawn(bot) as running:
        await running.push(message("om_1", chat="p2p"))
        # 应答已经发出：这时另开会话必须看得到，否则飞书不会再推，消息就丢了。
        [event] = await running.stored()
        [task] = await running.stored(Task)
        assert (event.bot_id, event.platform_msg_id) == (bot.id, "om_1")
        assert event.reply_context["gateway_instance"] == ME
        assert (task.kind, task.bot_id, task.inbound_event_id) == ("chat", bot.id, event.id)
        assert task.payload["message"]["parts"] == [{"type": "text", "text": "你好"}]
        # 飞书重推同一条：照常应答，不再建第二个任务。
        await running.push(message("om_1", chat="p2p"))
        assert len(await running.stored()) == 1 and len(await running.stored(Task)) == 1


async def test_group_message_waits_for_redelivery_until_the_bot_knows_its_own_id(db_session, spawn):
    bot = await _bot(db_session)
    async with spawn(bot, identity=None) as running:
        # 还不知道自己的 open_id，分不清这条是不是 @ 自己：不应答，等飞书重推。
        with pytest.raises(RuntimeError, match="redelivery"):
            await running.push(message("om_1", at=True))
        assert await running.stored() == []
        # 私聊不需要认 @，照收。
        await running.push(message("om_2", chat="p2p"))
        assert [e.platform_msg_id for e in await running.stored()] == ["om_2"]


async def test_mentions_from_people_make_tasks_and_from_bots_are_only_recorded(db_session, spawn):
    bot = await _bot(db_session)
    async with spawn(bot) as running:
        await running.push(message("om_plain"))
        await running.push(message("om_at", at=True))
        await running.push(message("om_bot", at=True, sender="bot"))
        # 没开旁听时没 @ 的群消息不收；别的机器人 @ 它的留底，不当成人的提问。
        events = await running.stored()
        assert [e.platform_msg_id for e in events] == ["om_at", "om_bot"]
        assert [t.inbound_event_id for t in await running.stored(Task)] == [events[0].id]


async def test_card_clicks_answer_with_what_happened(db_session, spawn):
    bot = await _bot(db_session)
    value = reply_value("看明细", requester="u_zhang", row="r1", buttons=["看明细"])
    async with spawn(bot) as running:
        denied = await running.push(click("ev1", value, user="u_li"))
        assert denied.toast.content == "只有提问人可以选择"
        assert await running.stored() == []
        accepted = await running.push(click("ev2", value))
        assert accepted.toast.content == "已收到，马上处理"
        [task] = await running.stored(Task)
        assert task.payload["message"]["parts"] == [{"type": "text", "text": "看明细"}]


async def test_submitted_secrets_are_stored_encrypted(db_session, spawn):
    bot = await _bot(db_session)
    value = {"task_id": card_task_id(uuid.uuid4()), "event_key": "submit"}
    async with spawn(bot) as running:
        await running.push(click("ev1", value, form={"token": "synthetic-token"}))
        [event] = await running.stored()
        assert event.payload["card_action"]["sealed"].startswith("enc:")
        assert "synthetic-token" not in json.dumps(event.payload)


async def test_dispatcher_acks_only_plain_messages_from_people(db_session, spawn):
    bot = await _bot(db_session, group_role="dispatcher", group_observe="on")
    async with spawn(bot) as running:
        await running.push(message("om_bot", sender="bot"))
        await running.push(message("om_at", at=True))
        await running.push(message("om_p2p", chat="p2p"))
        await running.push(message("om_plain"))
        await until(lambda: running.feishu.reacted("om_plain"), "没有打「处理中」表情")
        await running.rounds.settle()
        paths = [path for _, path, _ in running.feishu.calls]
        # 私聊的表情由出站那边按任务状态打、做完撤；这里不管它，否则会多留一个。
        group = [p for p in paths if p.endswith("/reactions") and "/om_p2p/" not in p]
        assert group == [f"{MESSAGES}/om_plain/reactions"]
        assert [p for p in paths if "/chats/" in p] == ["/open-apis/im/v1/chats/oc_group"]


async def test_ordinary_bot_listening_in_a_group_does_not_ack(db_session, spawn):
    bot = await _bot(db_session, group_observe="on")
    async with spawn(bot) as running:
        await running.push(message("om_plain"))
        [event] = await running.stored()
        # 没 @ 它的群消息只排一个「要不要接话」的判断，不当成提问。
        [task] = await running.stored(Task)
        assert (event.platform_msg_id, task.kind) == ("om_plain", "group_observe")
        await running.rounds.settle()
        assert running.feishu.calls == []


async def test_connection_keeps_receiving_after_handing_the_lease_over(
    db_session, db_engine, spawn
):
    bot = await _bot(db_session, group_role="dispatcher", group_observe="on")
    raw = create_async_engine(db_engine.url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    async with spawn(bot) as running, raw.connect() as successor:
        assert not await feishu_child.take_app_lock(successor, APP, wait=0)
        async with running.factory() as session:
            await session.execute(
                update(BotLease)
                .where(BotLease.bot_id == bot.id)
                .values(holder_instance=None, generation=2)
            )
            await session.commit()
        # 应用独占锁交出来了，接手方拿得到。
        assert await feishu_child.take_app_lock(successor, APP, wait=5, poll=0.02)
        # 接手方连上之前这条连接照收消息，但不再往飞书发东西（表情也不打）。
        await running.push(message("om_late"))
        assert [e.platform_msg_id for e in await running.stored()] == ["om_late"]
        assert not running.channel.closed
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(running.task, 5)
        assert running.channel.closed and running.feishu.calls == []
    await raw.dispose()


# ---- 每轮重读配置 ----------------------------------------------------------


async def test_welcome_message_edits_apply_without_a_restart(db_session, spawn):
    bot = await _bot(db_session, welcome_message="旧欢迎语")
    async with spawn(bot) as running:
        await running.push(entered("ev1"))
        await until(running.feishu.sent, "欢迎语没有发出")
        assert "旧欢迎语" in running.feishu.sent()[0]
        await running.edit(welcome_message="新欢迎语")
        await running.rounds.settle()
        await running.push(entered("ev2"))
        await until(lambda: len(running.feishu.sent()) == 2, "改过的欢迎语没有发出")
        assert "新欢迎语" in running.feishu.sent()[1]


async def test_group_listening_switch_applies_without_a_restart(db_session, spawn):
    bot = await _bot(db_session, group_role="dispatcher")
    async with spawn(bot) as running:
        await running.push(message("om_1"))
        assert await running.stored() == []
        await running.edit(group_observe="shadow")
        await running.rounds.settle()
        await running.push(message("om_2"))
        assert [e.platform_msg_id for e in await running.stored()] == ["om_2"]
        # 调度员开着旁听，单人群里收到就打表情。
        await until(lambda: running.feishu.reacted("om_2"), "打开旁听后没有打表情")
        await running.edit(group_observe="off")
        await running.rounds.settle()
        await running.push(message("om_3"))
        assert len(await running.stored()) == 1


async def test_rich_card_switch_and_new_name_apply_without_a_restart(db_session, spawn):
    bot = await _bot(db_session, rich_cards=False)
    async with spawn(bot) as running:
        await running.say(bot.id, "a", markdown=RICH_ANSWER)
        await until(running.feishu.sent, "消息没有发出")
        assert '"chart"' not in running.feishu.sent()[0]
        await running.edit(rich_cards=True, name="改过的名字")
        await running.rounds.settle()
        await running.say(bot.id, "b", markdown=RICH_ANSWER)
        await until(lambda: len(running.feishu.sent()) >= 2, "打开富卡片后消息没有发出")
        assert '"chart"' in running.feishu.sent()[1]
        pending = {"user": "u_zhang", "message_id": "om_1", "question": "选哪个", "code": "T-1"}
        await running.say(bot.id, "c", _pending_feed=pending)
        [feed] = await until(
            lambda: [b for _, _, b in running.feishu.calls if "feed_cards" in b], "没有提醒"
        )
        assert feed["feed_cards"][0]["app_feed_card"]["title"] == "改过的名字：等你处理"


async def _seed(session: Any, kind: str) -> tuple[Any, Bot]:
    if kind == "bot":
        bot = await _bot(session)
        return bot, bot
    return await _app(session)


@pytest.mark.parametrize("kind", ["bot", "app"])
@pytest.mark.parametrize("reason", ["secret_rotated", "removed", "supervisor_gone"])
async def test_child_exits_and_disconnects(db_session, db_engine, spawn, kind, reason):
    target, _ = await _seed(db_session, kind)
    async with spawn(target) as running:
        await running.rounds.settle()
        assert not running.task.done()
        if reason == "supervisor_gone":
            running.supervisor.alive = False
        elif reason == "removed" and kind == "bot":
            async with running.factory() as session:
                await session.delete(await session.get(Bot, target.id))
                await session.commit()
        elif reason == "removed":
            await running.edit(enabled=False)
        elif kind == "bot":
            rotated = {"app_id": APP, "app_secret": "rotated"}
            encrypted = encrypt_json(Cipher(MASTER), rotated, CREDENTIALS_AAD)
            await running.edit(credentials_enc=encrypted)
        else:
            await running.edit(secret_enc=Cipher(MASTER).encrypt("rotated", SECRET_AAD))
        # 自己退出并断开长连接、交出应用独占锁，不占着连接用旧密钥。
        done, _ = await asyncio.wait({running.task}, timeout=10)
        assert done and running.task.exception() is None
        assert running.channel.closed
        async with db_engine.connect() as conn:
            assert await feishu_child.take_app_lock(conn, APP, wait=0)


async def test_disabled_assistant_no_longer_sends_and_its_output_lock_is_released(
    db_session, db_engine, spawn
):
    app, assistant = await _app(db_session)

    async def locked() -> bool:
        key = f"feishu-output:{assistant.id}"
        async with db_engine.connect() as conn:
            free = await conn.scalar(
                select(func.pg_try_advisory_xact_lock(func.hashtextextended(key, 0)))
            )
            return not free

    async with spawn(app) as running:
        await running.say(assistant.id, "a", markdown="第一条")
        await until(running.feishu.sent, "助理的消息没有发出")
        assert await locked()
        async with running.factory() as session:
            (await session.get(Bot, assistant.id)).enabled = False
            await session.commit()

        async def unlocked() -> bool:
            return not await locked()

        await until(unlocked, "停用的助理还占着出站锁")
        await running.say(assistant.id, "b", markdown="停用后的消息")
        await running.rounds.settle()
        assert len(running.feishu.sent()) == 1


# ---- 出错恢复 --------------------------------------------------------------


@pytest.mark.parametrize("kind", ["bot", "app"])
@pytest.mark.parametrize(
    "fault",
    [OperationalError("SELECT 1", {}, Exception("connection lost")), FeishuError(99991400)],
    ids=["database", "feishu"],
)
async def test_failed_round_pauses_then_delivery_continues(
    db_session, spawn, monkeypatch, kind, fault
):
    target, speaker = await _seed(db_session, kind)
    async with spawn(target) as running:
        for module in (feishu_child, app_child):
            monkeypatch.setattr(module, "ERROR_BACKOFF_SECONDS", 0.3)
        running.rounds.faults = [fault]
        [failed] = await until(lambda: running.rounds.failed, "没有跑到出错的那一轮")
        await running.say(speaker.id, "a", markdown="恢复后的消息")
        await until(running.feishu.sent, "出错之后不再投递")
        # 歇过退避时间才有下一轮：新消息的通知也不会让它立刻重试。
        assert running.rounds.started[failed + 1] - running.rounds.started[failed] >= 0.3
        # 连接一直留着，没有断开重连。
        assert not running.task.done() and len(running.channels) == 1
        assert not running.channel.closed
        [item] = await running.stored(OutboxItem)
        assert item.attempts == 0


@pytest.mark.parametrize("kind", ["bot", "app"])
@pytest.mark.parametrize(
    "fault", [RuntimeError("unexpected"), FeishuError(-1)], ids=["unexpected", "feishu"]
)
async def test_stop_signal_interrupts_the_pause_after_an_error(
    db_session, spawn, monkeypatch, kind, fault
):
    target, _ = await _seed(db_session, kind)
    async with spawn(target) as running:
        for module in (feishu_child, app_child):
            monkeypatch.setattr(module, "ERROR_BACKOFF_SECONDS", 60)
        running.rounds.faults = [fault]
        await until(lambda: running.rounds.failed, "没有跑到出错的那一轮")
        os.kill(os.getpid(), signal.SIGTERM)
        done, _ = await asyncio.wait({running.task}, timeout=10)
        assert done and running.channel.closed
