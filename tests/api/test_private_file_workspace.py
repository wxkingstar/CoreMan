"""个人文件与员工工作目录互传：找对节点和目录；取回中途出错时工作目录里什么都不留。

从个人工具入口调进来，只有两头是假的：私聊文件服务的 HTTP，以及到运行节点的通道（通道那头是
节点真实的收发文件代码，落在临时目录里）。
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from coreman.core.auth.token_providers import IssuedToken
from coreman.core.db.models import (
    AssistantTranscript,
    BusinessSystem,
    InboundEvent,
    RelayServer,
    RuntimeNode,
)
from coreman.core.feishu_personal import browser_files, browser_transfer
from coreman.core.relay.agent_client import AgentError
from runtime_daemon.browser_files import Files
from tests.api.test_feishu_personal import URL, headers, rpc, setup, value

Serve = Callable[[str, dict[str, Any]], httpx.Response]


def ok(data: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json={"code": 0, "data": data})


def refused(code: str) -> httpx.Response:
    return httpx.Response(403, json={"code": 403, "error_code": code, "message": "untrusted"})


async def private_files(
    client: Any, app: Any, db_session: Any, monkeypatch: Any, serve: Serve, *, assistant=False
) -> tuple[Any, Any, Any, dict[str, str]]:
    """本人私聊里的一轮，员工能用私聊文件服务；`serve(接口名, 参数)` 决定服务怎么答。"""
    monkeypatch.setenv("PRIVATE_MCP_FILES_V2", "true")
    monkeypatch.setenv("PRIVATE_MCP_SYSTEM_KEY", "files")
    monkeypatch.setenv("PRIVATE_MCP_TURN_KEY", "k" * 32)
    if assistant:
        from tests.api.test_assistant_extensions import owner_scope

        bot, user, task, auth, prepare = await owner_scope(client, app, db_session)
    else:
        bot, user, task = await setup(db_session, app)
    user.email = "ana@example.org"
    db_session.add(
        BusinessSystem(
            key="files",
            name="PrivateFiles",
            environment="test",
            token_delivery="mcp",
            token_provider="sso",
            token_audience="mcp",
            mcp_url="https://example.org/mcp",
            default_for_all_bots=True,
        )
    )
    event = await db_session.get(InboundEvent, task.inbound_event_id)
    payload = copy.deepcopy(event.payload)
    payload["raw"]["header"]["event_type"] = "im.message.receive_v1"
    event.payload = payload
    await db_session.commit()
    if assistant:
        await prepare()
    else:
        auth = await headers(app, task, user)

    def answer(request: httpx.Request) -> httpx.Response:
        name = request.url.path.removeprefix("/api/mcp/").removeprefix("tools/")
        return serve(name, json.loads(request.content or b"{}"))

    async def issue(*args: Any, **kwargs: Any) -> IssuedToken:
        return IssuedToken("test.payload.signature", 300, int(time.time()) + 300, "bearer")

    monkeypatch.setattr(browser_files.service, "issue_short_token", issue)
    monkeypatch.setattr(
        browser_files.mcp_client,
        "make_http",
        lambda *a, **kw: httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )
    return bot, user, task, auth


class Node:
    """员工所在的运行节点。拒绝时和真节点一样只说没做成，不说原因。"""

    def __init__(self, monkeypatch: Any, root: Path) -> None:
        self.files, self.root = Files(), root
        self.asked: list[tuple[uuid.UUID, dict[str, Any]]] = []
        monkeypatch.setattr(browser_transfer, "call_agent", self.call)

    async def call(self, relay: Any, cipher: Any, operation: str, data: Any) -> dict[str, Any]:
        assert operation == "workspace-personal"
        self.asked.append((relay.id, data))
        try:
            return self.files.run(self.root, data)
        except (KeyError, TypeError, ValueError, OSError):
            raise AgentError("operation_failed") from None

    @property
    def actions(self) -> list[str]:
        return [data["action"] for _, data in self.asked]


async def use(client: Any, auth: dict[str, str], tool: str, **arguments: Any) -> dict[str, Any]:
    asked = rpc(browser_files.TOOL, {"tool": tool, "arguments": arguments})
    return value(await client.post(URL, headers=auth, json=asked))


CLIENT_REQUIRED = "transfer_client_required"


def staging(calls: list[tuple[str, dict[str, Any]]]) -> Serve:
    def serve(name: str, params: dict[str, Any]) -> httpx.Response:
        calls.append((name, params))
        if name == "personal_file_preflight":
            return ok({"state": "ready"})
        assert name == "personal_file_stage"
        return ok({"state": "staged", "job_id": "job"})

    return serve


async def another_node(session: Any) -> uuid.UUID:
    node = RuntimeNode(
        id=uuid.uuid4(),
        name="node-2",
        token_hash="another-token-hash",
        workspace_root="/data/skills",
        hostname="relay2.test",
        username="coreman",
        platform="linux",
        architecture="amd64",
        environment="host",
        version="test",
        capabilities={},
    )
    session.add(node)
    await session.flush()
    return node.id


@pytest.mark.parametrize("where", ["ready", "relay_disabled", "relay_without_node"])
async def test_files_are_read_from_the_employees_own_directory_on_its_node(
    client, app, db_session, monkeypatch, tmp_path, where
):
    calls: list[tuple[str, dict[str, Any]]] = []
    bot, _, _, auth = await private_files(client, app, db_session, monkeypatch, staging(calls))
    node = Node(monkeypatch, tmp_path)
    (tmp_path / "report.csv").write_bytes(b"a,b\n")
    relay = await db_session.get(RelayServer, bot.relay_server_id)
    if where == "relay_disabled":
        relay.is_active = False
    elif where == "relay_without_node":
        relay.runtime_node_id = None
    await db_session.commit()
    out = await use(client, auth, "personal_file_stage", workspace_path="report.csv")
    if where != "ready":
        # 说清楚是节点的问题，也不去服务那边占一个上传任务。
        assert out["error"] == CLIENT_REQUIRED and "节点" in out["hint"]
        assert node.asked == [] and [name for name, _ in calls] == ["personal_file_preflight"]
        return
    assert out == {"state": "staged", "job_id": "job"}
    [(relay_id, asked)] = node.asked
    assert relay_id == relay.id
    assert asked == {
        "bot_id": str(bot.id),
        "working_dir": "/data/skills/sales_bot",
        "path": "report.csv",
        "action": "inspect",
    }
    assert calls[-1] == (
        "personal_file_stage",
        {"size": 4, "sha256": hashlib.sha256(b"a,b\n").hexdigest(), "name": "report.csv"},
    )


@pytest.mark.parametrize("ticket", ["this_turn", "none", "other_node", "other_session"])
async def test_the_assistant_only_reaches_the_directory_of_the_turn_in_progress(
    client, app, db_session, monkeypatch, tmp_path, ticket
):
    """助理每一轮在节点上有单独的临时目录，凭派出这一轮时的交接编号进去；对不上就不进。"""
    bot, _, _, auth = await private_files(
        client, app, db_session, monkeypatch, staging([]), assistant=True
    )
    node = Node(monkeypatch, tmp_path)
    (tmp_path / "report.csv").write_bytes(b"a,b\n")
    relay = await db_session.get(RelayServer, bot.relay_server_id)
    turn = await db_session.scalar(
        select(AssistantTranscript).where(AssistantTranscript.bot_id == bot.id)
    )
    if ticket == "this_turn":
        turn.pending_node_id = relay.runtime_node_id
    elif ticket == "other_node":
        # 换过运行时：上一轮还记在原来的节点上。
        turn.pending_node_id = await another_node(db_session)
    elif ticket == "other_session":
        db_session.add(
            AssistantTranscript(
                bot_id=bot.id,
                session_id=uuid.uuid4(),
                pending_transfer=uuid.uuid4(),
                pending_node_id=relay.runtime_node_id,
            )
        )
    await db_session.commit()
    out = await use(client, auth, "personal_file_stage", workspace_path="report.csv")
    if ticket == "this_turn":
        assert out == {"state": "staged", "job_id": "job"}
        [(_, asked)] = node.asked
        assert asked["assistant_turn"] == turn.pending_transfer.hex
        assert asked["working_dir"] == bot.working_dir
    else:
        assert out["error"] == CLIENT_REQUIRED and node.asked == []


CONTENT = b"0123456789abcdefghij"
DIGEST = hashlib.sha256(CONTENT).hexdigest()


class Outgoing:
    """电脑上选好、等着取回工作目录的一份文件。`problem` 是取回途中出的岔子。"""

    def __init__(self, problem: str = "") -> None:
        self.problem = problem
        self.manifests = 0
        self.calls: list[str] = []

    def __call__(self, name: str, params: dict[str, Any]) -> httpx.Response:
        self.calls.append(name)
        if name == "personal_file_preflight":
            return ok({"state": "ready"})
        if name == "file_status":
            return ok({"state": "ready", "job_id": "job"})
        leaf = name.removeprefix("file-transfers/job/")
        if leaf == "manifest":
            return self.manifest()
        if leaf == "receipt":
            assert params == {"sha256": DIGEST}
            if self.problem == "receipt_down":
                return httpx.Response(503, text="busy")
            if self.problem == "receipt_refused":
                return refused("grant_revoked")
            return httpx.Response(200, json={"state": "saved"})
        index = int(leaf.removeprefix("parts/"))
        block = CONTENT[index * 8 : index * 8 + 8]
        if index == 1 and self.problem == "part_refused":
            return refused("grant_revoked")
        if index == 1 and self.problem == "short_part":
            block = block[:-1]
        if index == 1 and self.problem == "other_content":
            block = b"X" * 8
        return httpx.Response(200, content=block)

    def manifest(self) -> httpx.Response:
        self.manifests += 1
        body = {
            "direction": "download",
            "ready": True,
            "part_size": 8,
            "size": len(CONTENT),
            "sha256": DIGEST,
        }
        # 第二次是内容取完、落盘之前的复核。
        if self.manifests == 2:
            body.update(
                {
                    "withdrawn": {"ready": False},
                    "replaced": {"sha256": "0" * 64},
                    "resized": {"size": 21},
                }.get(self.problem, {})
            )
        return httpx.Response(200, json=body)


async def fetch(client: Any, app: Any, db_session: Any, monkeypatch: Any, root: Path, serve: Serve):
    # 分块调小，几个字节就能分三块取。
    monkeypatch.setattr(browser_transfer, "PART", 8)
    _, _, _, auth = await private_files(client, app, db_session, monkeypatch, serve)
    node = Node(monkeypatch, root)
    out = await use(client, auth, "file_status", workspace_path="report.csv", job_id="job")
    return out, node


@pytest.mark.parametrize(
    ("problem", "written"),
    [
        # 内容都到了，但本人在落盘之前撤了授权，或那份文件已经换了。
        ("withdrawn", 3),
        ("replaced", 3),
        ("resized", 3),
        ("other_content", 3),
        # 取到第二块就不对：后面的不再取，不对的那块也不写进节点。
        ("short_part", 1),
        ("part_refused", 1),
    ],
)
async def test_a_retrieval_that_goes_wrong_leaves_nothing_in_the_workspace(
    client, app, db_session, monkeypatch, tmp_path, problem, written
):
    service = Outgoing(problem)
    out, node = await fetch(client, app, db_session, monkeypatch, tmp_path, service)
    assert out["error"] == ("grant_revoked" if problem == "part_refused" else "outcome_unknown")
    assert out["job_id"] == "job" and "state" not in out
    # 没让节点落成正式文件，写了一半的也撤掉了；服务那边没收到「已保存」。
    assert node.actions == ["check", "start", *["write"] * written, "abort"]
    assert list(tmp_path.iterdir()) == []
    assert not any(name.endswith("receipt") for name in service.calls)


@pytest.mark.parametrize(
    ("problem", "receipt"),
    [("", None), ("receipt_down", "outcome_unknown"), ("receipt_refused", "grant_revoked")],
)
async def test_a_saved_file_is_reported_saved_even_if_the_receipt_is_lost(
    client, app, db_session, monkeypatch, tmp_path, problem, receipt
):
    """文件已经在工作目录里：回执没送到只附带说明，不能说成失败让员工重取一遍。"""
    out, node = await fetch(client, app, db_session, monkeypatch, tmp_path, Outgoing(problem))
    assert (tmp_path / "report.csv").read_bytes() == CONTENT
    assert node.actions[-1] == "finish"
    expected = {"state": "saved", "job_id": "job", "size": 20, "workspace_path": "report.csv"}
    assert out == (expected if receipt is None else {**expected, "receipt": receipt})


@pytest.mark.parametrize(
    ("second_check", "error"),
    [
        (lambda: ok({"state": "personal_consent_required"}), "grant_revoked"),
        (lambda: refused("owner_paused"), "owner_paused"),
        (lambda: httpx.Response(502, text="bad gateway"), "file_unavailable"),
    ],
    ids=["consent_withdrawn", "paused_by_owner", "service_down"],
)
async def test_a_long_term_file_is_dropped_if_permission_ends_while_it_is_written(
    client, app, db_session, monkeypatch, tmp_path, second_check, error
):
    checks: list[str] = []

    def serve(name: str, params: dict[str, Any]) -> httpx.Response:
        if name == "personal_file_preflight":
            checks.append(name)
            return ok({"state": "ready"}) if len(checks) == 1 else second_check()
        assert (name, params) == ("personal_file_download", {"file_id": "id"})
        body = base64.b64encode(CONTENT).decode()
        return ok({"file_name": "a.csv", "size": len(CONTENT), "content_base64": body})

    _, _, _, auth = await private_files(client, app, db_session, monkeypatch, serve)
    node = Node(monkeypatch, tmp_path)
    out = await use(
        client, auth, "personal_file_download", file_id="id", workspace_path="report.csv"
    )
    assert out["error"] == error and "content_base64" not in out
    assert node.actions == ["check", "start", "write", "abort"]
    assert list(tmp_path.iterdir()) == []


async def test_a_long_term_file_of_the_wrong_size_is_not_written(
    client, app, db_session, monkeypatch, tmp_path
):
    def serve(name: str, params: dict[str, Any]) -> httpx.Response:
        if name == "personal_file_preflight":
            return ok({"state": "ready"})
        body = base64.b64encode(CONTENT[:-1]).decode()
        return ok({"file_name": "a.csv", "size": len(CONTENT), "content_base64": body})

    _, _, _, auth = await private_files(client, app, db_session, monkeypatch, serve)
    node = Node(monkeypatch, tmp_path)
    out = await use(
        client, auth, "personal_file_download", file_id="id", workspace_path="report.csv"
    )
    assert out == {"error": "file_unavailable"}
    assert node.actions == ["check"] and list(tmp_path.iterdir()) == []
