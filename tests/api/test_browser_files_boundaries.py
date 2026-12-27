"""私聊里的本机文件工具：能看到什么、哪些做不了、上传卡凭什么发、断网时怎么说。

外部只有令牌签发、文件服务和节点命令通道是假的；节点那一头用真的文件收发代码。
"""

import asyncio
import copy
import hashlib
import json
import time
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select, text

from coreman.core.assistants import extension_tools
from coreman.core.auth.token_providers import IssuedToken
from coreman.core.db.models import (
    AssistantTranscript,
    BusinessSystem,
    InboundEvent,
    InteractionState,
    OutboxItem,
)
from coreman.core.feishu_personal import browser_files, browser_transfer
from coreman.core.timeutils import utcnow
from runtime_daemon.browser_files import Files
from tests.api.test_assistant_extensions import owner_scope
from tests.api.test_feishu_personal import URL, headers, rpc, setup, value

CONTENT = b"fixture"
DIGEST = hashlib.sha256(CONTENT).hexdigest()


class FileServer:
    """假文件服务：answers 是各工具的回答，requests 记下收到的每一个请求。"""

    def __init__(self):
        self.answers = {"personal_file_preflight": {"state": "ready"}}
        self.requests = []

    def __call__(self, request):
        path = request.url.path
        self.requests.append(path.removeprefix("/api/mcp/"))
        answer = self.answers[path.rsplit("/", 1)[1]]
        if callable(answer):
            answer = answer(request)
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(200, json={"code": 0, "data": answer})


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("PRIVATE_MCP_FILES_V2", "true")
    monkeypatch.setenv("PRIVATE_MCP_SYSTEM_KEY", "files")
    monkeypatch.setenv("PRIVATE_MCP_TURN_KEY", "k" * 32)
    monkeypatch.delenv("PRIVATE_MCP_BOT_ID", raising=False)
    fake = FileServer()

    async def issue(*args, **kwargs):
        return IssuedToken("test.payload.signature", 300, int(time.time()) + 300, "bearer")

    monkeypatch.setattr(browser_files.service, "issue_short_token", issue)
    monkeypatch.setattr(
        browser_files.mcp_client,
        "make_http",
        lambda *a, **kw: httpx.AsyncClient(transport=httpx.MockTransport(fake)),
    )
    return fake


async def private_turn(client, app, db_session, *, assistant=False):
    """本人私聊里的一轮，能用文件服务；返回调用工具的函数和这项服务。"""
    if assistant:
        _, user, task, auth, prepare = await owner_scope(client, app, db_session)
    else:
        _, user, task = await setup(db_session, app)
    user.email = "ana@example.org"
    system = BusinessSystem(
        key="files",
        name="BrowserFiles",
        environment="test",
        token_delivery="mcp",
        token_provider="sso",
        token_audience="mcp",
        mcp_url="https://example.org/mcp",
        default_for_all_bots=True,
    )
    db_session.add(system)
    event = await db_session.get(InboundEvent, task.inbound_event_id)
    payload = copy.deepcopy(event.payload)
    payload["raw"]["header"]["event_type"] = "im.message.receive_v1"
    event.payload = payload
    await db_session.commit()
    if assistant:
        await prepare()
    else:
        auth = await headers(app, task, user)

    async def post(tool, **arguments):
        params = {"tool": tool, "arguments": arguments}
        return await client.post(URL, headers=auth, json=rpc(browser_files.TOOL, params))

    return post, system


async def cards(db_session):
    return list(await db_session.scalars(select(OutboxItem)))


@pytest.mark.parametrize("assistant", [False, True])
async def test_describe_lists_only_what_this_turn_may_use(
    client, app, db_session, server, assistant
):
    post, _ = await private_turn(client, app, db_session, assistant=assistant)
    transfer = {
        "type": "object",
        "properties": {k: {"type": "string"} for k in ("direction", "name", "size", "sha256")},
        "required": ["direction", "name", "size", "sha256"],
    }
    plain = {"type": "object", "properties": {"root_id": {"type": "string"}}}
    names = {
        "file_transfer": transfer,
        "personal_file_list": plain,
        "browser_run": plain,
        "personal_file_decide": plain,
        "browser_device_update": plain,
    }
    server.answers["tools"] = {"tools": [{"name": n, "input_schema": s} for n, s in names.items()]}
    out = value(await post("describe"))
    listed = {item["name"]: item["input_schema"] for item in out["tools"]}
    # 助理的浏览器操作走审批那条路，这里不列。
    assert set(listed) == {"file_transfer", "personal_file_list"} | (
        set() if assistant else {"browser_run"}
    )
    assert listed["personal_file_list"] == plain
    # 收发文件：大小和摘要由平台算，AI 只要给工作区里的路径。
    assert set(listed["file_transfer"]["properties"]) == {"direction", "name", "workspace_path"}
    assert set(listed["file_transfer"]["required"]) == {"direction", "workspace_path"}
    assert server.requests == ["tools"]


