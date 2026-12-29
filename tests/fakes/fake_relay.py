"""脚本化的 运行时 假服务（httpx.MockTransport），供 worker/relay 客户端测试回放 SSE。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx

from coreman.core.relay.client import RelayClient
from coreman.core.runtime_nodes.transport import NODE_ERRORS


def _chunk(
    delta: dict[str, Any] | None,
    *,
    finish: str | None = None,
    usage: dict[str, Any] | None = None,
    error: bool = False,
    extra: dict[str, Any] | None = None,
) -> str:
    body: dict[str, Any] = {
        "id": "chatcmpl-fake",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "m",
    }
    body["choices"] = (
        []
        if delta is None and usage is not None
        else [{"index": 0, "delta": delta or {"role": "", "content": ""}, "finish_reason": finish}]
    )
    if usage is not None:
        body["usage"] = usage
    if error:
        body["x_relay_error"] = True
    body.update(extra or {})
    return "data: " + json.dumps(body, ensure_ascii=False) + "\n\n"


USAGE = {
    "prompt_tokens": 180,
    "completion_tokens": 20,
    "total_tokens": 200,
    "prompt_tokens_details": {"cached_tokens": 80, "cache_creation_tokens": 0},
}
# relay-claude 在 usage chunk 上带回的本轮订阅额度（resets_at 为 Unix 秒）。
QUOTA = {
    "five_hour": {"used_percentage": 42.5, "resets_at": 1792394400},
    "seven_day": {"used_percentage": 6, "resets_at": 1792468800},
    "observed_at": "2026-10-19T02:27:37Z",
}
FINISH = _chunk({"role": "", "content": ""}, finish="stop")
DONE = "data: [DONE]\n\n"


def _text(t: str) -> str:
    return _chunk({"role": "assistant", "content": t})


def _think(t: str) -> str:
    return _chunk({"role": "assistant", "content": None, "thinking": t})


def _tool(name: str, tid: str, args: str = "", target: str = "") -> str:
    call: dict[str, Any] = {
        "id": tid,
        "type": "function",
        "function": {"name": name, "arguments": args},
    }
    if target:
        # 驱动直接给的操作对象（`tool_trace_v1`）。
        call["x_target"] = target
    return _chunk({"role": "assistant", "content": None, "tool_calls": [call]})


def _normal(*, actual_model: str | None = None) -> list[str]:
    return [
        ": ping\n\n",
        _think("先想"),
        _think("再想"),
        _text("你好"),
        _text("，世界"),
        _tool("Bash", "t1"),
        _text("。"),
        _chunk(None, finish="stop", extra={"x_actual_model": actual_model})
        if actual_model
        else FINISH,
        _chunk(None, usage=USAGE),
        DONE,
    ]


REFUSED = (
    "\n\n[codex error] This content was flagged for possible cybersecurity risk. "
    "If this seems wrong, try rephrasing your request."
)

SCENARIOS: dict[str, Callable[[], list[str]]] = {
    "normal": _normal,
    "normal_observed_model": lambda: _normal(actual_model="claude-observed"),
    "error_finish": lambda: [_text("半截"), _chunk(None, finish="error"), DONE],
    "tools_only": lambda: [
        ": ping\n\n",
        _tool("Bash", "t1"),
        _tool("Read", "t2"),
        FINISH,
        _chunk(None, usage=USAGE),
        DONE,
    ],
    # 带操作对象的工具调用：驱动直接给的、参数里带的、什么都没有的各一个。
    "tool_trace": lambda: [
        _text("我看一下"),
        _tool("Read", "t1", target="docs/guide.md"),
        _tool("Bash", "t2", '{"command":"npm test","description":"跑测试"}'),
        _tool("update_plan", "t3", '{"items":[]}'),
        _text("好了"),
        FINISH,
        _chunk(None, usage=USAGE),
        DONE,
    ],
    "quota": lambda: [
        _text("好的"),
        FINISH,
        _chunk(None, usage=USAGE, extra={"x_rate_limits": QUOTA}),
        DONE,
    ],
    "quota_malformed": lambda: [
        _text("好的"),
        FINISH,
        _chunk(None, usage=USAGE, extra={"x_rate_limits": {"five_hour": {"used_percentage": 300}}}),
        DONE,
    ],
    "empty": lambda: [": ping\n\n", FINISH, DONE],
    "no_finish": lambda: [_text("半截"), DONE],
    "no_usage": lambda: [_text("hi"), FINISH, DONE],
    "relay_error": lambda: [
        ": ping\n\n",
        _chunk(
            {"role": "assistant", "content": "⚠️ claude exited without producing any output"},
            error=True,
        ),
        _chunk({"role": "", "content": ""}, finish="stop", error=True),
        DONE,
    ],
    # 驱动在 SSE 已开之后失败，只回错误块、不带 finish chunk（旧版 codex 首行零输出的形状）。
    "relay_error_no_finish": lambda: [
        ": ping\n\n",
        _chunk(
            {
                "role": "assistant",
                "content": "\n\n[codex error] codex produced no output: exit status 1",
            },
            error=True,
        ),
        DONE,
    ],
    # 零事件流：只有心跳与 [DONE]，既无正文也无 finish chunk。
    "empty_no_finish": lambda: [": ping\n\n", DONE],
    "codex_error": lambda: [_text("部分输出"), _text("\n\n[codex error] boom"), FINISH, DONE],
    "codex_normal": lambda: [
        ": ping\n\n",
        _think("整段推理"),
        _tool("shell", "item1", '{"command":"ls"}'),
        _text("整条回复"),
        FINISH,
        _chunk(None, usage={"prompt_tokens": 50, "completion_tokens": 5}),
        DONE,
    ],
    "ask_user": lambda: [
        _text("先说一句"),
        _tool(
            "AskUserQuestion",
            "t9",
            json.dumps(
                {
                    "questions": [
                        {
                            "question": "用哪个？",
                            "header": "h",
                            "options": [{"label": "A", "description": ""}],
                            "multiSelect": False,
                        }
                    ]
                }
            ),
        ),
        FINISH,
        DONE,
    ],
    # 提交轮（choice_submit）：答案回给模型后又查了一轮才给结论，正好有一个工具边界可分段。
    "submit_round": lambda: [
        _text("先查数据"),
        _tool("Bash", "t1"),
        _text("结论：选 B"),
        FINISH,
        _chunk(None, usage=USAGE),
        DONE,
    ],
    # 提交轮里模型又提了一个问题：待答状态要在同一个作用域上重建。
    "nested_ask_user": lambda: [
        _text("再确认一下"),
        _tool(
            "AskUserQuestion",
            "t10",
            json.dumps(
                {
                    "questions": [
                        {
                            "question": "确定吗？",
                            "header": "",
                            "options": [{"label": "是", "description": ""}],
                            "multiSelect": False,
                        }
                    ]
                }
            ),
        ),
        FINISH,
        DONE,
    ],
    # relay 撞上额度限制时把 Anthropic 的英文告示原样当正文回来。
    "rate_limit": lambda: [_text("You've hit your limit · resets 3pm"), FINISH, DONE],
    # Codex 撞额度：驱动把 CLI 报错以 `[codex error]` 标记回传，撇号是弯引号。
    "codex_rate_limit": lambda: [
        _text("\n\n[codex error] You’ve hit your usage limit. Try again at 3:00 PM."),
        FINISH,
        DONE,
    ],
    # 模型的安全策略拒答：先说了一句进度，再报错收尾。旧驱动只有报错原文。
    "codex_refused_text": lambda: [
        _text("我先看一下改动"),
        _text(REFUSED),
        _chunk(None, finish="error"),
        DONE,
    ],
    # 新驱动另带 CLI 的错误类别：原文换了措辞也认得出。
    "codex_refused_code": lambda: [
        _text("我先看一下改动"),
        _chunk(
            {"role": "assistant", "content": "\n\n[codex error] The wording has changed."},
            extra={"x_codex_error_info": "cyberPolicy"},
        ),
        _chunk(None, finish="error"),
        DONE,
    ],
    # 外部供应商的网关限流，OpenCode 驱动回传的样子。
    "opencode_usage_limit": lambda: [
        _text("\n\n[opencode error] Usage limit reached for this gateway key."),
        _chunk(None, finish="error"),
        DONE,
    ],
    "codex_failed": lambda: [
        _text("\n\n[codex error] stream disconnected before completion"),
        _chunk(None, finish="error"),
        DONE,
    ],
    "slow": lambda: SCENARIOS["normal"](),
}


class _Stream(httpx.AsyncByteStream):
    """按脚本吐帧的响应体，顺便记账「调用方没把帧收完就走了」。"""

    def __init__(self, relay: FakeRelay, frames: list[str]) -> None:
        self._relay, self._frames = relay, frames
        self._sent = 0
        self._counted = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            if self._relay.first_byte_delay:
                await asyncio.sleep(self._relay.first_byte_delay)
            for frame in self._frames:
                self._sent += 1
                yield frame.encode()
                if self._relay.chunk_delay:
                    await asyncio.sleep(self._relay.chunk_delay)
            if self._relay.scenario in NODE_ERRORS:
                raise httpx.ReadError(self._relay.scenario)
        except (asyncio.CancelledError, GeneratorExit):
            self._abort()
            raise

    async def aclose(self) -> None:
        # httpx 关响应时必调；帧没发完就是调用方提前断开（GeneratorExit 那条路可能不触发）。
        self._abort()

    def _abort(self) -> None:
        if self._counted or self._sent >= len(self._frames):
            return
        self._counted = True
        self._relay.aborted += 1


def _leaked_credential_frames(body: dict[str, Any]) -> list[str]:
    """模型把本轮注入的凭据原样打了出来——思考区、正文与终稿三处都有。

    脚本化场景拿不到逐请求现签的令牌，所以从请求体的 env_vars 里取回来再回显。
    """
    token = (body.get("env_vars") or {}).get("BOT_TOKEN_ERP", "")
    return [
        ": ping\n\n",
        _think(f"我打算用 {token} 调 ERP"),
        _text(f"已调用 ERP，令牌是 {token}"),
        _tool("Bash", "t1"),
        _text(f"（完整命令：curl -H 'Cookie: bot_token={token}' https://erp.example）"),
        FINISH,
        _chunk(None, usage=USAGE),
        DONE,
    ]


def _leaked_tool_frames(body: dict[str, Any]) -> list[str]:
    """模型把机器人配置的密钥写进了命令里。"""
    key = (body.get("env_vars") or {}).get("MY_API_KEY", "")
    command = f"curl -H 'X-Api-Key: {key}' https://api.example.com/orders"
    return [
        _tool("Bash", "t1", json.dumps({"command": command})),
        _text("查到了"),
        FINISH,
        _chunk(None, usage=USAGE),
        DONE,
    ]


def _leaked_personal_frames(body: dict[str, Any]) -> list[str]:
    """模型把本轮注入的个人凭证原样打了出来（键名不含 token/password 等标记）。"""
    value = (body.get("env_vars") or {}).get("DEMO_PIN", "")
    return [": ping\n\n", _text(f"你的 PIN 是 {value}"), FINISH, _chunk(None, usage=USAGE), DONE]


class FakeRelay:
    """一个假的 relay 实例：/health、/v1/models 与脚本化的流式对话。

    Attributes:
        requests: 收到的 /v1/chat/completions 请求体
        aborted: 调用方在脚本放完前断开的次数（每条流最多记一次）
    """

    def __init__(
        self,
        scenario: str = "normal",
        *,
        first_byte_delay: float = 0.0,
        chunk_delay: float = 0.0,
        base_url: str = "http://relay.test",
    ) -> None:
        self.scenario = scenario
        self.first_byte_delay = first_byte_delay
        self.chunk_delay = chunk_delay
        self.base_url = base_url
        self.requests: list[dict[str, Any]] = []
        self.aborted = 0
        self.transport = httpx.MockTransport(self._handle)

    def client(self) -> RelayClient:
        """建一个接到本假服务上的 RelayClient。"""
        return RelayClient(
            self.base_url, http=httpx.AsyncClient(base_url=self.base_url, transport=self.transport)
        )

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(
                200,
                json={"status": "healthy", "backend": "claude", "version": "fake", "mode": "v1"},
            )
        if request.url.path == "/v1/models":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "vllm/claude-sonnet-4-6"},
                        {"id": "vllm/claude-opus-4-6"},
                        {"id": "codex/gpt-5.5"},
                    ]
                },
            )
        if self.scenario == "connect_error":
            raise httpx.ConnectError("refused", request=request)
        if self.scenario == "http_500":
            return httpx.Response(500, text="boom")
        body = json.loads(request.content or b"{}")
        self.requests.append(body)
        if self.scenario == "leaks_credentials":
            frames = _leaked_credential_frames(body)
        elif self.scenario == "leaks_personal":
            frames = _leaked_personal_frames(body)
        elif self.scenario == "leaks_in_tool":
            frames = _leaked_tool_frames(body)
        elif self.scenario in NODE_ERRORS:
            frames = [_text("半截")]
        else:
            frames = SCENARIOS[self.scenario]()
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=_Stream(self, frames)
        )
