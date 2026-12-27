"""平台发给节点的操作：平台这边登记了才发得出去，节点那边认得才做得了，两边的名单要对得上。

这里的节点是真的守护进程，平台的请求经它照常校验、分派、回执，只省掉中间的反向通道。
"""

import ast
import base64
import contextlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import get_args

import httpx
import pytest

import coreman
import runtime_daemon.daemon as node_module
from coreman.api.routers.relay_agent import ProbeIn
from coreman.core.db.models import RelayServer, RuntimeNode
from coreman.core.relay import agent_client
from tests.api.conftest import login_as
from tests.integration.worker_helpers import seed_bot
from tests.unit.runtime_daemon_support import make_daemon

# 节点不接一个操作时给的两种回答。
UNKNOWN = {"不支持的操作", "不支持的工作区操作"}


class Node:
    """接在 `call_agent` 后面的一台节点；`received` 是它收到过的操作，`unknown` 是其中不接的。"""

    def __init__(self, directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # 席位的配置目录写在进程环境里：先占住再删，用例结束时一定还原。
        for key in ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN"):
            monkeypatch.setenv(key, "")
            monkeypatch.delenv(key)
        self.received: list[str] = []
        self.unknown: set[str] = set()
        self.daemon = make_daemon(directory)
        self.daemon.capabilities["claude"] = {
            "installed": True,
            "login": "ready",
            "account": "a@example.com",
            "seats": [{"id": "default", "account": "a@example.com", "active": True}],
        }
        self.agent = node_module.RuntimeAgent(self.daemon, "claude", "relay-claude")
        self.daemon.agents["claude"] = self.agent
        # 只换掉要起外部进程、连平台的几处：查登录、拉起驱动、后台探测、上报记忆。
        monkeypatch.setattr(node_module, "cli_status", self.login)
        monkeypatch.setattr(self.daemon, "_start_driver", lambda provider: None)
        monkeypatch.setattr(self.agent, "health_check", lambda: "auth_fail")
        monkeypatch.setattr(self.agent, "probe_rate_limits", lambda: None)
        monkeypatch.setattr(self.agent, "report", lambda endpoint, body: {})
        monkeypatch.setattr(
            agent_client,
            "make_http",
            lambda relay: httpx.AsyncClient(
                base_url="http://runtime", transport=httpx.MockTransport(self.serve)
            ),
        )

    def login(self, provider: str, env: dict | None = None) -> dict:
        directory = (env or {}).get("CLAUDE_CONFIG_DIR")
        account = "b@example.com" if directory else "a@example.com"
        return {"installed": True, "login": "ready", "account": account}

    async def serve(self, request: httpx.Request) -> httpx.Response:
        operation = json.loads(request.content)["type"]
        self.received.append(operation)
        frames: list[dict] = []

        async def send_frames(identity: str, batch: list[dict]) -> None:
            frames.extend(batch)

        self.daemon.send_frames = send_frames  # type: ignore[method-assign]
        # 助理技能的请求走单独的排队路径，交给节点时仍是普通操作（见 runtime_protocol）。
        path = request.url.path.replace("/assistant-skill-run", "/")
        await self.daemon.execute(
            {
                "id": "call-1",
                "provider": "claude",
                "method": request.method,
                "path": path,
                "body": base64.b64encode(request.content).decode(),
            }
        )
        if error := frames[-1].get("error"):
            raise httpx.ConnectError(error, request=request)
        body = b"".join(base64.b64decode(frame["data"]) for frame in frames)
        answer = httpx.Response(frames[0]["status_code"], content=body)
        if answer.status_code != 200 or answer.json().get("message") in UNKNOWN:
            self.unknown.add(operation)
        return answer


def operations_sent() -> set[str]:
    """平台代码里交给 `call_agent` 的全部操作名，含经包装函数（把自己收到的操作名原样转交）的。"""
    root = Path(coreman.__file__).parent
    trees = [
        ast.parse(text)
        for path in sorted(root.rglob("*.py"))
        if re.search(r"call_agent|node_call|AgentCall", text := path.read_text())
    ]
    senders, names, grown = {"call_agent"}, set(), True
    # 别的模块可以写成 `模块.函数(...)` 来调；接口里临时定义的包装只在原处按名字调。
    exported = {"call_agent"}

    def literals(call: ast.Call) -> set[str]:
        values = [*call.args, *(keyword.value for keyword in call.keywords)]
        return {
            value.value
            for value in values
            if isinstance(value, ast.Constant)
            and isinstance(value.value, str)
            and re.fullmatch(r"[a-z]+(-[a-z]+)*", value.value)
        }

    def sends(tree: ast.AST) -> list[ast.Call]:
        return [
            item
            for item in ast.walk(tree)
            if isinstance(item, ast.Call)
            and (
                (isinstance(item.func, ast.Name) and item.func.id in senders)
                or (
                    isinstance(item.func, ast.Attribute)
                    and isinstance(item.func.value, ast.Name)
                    and item.func.attr in exported
                )
            )
        ]

    while grown:
        grown = False
        for tree in trees:
            for item in ast.walk(tree):
                if not isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef):
                    continue
                texts = {
                    arg.arg
                    for arg in [*item.args.args, *item.args.kwonlyargs]
                    if isinstance(arg.annotation, ast.Name) and arg.annotation.id == "str"
                }
                forwards = any(
                    not literals(call)
                    and any(isinstance(a, ast.Name) and a.id in texts for a in call.args)
                    for call in sends(item)
                )
                if forwards and item.name not in senders:
                    senders.add(item.name)
                    if item in tree.body:
                        exported.add(item.name)
                    grown = True
    for tree in trees:
        for call in sends(tree):
            names |= literals(call)
    # 管理台的手动探测：操作名由请求体给，只有这几种。
    return names | set(get_args(ProbeIn.model_fields["operation"].annotation))


