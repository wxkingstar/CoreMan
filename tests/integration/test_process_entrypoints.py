"""进程按部署用的那条命令起得来：API 的 uvicorn 入口、scheduler 和 worker 的 python -m 入口。

别的用例都自己建应用、自己建服务对象，入口写错它们看不出来，容器起来就退出。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
import yaml
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from uvicorn.importer import import_from_string

from coreman.core.bus import tasks
from coreman.core.db.models import ProcessInstance, Task
from tests.integration.test_worker_service import _bot

pytestmark = pytest.mark.usefixtures("runtime_settings", "db_session")

ROOT = Path(__file__).resolve().parents[2]
# 等同 `python -m coreman.runtime.<服务>`，只把健康端口改成系统挑的空闲端口：
# 固定端口在并行跑或本机已有服务时会撞上。
LAUNCH = (
    "import runpy, sys\n"
    "from coreman.runtime.base import HEALTH_PORTS\n"
    "HEALTH_PORTS[sys.argv[1]] = 0\n"
    "runpy.run_module(f'coreman.runtime.{sys.argv[1]}', run_name='__main__')\n"
)
# 看护权是一把会话级咨询锁：有没有进程握着它。
LEADING = text(
    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted"
    " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
    " AND ((classid::bigint << 32) | objid::bigint) = hashtext('coreman-scheduler')"
)


def _api_targets() -> dict[str, str]:
    """两种部署方式交给 uvicorn 的「模块:名字」。"""
    dockerfile = (ROOT / "deploy" / "Dockerfile.api").read_text(encoding="utf-8")
    command = re.search(r"^CMD (\[.*?\])", dockerfile.replace("\\\n", " "), re.M)
    assert command
    quickstart = (ROOT / "deploy" / "quickstart" / "compose.yaml").read_text(encoding="utf-8")
    commands = {
        "image": json.loads(command.group(1)),
        "quickstart": yaml.safe_load(quickstart)["services"]["api"]["command"],
    }
    assert all(os.path.basename(c[0]) == "uvicorn" for c in commands.values())
    return {name: c[1] for name, c in commands.items()}


@pytest.mark.parametrize("deployment", ["image", "quickstart"])
async def test_the_name_given_to_uvicorn_is_an_app_that_answers(deployment: str) -> None:
    """取不到名字时 API 直接退出；取到的得是应用本身，不是还要再调一次的工厂函数。"""
    app = import_from_string(_api_targets()[deployment])
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            health = await client.get("/health")
    assert health.status_code == 200 and health.json()["db"] == "ok"


async def test_the_proxy_checks_the_api_on_a_path_that_answers() -> None:
    """反向代理按这个地址判断 API 死活：地址不通，两台 API 都会被摘掉，所有请求只剩 503。"""
    caddyfile = (ROOT / "deploy" / "Caddyfile").read_text(encoding="utf-8")
    path = re.search(r"^\s*health_uri (\S+)$", caddyfile, re.M)
    assert path
    app = import_from_string(_api_targets()["image"])
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            answer = await client.get(path.group(1))
    # 网页的兜底路由对任何地址都可能回 200，要认得出是健康检查本身。
    assert answer.status_code == 200 and answer.json()["db"] == "ok"


@asynccontextmanager
async def _process(service: str, tmp_path: Path) -> AsyncIterator[asyncio.subprocess.Process]:
    """起一个真的服务进程；离开时还在就结束它，用例失败时把它的日志一起打出来。"""
    output = tmp_path / f"{service}.log"
    with output.open("wb") as log:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            LAUNCH,
            service,
            cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": str(ROOT)},
            stdout=log,
            stderr=log,
        )
    try:
        async with asyncio.timeout(60):
            yield process
    except BaseException:
        print(output.read_text(encoding="utf-8", errors="replace")[-2000:])
        raise
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def _instance(session: AsyncSession) -> tuple[str, bool]:
    """登记的服务名，以及是否已标成停止。"""
    row = (await session.execute(select(ProcessInstance.service, ProcessInstance.stopped_at))).one()
    await session.rollback()
    return row.service, row.stopped_at is not None


async def test_the_scheduler_process_takes_the_lead_and_stops_on_a_signal(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    async with _process("scheduler", tmp_path) as process:
        # 拿到看护权才算开始干活：掉线的任务、过期的租约都等着它处理。
        while not await db_session.scalar(LEADING):
            assert process.returncode is None, "进程起来就退出了"
            await db_session.rollback()
            await asyncio.sleep(0.05)
        await db_session.rollback()
        assert await _instance(db_session) == ("scheduler", False)
        process.send_signal(signal.SIGTERM)
        assert await process.wait() == 0
    assert await _instance(db_session) == ("scheduler", True)


async def test_the_worker_process_takes_work_and_stops_on_a_signal(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    """登记表齐全但没把服务跑起来时，进程会安静地正常退出，消息从此没人处理。"""
    bot = await _bot(db_session)
    async with _process("worker", tmp_path) as process:
        # 没人处理的种类：不碰模型和飞书，只看它有没有真的认领并给出结局。
        new = tasks.NewTask(bot_id=bot.id, kind="unregistered", payload={}, session_key="k")
        task = await tasks.enqueue(db_session, new)
        assert task is not None
        outcome = select(Task.status, Task.error_code).where(Task.id == task.id)
        await db_session.commit()
        while (row := (await db_session.execute(outcome)).one()).status in tasks.OPEN:
            assert process.returncode is None, "进程起来就退出了"
            await db_session.rollback()
            await asyncio.sleep(0.05)
        assert tuple(row) == ("failed", "unknown_kind")
        await db_session.rollback()
        process.send_signal(signal.SIGTERM)
        assert await process.wait() == 0
    assert await _instance(db_session) == ("worker", True)
