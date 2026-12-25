import json
import uuid

import httpx
import pytest

from coreman.core.db.models import RelayServer
from coreman.core.relay import agent_client


def _relay(**values: object) -> RelayServer:
    return RelayServer(
        runtime_node_id=uuid.uuid4(), model_provider="claude", is_active=True, **values
    )


def _fake_http(monkeypatch: pytest.MonkeyPatch, handler) -> None:  # type: ignore[no-untyped-def]
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        agent_client,
        "make_http",
        lambda r: httpx.AsyncClient(base_url="http://runtime", transport=transport),
    )


async def test_agent_requests_reach_node_without_token_and_cannot_override_operation(monkeypatch):
    seen = []

    def handler(req):
        seen.append(req)
        assert "authorization" not in req.headers
        assert b'"type":"status"' in req.content
        return httpx.Response(200, json={"success": True, "count": 0})

    _fake_http(monkeypatch, handler)
    relay = _relay()
    result = await agent_client.call_agent(relay, None, "status", {"type": "pull"})
    assert result["count"] == 0
    relay.is_active = False
    with pytest.raises(agent_client.AgentError):
        await agent_client.call_agent(relay, None, "status")
    for retired in ("mail-probe", "check-active-tasks"):
        with pytest.raises(agent_client.AgentError):
            await agent_client.call_agent(_relay(), None, retired)
    assert len(seen) == 1


async def test_managed_skill_uses_sandbox_queue(monkeypatch):
    def handler(req):
        assert req.url.path == "/assistant-skill-run"
        assert req.extensions[agent_client.SANDBOX_EXTENSION] is True
        return httpx.Response(200, json={"success": True})

    _fake_http(monkeypatch, handler)
    await agent_client.call_agent(_relay(), None, "assistant-skill-run")


async def test_standalone_relay_is_rejected_before_any_request(monkeypatch):
    _fake_http(monkeypatch, lambda req: pytest.fail("must not send"))
    relay = RelayServer(model_provider="claude", is_active=True)
    with pytest.raises(agent_client.AgentError):
        await agent_client.call_agent(relay, None, "ping")
    monkeypatch.undo()
    with pytest.raises(agent_client.AgentError):
        agent_client.make_http(relay)


async def test_agent_error_body_is_never_forwarded(monkeypatch):
    _fake_http(monkeypatch, lambda r: httpx.Response(500, text="synthetic-private-output"))
    with pytest.raises(agent_client.AgentError) as exc:
        await agent_client.call_agent(_relay(), None, "status")
    assert "synthetic-private-output" not in str(exc.value)


async def test_instruction_conflict_code_is_forwarded_without_runtime_text(monkeypatch):
    _fake_http(
        monkeypatch,
        lambda r: httpx.Response(
            200,
            json={
                "success": False,
                "code": "instructions_conflict",
                "message": "private filesystem text",
            },
        ),
    )
    with pytest.raises(agent_client.AgentError) as caught:
        await agent_client.call_agent(_relay(), None, "workspace-init")
    assert caught.value.code == "instructions_conflict"
    assert "private filesystem" not in str(caught.value)
    assert caught.value.detail is None


async def test_operation_failure_reason_is_forwarded_as_sanitized_detail(monkeypatch):
    message = "Git 来源不在白名单内\x1b[31m\n" + "长" * 300
    _fake_http(
        monkeypatch,
        lambda r: httpx.Response(
            200, json={"success": False, "code": "operation_failed", "message": message}
        ),
    )
    with pytest.raises(agent_client.AgentError) as caught:
        await agent_client.call_agent(_relay(), None, "install-skill")
    assert caught.value.code == "operation_failed"
    detail = caught.value.detail
    assert detail is not None and detail.startswith("Git 来源不在白名单内[31m长")
    assert len(detail) == 200 and all(c.isprintable() for c in detail)
    # The platform text stays generic; callers opt in to showing the node's reason.
    assert "白名单" not in str(caught.value)


