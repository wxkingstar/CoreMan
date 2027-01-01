import json

import httpx
import pytest

from coreman.core.relay.client import ChatRequest, RelayClient, RelayError
from coreman.core.runtime_nodes.transport import SLOTLESS_EXTENSION


def _client(handler):  # type: ignore[no-untyped-def]
    return RelayClient(
        "http://relay.test:50009",
        http=httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://relay.test:50009"
        ),
    )


async def test_health_healthy_and_models() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(
                200,
                json={"status": "healthy", "backend": "claude", "version": "2.2.0", "mode": "v1"},
            )
        assert req.url.path == "/v1/models"
        return httpx.Response(
            200,
            json={
                "object": "list",
                "data": [{"id": "vllm/claude-sonnet-4-6"}, {"id": "codex/gpt-5.5"}],
            },
        )

    c = _client(handler)
    h = await c.health()
    assert (h.status, h.backend, h.version, h.mode) == ("healthy", "claude", "2.2.0", "v1")
    assert h.latency_ms >= 0
    assert await c.models() == ["vllm/claude-sonnet-4-6", "codex/gpt-5.5"]


async def test_health_down_timeout_auth_fail() -> None:
    def down(req: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="Claude CLI not available: boom")

    h = await _client(down).health()
    assert h.status == "down" and h.detail is not None and "503" in h.detail and "boom" in h.detail

    def timeout(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=req)

    assert (await _client(timeout).health()).status == "timeout"

    def auth(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "error", "detail": "not logged in, run /login"})

    assert (await _client(auth).health()).status == "auth_fail"

    def html(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>gateway</html>")

    assert (await _client(html).health()).status == "down"


async def test_models_error_raises() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="x")

    try:
        await _client(handler).models()
        raise AssertionError("应抛 RelayError")
    except RelayError:
        pass


def test_to_body_accepts_content_parts() -> None:
    parts = [
        {"type": "text", "text": "看图"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
    ]
    req = ChatRequest(
        model="vllm/claude-sonnet-4-6",
        system_prompt="s",
        user_content=parts,
        working_dir="/d",
        session_id="x",
        backend="claude",
    )
    assert req.to_body()["messages"][1] == {"role": "user", "content": parts}


def test_turn_context_goes_before_the_user_message() -> None:
    """本轮块不经消毒、发送时才接上：开流后换成带媒体的 content，块也还在最前面。"""
    req = ChatRequest(
        model="m",
        system_prompt="s",
        user_content="你好",
        working_dir="/d",
        session_id="x",
        backend="claude",
        turn_context="[SYS_TURN:t]\n[/SYS_TURN:t]",
    )
    assert req.to_body()["messages"][1]["content"] == "[SYS_TURN:t]\n[/SYS_TURN:t]\n\n你好"
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}
    req.user_content = [image]
    assert req.to_body()["messages"][1]["content"] == [
        {"type": "text", "text": "[SYS_TURN:t]\n[/SYS_TURN:t]"},
        image,
    ]


def test_to_body_sends_worktree_only_in_dev_mode() -> None:
    def body(worktree: bool) -> dict:
        return ChatRequest(
            model="m",
            system_prompt="s",
            user_content="hi",
            working_dir="/d",
            session_id="x",
            backend="claude",
            worktree=worktree,
        ).to_body()

    assert "worktree" not in body(False)
    assert body(True)["worktree"] is True and "worktree_on_demand" not in body(True)


def test_to_body_sends_max_context_tokens_only_when_positive() -> None:
    def body(limit: int | None) -> dict:
        return ChatRequest(
            model="m",
            system_prompt="s",
            user_content="hi",
            working_dir="/d",
            session_id="x",
            backend="claude",
            max_context_tokens=limit,
        ).to_body()

    assert "max_context_tokens" not in body(None)
    assert "max_context_tokens" not in body(0)
    assert "max_context_tokens" not in body(-1)
    assert body(128_000)["max_context_tokens"] == 128_000


async def test_steer_tells_accepted_from_refused() -> None:
    statuses = [200, 404, 409, 500]
    seen: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/steer"
        assert req.extensions[SLOTLESS_EXTENSION] is True
        seen.append(json.loads(req.content))
        return httpx.Response(statuses[len(seen) - 1], json={})

    client = _client(handler)
    assert await client.steer("s-1", "42", "只看本月的") is True
    assert seen == [{"session_id": "s-1", "steer_id": "42", "text": "只看本月的"}]
    parts = [{"type": "text", "text": "x"}]
    assert await client.steer("s-1", "42", parts) is False
    assert seen[-1] == {"session_id": "s-1", "steer_id": "42", "content": parts}
    assert await client.steer("s-1", "42", "x") is False
    with pytest.raises(RelayError):
        await client.steer("s-1", "42", "x")


async def _in_pieces(raw: bytes, size: int):  # type: ignore[no-untyped-def]
    for at in range(0, len(raw), size):
        yield raw[at : at + size]


@pytest.mark.parametrize("attach", [False, True])
@pytest.mark.parametrize("size", [1, 7, 100_000])
async def test_text_with_line_separators_reaches_the_reader_whole(attach: bool, size: int) -> None:
    said = "上\u0085中\u2028下\u2029完"
    chunk = {"choices": [{"delta": {"content": said}, "finish_reason": None}]}
    end = 'data: {"choices": [{"delta": {}, "finish_reason": "stop"}]}'
    # 三种行尾都认，包括恰好被切在两段之间的 \r\n。
    first = f"data: {json.dumps(chunk, ensure_ascii=False)}"
    raw = f": hi\r\n{first}\r\n\r\n{end}\n\ndata: [DONE]\r\r".encode()
    headers = {"content-type": "text/event-stream"}
    client = _client(lambda _: httpx.Response(200, headers=headers, content=_in_pieces(raw, size)))
    if attach:
        stream = client.live_attach("s1", total_timeout=5)
    else:
        request = ChatRequest(
            model="m",
            system_prompt="s",
            user_content="你好",
            working_dir="/d",
            session_id="s1",
            backend="claude",
        )
        stream = client.chat_stream(request, total_timeout=5)
    events = [event async for event in stream]
    assert "".join(getattr(event, "text", "") for event in events) == said