@pytest.mark.parametrize("tool", ["personal_file_decide", "personal_file_delete", "shell"])
async def test_a_tool_that_is_not_listed_is_refused_before_any_request(
    client, app, db_session, server, tool
):
    post, _ = await private_turn(client, app, db_session)
    server.answers[tool] = {"state": "done"}
    assert value(await post(tool, file_id="f")) == {"error": "tool_unavailable"}
    assert server.requests == []


async def test_an_assistant_stops_after_its_calls_for_the_turn_are_used_up(
    client, app, db_session, server, monkeypatch
):
    monkeypatch.setattr(extension_tools, "MAX_CALLS", 2)
    post, _ = await private_turn(client, app, db_session, assistant=True)
    server.answers["personal_file_list"] = {"files": []}
    # 不在名单里的不占次数。
    assert value(await post("browser_run")) == {"error": "tool_unavailable"}
    for _ in range(2):
        assert value(await post("personal_file_list")) == {"files": []}
    for tool in ("personal_file_list", "describe"):
        assert value(await post(tool)) == {"error": "private_file_tool_unavailable"}
    assert server.requests == ["tools/personal_file_list"] * 2


async def blocked_on_a_lock(factory):
    async with factory() as watcher:
        for _ in range(200):
            waiting = await watcher.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            )
            await watcher.rollback()
            if waiting:
                return
            await asyncio.sleep(0.02)
    pytest.fail("调用没有在等锁")


async def test_a_service_turned_off_while_the_call_waits_is_not_used(
    client, app, db_session, server
):
    post, system = await private_turn(client, app, db_session, assistant=True)
    server.answers["personal_file_list"] = {"files": ["private.txt"]}
    # 同一轮里另一次调用占着计次的锁，这一次在等；等的时候管理员停用了这项服务。
    await db_session.execute(select(AssistantTranscript).with_for_update())
    system.enabled = False
    await db_session.flush()
    call = asyncio.create_task(post("personal_file_list"))
    await blocked_on_a_lock(app.state.session_factory)
    assert not call.done()
    await db_session.commit()
    assert value(await asyncio.wait_for(call, 10)) == {"error": "private_file_tool_unavailable"}
    assert server.requests == []


async def test_calls_made_at_the_same_time_share_one_allowance(
    client, app, db_session, server, monkeypatch
):
    monkeypatch.setattr(extension_tools, "MAX_CALLS", 1)
    post, _ = await private_turn(client, app, db_session, assistant=True)
    server.answers["personal_file_list"] = {"files": []}
    # 另一次调用正要用掉最后一次；这一次等它记完再看，不能按旧次数放行。
    [turn] = await db_session.scalars(select(AssistantTranscript).with_for_update())
    turn.pending_extensions = {**turn.pending_extensions, "reads": 1}
    await db_session.flush()
    call = asyncio.create_task(post("personal_file_list"))
    await blocked_on_a_lock(app.state.session_factory)
    await db_session.commit()
    assert value(await asyncio.wait_for(call, 10)) == {"error": "private_file_tool_unavailable"}
    assert server.requests == []


def upload_waiting(**changes):
    """文件服务要求本人确认这次网页上传时给出的快照。"""
    return {
        "state": "awaiting_confirmation",
        "kind": "upload",
        "request_id": "req1",
        "job_id": "job",
        "expires_at_utc": (utcnow() + timedelta(minutes=5)).isoformat(),
        "file_name": "报价.xlsx",
        "device": "Mac",
        "size": 9,
        "purpose": "预览",
        "origin": "https://merchant.example",
        **changes,
    }


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"origin": "http://merchant.example"}, id="plain_http"),
        pytest.param({"origin": "https://"}, id="no_site"),
        pytest.param({"origin": "https://bank.example@merchant.example"}, id="user_in_address"),
        pytest.param({"origin": "https://merchant.example/pay"}, id="path"),
        pytest.param({"origin": "https://merchant.example?next=1"}, id="query"),
        pytest.param({"origin": "https://merchant.example#pay"}, id="fragment"),
        pytest.param({"file_name": ""}, id="no_file_name"),
        pytest.param({"purpose": ""}, id="no_purpose"),
        pytest.param({"device": ""}, id="no_device"),
    ],
)
async def test_no_upload_card_without_a_clear_site_and_file(
    client, app, db_session, server, changes
):
    post, _ = await private_turn(client, app, db_session)
    server.answers["browser_upload"] = upload_waiting(**changes)
    refused = await post("browser_upload", session_id=1)
    # 说不清传什么、传给谁，就不能让本人点同意。
    assert refused.status_code != 200
    assert await cards(db_session) == []
    assert (await db_session.scalars(select(InteractionState))).all() == []

    server.answers["browser_upload"] = upload_waiting()
    assert value(await post("browser_upload", session_id=1))["state"] == "awaiting_confirmation"
    [sent] = await cards(db_session)
    shown = json.dumps(sent.payload["card"], ensure_ascii=False)
    assert "https://merchant.example" in shown and "报价.xlsx" in shown and "预览" in shown


