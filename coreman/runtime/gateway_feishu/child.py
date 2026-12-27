"""每应用独立 SDK 进程；数据库循环与 SDK WS 线程隔离。"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import multiprocessing
import signal
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from lark_oapi.ws import client as ws_client
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from coreman.core.bots.secrets import CREDENTIALS_AAD, decrypt_json
from coreman.core.bus import leases
from coreman.core.bus.notify import Listener, asyncpg_dsn
from coreman.core.config import get_settings
from coreman.core.db.models import Bot
from coreman.core.db.session import make_session_factory
from coreman.core.logging import configure_logging, failure_fields, get_logger
from coreman.core.platforms.feishu import FeishuClient, FeishuError
from coreman.runtime.gateway_feishu.channel import DurableChannel
from coreman.runtime.gateway_feishu.inbound import normalize_event
from coreman.runtime.gateway_feishu.reply_buttons import Outcome, admit
from coreman.runtime.gateway_feishu.transport import FeishuTransport, LeaseLost


@dataclass
class BotInfo:
    id: uuid.UUID
    bot_key: str
    welcome_message: str | None
    # 群聊旁听开着（shadow / on）：网关放行没 @ 机器人的群消息。
    observe: bool = False
    # 开着旁听（shadow / on）的调度员：单人群里收到消息就打「处理中」表情。
    dispatch_live: bool = False


# 子进程连接池：出站那一路一条会话，入站 ack 那一路一条会话。常驻的应用独占锁连接走单独的
# NullPool 引擎、不占这两个名额，出站锁也由它持有，出站就不必再占一条池连接跨越整轮。
# 这条连接是 AUTOCOMMIT 并使用会话级咨询锁：它若停在一个不结束的事务里，迁移中的在线建索引
# （CREATE INDEX CONCURRENTLY）和 VACUUM 都会一直等它，滚动升级就卡在迁移上。
# 两条都常驻、不设临时名额：临时连接还回来要先关掉，关完才让出名额，而且不通知在排队的人。
# 出站发完消息、手里占着一条再要第二条存正文时撞上，就得等满 pool_timeout（30 秒）。
POOL_SIZE, MAX_OVERFLOW = 2, 0
# 没有本 bot 的通知时多久兜底跑一轮：卡片 9 分钟转静态、失败退避到点都靠它。
IDLE_POLL_SECONDS = 3.0
ERROR_BACKOFF_SECONDS = 5.0
WAKE_CHANNELS = ("stream_updated", "outbox_added")
# 应用独占锁：同一个飞书应用只许一个机器人（或一个助理应用连接）连。交接时上一任要到它下一轮
# 发现租约没了才交出锁（最多一个兜底轮询），接手方等这么久再认定被别的机器人占着。
APP_LOCK_WAIT_SECONDS = 30.0
APP_LOCK_POLL_SECONDS = 0.5
# 租约交出去之后连接最多留这么久：正常由 supervisor 在接手方连上后停掉本进程，这里只是兜底。
LINGER_SECONDS = 60.0
_APP_LOCK = text("SELECT pg_try_advisory_lock(hashtextextended(:key,0))")
_APP_UNLOCK = text("SELECT pg_advisory_unlock(hashtextextended(:key,0))")


def app_lock_key(feishu_app_id: str) -> str:
    return f"feishu-app-connection:{feishu_app_id}"


async def take_app_lock(
    guard: AsyncConnection,
    feishu_app_id: str,
    *,
    wait: float = APP_LOCK_WAIT_SECONDS,
    poll: float = APP_LOCK_POLL_SECONDS,
) -> bool:
    """拿应用独占锁；拿不到就等上一任交出来（交接），等满 `wait` 秒还拿不到返回 False。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait
    while True:
        if await guard.scalar(_APP_LOCK, {"key": app_lock_key(feishu_app_id)}):
            return True
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(poll)


async def give_up_app_lock(guard: AsyncConnection, feishu_app_id: str) -> None:
    await guard.scalar(_APP_UNLOCK, {"key": app_lock_key(feishu_app_id)})


