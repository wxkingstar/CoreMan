"""飞书网关进程起得来、留得住，拉起的子进程连的是认领到的那个机器人（或助理应用）。"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from lark_oapi.ws import client as ws_client
from sqlalchemy import select, update

from coreman.core.bus import app_leases, instances, leases
from coreman.core.db.models import AppLease, Bot, BotLease, PlatformApp, ProcessInstance, User
from coreman.runtime.gateway_feishu import app_child, child
from coreman.runtime.gateway_feishu import service as feishu_service
from coreman.runtime.gateway_feishu.service import GatewayFeishuService

pytestmark = pytest.mark.usefixtures("runtime_settings")

ROOT = Path(__file__).resolve().parents[2]
# 等同 `python -m coreman.runtime.gateway_feishu`，只把健康端口改成系统挑的空闲端口：
# 固定端口在并行跑或本机已有网关时会撞上。
ENTRY = (
    "import runpy\n"
    "from coreman.runtime.base import HEALTH_PORTS\n"
    "HEALTH_PORTS['gateway-feishu'] = 0\n"
    "runpy.run_module('coreman.runtime.gateway_feishu', run_name='__main__')\n"
)
LIMIT = 60.0


async def test_gateway_process_stays_up_until_told_to_stop(db_session, tmp_path):
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        ENTRY,
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    instance = select(ProcessInstance).execution_options(populate_existing=True)
    try:
        async with asyncio.timeout(LIMIT):
            while (row := await db_session.scalar(instance)) is None:
                assert process.returncode is None, "网关进程起来就退出了"
                await db_session.rollback()
                await asyncio.sleep(0.05)
            assert (row.service, row.stopped_at) == ("gateway-feishu", None)
            await db_session.rollback()
            process.send_signal(signal.SIGTERM)
            output, _ = await process.communicate()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    assert process.returncode == 0, output.decode()
    assert (await db_session.scalar(instance)).stopped_at is not None


class InlineProcess:
    """不另起系统进程：在拉起它的那个线程里把子进程入口跑完，之后当作还活着。"""

    exitcode = None

    def __init__(
        self, *, target: Callable[..., None], args: tuple[Any, ...], daemon: bool = False
    ) -> None:
        self._target, self._args, self._daemon = target, args, daemon

    def start(self) -> None:
        # 不是守护进程的话，网关异常退出时会一直等它结束，容器也就不会重启。
        assert self._daemon
        self._target(*self._args)


async def test_each_child_connects_what_was_claimed_under_the_claimed_lease(
    db_session, monkeypatch
):
    owner = User(display_name="张三")
    app = PlatformApp(
        platform="feishu",
        name="个人助理",
        capabilities=["assistant"],
        app_id="cli_assistant",
        secret_enc="unused",
    )
    db_session.add_all([owner, app])
    await db_session.flush()
    bot = Bot(
        bot_key="demo-bot",
        platform="feishu",
        name="demo-bot",
        created_by=owner.id,
        model="m",
        working_dir="/d",
        credentials_enc="unused",
    )
    db_session.add(bot)
    await db_session.flush()
    service = GatewayFeishuService(port=0)
    await instances.register(
        db_session,
        instance_id=service.instance_id,
        service=service.name,
        version="dev",
        capacity=None,
    )
    # 都换过几次手：代次不是 1，两边也不一样，传错了看得出来。
    await leases.ensure_rows(db_session, "feishu")
    await app_leases.ensure_rows(db_session)
    await db_session.execute(update(BotLease).values(generation=6))
    await db_session.execute(update(AppLease).values(generation=2))
    await db_session.commit()

    connected: list[tuple[str, uuid.UUID, str, int]] = []
    loops: list[asyncio.AbstractEventLoop] = []

    def connects(kind: str) -> Any:
        async def run(key: uuid.UUID, instance_id: str, generation: int) -> None:
            connected.append((kind, key, instance_id, generation))
            loops.append(ws_client.loop)

        return run

    monkeypatch.setattr(feishu_service, "FORKSERVER", SimpleNamespace(Process=InlineProcess))
    monkeypatch.setattr(child, "run_child", connects("bot"))
    monkeypatch.setattr(app_child, "run_app", connects("app"))
    monkeypatch.setattr(ws_client, "loop", ws_client.loop)  # 子进程入口会换掉它，用例后还原
    try:
        await service.reconcile()
        assert sorted(connected) == [
            ("app", app.id, service.instance_id, 3),
            ("bot", bot.id, service.instance_id, 7),
        ]
    finally:
        await service._engine.dispose()
        for loop in loops:
            loop.close()