async def test_every_operation_the_platform_sends_is_registered_and_known_to_the_node(
    tmp_path, monkeypatch
):
    node = Node(tmp_path, monkeypatch)
    relay = RelayServer(runtime_node_id=node.daemon.config["node_id"], is_active=True)

    async def send(operations: set[str]) -> None:
        for operation in sorted(operations):
            # 只给目录和员工，多半会因为缺别的参数被拒：这里只看认不认得。
            with contextlib.suppress(agent_client.AgentError):
                await agent_client.call_agent(
                    relay, None, operation, {"working_dir": "demo", "bot_id": "demo-bot"}
                )

    # 没有的操作，节点确实是这样回的：下面才能凭它认出漏掉的。
    with monkeypatch.context() as patch:
        made_up = {"no-such-operation", "workspace-no-such"}
        patch.setattr(agent_client, "OPERATIONS", made_up)
        await send(made_up)
    assert node.unknown == made_up
    node.unknown.clear()

    sent = operations_sent()
    # 直接调用、经接口里的包装、经回调传进领域层的、写成 `模块.函数` 的，几种写法都扫得到。
    assert {
        "workspace-remove",
        "seat-remove",
        "seat-activate",
        "workspace-delta",
        "health-check",
    } <= sent
    await send(sent | agent_client.OPERATIONS)
    assert sent - set(node.received) == set(), "平台要用，但没有登记进 OPERATIONS，发不出去"
    # 有的操作只给个人助理用，普通节点不接，要助理专用的那种节点接。
    only_for_assistants, node.unknown = node.unknown, set()
    node.daemon.assistant_only = node.agent.assistant_only = True
    await send(only_for_assistants)
    assert node.unknown == set(), "平台会发，但节点不认识"


async def test_seats_are_managed_on_a_real_node(client, db_session, monkeypatch, tmp_path):
    node = Node(tmp_path, monkeypatch)
    _, relay, _ = await seed_bot(db_session)
    row = await db_session.get(RuntimeNode, relay.runtime_node_id)
    row.heartbeat_at = datetime.now(UTC)
    row.capabilities = {
        "claude": {
            **node.daemon.capabilities["claude"],
            "seat_switch_v1": True,
            "login_refresh_v1": True,
        }
    }
    await db_session.commit()
    await login_as(client, db_session, role="platform_admin")
    base = f"/api/admin/runtime-nodes/{row.id}/claude"

    created = await client.post(f"{base}/seats", json={"label": "备用"})
    assert created.status_code == 201, created.text
    seat = created.json()["data"]["seat_id"]
    assert [(s["id"], s["label"]) for s in created.json()["data"]["seats"]] == [
        ("default", ""),
        (seat, "备用"),
    ]
    switched = await client.post(f"{base}/seats/{seat}/activate")
    assert switched.status_code == 200, switched.text
    assert node.daemon.seats.active("claude") == seat
    refreshed = await client.post(f"{base}/refresh-login")
    assert refreshed.status_code == 200, refreshed.text
    # 节点拒绝的理由原样给管理员看。
    refused = await client.delete(f"{base}/seats/{seat}")
    assert refused.status_code == 422 and "当前席位" in refused.json()["message"]
    back = await client.post(f"{base}/seats/default/activate")
    assert back.status_code == 200, back.text
    removed = await client.delete(f"{base}/seats/{seat}")
    assert removed.status_code == 200, removed.text
    assert [s["id"] for s in removed.json()["data"]["seats"]] == ["default"]
    assert node.daemon.seats.ids("claude") == ["default"]
    assert node.received == [
        "seat-create",
        "seat-activate",
        "seat-login-refresh",
        "seat-login-verify",
        "seat-remove",
        "seat-activate",
        "seat-remove",
    ]
