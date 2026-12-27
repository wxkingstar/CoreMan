"""关掉体检页面：节点上的那次调用要马上停下，审计要记下「已取消」。"""

import asyncio
import socket
from datetime import UTC, datetime

import httpx
import uvicorn
from sqlalchemy import select

from coreman.core.db.models import AuditLog, Bot, RelayServer, RuntimeCall, RuntimeNode
from tests.api.test_health_report import prepare


async def until(check, seconds=5.0):
    """轮询到条件成立；到时限返回最后一次的结果，由断言说明差在哪。"""
    deadline = asyncio.get_running_loop().time() + seconds
    while (  # noqa: ASYNC110 状态在数据库里，只能轮询
        not (value := await check()) and asyncio.get_running_loop().time() < deadline
    ):
        await asyncio.sleep(0.02)
    return value


async def test_closing_the_page_cancels_the_call_on_the_node(client, app, db_session):
    bot: Bot = await prepare(client, db_session)
    relay = await db_session.get(RelayServer, bot.relay_server_id)
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    node.heartbeat_at = datetime.now(UTC)
    await db_session.commit()

    async def call_status(*wanted: str) -> str | None:
        status = await db_session.scalar(select(RuntimeCall.status))
        await db_session.commit()
        return status if status in wanted else None

    async def finished() -> list[str]:
        rows = await db_session.scalars(
            select(AuditLog).where(AuditLog.action == "bot.health_report_finished")
        )
        found = [row.diff["status"][1] for row in rows]
        await db_session.commit()
        return found

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error"))
    serving = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:  # noqa: ASYNC110 uvicorn 只给了一个布尔标志
        await asyncio.sleep(0.01)
    try:
        sent = client.build_request("POST", f"/api/admin/bots/{bot.id}/health-report")
        url = f"http://127.0.0.1:{sock.getsockname()[1]}{sent.url.path}"
        headers = {k: sent.headers[k] for k in ("cookie", "x-csrf-token")}
        async with (
            httpx.AsyncClient() as page,
            page.stream("POST", url, headers=headers) as response,
        ):
            assert response.status_code == 200
            assert await until(lambda: call_status("queued")) == "queued"
        # 到这里页面已经关掉。
        assert await until(lambda: call_status("cancelled")) == "cancelled"
        assert await until(finished) == ["cancelled"]
    finally:
        server.should_exit = True
        await serving
