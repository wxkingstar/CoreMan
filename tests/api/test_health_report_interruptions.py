"""运行环境体检没能正常走完（节点报错、内容超限、中途改配置、关掉页面）和同时体检的上限。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.routers import health_report
from coreman.core.db.models import AuditLog, Bot
from coreman.core.relay.sse import FinishEvent, RelayErrorEvent, TextDelta
from tests.api.test_health_report import prepare

BUSY = "已有运行环境检查正在进行，请稍后重试。"


class Node:
    """假节点：按给定顺序回放事件；回放到函数时执行它（用来在体检中途做点别的）。"""

    def __init__(self, *events: Any) -> None:
        self.events = events
        self.requests: list[Any] = []
        self.sent: list[Any] = []
        self.closed = False

    async def chat_stream(self, request: Any, **_: Any) -> AsyncIterator[Any]:
        self.requests.append(request)
        for event in self.events:
            if callable(event):
                await event()
                continue
            self.sent.append(event)
            yield event

    async def aclose(self) -> None:
        self.closed = True


def path(bot: Bot) -> str:
    return f"/api/admin/bots/{bot.id}/health-report"


async def outcome(session: AsyncSession) -> list[str]:
    rows = await session.scalars(
        select(AuditLog)
        .where(AuditLog.action == "bot.health_report_finished")
        .order_by(AuditLog.id)
    )
    return [(row.diff or {})["status"][1] for row in rows]


async def test_error_after_partial_text_is_not_shown_as_done(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLI 半路报错时收尾原因仍可能是 stop，已经出过的正文不能让它算成体检完成。"""
    bot = await prepare(client, db_session)
    node = Node(TextDelta("技能目录正常。" * 10), RelayErrorEvent("boom"), FinishEvent("stop"))
    monkeypatch.setattr(health_report, "make_client", lambda _: node)

    page = (await client.post(path(bot))).text
    assert "技能目录正常" in page
    assert "event: error" in page and "运行环境检查未完整完成" in page
    assert "event: done" not in page
    assert await outcome(db_session) == ["failed"] and node.closed


@pytest.mark.parametrize(
    ("piece", "finished"),
    [
        # 128 KiB 按字节算：正好到上限可以，四万多个汉字（十三万多字节）就超了。
        pytest.param("a" * 64 * 1024, True, id="exactly-the-limit"),
        pytest.param("测" * 22_000, False, id="over-the-limit"),
    ],
)
async def test_report_text_is_limited_in_total(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    piece: str,
    finished: bool,
) -> None:
    bot = await prepare(client, db_session)
    node = Node(TextDelta(piece), TextDelta(piece), FinishEvent("stop"))
    monkeypatch.setattr(health_report, "make_client", lambda _: node)

    page = (await client.post(path(bot))).text
    assert ("event: done" in page) is finished
    assert ("event: error" in page) is not finished
    assert await outcome(db_session) == ["succeeded" if finished else "failed"]


async def test_bot_changed_during_the_report_is_not_shown_as_done(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot = await prepare(client, db_session)

    async def save_bot() -> None:
        bot.working_dir = "/data/skills/moved"
        await db_session.commit()

    node = Node(TextDelta("一切正常。"), save_bot, FinishEvent("stop"))
    monkeypatch.setattr(health_report, "make_client", lambda _: node)

    page = (await client.post(path(bot))).text
    assert "event: error" in page and "配置已变更" in page
    assert "event: done" not in page
    assert await outcome(db_session) == ["failed"]


async def test_closing_the_page_stops_reading_from_the_node(
    client: httpx.AsyncClient,
    app: FastAPI,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """服务器声明 ASGI 2.4 时框架不再代为监听断开，要靠体检自己发现。"""
    bot = await prepare(client, db_session)
    left = asyncio.Event()

    async def leave() -> None:
        left.set()

    node = Node(TextDelta("第一段"), leave, TextDelta("第二段"), TextDelta("第三段"))
    monkeypatch.setattr(health_report, "make_client", lambda _: node)
    page = b""
    asked = False

    async def receive() -> dict[str, Any]:
        nonlocal asked
        if not asked:
            asked = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await left.wait()
        return {"type": "http.disconnect"}

    async def send(message: Any) -> None:
        nonlocal page
        page += message.get("body", b"")

    request = client.build_request("POST", path(bot))
    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path(bot),
            "raw_path": path(bot).encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [(key.lower(), value) for key, value in request.headers.raw],
            "client": ("192.0.2.1", 1234),
            "server": ("testserver", 80),
        },
        receive,
        send,
    )
    # 发现断开之前最多多读一段，后面的不再要，节点连接随即关闭。
    assert node.sent == [TextDelta("第一段"), TextDelta("第二段")]
    assert node.closed and b"event: start" in page and b"event: done" not in page
    assert await outcome(db_session) == ["cancelled"]