async def linger(stop: asyncio.Event, supervisor: Any, seconds: float = LINGER_SECONDS) -> None:
    """租约交出去之后：长连接留着继续收事件，直到被停掉、supervisor 没了或到点。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while not stop.is_set() and supervisor.is_alive() and loop.time() < deadline:
        await _sleep_unless_stopped(stop, 1.0)


async def wait_for_notice(
    listener: Listener, wanted: Callable[[str], bool], stop: asyncio.Event, poll_seconds: float
) -> None:
    """睡到有 `wanted` 认的 bot 的流 / 出站通知、收到停止信号，或兜底轮询到点为止。

    所有飞书子进程都听同样的通道：不认的 bot 的通知不算数，继续睡满剩下的时间。
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + poll_seconds
    while not stop.is_set():
        remaining = deadline - loop.time()
        if remaining <= 0:
            return
        waiters = [asyncio.create_task(listener.wait(ch, remaining)) for ch in WAKE_CHANNELS]
        stopper = asyncio.create_task(stop.wait())
        done, pending = await asyncio.wait([*waiters, stopper], return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        payloads = [p for task in waiters if task in done for p in task.result()]
        if any(wanted(str(p.get("bot_id") or "")) for p in payloads):
            return


async def wait_for_work(
    listener: Listener, bot_id: uuid.UUID, stop: asyncio.Event, poll_seconds: float
) -> None:
    """睡到本 bot 有流 / 出站通知、收到停止信号，或兜底轮询到点为止。"""
    target = str(bot_id)
    await wait_for_notice(listener, lambda value: value == target, stop, poll_seconds)


async def _sleep_unless_stopped(stop: asyncio.Event, seconds: float) -> None:
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)


def _dispatch_live(bot: Bot) -> bool:
    return bot.group_role == "dispatcher" and bot.group_observe != "off"


