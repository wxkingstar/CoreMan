"""一轮对话从平台经真的节点走到 AI 命令行，再原路回来：四种后端各跑一遍。

节点按安装后的样子跑：守护进程单独一个进程，由它拉起真的 Go 驱动；平台是真的 HTTP 服务，发对话用
worker 那个客户端。只有 AI 命令行是假的（tests/fakes/ai_cli.py），不用账号，也不调模型。

驱动取自本机平台的安装包（runtime_daemon/build.py 构建，要和当前源码一致），没有就用 Go 现编。
两样都没有时跳过；设了 REQUIRE_NODE_CHAIN=1 就报错，免得 CI 上一直没跑也没人知道。
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tarfile
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import aclosing, asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
import uvicorn
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from coreman.api.main import create_app
from coreman.core.config import Settings, reset_settings_cache
from coreman.core.db.models import RelayServer, RuntimeNode
from coreman.core.db.session import make_engine, make_session_factory
from coreman.core.relay.client import ChatRequest, RelayClient
from coreman.core.relay.sse import (
    ActualModelEvent,
    FinishEvent,
    RuntimeObservationEvent,
    SseEvent,
    TextDelta,
    ThinkingDelta,
    ToolUseStart,
    UsageEvent,
)
from coreman.core.runtime_nodes.bundle import stale_bundle_reason
from coreman.core.runtime_nodes.transport import ReverseTransport
from runtime_daemon.lifecycle import remove_socket_dirs
from tests.api.conftest import MASTER_KEY, login_as
from tests.conftest import SEED_MODEL_CATALOG, cleanup_sql, model_catalog_seed
from tests.fakes import ai_cli

pytestmark = pytest.mark.asyncio(loop_scope="module")

ROOT = Path(__file__).parents[2]
PROVIDERS = ("claude", "codex", "opencode", "antigravity")
SYSTEM = platform.system().lower()


def build_release(target: Path) -> None:
    arch = "arm64" if platform.machine() in ("arm64", "aarch64") else "amd64"
    bundle = ROOT / f"runtime_daemon/dist/coreman-runtime-{SYSTEM}-{arch}.tar.gz"
    package = target / "runtime_daemon"
    if bundle.exists() and stale_bundle_reason(ROOT, bundle) is None:
        with tarfile.open(bundle) as archive:
            archive.extractall(target, filter="data")
    elif go := shutil.which("go"):
        package.mkdir(parents=True)
        for source in (ROOT / "runtime_daemon").glob("*.py"):
            shutil.copy2(source, package)
        subprocess.run(
            [go, "build", "-buildvcs=false", "-o", f"{package / 'bin'}/"]
            + [f"./cmd/relay-{provider}" for provider in PROVIDERS],
            cwd=ROOT / "runtime_daemon/drivers",
            env={**os.environ, "CGO_ENABLED": "0"},
            check=True,
        )
        for provider in PROVIDERS:
            (package / f"bin/relay-{provider}").rename(package / f"bin/runtime-{provider}")
    else:
        missing = "没有本机平台的安装包，也没有 Go 来编译驱动"
        (pytest.fail if os.environ.get("REQUIRE_NODE_CHAIN") == "1" else pytest.skip)(missing)


@pytest.fixture(scope="session")
def release(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """装到节点上的那一份；整次测试只备一次，xdist 的几个进程共用。"""
    shared = tmp_path_factory.getbasetemp()
    if "PYTEST_XDIST_WORKER" in os.environ:
        shared = shared.parent
    target = shared / "node-release"
    with (shared / "node-release.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not target.exists():
            partial = Path(tmp_path_factory.mktemp("node-release"))
            build_release(partial)
            partial.rename(target)
    return target


async def until(what: str, seconds: float, probe: Callable[[], bool]) -> None:
    deadline = time.monotonic() + seconds
    while not probe():
        assert time.monotonic() < deadline, f"{seconds} 秒没等到：{what}"
        await asyncio.sleep(0.05)


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class Node:
    """平台的接口服务，加一台装了四种 AI 的节点。"""

    def __init__(
        self, app: FastAPI, sessions: async_sessionmaker[AsyncSession], release: Path, home: Path
    ) -> None:
        self.app, self.sessions, self.release, self.home = app, sessions, release, home
        self.config, self.projects = home / "config.json", home / "projects"
        self.listening = socket.create_server(("127.0.0.1", 0))
        self.booted: asyncio.Task[None] | None = None
        self.id = uuid.UUID(int=0)
        self.models: dict[str, str] = {}
        self.clients: dict[str, RelayClient] = {}

    def install(self, token: str) -> None:
        port = self.listening.getsockname()[1]
        ai_cli.install(self.home / "bin")
        self.projects.mkdir()
        self.config.write_text(
            json.dumps(
                {
                    "api_url": f"http://127.0.0.1:{port}",
                    "install_token": token,
                    "workspace_root": str(self.projects),
                    "release": str(self.release),
                    "schedules": False,
                }
            )
        )

    def start(self) -> None:
        self.server = uvicorn.Server(
            uvicorn.Config(
                self.app, lifespan="off", log_level="critical", timeout_graceful_shutdown=0
            )
        )
        # 服务停止时会关掉交给它的套接字：给一份副本，重启后还用这个端口。
        self.serving = asyncio.create_task(self.server.serve(sockets=[self.listening.dup()]))
        with (self.home / "output").open("ab") as output:
            self.daemon = subprocess.Popen(
                [sys.executable, "-m", "runtime_daemon.daemon", "--config", str(self.config)],
                cwd=self.release,
                env={"HOME": str(self.home), "PATH": f"{self.home / 'bin'}:/usr/bin:/bin"},
                stdout=output,
                stderr=subprocess.STDOUT,
            )

    async def stop(self) -> None:
        """节点退出才返回。接口服务一起停：节点挂着的长轮询不用等到点。"""
        self.daemon.terminate()
        self.server.should_exit = True
        await self.serving
        try:
            code = await asyncio.to_thread(self.daemon.wait, 20)
        finally:
            self.daemon.kill()
        assert code == 0, (self.home / "output").read_text()

    async def restart(self) -> None:
        await self.stop()
        self.start()

    async def ready(self) -> None:
        """只启动一次；没起来时后面的用例直接拿到同一个错误，不再各等一遍。"""
        if self.booted is None:
            self.booted = asyncio.create_task(self.boot())
        await self.booted

    async def boot(self) -> None:
        self.start()

        def registered() -> bool:
            assert self.daemon.poll() is None, (self.home / "output").read_text()
            backends = json.loads(self.config.read_text()).get("backends", {})
            return set(backends) == set(PROVIDERS)

        await until("平台给四种 AI 都建好登记", 60, registered)
        # OpenCode 和 Antigravity 在心跳里才补建，跑着的节点每分钟看一次，重启过的马上能接活。
        await self.restart()
        async with self.sessions() as session:
            [row] = await session.scalars(select(RuntimeNode))
            relays = list(await session.scalars(select(RelayServer)))
        self.id = row.id
        # 不用第一个：它多半是驱动的默认模型，模型没传到也看不出来。
        self.models = {p: row.capabilities[p]["models"][-1] for p in PROVIDERS}
        self.clients = {relay.model_provider: RelayClient.for_relay(relay) for relay in relays}

    async def chat(self, provider: str) -> Chat:
        await self.ready()
        return Chat(self, provider)

    async def close(self) -> None:
        for client in self.clients.values():
            await client.aclose()
        if self.booted is not None:
            if self.booted.exception() is None:
                await self.stop()
            else:
                # 多半刚拉起，还没接管停止信号，正常停会再报一个错，盖住没起来的原因。
                self.daemon.kill()
                self.server.should_exit = True
                await self.serving
            node_id = json.loads(self.config.read_text())["node_id"]
            # 目录太长时套接字放在 /tmp 下，不随测试的临时目录清掉。
            remove_socket_dirs(self.home, node_id)
        self.listening.close()


class Chat:
    """一个会话：自己的会话号，自己的工作目录。"""

    def __init__(self, node: Node, provider: str) -> None:
        self.node, self.provider, self.model = node, provider, node.models[provider]
        self.session_id = str(uuid.uuid4())
        self.workdir = node.projects / self.session_id
        self.rules, self.setting = "Follow the team rules.", "demo"

    def send(self, text: str) -> AsyncGenerator[SseEvent, None]:
        return self.node.clients[self.provider].chat_stream(
            ChatRequest(
                model=self.model,
                system_prompt=self.rules,
                user_content=text,
                working_dir=str(self.workdir),
                session_id=self.session_id,
                backend=self.provider,
                # 带上提问人，和平台真发的一样：知道是谁，Codex 才把进程留给同一个人的下一句。
                env_vars={"DEMO_SETTING": self.setting, "COREMAN_USER_LOGIN": "demo-user"},
            ),
            total_timeout=30,
            read_timeout=30,
        )

    async def ask(self, text: str) -> list[SseEvent]:
        return [event async for event in self.send(text)]

    def told(self) -> dict[str, Any]:
        """命令行这一轮该按什么跑：模型、目录、规则和环境变量。"""
        return {
            "model": self.model.removeprefix(f"{self.provider}/"),
            "cwd": str(self.workdir),
            "rules": self.rules,
            "setting": self.setting,
        }

    def answer(self, turn: int) -> list[SseEvent]:
        """假命令行做完会话里的第 turn 轮，平台该收到的事件；用量只算这一轮。"""
        # Codex 不给命令写说明，也不报写入缓存的用量；它和 OpenCode 的实际模型要另查会话库。
        tool, summary, written, actual = {
            "claude": ("Bash", "Run the tests", 40, True),
            "codex": ("shell", "make test", 0, False),
            "opencode": ("bash", "Run the tests", 40, False),
            "antigravity": ("run_command", "Run the tests", 40, True),
        }[self.provider]
        return [
            RuntimeObservationEvent(seat_id="default"),
            TextDelta("Looking."),
            ToolUseStart(tool, "call_1", summary, command="make test", target="make test"),
            TextDelta(f"Answer {turn}."),
            *([ActualModelEvent(self.model)] if actual else []),
            FinishEvent("stop"),
            UsageEvent(300, 25, 1200, written),
        ]

    def log(self, event: str = "") -> list[dict[str, Any]]:
        """假命令行在这个会话的工作目录里记下的。"""
        lines = map(json.loads, (self.node.home / "cli-log").read_text().splitlines())
        here = [line for line in lines if line["dir"] == str(self.workdir)]
        return [line for line in here if event in ("", line["event"])]

    async def recorded(self) -> list[str]:
        """平台用自己的会话号向节点要这个会话的记录，取出每一轮的提问。"""
        prompts = []
        # 这条流一直开着，还每 10 秒发一次保活：对方不说历史到头，光靠读超时停不下来。
        async with (
            asyncio.timeout(30),
            httpx.AsyncClient(
                transport=ReverseTransport(self.node.id, self.provider),
                base_url="http://runtime",
                timeout=30,
            ) as http,
            http.stream("GET", f"/session/{self.session_id}/events") as response,
        ):
            async for line in response.aiter_lines():
                event = json.loads(line.removeprefix("data: ")) if line[:6] == "data: " else {}
                if event.get("type") == "request":
                    prompts.append(event["data"]["messages"][-1]["content"])
                elif event.get("type") == "history_end":
                    break
        return prompts


@asynccontextmanager
async def serve_node(
    database_url: str, release: Path, engine: AsyncEngine, tmp_path_factory: pytest.TempPathFactory
) -> AsyncIterator[Node]:
    sessions = make_session_factory(engine)
    with pytest.MonkeyPatch.context() as env:
        for key, value in {
            "DATABASE_URL": database_url,
            "MASTER_KEY": MASTER_KEY,
            "SESSION_SECRET": "unit-test-session-secret-0123456789",
            "PUBLIC_BASE_URL": "http://testserver",
        }.items():
            env.setenv(key, value)
        reset_settings_cache()
        app = create_app(Settings())  # type: ignore[call-arg]
        async with app.router.lifespan_context(app):
            running = Node(app, sessions, release, tmp_path_factory.mktemp("node").resolve())
            async with (
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://testserver"
                ) as admin,
                sessions() as session,
            ):
                await login_as(admin, session, role="platform_admin")
                link = await admin.post(
                    "/api/admin/runtime-nodes/install-links",
                    json={"workspace_root": str(running.projects)},
                )
            running.install(link.json()["data"]["url"].split("/install/")[1].split("/")[0])
            try:
                yield running
            finally:
                await running.close()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def node(
    release: Path, migrated_database: str, tmp_path_factory: pytest.TempPathFactory
) -> AsyncIterator[Node]:
    """整个文件共用一台：启动两遍要几秒，每条用例各开各的会话，互不影响。

    `app`、`db_session` 那套夹具每条用例清一次库，这里只能自己搭，用完照样清库。
    """
    engine = make_engine(migrated_database)
    try:
        async with serve_node(migrated_database, release, engine, tmp_path_factory) as running:
            yield running
    finally:
        # 节点停得不干净也要清，不然留下的节点会让之后的用例跟着失败。
        reset_settings_cache()
        async with engine.begin() as conn:
            await conn.exec_driver_sql(await cleanup_sql(conn, migrated_database))
            await conn.execute(SEED_MODEL_CATALOG, model_catalog_seed())
        await engine.dispose()


def shown(events: list[SseEvent]) -> list[SseEvent]:
    """工具的参数和结果另有一份排好版的文字，走思考过程；这里不看。"""
    return [event for event in events if not isinstance(event, ThinkingDelta)]


def asked(turn: dict[str, Any]) -> str:
    """交给命令行的提问，去掉标明谁说的开头：Claude 每轮都有，别家只在新会话的第一轮有。"""
    return turn["prompt"].removeprefix("Human: ").removeprefix("" if turn["resumed"] else "User: ")


@pytest.mark.parametrize("provider", PROVIDERS)
async def test_turn_reaches_the_cli_and_comes_back(node: Node, provider: str) -> None:
    chat = await node.chat(provider)
    # 半路失败也要关掉流，不然停在那里的命令行占着节点的名额，后面的用例跟着排队。
    async with aclosing(chat.send("HOLD Check the build.")) as stream:
        events = [await anext(stream), await anext(stream)]
        # 命令行还停在第一句之后，平台已经收到它：正文是边出边送的。
        assert events == chat.answer(1)[:2]
        (chat.workdir / "go-on").touch()
        events += [event async for event in stream]
    assert shown(events) == chat.answer(1)

    [turn] = chat.log("turn")
    assert asked(turn) == "HOLD Check the build."
    assert not turn["resumed"]
    assert chat.told().items() <= turn.items()


@pytest.mark.parametrize("provider", PROVIDERS)
async def test_next_message_continues_the_conversation(node: Node, provider: str) -> None:
    chat = await node.chat(provider)
    await chat.ask("Check the build.")
    # 命令行答的是会话里的第二轮；它报的累计用量，平台只记这一轮的。
    chat.rules, chat.setting = "Follow the new rules.", "changed"
    assert shown(await chat.ask("And the docs?")) == chat.answer(2)
    first, second = chat.log("turn")
    assert second["session"] == first["session"]
    assert second["resumed"] and asked(second) == "And the docs?"
    # 开着的会话也按这一轮的规则和环境变量跑，不停在第一轮那份上。
    assert chat.told().items() <= second.items()
    assert await chat.recorded() == ["Check the build.", "And the docs?"]


@pytest.mark.parametrize("provider", PROVIDERS)
async def test_stopping_a_turn_ends_the_cli(node: Node, provider: str) -> None:
    """用户点停止：平台关掉这条流，节点上的命令行要跟着退，同一个会话接着还能聊。"""
    chat = await node.chat(provider)
    async with aclosing(chat.send("HOLD Check the build.")) as stream:
        assert [await anext(stream), await anext(stream)] == chat.answer(1)[:2]
    await until("命令行退出", 15, lambda: not any(alive(line["pid"]) for line in chat.log()))
    # 每个进程都是被叫停后自己收的尾：直接强杀的话，它正跑着的命令会留在节点上。
    assert {line["pid"] for line in chat.log("stopped")} == {line["pid"] for line in chat.log()}
    assert shown(await chat.ask("Never mind.")) == chat.answer(2)


async def test_restarted_node_picks_up_its_conversations(node: Node) -> None:
    """节点升级要重启：旧驱动得跟着退，重启后不用重新注册，原来的会话接着聊。"""
    chats = [await node.chat(provider) for provider in PROVIDERS]
    await asyncio.gather(*(chat.ask("Check the build.") for chat in chats))
    drivers = {chat.log("turn")[0]["driver"] for chat in chats}
    assert len(drivers) == len(PROVIDERS)
    assert all(map(alive, drivers))
    await node.restart()
    assert not any(map(alive, drivers))
    # 命令行也一个不剩，包括 Codex 留着等下一句的那个。
    assert not any(alive(line["pid"]) for chat in chats for line in chat.log())
    answers = await asyncio.gather(*(chat.ask("And the docs?") for chat in chats))
    assert [shown(events) for events in answers] == [chat.answer(2) for chat in chats]


async def test_node_reports_itself_and_answers_operations(node: Node) -> None:
    await node.ready()
    # 安装令牌只用一次，注册完就从配置里删掉。
    assert "install_token" not in json.loads(node.config.read_text())
    async with node.sessions() as session:
        row = await session.get_one(RuntimeNode, node.id)
        assert (row.platform, row.workspace_root) == (SYSTEM, str(node.projects))
    for provider in PROVIDERS:
        async with httpx.AsyncClient(
            transport=ReverseTransport(node.id, provider), base_url="http://runtime", timeout=30
        ) as http:
            pong = await http.post("/", json={"type": "ping"})
        assert pong.json()["memory_protocol"] == 2