# ---- 同时体检的上限 -----------------------------------------------------------


class Holder:
    """发起体检并让它停在节点上不返回，直到放行。"""

    def __init__(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
        self.client, self.monkeypatch = client, monkeypatch
        self.release = asyncio.Event()
        self.running: list[asyncio.Task[httpx.Response]] = []

    async def begin(self, bot: Bot) -> asyncio.Task[httpx.Response]:
        reached = asyncio.Event()

        async def wait() -> None:
            reached.set()
            await self.release.wait()

        node = Node(wait, TextDelta("一切正常。"), FinishEvent("stop"))
        self.monkeypatch.setattr(health_report, "make_client", lambda _: node)
        task = asyncio.create_task(self.client.post(path(bot)))
        self.running.append(task)
        arrival = asyncio.create_task(reached.wait())
        await asyncio.wait({task, arrival}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
        arrival.cancel()
        assert reached.is_set(), task.result().text if task.done() else "体检没有发给节点"
        return task


@pytest.fixture
async def holder(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Holder]:
    held = Holder(client, monkeypatch)
    yield held
    # 断言中途失败时也要放行，不留下占着数据库连接的请求。
    held.release.set()
    await asyncio.gather(*held.running, return_exceptions=True)


async def refused(client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, bot: Bot) -> None:
    """这次体检被挡下：页面说明原因，节点什么也没收到。"""
    node = Node(TextDelta("一切正常。"), FinishEvent("stop"))
    monkeypatch.setattr(health_report, "make_client", lambda _: node)
    page = (await client.post(path(bot))).text
    assert "event: error" in page and BUSY in page
    assert "event: start" not in page and node.requests == []


async def accepted(client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, bot: Bot) -> None:
    node = Node(TextDelta("一切正常。"), FinishEvent("stop"))
    monkeypatch.setattr(health_report, "make_client", lambda _: node)
    assert "event: done" in (await client.post(path(bot))).text


async def test_one_report_at_a_time_for_a_bot(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    holder: Holder,
) -> None:
    bot = await prepare(client, db_session)
    first = await holder.begin(bot)
    await refused(client, monkeypatch, bot)

    holder.release.set()
    assert "event: done" in (await first).text
    await accepted(client, monkeypatch, bot)


async def test_two_reports_at_a_time_across_all_bots(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    holder: Holder,
) -> None:
    bot = await prepare(client, db_session)
    others = [
        Bot(
            bot_key=f"demo-bot-{index}",
            platform=bot.platform,
            name=f"演示 {index}",
            created_by=bot.created_by,
            relay_server_id=bot.relay_server_id,
            model=bot.model,
            working_dir=f"/data/skills/demo-bot-{index}",
            merged_system_prompt="你是演示员工",
            credentials_enc=bot.credentials_enc,
            env_vars_enc=bot.env_vars_enc,
        )
        for index in (1, 2)
    ]
    db_session.add_all(others)
    await db_session.commit()

    first = await holder.begin(bot)
    second = await holder.begin(others[0])
    await refused(client, monkeypatch, others[1])

    holder.release.set()
    assert "event: done" in (await first).text and "event: done" in (await second).text
    await accepted(client, monkeypatch, others[1])