async def run_child(bot_id: uuid.UUID, instance_id: str, generation: int) -> None:
    # 父进程是 forkserver，它被各子进程持有的管道吊着，supervisor 死了它也不退，父进程号不变；
    # 所以看 multiprocessing 留给子进程的 supervisor 哨兵。
    supervisor = multiprocessing.parent_process()
    assert supervisor is not None  # 只由 supervisor 的 `spawn` 拉起
    cfg = get_settings()
    configure_logging(service="gateway-feishu-child", instance=instance_id, level=cfg.log_level)
    log = get_logger(__name__).bind(bot_id=str(bot_id))
    engine = create_async_engine(
        cfg.database_url,
        pool_size=POOL_SIZE,
        max_overflow=MAX_OVERFLOW,
        pool_pre_ping=True,
        hide_parameters=True,
    )
    guard_engine = create_async_engine(
        cfg.database_url,
        poolclass=NullPool,
        hide_parameters=True,
        isolation_level="AUTOCOMMIT",
    )
    factory = make_session_factory(engine)
    listener: Listener | None = None
    app_guard: AsyncConnection | None = None
    client: FeishuClient | None = None
    channel: DurableChannel | None = None
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    try:
        async with factory() as session:
            bot = await session.get(Bot, bot_id)
            if bot is None or not bot.enabled or bot.platform != "feishu" or bot.kind != "standard":
                return
            credentials = decrypt_json(cfg.build_cipher(), bot.credentials_enc, CREDENTIALS_AAD)
            initial_credentials = bot.credentials_enc
            info = BotInfo(
                bot.id,
                bot.bot_key,
                bot.welcome_message,
                observe=bot.group_observe != "off",
                dispatch_live=_dispatch_live(bot),
            )
        app_id, secret = credentials["app_id"], credentials["app_secret"]
        app_guard = await guard_engine.connect()
        if not await take_app_lock(app_guard, app_id):
            raise RuntimeError("application already connected by another bot")
        client = FeishuClient(app_id, secret)
        transport = FeishuTransport(
            factory,
            client,
            bot_id=bot_id,
            instance_id=instance_id,
            generation=generation,
            guard=app_guard,
            credentials_fingerprint=hashlib.sha256(initial_credentials.encode()).hexdigest(),
        )
        await transport.fence()

        cipher = cfg.build_cipher()

        # 租约已经交给别的网关：不再发送，长连接留着收事件（见 `linger`）。
        handed_over = False

        async def accept(raw: dict[str, Any]) -> Outcome | None:
            # 入站不查租约围栏：落库按消息 id 去重，交接时新旧两条连接谁收到都一样。拒收的话飞书
            # 要过几分钟才重推，用户就会看到「发了没反应、过一会又回」。
            assert channel is not None
            identity = channel.bot_identity
            bot_open_id = str(identity.open_id if identity else "")
            raw_message = (raw.get("event") or {}).get("message") or {}
            if raw_message.get("chat_type") == "group" and not bot_open_id:
                raise RuntimeError("bot identity not ready")
            message = normalize_event(
                raw,
                bot_id=bot_id,
                app_id=app_id,
                bot_open_id=bot_open_id,
                gateway_instance=instance_id,
                now=datetime.now(UTC),
                allow_bot=True,
                observe=info.observe,
                cipher=cipher,
            )
            if message is None:
                return None
            async with factory() as session:
                await session.execute(text("SET LOCAL statement_timeout = 1500"))
                # 回复按钮：提问人以外的人点击直接拒绝；会话类型按真实私聊记录改判。
                outcome = await admit(session, info, message, lease_generation=generation)
                await session.commit()
            if (
                info.dispatch_live
                and not handed_over
                and message.kind == "message"
                and message.chat_type == "group"
                and message.sender.sender_type != "bot"
                and not message.mentions_bot
            ):
                transport.acks.start(message.chat_id, message.message_id)
            return outcome

        channel = DurableChannel(
            accept=accept,
            app_id=app_id,
            app_secret=secret,
            encrypt_key=credentials.get("encrypt_key", ""),
            verification_token=credentials.get("verification_token", ""),
        )
        await channel.start_background(timeout=30)
        async with factory() as session:
            await leases.set_state(session, bot_id, "subscribed", instance_id=instance_id)
            await session.commit()
        listener = Listener(asyncpg_dsn(cfg.database_url), WAKE_CHANNELS)
        await listener.start()
        while not stop.is_set():
            if not supervisor.is_alive():
                break
            # 独占锁连接的探活放在 try 外面：它断了独占就没了，只能退出让 supervisor 重启。
            await app_guard.execute(text("SELECT 1"))
            try:
                async with factory() as session:
                    current = await session.get(Bot, bot_id)
                if current is None or current.credentials_enc != initial_credentials:
                    break
                info.welcome_message = current.welcome_message
                info.observe = current.group_observe != "off"
                info.dispatch_live = _dispatch_live(current)
                transport.rich_cards = current.rich_cards
                transport.bot_name = current.name
                more = await transport.round()  # 租约围栏在这一轮开头查一次
            except LeaseLost:
                # 交接或被接管：出站锁与应用独占锁交给接手方，连接留到它连上。
                log.info("feishu_child_lease_lost")
                handed_over = True
                await transport.release()
                await give_up_app_lock(app_guard, app_id)
                await linger(stop, supervisor)
                break
            except FeishuError as exc:
                log.warning("feishu_delivery_failed", code=exc.code)
                await _sleep_unless_stopped(stop, ERROR_BACKOFF_SECONDS)
                continue
            except Exception as exc:  # noqa: BLE001 库抖动、SDK 之外的异常：记一笔下一轮再来
                # 只记异常类型：消息里可能带 SQL 参数或平台响应。
                log.error("feishu_child_round_failed", **failure_fields(exc))
                await _sleep_unless_stopped(stop, ERROR_BACKOFF_SECONDS)
                continue
            if not more:
                await wait_for_work(listener, bot_id, stop, IDLE_POLL_SECONDS)
    except LeaseLost:
        log.info("feishu_child_lease_lost")
    finally:
        if channel:
            try:
                await asyncio.wait_for(channel.disconnect(), timeout=5)
            except (TimeoutError, RuntimeError):
                pass
        if client:
            await client.aclose()
        if listener:
            await listener.stop()
        if app_guard:
            await app_guard.close()
        await engine.dispose()
        await guard_engine.dispose()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(sig)


def run_process(bot_id: uuid.UUID, instance_id: str, generation: int) -> None:
    """forkserver 子进程入口（supervisor 的 `spawn`）。"""
    # 预加载时关掉了 SDK 的模块级事件循环（见 preload），本进程的长连接另建一个。
    ws_client.loop = asyncio.new_event_loop()
    try:
        asyncio.run(run_child(bot_id, instance_id, generation))
    except Exception:
        # 子进程默认 traceback 可能携带 SDK 响应；这里只报告失败类型的稳定事件。
        get_logger(__name__).error("feishu_child_failed")
        raise SystemExit(1) from None
