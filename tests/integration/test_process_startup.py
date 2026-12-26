"""五个常驻进程按线上的方式各起一遍：起得来、健康检查通过、真的能干活、收到停止信号正常退出。

别的用例都在测试进程里直接造服务对象，入口文件写错、登记表漏了处理器它们看不出来。
"""

from __future__ import annotations

import asyncio
import functools
import json
import os
import signal
import socket
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.db.models import ChatLog, InboundEvent, ProcessInstance, Task, TaskStream
from coreman.core.db.session import make_session_factory
from coreman.core.i18n.messages import msg
from tests.integration.worker_helpers import seed_bot

ROOT = Path(__file__).resolve().parents[2]
# 等同 `python -m <模块>`，只把健康检查端口换成空闲端口：固定端口在并行跑或本机已有服务时会撞。
LAUNCH = """
import runpy, sys
from coreman.runtime import base
base.HEALTH_PORTS = dict.fromkeys(base.HEALTH_PORTS, 0)
runpy.run_module(sys.argv[1], run_name="__main__", alter_sys=True)
"""
RUNTIMES = {
    "worker": "coreman.runtime.worker",
    "scheduler": "coreman.runtime.scheduler",
    "gateway-wecom": "coreman.runtime.gateway_wecom",
    "gateway-feishu": "coreman.runtime.gateway_feishu",
}
# 机器很忙时也不误报：五个进程一起导入代码最耗时。
LIMIT = 90.0


class Processes:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.running: dict[str, asyncio.subprocess.Process] = {}
        self.ports: dict[str, int] = {}
        self.waiting: dict[str, str] = {}

    def log(self, name: str) -> str:
        return (self.tmp_path / f"{name}.log").read_text(encoding="utf-8")

    async def launch(self, name: str, *argv: str, fds: tuple[int, ...] = ()) -> None:
        # 只给必需的配置，工作目录也换掉：开发机上的 .env 和环境变量影响不到它们。
        required = ("DATABASE_URL", "MASTER_KEY", "SESSION_SECRET", "PUBLIC_BASE_URL")
        with (self.tmp_path / f"{name}.log").open("wb") as output:
            self.running[name] = await asyncio.create_subprocess_exec(
                sys.executable,
                *argv,
                cwd=self.tmp_path,
                env={
                    **{key: os.environ[key] for key in ("PATH", *required)},
                    "PYTHONPATH": str(ROOT),
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "PYTHONIOENCODING": "utf-8",
                    "OBJECT_STORAGE_ROOT": str(self.tmp_path / "storage"),
                },
                stdout=output,
                stderr=output,
                pass_fds=fds,
            )

    async def until(self, name: str, ready: Callable[[], Any], what: str) -> Any:
        self.waiting[name] = what
        while True:
            value = ready()
            if value := (await value if asyncio.iscoroutine(value) else value):
                del self.waiting[name]
                return value
            code = self.running[name].returncode
            assert code is None, f"{name} 退出了（{code}）：{self.log(name)[-3000:]}"
            await asyncio.sleep(0.05)

    def _bound_port(self, name: str) -> int | None:
        for line in self.log(name).splitlines(keepends=True):
            if '"service_started"' in line and line.endswith("\n"):
                return int(json.loads(line)["port"])
        return None

    async def port(self, name: str) -> int:
        if name not in self.ports:
            self.ports[name] = await self.until(
                name, lambda: self._bound_port(name), "打印监听端口"
            )
        return self.ports[name]

    async def health(self, name: str) -> dict[str, Any]:
        url = f"http://127.0.0.1:{await self.port(name)}/health"

        async def ok() -> httpx.Response | None:
            try:
                async with httpx.AsyncClient(trust_env=False, timeout=30) as client:
                    return await client.get(url)
            except httpx.TransportError:
                return None  # 还没起来，或者已经退出了（外面会查）

        reply = await self.until(name, ok, "健康检查")
        assert reply.status_code == 200, f"{name}：{reply.text}"
        return dict(reply.json())

    async def stop(self, name: str) -> int:
        self.running[name].send_signal(signal.SIGTERM)
        return await self.running[name].wait()


@pytest.fixture
def processes(tmp_path: Path, runtime_settings: None) -> Any:
    @asynccontextmanager
    async def start() -> AsyncIterator[Processes]:
        group = Processes(tmp_path)
        try:
            async with asyncio.timeout(LIMIT):
                yield group
        except TimeoutError:
            raise AssertionError(f"{LIMIT:.0f} 秒内没等到：{group.waiting}") from None
        finally:
            for process in group.running.values():
                if process.returncode is None:
                    process.kill()
                    await process.wait()

    return start


