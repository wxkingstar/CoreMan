"""端到端：假飞书平台 → 真的飞书网关子进程 → PostgreSQL → worker（假运行时）→ 卡片发回飞书。

supervisor、fork 出来的子进程、官方 SDK 的长连接、worker 都是真的，中间只有测试库这一条总线；
断的是用户看得见的东西：消息被收下、只答一遍、答在自己那条消息下面、答案完整。
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bots.secrets import CREDENTIALS_AAD, encrypt_json
from coreman.core.db.models import Bot, BotLease, ChatLog, InboundEvent, UserIdentity
from coreman.core.platforms import feishu
from coreman.runtime.gateway_feishu import service as feishu_service
from coreman.runtime.gateway_feishu.service import GatewayFeishuService
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from coreman.runtime.worker.commands import CommandHandler
from coreman.runtime.worker.service import WorkerService
from tests.fakes.fake_feishu_platform import BOT_OPEN_ID, FakeFeishuPlatform, RedirectedChild
from tests.fakes.fake_relay import FakeRelay
from tests.integration.worker_helpers import seed_bot, user_input

APP, SECRET, USER = "cli_example", "synthetic-secret", "u_zhang"
# `runtime_settings` 设的那几项，要原样带到子进程里。
SETTINGS = ("DATABASE_URL", "MASTER_KEY", "SESSION_SECRET", "PUBLIC_BASE_URL")
# 第一次拉起子进程要先预加载飞书 SDK（几秒），机器忙时更久；子进程提前退出会当场报错。
CONNECT_LIMIT = 60.0
ANSWER_LIMIT = 30.0


async def _until(check: Callable[[], Awaitable[Any]], limit: float, what: str) -> Any:
    try:
        async with asyncio.timeout(limit):
            while True:
                if met := await check():
                    return met
                await asyncio.sleep(0.02)
    except TimeoutError:
        raise AssertionError(f"没等到：{what}") from None


@pytest.fixture
async def platform(
    runtime_settings: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[FakeFeishuPlatform]:
    fake = FakeFeishuPlatform()
    await fake.start()
    # worker 也会直接查飞书接口，同样指到本地。
    monkeypatch.setattr(feishu, "BASE_URL", fake.url)
    env = {name: os.environ[name] for name in SETTINGS}
    child = RedirectedChild(fake.url, env)
    monkeypatch.setattr(feishu_service, "run_child_process", child)
    yield fake
    await fake.stop()


async def _seed(session: AsyncSession) -> Bot:
    bot, _, cipher = await seed_bot(session)
    bot.platform = "feishu"
    bot.credentials_enc = encrypt_json(
        cipher, {"app_id": APP, "app_secret": SECRET}, CREDENTIALS_AAD
    )
    session.add(UserIdentity(user_id=bot.created_by, platform="feishu", platform_user_id=USER))
    await session.commit()
    return bot


def _message(mid: str, text: str, *, chat_id: str, group: bool = False) -> dict[str, Any]:
    mentions = [{"key": "@_user_1", "id": {"open_id": BOT_OPEN_ID}, "name": "demo-bot"}]
    return {
        "header": {"app_id": APP, "event_type": "im.message.receive_v1", "event_id": f"ev_{mid}"},
        "event": {
            "sender": {
                "sender_type": "user",
                "sender_id": {"user_id": USER, "open_id": "ou_zhang"},
            },
            "message": {
                "message_id": mid,
                "chat_id": chat_id,
                "chat_type": "group" if group else "p2p",
                "message_type": "text",
                "content": json.dumps({"text": text}),
                "mentions": mentions if group else [],
            },
        },
    }


async def test_messages_reach_the_real_child_process_and_are_answered_once(
    db_session: AsyncSession, platform: FakeFeishuPlatform
) -> None:
    bot = await _seed(db_session)
    relay = FakeRelay("normal")
    gateway = GatewayFeishuService(port=0, interval=0.2)
    worker = WorkerService(
        port=0,
        handlers={"command": CommandHandler(), "chat": ChatTaskHandler()},
        poll_interval=0.2,
        heartbeat_seconds=0.3,
        relay_client_factory=lambda _r: relay.client(),
        stop_grace_seconds=10,
    )
    running = [asyncio.create_task(gateway.run()), asyncio.create_task(worker.run())]

    async def connected() -> bool:
        assert not any(task.done() for task in running), "服务提前退出"
        child = gateway.children.get(bot.id)
        # 退出过的子进程要么还挂着退出码，要么已经排上了下一次重启。
        exited = child and (child.next_start or (child.process and child.process.returncode))
        assert not exited, "飞书子进程提前退出"
        async with gateway.factory() as session:
            lease = await session.get(BotLease, bot.id)
        return lease is not None and lease.connection_state == "subscribed"

    async def answered(mid: str) -> str | None:
        assert not any(task.done() for task in running), "服务提前退出"
        replies = platform.replies_to(mid)
        return platform.finished_card(replies[0]["data"]["card_id"]) if replies else None

    try:
        await _until(connected, CONNECT_LIMIT, "飞书子进程连上")
        assert platform.connections == 1 and platform.secrets == {SECRET}

        private = _message("om_private", "查一下订单", chat_id="oc_private")
        await platform.deliver(private)
        await platform.deliver(private)  # 应答没送到时飞书会再推一遍同一条
        content = await _until(lambda: answered("om_private"), ANSWER_LIMIT, "私聊的回答")
        assert content.startswith("你好，世界\n\n。")

        # 坏事件丢掉也要应答收下，不然飞书会一直重推同一条。
        broken = _message("om_broken", "查一下物流", chat_id="oc_private")
        broken["event"]["message"]["content"] = "{"
        await platform.deliver(broken)

        # 群里要认出 @ 的是自己：机器人的身份是子进程连上时向平台问来的。
        await platform.deliver(
            _message("om_group", "@_user_1 查一下库存", chat_id="oc_group", group=True)
        )
        content = await _until(lambda: answered("om_group"), ANSWER_LIMIT, "群里的回答")
        assert content.startswith("你好，世界\n\n。")
    finally:
        worker.request_stop("test")
        gateway.request_stop("test")
        await asyncio.wait_for(asyncio.gather(*running, return_exceptions=True), 60)

    # 每条只交给模型一次、只回一张卡片，都答在各自那条消息下面。
    assert [user_input(body) for body in relay.requests] == ["查一下订单", "查一下库存"]
    assert [len(platform.replies_to(mid)) for mid in ("om_private", "om_group")] == [1, 1]
    received = await db_session.scalars(select(InboundEvent.platform_msg_id))
    assert sorted(received) == ["om_group", "om_private"]
    logs = list(await db_session.scalars(select(ChatLog).order_by(ChatLog.id)))
    assert [(log.message_content, log.status) for log in logs] == [
        ("查一下订单", "success"),
        ("查一下库存", "success"),
    ]
    # 停机把长连接断开、把租约交回，下一个网关马上能接。
    await _until(platform.idle, 5.0, "长连接断开")
    lease = await db_session.get(BotLease, bot.id)
    assert lease is not None and lease.holder_instance is None