@pytest.mark.parametrize(
    "body",
    [
        {"success": False, "message": "private output"},
        {"success": False, "code": "conflict", "message": "private output"},
        {"success": False, "code": "unknown", "message": "private output"},
        {"success": False, "code": "operation_failed", "message": ["not", "text"]},
        {"success": False, "code": "operation_failed", "message": " \n "},
        {"success": False, "code": "operation_failed"},
        ["not", "an", "object"],
    ],
)
async def test_only_operation_failed_messages_become_detail(monkeypatch, body):
    _fake_http(monkeypatch, lambda r: httpx.Response(200, json=body))
    with pytest.raises(agent_client.AgentError) as caught:
        await agent_client.call_agent(_relay(), None, "install-skill")
    assert caught.value.detail is None
    assert caught.value.code in {None, "conflict", "operation_failed"}


async def test_older_node_execution_failure_keeps_its_frame_code(monkeypatch):
    # The reverse transport raises a node's error frame as a ConnectError named after it.
    def failed(request):
        raise httpx.ConnectError("execution_failed", request=request)

    _fake_http(monkeypatch, failed)
    with pytest.raises(agent_client.AgentError) as caught:
        await agent_client.call_agent(_relay(), None, "install-skill")
    assert caught.value.code == "execution_failed" and caught.value.detail is None

    def offline(request):
        raise httpx.ConnectError("运行时离线或未启用", request=request)

    _fake_http(monkeypatch, offline)
    with pytest.raises(agent_client.AgentError) as caught:
        await agent_client.call_agent(_relay(), None, "install-skill")
    assert caught.value.code == agent_client.OFFLINE


def _flaky(monkeypatch, failures):
    """前几次按 failures 失败，之后成功；返回收到的操作。"""
    seen, left = [], list(failures)

    def handler(request):
        seen.append(json.loads(request.content)["type"])
        failure = left.pop(0) if left else None
        if failure == "offline":
            return httpx.Response(503, text="运行时离线或未启用")
        if failure:
            raise httpx.ReadError(failure, request=request)
        return httpx.Response(200, json={"success": True})

    _fake_http(monkeypatch, handler)
    monkeypatch.setattr(agent_client, "NODE_RETRY_SECONDS", 0.001)
    return seen


async def test_a_node_that_answered_before_is_waited_for_while_it_restarts(monkeypatch):
    seen = _flaky(monkeypatch, [None, "offline", "offline", None, "control_lost"])
    relay = _relay()
    with agent_client.waiting_for_nodes():
        await agent_client.call_agent(relay, None, "ping")
        # 没接到命令的，什么操作都能重发。
        await agent_client.call_agent(relay, None, "workspace-finish")
        # 接了没做完的，只重发重做一遍也没关系的。
        await agent_client.call_agent(relay, None, "workspace-export")
    assert seen == ["ping"] + ["workspace-finish"] * 3 + ["workspace-export"] * 2


async def test_an_interrupted_write_is_left_to_the_caller(monkeypatch):
    seen = _flaky(monkeypatch, [None, "control_lost"])
    relay = _relay()
    with agent_client.waiting_for_nodes():
        await agent_client.call_agent(relay, None, "ping")
        with pytest.raises(agent_client.AgentError) as caught:
            await agent_client.call_agent(relay, None, "workspace-finish")
    assert caught.value.code == "control_lost" and len(seen) == 2


@pytest.mark.parametrize("case", ["never-answered", "patience-used-up", "outside"])
async def test_an_offline_node_is_not_waited_for(monkeypatch, case):
    first = [] if case == "never-answered" else [None]
    seen = _flaky(monkeypatch, [*first, *["offline"] * 50])
    relay = _relay()

    async def go():
        if first:
            await agent_client.call_agent(relay, None, "ping")
        seen.clear()
        with pytest.raises(agent_client.AgentError) as caught:
            await agent_client.call_agent(relay, None, "ping")
        assert caught.value.code == agent_client.OFFLINE

    if case == "outside":
        await go()
    else:
        with agent_client.waiting_for_nodes(0.0025):
            await go()
    assert len(seen) == (4 if case == "patience-used-up" else 1)


