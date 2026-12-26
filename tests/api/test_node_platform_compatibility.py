"""节点与平台各写一份约定、又分开升级：拿真的守护进程对着真的接口，核对字段、名字和上限。

假的只有 AI 的命令行（PATH 上的几行脚本）和驱动（守护进程在本机 socket 上连的那一头）。
"""

import asyncio
import json
import os
import secrets
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import runtime_daemon.daemon as module
from coreman.core import session_states, workspace_files
from coreman.core.assistants import runtime as assistants
from coreman.core.auth import system_access
from coreman.core.bots import workspace_env
from coreman.core.chat import background_runs, steering, topics
from coreman.core.db.models import AlertState, RelayServer, RuntimeNode
from coreman.core.feishu_docs import policy as feishu_docs
from coreman.core.feishu_personal import policy as feishu_personal
from coreman.core.knowledge import memory
from coreman.core.observability.alerts import release_switch_key
from coreman.core.relay import seat_probe
from coreman.core.runtime_nodes import dev_preview, state_mirror
from coreman.core.runtime_nodes.transport import online
from coreman.core.systems_catalog import policy as systems_catalog
from coreman.core.wecom_personal import policy as wecom_personal
from coreman.core.work_tasks import feishu_access
from runtime_daemon import install_service, lifecycle, seats
from runtime_daemon.daemon import Daemon
from tests.api.conftest import login_as
from tests.api.test_runtime_protocol import _caller
from tests.unit.runtime_daemon_support import make_daemon

CLIS = {
    "claude": """case "$1" in
--version) echo "9.9.9 (Claude Code)";;
auth) echo '{"loggedIn": true, "email": "claude@example.com", "subscriptionType": "max",' \
           '"accountVerified": true}';;
esac""",
    "codex": """case "$1" in
--version) echo "codex-cli 9.9.9";;
login) echo "Logged in using ChatGPT";;
esac""",
    "opencode": "echo 1.9.9",
    "agy": """case "$1" in
--version) echo 9.9.9;;
*) echo '{"status": "SUCCESS", "command": {"data": {}}}';;
esac""",
}
# 会改变席位目录与登录位置的变量：开发机上可能设着。
SEAT_ENV = (*seats.ENV_KEY.values(), seats.CLAUDE_TOKEN_ENV, "XDG_DATA_HOME")


