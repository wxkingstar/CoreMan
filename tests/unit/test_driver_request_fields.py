"""平台与守护进程发给 Go 驱动的请求体，和驱动那边用的样例一致。

样例是 runtime_daemon/drivers/cmd/relay-claude/testdata/platform_requests.json，Go 的
platform_requests_test.go 拿它核对驱动认得每个字段。两边字段名对不上时线上不报错，只当没传，
所以这边拼出来的内容一变，样例要跟着改，Go 那边才会一起核对。
"""

import base64
import dataclasses
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from coreman.core.relay.client import ChatRequest
from runtime_daemon.agent import Agent
from runtime_daemon.assistant_turns import plan_turn
from runtime_daemon.daemon import RuntimeAgent
from tests.unit.runtime_daemon_support import make_daemon

SAMPLES = json.loads(
    (
        Path(__file__).parents[2]
        / "runtime_daemon/drivers/cmd/relay-claude/testdata/platform_requests.json"
    ).read_text()
)

BASE: dict[str, Any] = {
    "model": "claude-opus-5-6",
    "system_prompt": "Follow the team rules.",
    "backend": "claude",
}
TURN: dict[str, Any] = {
    **BASE,
    "user_content": [
        {"type": "text", "text": "Summarise the report."},
        {
            "type": "file_url",
            "file_url": {"url": "data:text/plain;base64,aGk=", "filename": "report.txt"},
        },
    ],
    "working_dir": "demo-bot",
    "session_id": "topic-session",
    "effort": "high",
    "env_vars": {"COREMAN_BOT_KEY": "demo-bot"},
    "max_turns": 37,
    "max_context_tokens": 400_000,
    "turn_context": "[SYS_TURN:t]\nAsked by a colleague.\n[/SYS_TURN:t]",
    "worktree": True,
    "resume_fallback": "- Carried over from the group chat.",
    "fork_session_id": "group-session",
    "live_owner": "user-1",
    "live_deadline": 4102444800,
    "state_mirror": {"ttl_hours": 72},
}
JOINED: dict[str, Any] = {
    **BASE,
    "user_content": "How is it going?",
    "working_dir": "demo-bot",
    "session_id": "topic-session",
    "live_owner": "user-1",
    "live_deadline": 4102444800,
    "live_join": True,
}
ASSISTANT: dict[str, Any] = {
    **BASE,
    "user_content": "What is due today?",
    "session_id": "assistant-session",
    "max_turns": 37,
    "sandbox": True,
    "transcript": {"transfer": "0" * 32, "restore": False},
    "assistant_extensions": {"version": 1, "skills": []},
}


@pytest.fixture
def daemon(tmp_path, monkeypatch):
    node = make_daemon(tmp_path)
    node.socket_dir = tmp_path
    node.agents["claude"] = Agent(
        root=Path(node.config["workspace_root"]),
        home=tmp_path,
        api_url="http://localhost",
        token="x" * 32,
        relay_id="relay-claude",
    )

    async def send_frames(identity, frames) -> None: ...

    monkeypatch.setattr(node, "send_frames", send_frames)
    return node


async def _through_the_daemon(daemon, monkeypatch, request: ChatRequest) -> dict[str, Any]:
    """平台拼的请求体经守护进程转手后，驱动收到的样子。"""
    received: list[dict[str, Any]] = []

    def driver(call: httpx.Request) -> httpx.Response:
        received.append(json.loads(call.content))
        return httpx.Response(200, content=b"data: [DONE]\n\n")

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **_: httpx.MockTransport(driver))
    await daemon.execute(
        {
            "id": "call-1",
            "provider": "claude",
            "method": "POST",
            "path": "/v1/chat/completions",
            "body": base64.b64encode(json.dumps(request.to_body()).encode()).decode(),
        }
    )
    assert len(received) == 1
    body = received[0]
    # 本机目录换成样例里的写法。
    projects = str(daemon.agents["claude"].root)
    assert body["working_dir"].startswith(projects)
    body["working_dir"] = body["working_dir"].replace(projects, "/node/projects")
    return body


async def test_chat_turn_matches_the_driver_sample(daemon, monkeypatch) -> None:
    body = await _through_the_daemon(daemon, monkeypatch, ChatRequest(**TURN))
    # 守护进程补的两样：记忆目录写进 settings，临时区与缓存目录写进环境变量。
    settings = json.loads(body["settings"])
    assert list(settings) == ["autoMemoryDirectory"]
    body["settings"] = json.dumps({"autoMemoryDirectory": "/node/memory"})
    assert body["env_vars"].items() >= TURN["env_vars"].items()
    body["env_vars"] = TURN["env_vars"]
    assert body == SAMPLES["turn"]


async def test_joined_message_matches_the_driver_sample(daemon, monkeypatch) -> None:
    body = await _through_the_daemon(daemon, monkeypatch, ChatRequest(**JOINED))
    # 接进已有进程的一条不带凭据；守护进程补的临时区变量，驱动在这条路上不看。
    body.pop("env_vars")
    assert body == SAMPLES["joined"]


def test_assistant_turn_matches_the_driver_sample(tmp_path) -> None:
    root = tmp_path / "projects"
    (root / "assistant-1").mkdir(parents=True)
    request = ChatRequest(**ASSISTANT, working_dir=str(root / "assistant-1"))
    assert plan_turn("claude", request.to_body(), workspace_root=root).body == SAMPLES["assistant"]


def test_health_probe_matches_the_driver_sample(daemon, monkeypatch) -> None:
    probes: list[dict[str, Any]] = []

    class Driver:
        def __init__(self, **_: Any) -> None: ...

        def __enter__(self) -> "Driver":
            return self

        def __exit__(self, *_: Any) -> None: ...

        def get(self, path: str) -> SimpleNamespace:
            return SimpleNamespace(status_code=200)

        def post(self, path: str, json: dict[str, Any]) -> SimpleNamespace:
            probes.append(json)
            return SimpleNamespace(
                status_code=200, json=lambda: {"choices": [{"message": {"content": "OK"}}]}
            )

    monkeypatch.setattr(httpx, "Client", Driver)
    agent = RuntimeAgent(daemon, "claude", "relay-claude")
    agent.model = "claude-opus-5-6"
    monkeypatch.setattr(agent, "report", lambda *_a: None)
    agent.health_check()
    (probe,) = probes
    root = str(agent.root)
    assert probe["working_dir"].startswith(root)
    probe["working_dir"] = probe["working_dir"].replace(root, "/node/projects")
    assert probe == SAMPLES["health_probe"]


def test_every_request_field_is_in_a_sample() -> None:
    """给 ChatRequest 加了字段，要在上面的样例请求里填上，驱动那边才会核对到。"""
    # provider_config 只发给 OpenCode 驱动，守护进程不让它进 Claude 驱动；worktree_on_demand 是给
    # 守护进程看的，不往驱动传（见 test_runtime_worktree_rounds）。
    covered = {*TURN, *JOINED, *ASSISTANT, "provider_config", "worktree_on_demand"}
    assert [f.name for f in dataclasses.fields(ChatRequest) if f.name not in covered] == []