def test_delta_sync_operations_are_registered():
    """没登记的操作 call_agent 根本不发：新增的节点命令必须在名单里。"""
    assert {"workspace-delta", "workspace-skills"} <= agent_client.OPERATIONS
    # 比对要给目标目录里没缓存过的文件算哈希，落位要核对收到的每个文件。
    assert "workspace-delta" in agent_client.SLOW_OPERATIONS
    assert "workspace-skills" not in agent_client.SLOW_OPERATIONS


@pytest.mark.parametrize(
    "operation,payload,seconds",
    [
        ("workspace-delta", {"action": "plan"}, 950),
        # 换机导出、导入、落位对大目录都可能跑几分钟，无论是否增量都按慢操作等。
        ("workspace-export", {"delta": True}, 950),
        ("workspace-export", {}, 950),
        ("workspace-export", {"delta": "yes"}, 950),
        ("workspace-import", {}, 950),
        ("workspace-finish", {}, 950),
        ("workspace-skills", {}, 130),
        # 丢掉暂存目录很快，不按慢操作等。
        ("workspace-delta", {"action": "abort"}, 130),
        # 带 deadline 的一步：节点到点就停，这边等 deadline 加一点余量，不超过本来的上限。
        ("workspace-delta", {"action": "plan", "deadline": 100}, 115),
        ("workspace-export", {"delta": True, "deadline": 5000}, 950),
        ("workspace-pack", {"action": "read", "deadline": 1}, 16),
        ("workspace-delta", {"action": "plan", "deadline": True}, 950),
    ],
)
async def test_delta_sync_operations_get_the_time_they_need(
    monkeypatch, operation, payload, seconds
):
    seen = []

    def handler(req):
        seen.append(req.extensions["timeout"])
        return httpx.Response(200, json={"success": True})

    _fake_http(monkeypatch, handler)
    await agent_client.call_agent(_relay(), None, operation, payload)
    assert seen[0]["read"] == seconds


async def test_delta_plan_may_answer_with_a_long_list_of_paths(monkeypatch):
    """比对结果是要传的路径（最多 20 万条）：响应上限与换机清单一样，别的操作仍是 4MB。"""
    body = {"success": True, "need": ["x" * 100] * 50000}
    _fake_http(monkeypatch, lambda r: httpx.Response(200, json=body))
    result = await agent_client.call_agent(_relay(), None, "workspace-delta", {"action": "plan"})
    assert len(result["need"]) == 50000
    with pytest.raises(agent_client.AgentError, match="Agent 响应超过上限"):
        await agent_client.call_agent(_relay(), None, "workspace-info")


async def test_timeout_error_sets_timeout_code_without_leaking_details(monkeypatch):
    def timed_out(request):
        raise httpx.ReadTimeout("internal-host:1234", request=request)

    _fake_http(monkeypatch, timed_out)
    with pytest.raises(agent_client.AgentError) as caught:
        await agent_client.call_agent(_relay(), None, "workspace-export")
    assert caught.value.code == "timeout"
    assert caught.value.detail is None
    assert "internal-host" not in str(caught.value)


async def test_only_readonly_and_probe_operations_use_slotless_extension(monkeypatch):
    seen: list[tuple[str, bool]] = []

    def handler(req):
        import json

        op = json.loads(req.content)["type"]
        seen.append((op, bool(req.extensions.get(agent_client.SLOTLESS_EXTENSION))))
        return httpx.Response(200, json={"success": True})

    _fake_http(monkeypatch, handler)
    for op in (
        "ping",
        "status",
        "workspace-personal",
        "workspace-info",
        "workspace-probe",
        "workspace-skills",
        "workspace-env",
        "workspace-export",
        "workspace-write",
        "collect-memory",
        "read-memory",
        "session-mirror-status",
        "workspace-git-status",
        "workspace-git-diff",
    ):
        await agent_client.call_agent(_relay(), None, op)
    assert seen == [
        ("ping", True),
        ("status", True),
        ("workspace-personal", True),
        ("workspace-info", True),
        ("workspace-probe", True),
        ("workspace-skills", True),
        ("workspace-env", True),
        ("workspace-export", False),
        ("workspace-write", False),
        ("collect-memory", False),
        ("read-memory", False),
        ("session-mirror-status", False),
        ("workspace-git-status", False),
        ("workspace-git-diff", False),
    ]