@pytest.mark.parametrize("kind", ["upload", "consent"])
@pytest.mark.parametrize("status", ["cancelled", "submitted"])
async def test_a_request_already_answered_is_reported_as_closed(
    client, app, db_session, server, kind, status
):
    post, _ = await private_turn(client, app, db_session)
    if kind == "upload":
        tool = "browser_upload"
        server.answers[tool] = upload_waiting()
    else:
        tool = "personal_file_list"
        server.answers[tool] = upload_waiting(kind=kind, state="personal_consent_required")
    assert "确认卡" in value(await post(tool))["hint"]
    # 还没点：再提一次仍指向原来那张卡，不另发。
    assert "确认卡" in value(await post(tool))["hint"]
    [state] = await db_session.scalars(select(InteractionState))
    state.status = status
    await db_session.commit()
    # 本人已经点过：不能再让他去找一张按不动的卡。
    assert value(await post(tool)) == {"error": "confirmation_closed"}
    assert len(await cards(db_session)) == 1
    # 另一次请求是另一件事，照样发新卡。
    server.answers[tool] |= {"request_id": "req2"}
    assert "确认卡" in value(await post(tool))["hint"]
    assert len(await cards(db_session)) == 2


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """员工工作目录；节点命令通道直接落到这里。"""
    directory = tmp_path / "work"
    directory.mkdir(mode=0o755)
    node = Files()

    async def call(relay, cipher, operation, data):
        assert operation == "workspace-personal"
        return node.run(directory, data)

    monkeypatch.setattr(browser_transfer, "call_agent", call)
    return directory


def offline(request):
    raise httpx.ConnectError("offline", request=request)


def expired(request):
    return httpx.Response(410, json={"code": 410, "error_code": "temp_expired"})


@pytest.mark.parametrize(
    ("part", "reported"),
    [
        (offline, "outcome_unknown"),
        (lambda _: httpx.Response(200, content=b"changed"), "outcome_unknown"),
        (expired, "temp_expired"),
    ],
    ids=["connection_lost", "damaged", "refused"],
)
async def test_an_interrupted_fetch_keeps_the_job_to_look_up(
    client, app, db_session, server, workspace, part, reported
):
    post, _ = await private_turn(client, app, db_session)
    server.answers |= {
        "file_transfer": {"state": "ready", "job_id": "job-1"},
        "manifest": lambda _: httpx.Response(
            200,
            json={
                "direction": "download",
                "ready": True,
                "size": len(CONTENT),
                "sha256": DIGEST,
                "part_size": browser_transfer.PART,
            },
        ),
        "0": part,
    }
    out = value(
        await post("file_transfer", direction="to_agent", entry_id="f", workspace_path="report.csv")
    )
    # 任务已经建好：给出编号让 AI 去查，而不是报服务不可用、引它再提交一次。
    assert out["error"] == reported and out["job_id"] == "job-1"
    assert ("不要重复提交" in out.get("hint", "")) is (reported == "outcome_unknown")
    assert list(workspace.iterdir()) == []
    assert "file-transfers/job-1/receipt" not in server.requests


@pytest.mark.parametrize("answered", [{"job_id": "job-2"}, {}])
async def test_a_status_for_another_job_is_not_fetched(
    client, app, db_session, server, workspace, answered
):
    post, _ = await private_turn(client, app, db_session)
    server.answers["file_status"] = {"state": "ready", **answered}
    out = value(await post("file_status", job_id="job-1", workspace_path="report.csv"))
    assert out == {"error": "invalid_job"}
    assert not [path for path in server.requests if path.startswith("file-transfers/")]
    assert list(workspace.iterdir()) == []


@pytest.mark.parametrize("staging", ["offline", "consent_withdrawn"])
async def test_sending_to_a_device_reports_both_copies(
    client, app, db_session, server, workspace, staging
):
    (workspace / "report.csv").write_bytes(CONTENT)
    post, _ = await private_turn(client, app, db_session)
    stored = []
    server.answers |= {
        "file_transfer": {"state": "receiving", "job_id": "device-job"},
        "personal_file_stage": offline
        if staging == "offline"
        else {"state": "personal_consent_required", "kind": "consent"},
        "manifest": lambda _: httpx.Response(
            200,
            json={
                "direction": "upload",
                "size": len(CONTENT),
                "sha256": DIGEST,
                "part_size": browser_transfer.PART,
            },
        ),
        "0": lambda request: stored.append(request.content) or httpx.Response(200, json={}),
        "seal": lambda _: httpx.Response(200, json={"state": "queued"}),
    }
    out = value(
        await post(
            "file_transfer",
            direction="to_device",
            root_id="root",
            operation_id="op",
            workspace_path="report.csv",
        )
    )
    if staging == "consent_withdrawn":
        # 授权中途被收回：一个字节都不送出去，也不再发卡。
        assert out == {"error": "grant_revoked"} and stored == []
        assert await cards(db_session) == []
        return
    # 送到电脑的那份已经排上了，只有暂存那份说不准；分开说，AI 才不会整份重送。
    assert out == {
        "device": {"state": "queued", "job_id": "device-job"},
        "workspace": {"error": "outcome_unknown"},
    }
    assert stored == [CONTENT]