def script(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


@pytest.fixture
def clis(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """四种 AI 都装好、登录好的机器；返回放命令行脚本的目录。"""
    directory = tmp_path / "clis"
    directory.mkdir()
    for name, body in CLIS.items():
        script(directory / name, body)
    for key in SEAT_ENV:
        monkeypatch.setenv(key, "")  # 先占住再删：用例里改动了也一定还原
        monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", f"{directory}:/usr/bin:/bin")
    key = tmp_path / ".local/share/opencode/auth.json"
    key.parent.mkdir(parents=True)
    key.write_text(json.dumps({"opencode-go": {"type": "api"}}))
    return directory


def driver(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/v1/models":
        return httpx.Response(200, json={"data": [{"id": "driver-model"}]})
    if request.url.path == "/health":
        flags = {flag for flags in module.DRIVER_CAPABILITIES.values() for flag in flags}
        return httpx.Response(
            200, json={"capabilities": dict.fromkeys(flags, True), "live_sessions": True}
        )
    return httpx.Response(200, json={"sessions": []})


class NewerNode(httpx.AsyncBaseTransport):
    """替更新的节点说话：协议版本更高，发的每个对象里都比平台认识的多一个字段。"""

    def __init__(self, platform: httpx.AsyncBaseTransport) -> None:
        self.platform = platform

    def extended(self, value: Any) -> Any:
        if isinstance(value, dict):
            return {**{k: self.extended(v) for k, v in value.items()}, "added_later_v9": True}
        return [self.extended(item) for item in value] if isinstance(value, list) else value

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        headers = {k: v for k, v in request.headers.items() if k != "content-length"}
        body = self.extended(json.loads(await request.aread()))
        if "protocol" in body:
            body["protocol"] = module.PROTOCOL_VERSION + 1
        return await self.platform.handle_async_request(
            httpx.Request(request.method, request.url, headers=headers, json=body)
        )


class Machine:
    """按安装链接配好、还没注册的一台机器；`refused` 是平台没收下的请求。"""

    def __init__(self, config: Path, platform: httpx.AsyncBaseTransport) -> None:
        self.config, self.platform = config, platform
        self.daemon: Daemon | None = None
        self.refused: list[tuple[str, int, str]] = []

    async def record(self, response: httpx.Response) -> None:
        if response.status_code >= 400:
            body = (await response.aread()).decode()
            self.refused.append((response.request.url.path, response.status_code, body))

    def boot(self, *, newer: bool = False) -> Daemon:
        self.daemon = Daemon(self.config)
        self.daemon.socket_dir = self.config.parent
        self.daemon.http = httpx.AsyncClient(
            transport=NewerNode(self.platform) if newer else self.platform,
            base_url="http://testserver",
            headers={
                "X-Runtime-ID": self.daemon.config["node_id"],
                "Authorization": "Bearer " + self.daemon.config["node_token"],
            },
            event_hooks={"response": [self.record]},
        )
        return self.daemon

    async def beat(self) -> None:
        await self.daemon.api("/api/runtime/heartbeat", self.daemon.heartbeat_body())

    async def heartbeat_round(self) -> None:
        """心跳循环走一圈：发出心跳，并照平台的答复去做。"""

        async def once(_: float) -> None:
            self.daemon.stopping.set()

        self.daemon.pause = once
        await self.daemon.heartbeat_loop()
        self.daemon.stopping.clear()
        assert self.refused == []

    async def answer(self, asked: Coroutine[Any, Any, httpx.Response]) -> httpx.Response:
        """平台发来一次调用：节点领走、做完、把结果传回去，中途一次都没被平台拒收。"""
        waiting = asyncio.create_task(asked)
        try:
            await asyncio.wait_for(self.daemon.poll_once(), 5)
            await asyncio.wait_for(asyncio.gather(*self.daemon.tasks.values()), 5)
            assert self.refused == []
            return await asyncio.wait_for(waiting, 5)
        finally:
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)

    async def row(self, session: AsyncSession) -> RuntimeNode:
        identity = uuid.UUID(self.daemon.config["node_id"])
        found = await session.get(RuntimeNode, identity, populate_existing=True)
        assert found is not None
        return found


@pytest.fixture
async def machine(
    app, client, db_session, tmp_path: Path, clis: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Machine]:
    await login_as(client, db_session, role="platform_admin")
    unregistered = make_daemon(
        tmp_path,
        api_url="http://testserver",
        node_token=secrets.token_urlsafe(32),
        release=str(tmp_path / "release"),
    )
    link = await client.post(
        "/api/admin/runtime-nodes/install-links",
        json={"workspace_root": unregistered.config["workspace_root"]},
    )
    assert link.status_code == 200, link.text
    token = link.json()["data"]["url"].split("/install/")[1].split("/")[0]
    unregistered.config.pop("backends")
    unregistered.config["install_token"] = token
    unregistered.save()
    real = httpx.AsyncHTTPTransport

    def local(*, uds: str | None = None, **kwargs: Any) -> httpx.AsyncBaseTransport:
        return httpx.MockTransport(driver) if uds else real(**kwargs)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", local)
    monkeypatch.setattr(Daemon, "start_driver", lambda self, provider: None)
    found = Machine(unregistered.config_path, httpx.ASGITransport(app=app))
    yield found
    if found.daemon is not None:
        await found.daemon.cancel_all()
        await found.daemon.http.aclose()


async def listed(client: httpx.AsyncClient) -> dict[str, Any]:
    [item] = (await client.get("/api/admin/runtime-nodes")).json()["data"]
    return item


@pytest.mark.parametrize(
    "manager,linger,status",
    [
        ("launchd", "", "launchd"),
        ("systemd", "yes", "systemd-user"),
        # 没开常驻登录的 Linux、没有服务管理器的容器。
        ("systemd", "no", "systemd-user-session"),
        ("supervised", "", "supervised"),
    ],
)
async def test_node_is_online_however_its_service_was_installed(
    machine: Machine, client, clis: Path, monkeypatch, manager, linger, status
):
    script(clis / "loginctl", f"echo {linger}")
    monkeypatch.setattr(install_service, "detect_manager", lambda: manager)
    for step in ("write_service", "start_service", "wait_online"):
        monkeypatch.setattr(install_service, step, lambda *args: None)
    assert install_service.install(machine.config) == 0

    await machine.boot().enroll()
    await machine.beat()

    node = await listed(client)
    assert (node["online"], node["service_status"]) == (True, status)


@pytest.mark.parametrize("configured,status", [("systemd", "systemd"), (None, "foreground")])
async def test_node_not_set_up_by_the_installer_is_online_too(
    machine: Machine, client, configured, status
):
    """服务由运维自己托管（系统级 systemd），或者直接在终端里跑的。"""
    daemon = machine.boot()
    if configured:
        daemon.config["service_status"] = configured
    await daemon.enroll()
    await machine.beat()
    node = await listed(client)
    assert (node["online"], node["service_status"]) == (True, status)


async def test_everything_a_node_found_out_reaches_the_console(machine: Machine, db_session):
    daemon = machine.boot()
    await daemon.enroll()
    await daemon.discover()
    await machine.beat()

    row = await machine.row(db_session)
    assert online(row) and row.version == module.__version__
    assert set(daemon.capabilities) == set(row.capabilities)
    for provider, found in daemon.capabilities.items():
        kept = row.capabilities[provider]
        assert found["installed"] and found["login"] == "ready" and found["models"], provider
        # 平台丢掉不认识的字段：节点报了、平台没留下的，等于这台节点没有这项能力。
        assert {key: kept.get(key) for key in found if key != "seats"} == {
            key: value for key, value in found.items() if key != "seats"
        }
        [seat], [kept_seat] = found["seats"], kept["seats"]
        assert {key: kept_seat.get(key) for key in seat} == seat
    assert row.capabilities["claude"]["account"] == "claude@example.com"
    assert row.capabilities["claude"]["plan_type"] == "max"


async def test_what_a_node_says_about_itself_reaches_the_console(
    machine: Machine, client, db_session
):
    """能力以外的字段平台都当可有可无：名字对不上时心跳照收，管理台只会一直显示「未知」。"""
    daemon = machine.boot()
    daemon.config.update(git_hosts=["github.com", "git.example.com"], max_concurrent=7)
    daemon.proxy = {"source": "environment", "url": "http://proxy.example.com:8080"}
    daemon.machine = "ab" * 32  # macOS 和容器里读不到机器编号
    daemon.live_table.sessions[0] = [{"session_id": "still-working"}]
    await daemon.enroll()
    lifecycle.write_result(daemon.data_dir, "failed", "driver did not start")
    await machine.beat()

    node = await listed(client)
    assert node["git_hosts"] == ["github.com", "git.example.com"]
    assert (node["max_concurrent"], node["active_calls"]) == (7, 1)
    assert node["proxy"] == {
        "source": "environment",
        "url": "http://proxy.example.com:8080",
        "pending": False,
    }
    row = await machine.row(db_session)
    assert row.live_sessions == ["still-working"]
    # 靠这两项认出同一台机器上的不同系统用户。
    assert (row.machine_fingerprint, row.uid) == ("ab" * 32, os.getuid())
    alert = await db_session.get(AlertState, release_switch_key(row.id))
    assert alert is not None and alert.active


async def test_a_node_acts_on_what_the_heartbeat_answers(
    machine: Machine, client, db_session, tmp_path: Path
):
    """心跳的答复也是两边各写一份：改项目主目录、给注册后才有的 AI 建实例，都靠它带给节点。"""
    daemon = machine.boot()
    await daemon.enroll()
    assert set(daemon.config["backends"]) == {"claude", "codex"}
    await daemon.discover()
    await machine.heartbeat_round()
    relays = {
        relay.model_provider: {"relay_id": str(relay.id)}
        for relay in await db_session.scalars(select(RelayServer))
    }
    assert set(relays) == set(module.PROVIDERS) and daemon.config["backends"] == relays

    moved = str(tmp_path / "moved")
    node = await listed(client)
    asked = await client.patch(
        f"/api/admin/runtime-nodes/{node['id']}", json={"workspace_root": moved}
    )
    assert asked.status_code == 200, asked.text
    await machine.heartbeat_round()  # 节点从答复里得知，照着换
    assert json.loads(machine.config.read_text())["workspace_root"] == moved
    await machine.heartbeat_round()  # 再报一次结果，平台才算换好
    node = await listed(client)
    assert (node["workspace_root"], node["root_change"]["status"]) == (moved, "applied")


async def test_node_at_its_own_limits_stays_online(machine: Machine, clis: Path, db_session):
    """节点自己放行到多长、多少个，平台就得收下多少：任何一项超了，整台节点都会离线。"""
    script(
        clis / "claude",
        f"""case "$1" in
--version) echo {"9" * 300};;
auth) echo '{json.dumps({"loggedIn": True, "email": "a" * 300, "subscriptionType": "p" * 40})}';;
esac""",
    )
    daemon = machine.boot()
    # 备用席位还没有令牌文件，不会去跑 CLI。
    daemon.seats.state("antigravity")["items"] = {
        f"{n:012x}": {"label": "席" * seats.MAX_LABEL} for n in range(seats.MAX_SEATS)
    }
    await daemon.enroll()
    await daemon.discover()
    await machine.beat()

    row = await machine.row(db_session)
    assert online(row) and machine.refused == []
    claude = row.capabilities["claude"]
    assert (len(claude["version"]), len(claude["account"])) == (100, 255)
    assert claude["plan_type"] == "p" * 40
    assert len(row.capabilities["antigravity"]["seats"]) == seats.MAX_SEATS + 1


async def test_platform_serves_a_node_that_is_newer_than_itself(
    machine: Machine, app, db_session, db_engine
):
    """发布时先升节点、再发平台：中间这段时间，节点多报的字段平台不认识，也要照常收、照常派活。"""
    daemon = machine.boot(newer=True)
    await daemon.enroll()
    daemon.config["root_change_result"] = {"id": "1", "path": "/srv/old", "status": "applied"}
    await daemon.discover()
    await machine.beat()

    row = await machine.row(db_session)
    assert online(row) and row.version == module.__version__
    assert row.protocol_version == module.PROTOCOL_VERSION + 1
    assert row.capabilities["claude"]["models"] == ["driver-model"]
    assert [seat["id"] for seat in row.capabilities["claude"]["seats"]] == ["default"]

    async with _caller(app, db_engine, row.id) as caller:
        answer = await machine.answer(caller.get("/v1/models"))
    assert answer.json() == {"data": [{"id": "driver-model"}]}


async def previews(session: AsyncSession, node: RuntimeNode, relay: RelayServer) -> bool:
    """开发环境预览的规则给了，而且知道节点能自己打印搭建约定。"""
    return "coreman-dev guide" in await dev_preview.rule(session, relay, relay.model_provider)


# 每一项是平台决定「这台节点上给不给这个功能」时真正问的那一句。
ON_EVERY_NODE = {
    "business systems": lambda s, n, r: systems_catalog.runtime_supported(
        n.capabilities, r.model_provider
    ),
    "business system MCP": lambda s, n, r: system_access.mcp_runtime_supported(
        s, relay=r, model=""
    ),
    "personal Feishu": lambda s, n, r: feishu_personal.runtime_supported(
        n.capabilities, r.model_provider
    ),
    "personal WeCom": lambda s, n, r: wecom_personal.runtime_supported(
        n.capabilities, r.model_provider
    ),
    "Feishu documents in groups": lambda s, n, r: feishu_docs.runtime_supported(
        n.capabilities, r.model_provider
    ),
    "Feishu documents in tasks": lambda s, n, r: feishu_docs.runtime_supported(
        n.capabilities, r.model_provider, feishu_access.RUNTIME_CAPABILITY
    ),
    "topics that inherit the chat": lambda s, n, r: topics.fork_supported(
        s, n.id, r.model_provider
    ),
    "messages into a running turn": lambda s, n, r: steering.supported(s, r),
    "files into a running turn": lambda s, n, r: steering.supported(
        s, r, steering.MEDIA_CAPABILITY
    ),
    "stored files": lambda s, n, r: workspace_files.offered(
        s, SimpleNamespace(kind="standard"), r, r.model_provider
    ),
    "dependencies kept on a switch": lambda s, n, r: workspace_env.node_capable(
        n, r.model_provider
    ),
    "development preview": previews,
}
ON_SOME = {
    "background sessions": lambda s, n, r: background_runs.supported(s, r, r.model_provider),
    "quota of every seat": lambda s, n, r: seat_probe.supported(n, r.model_provider),
    "session state mirror": lambda s, n, r: state_mirror.node_capable(n, r.model_provider),
    "session state in storage": lambda s, n, r: session_states.node_capable(n, r.model_provider),
    "shared memory": lambda s, n, r: memory.prompt_dir(s, r, r.model_provider, "/srv/bot"),
}
SESSION_STATE = {"session state mirror", "session state in storage"}
EXPECTED = {
    "claude": {"background sessions", "quota of every seat", *SESSION_STATE},
    "codex": {"quota of every seat", "shared memory", *SESSION_STATE},
    "opencode": {"shared memory", *SESSION_STATE},
    "antigravity": {"shared memory"},
}
Gate = Callable[[AsyncSession, RuntimeNode, RelayServer], bool | str | Awaitable[bool | str]]


async def features(
    session: AsyncSession, node: RuntimeNode, gates: dict[str, Gate]
) -> dict[str, set[str]]:
    """平台在这台节点的每种 AI 上会给哪些功能。"""
    found: dict[str, set[str]] = {}
    relays = select(RelayServer).where(RelayServer.runtime_node_id == node.id)
    for relay in list(await session.scalars(relays)):
        found[relay.model_provider] = set()
        for name, gate in gates.items():
            answer = gate(session, node, relay)
            if await answer if isinstance(answer, Awaitable) else answer:
                found[relay.model_provider].add(name)
    return found


async def test_an_upgraded_node_gets_every_feature_the_platform_can_offer(
    machine: Machine, db_session
):
    """能力靠名字对上：任何一边改了名，平台就把它当旧节点，功能对所有员工静默消失。"""
    daemon = machine.boot()
    daemon.dev_preview = SimpleNamespace(capability=lambda: True)  # 隧道在跑
    await daemon.enroll()
    await machine.beat()
    gates = {**ON_EVERY_NODE, **ON_SOME}
    # 还没装好 AI 时什么都不给。
    before = await features(db_session, await machine.row(db_session), gates)
    assert before == {"claude": set(), "codex": set()}

    await daemon.discover()
    await machine.beat()
    after = await features(db_session, await machine.row(db_session), gates)
    assert after == {provider: set(ON_EVERY_NODE) | some for provider, some in EXPECTED.items()}


async def test_a_node_for_personal_assistants_is_recognised(machine: Machine, db_session):
    daemon = machine.boot()
    daemon.assistant_only = True
    # 沙箱自检只能在装了 bubblewrap 的 Linux 上做，这里直接给出它通过后的结果。
    daemon.assistant.ready = dict.fromkeys(daemon.assistant.ready, True)
    daemon.assistant.extensions, daemon.assistant.skill_run = {"claude", "codex"}, True
    await daemon.enroll()
    await daemon.discover()
    await machine.beat()

    row = await machine.row(db_session)
    for provider in ("claude", "codex"):
        assert assistants.node_sandboxed(row, provider)
        assert assistants.supports_extensions(row, provider)
        assert row.capabilities[provider][module.assistant_skill_run.CAPABILITY] is True
    # 不能隔离的 AI 不会被当成能跑助理。
    assert not assistants.node_sandboxed(row, "opencode")


async def test_every_concurrency_the_console_offers_can_claim_work(
    machine: Machine, app, client, db_session, db_engine
):
    """空位数由节点按并发数报：平台收得比安装时能选的小，这台节点就一次活都领不到。"""
    offered = []
    for size in (32, 64, 128, 256):
        link = await client.post(
            "/api/admin/runtime-nodes/install-links", json={"options": {"max_concurrent": size}}
        )
        if link.status_code == 200:
            offered.append(size)
    assert 32 in offered

    daemon = machine.boot()
    await daemon.enroll()
    await daemon.discover()
    async with _caller(app, db_engine, uuid.UUID(daemon.config["node_id"])) as caller:
        for size in (None, *offered):  # None：安装时没填，用节点自己的默认值
            if size is not None:
                daemon.config["max_concurrent"] = size
            await machine.beat()
            assert (await machine.answer(caller.get("/v1/models"))).status_code == 200


async def test_a_fully_loaded_node_keeps_its_control_connection(machine: Machine):
    """所有位子都在忙时，领取照样要被收下：它也是取消任务、续控制租约的唯一通道。"""
    daemon = machine.boot()
    daemon.config["max_concurrent"] = 32
    await daemon.enroll()
    busy = {str(uuid.uuid4()): asyncio.create_task(asyncio.Event().wait()) for _ in range(32)}
    daemon.tasks.update(busy)
    daemon.abandoned.update(str(uuid.uuid4()) for _ in range(32))
    await machine.beat()
    # 平台那边没有这些调用（消费者早就走了），答复是全部取消，长轮询不会挂着等。
    await asyncio.wait_for(daemon.poll_once(), 5)
    await asyncio.wait_for(asyncio.wait(busy.values()), 5)
    assert machine.refused == [] and not daemon.abandoned
    assert all(task.cancelled() for task in busy.values())


async def test_a_result_of_many_full_blocks_is_taken_as_sent(
    machine: Machine, app, db_engine, monkeypatch
):
    """节点按自己的上限切块、分批；平台的上限更小时，短内容都正常，只有图片、大文件传不回来。
    批太大被拒时节点会退回一块一请求，传得完但慢很多，所以也不许拒。"""
    daemon = machine.boot()
    await daemon.enroll()
    await daemon.discover()
    content = "0123456789abcdef" * (module.CHUNK_SIZE // 16) * (module.MAX_BATCH_FRAMES + 8)
    monkeypatch.setattr(daemon.agents["claude"], "dispatch", lambda data: {"content": content})
    async with _caller(app, db_engine, uuid.UUID(daemon.config["node_id"])) as caller:
        answer = await machine.answer(caller.post("/", json={"type": "ping"}))
    assert answer.json() == {"content": content}