async def _plain_message(session: AsyncSession) -> int:
    """一条普通消息排进队列。员工的运行时停用着：处理器走到要连节点那一步，回一句就结束。"""
    bot, relay, _ = await seed_bot(session)
    relay.is_active = False
    message = {
        "platform": "wecom",
        "kind": "message",
        "chat_type": "single",
        "chat_id": "u_zhang",
        "sender": {"platform_user_id": "u_zhang", "open_id": None},
        "message_id": "m1",
        "mentions_bot": False,
        "parts": [{"type": "text", "text": "你好"}],
        "card_action": None,
        "raw": {},
    }
    event = InboundEvent(
        bot_id=bot.id,
        platform="wecom",
        platform_msg_id="m1",
        kind="message",
        chat_type="single",
        chat_id="u_zhang",
        sender_platform_user_id="u_zhang",
        payload=message,
        reply_context={"gateway_instance": "gw", "req_id": "r1"},
    )
    session.add(event)
    await session.flush()
    task = await tasks.enqueue(
        session,
        NewTask(
            bot_id=bot.id,
            kind="chat",
            payload={"message": message, "bot_key": bot.bot_key, "platform_user_id": "u_zhang"},
            session_key="u_zhang",
            inbound_event_id=event.id,
        ),
    )
    await session.commit()
    assert task is not None
    return task.id


async def test_every_process_starts_works_and_stops_on_a_signal(
    db_engine: AsyncEngine, db_session: AsyncSession, processes: Any
) -> None:
    factory = make_session_factory(db_engine)

    async def instances() -> dict[str, ProcessInstance]:
        async with factory() as session:
            rows = list(await session.scalars(select(ProcessInstance)))
        assert len({row.service for row in rows}) == len(rows)
        return {row.service: row for row in rows}

    async with processes() as group:
        with socket.create_server(("127.0.0.1", 0)) as listener:
            group.ports["api"] = listener.getsockname()[1]
            fd = listener.fileno()
            await asyncio.gather(
                group.launch(
                    "api", "-m", "uvicorn", "coreman.api.main:app", "--fd", str(fd), fds=(fd,)
                ),
                *(group.launch(name, "-c", LAUNCH, module) for name, module in RUNTIMES.items()),
            )

        health = dict(
            zip(
                ["api", *RUNTIMES],
                await asyncio.gather(*(group.health(name) for name in ["api", *RUNTIMES])),
                strict=True,
            )
        )
        assert health["api"]["db"] == "ok"
        assert {name: health[name]["service"] for name in RUNTIMES} == {n: n for n in RUNTIMES}

        async def beating(name: str) -> bool:
            row = (await instances()).get(name)
            return row is not None and row.heartbeat_at > row.started_at

        # 健康检查在服务就绪之前就能通：登记过、心跳动过才算真的在干活。
        for name in RUNTIMES:
            await group.until(name, functools.partial(beating, name), "登记并开始心跳")
        # 开始干活之后没有哪条后台循环退出。
        for name in RUNTIMES:
            assert (await group.health(name))["status"] == "ok"

        # 先停网关再造员工：网关在的话会去连真的聊天平台。
        gateways = ["gateway-wecom", "gateway-feishu"]
        codes = await asyncio.gather(*(group.stop(name) for name in gateways))
        assert codes == [0, 0], "\n".join(group.log(name)[-1500:] for name in gateways)

        task_id = await _plain_message(db_session)

        async def handled() -> Task | None:
            async with factory() as session:
                task = await session.get(Task, task_id)
            return task if task is not None and task.finished_at is not None else None

        task = await group.until("worker", handled, "处理普通消息")
        # 只有对话处理器会这么回：换成别的处理器（比如命令的）回的是别的话。
        outcome = (task.status, task.error_code)
        assert outcome == ("failed", "relay_unavailable"), group.log("worker")[-3000:]
        async with factory() as session:
            stream = await session.get(TaskStream, task_id)
        assert stream is not None and stream.final_text == msg("runtime_unconfigured")

        rest = ["worker", "scheduler", "api"]
        codes = await asyncio.gather(*(group.stop(name) for name in rest))
        assert codes[:2] == [0, 0], "\n".join(group.log(name)[-1500:] for name in rest)
        # uvicorn 收尾做完后把信号原样再发给自己，退出码是信号；收没收完看它自己的日志。
        assert codes[2] in (0, -signal.SIGTERM)
        assert "Application shutdown complete." in group.log("api"), group.log("api")[-1500:]
        assert "Traceback" not in group.log("api")
        # 对话记录是攒着写的：worker 停下之前要写完。
        async with factory() as session:
            logs = list(await session.scalars(select(ChatLog)))
        assert [(log.message_content, log.status) for log in logs] == [("你好", "error")]
        assert all(row.stopped_at is not None for row in (await instances()).values())
