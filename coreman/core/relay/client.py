"""运行时 HTTP 客户端。

GET /health（5 秒）与 GET /v1/models，以及
POST /v1/chat/completions 的流式对话。

/health 每次调用都会让 relay fork 一个 CLI，不要高频探测。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx

from coreman.core.db.models import RelayServer
from coreman.core.relay.custom_providers import ExternalProviderUnavailable, is_ext_model
from coreman.core.relay.sse import SseEvent, SseParser, aiter_lines
from coreman.core.runtime_nodes.transport import (
    NODE_ERRORS,
    NODE_UNAVAILABLE,
    SANDBOX_EXTENSION,
    SLOTLESS_EXTENSION,
    TOTAL_TIMEOUT_EXTENSION,
    ReverseTransport,
    RuntimeQueueTimeout,
)

_AUTH_MARKERS = ("not logged in", "/login", "401")


# 节点上的模型登录令牌正在更换，这一轮没有开始（节点回 503 的错误码）。
CREDENTIAL_EXPIRING = "credential_expiring"
# 驱动回 409 时的错误码（见 `LiveConflictError`）。
LIVE_CONFLICTS = ("live_owner_mismatch", "not_live", "live_busy")


class RelayError(Exception):
    """访问 relay 接口失败。

    Attributes:
        unavailable: 节点不会接这次调用时的原因（`NODE_OFFLINE` / `NODE_DRAINING` /
            `CREDENTIAL_EXPIRING`），其余为 None。
            只多带这个标记、不另起异常类型：类型名和原因文本照旧，按它们做的重试与健康判断不受影响
    """

    unavailable: str | None = None


class UnsandboxedPoolRequest(RelayError):
    """发往个人助理池运行时的对话请求没有带沙箱标记：池里不承载普通员工，这一定是调用方的错。"""

    def __init__(self) -> None:
        super().__init__("unsandboxed_pool_request")


class IncompleteResultError(RelayError):
    """流正常读完，却既没有确认终态（finish_reason），也没有 relay 回传的错误。"""


class RelayInterruptedError(RelayError):
    """节点上报调用已失败：任务执行到一半中断，消息里带节点的错误码。"""

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class WorkspacePrepareError(RelayError):
    """节点开轮前没能准备好这个会话的工作目录（请求没有到驱动，没有任何副作用）。"""


class RelayBusyError(RelayError):
    """运行时节点满载：对话排队超过上限仍未开始执行（没有任何副作用）。"""


class LiveConflictError(RelayError):
    """驱动拒收这条对话（409）：会话在后台阶段但属于别人（`live_owner_mismatch`）、要求接进
    后台阶段却已不在（`not_live`），或另一条消息正接在这个进程上（`live_busy`）。没有任何副作用，
    调用方可以调整后重发。"""

    def __init__(self, code: str) -> None:
        super().__init__(f"live_conflict: {code}")
        self.code = code


class LiveNotFoundError(RelayError):
    """`/live/*` 返回 404：这个会话不在后台阶段。"""


@dataclass
class RelayHealth:
    """一次 /health 探测的结果。"""

    status: str  # healthy / down / auth_fail / timeout
    detail: str | None
    latency_ms: int
    backend: str | None = None
    version: str | None = None
    mode: str | None = None


@dataclass
class ChatRequest:
    """一次 relay 对话请求的全部输入。"""

    model: str
    system_prompt: str
    # 纯文本，或多模态 content parts（text / image_url / file_url）——后者由
    # `ContentBuilder` 组装，`to_body` 原样放进 messages[1].content。
    user_content: str | list[dict[str, Any]]
    working_dir: str
    session_id: str
    backend: str
    effort: str | None = None
    env_vars: dict[str, str] = field(default_factory=dict)
    max_turns: int = 200
    # 全局上下文压缩阈值（token）：设置后驱动在 Agent 内原生压缩；None / 非正数不下发。
    max_context_tokens: int | None = None
    # 平台写的本轮块（发言者与本轮状态，见 prompting.build_turn_context）。不经消毒，
    # 发送时才接到 `user_content` 前面：开流后 `user_content` 会被换成下载好媒体的版本。
    turn_context: str = ""
    # 开发模式：节点把 Git 工作目录换成本会话的 worktree。
    worktree: bool = False
    # 定时任务：不预先建 worktree，留在工作目录里跑，要改代码时再建。没升级的节点照旧预先建。
    worktree_on_demand: bool = False
    # 换运行时后原生续聊的首轮：驱动续不上原会话、改开新会话时，把这段放进本轮块。
    resume_fallback: str = ""
    # 飞书话题继承群主会话的首轮：本会话还不存在时，驱动从这个会话分叉出来；分叉不了时
    # 用 resume_fallback 开新会话。
    fork_session_id: str = ""
    # 个人助理的一轮：节点在沙箱里跑，`transcript` 是转录的交接（core/assistants/transcripts.py）。
    sandbox: bool = False
    transcript: dict[str, Any] | None = None
    assistant_extensions: dict[str, Any] | None = None
    # 后台阶段（仅 Claude、节点声明了 claude_background_sessions_v1）：提问人的平台用户 id 与
    # 整段工作的到期时间（Unix 秒）。`live_join` 表示平台认定会话正在后台阶段、这条要写进那个
    # 进程：本轮没签发凭据，驱动发现会话已不在后台阶段时必须拒收（409 not_live），不能用这份
    # 空环境起新进程。
    live_owner: str = ""
    live_deadline: int | None = None
    live_join: bool = False
    # 请节点这一轮镜像会话状态（见 core/runtime_nodes/state_mirror.py）；None 表示不要。
    state_mirror: dict[str, Any] | None = None
    # 外部模型供应商本轮配置（slug / protocol / base_url / api_key / model_id / extra_headers）。
    # 由平台在派发前解析，按轮随请求下发，密钥不落盘、不进日志。
    provider_config: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        # 沙箱与转录交接成对出现：只有一个，说明调用方拼错了。
        if self.sandbox != (self.transcript is not None):
            raise ValueError("sandbox and transcript must be set together")

    def user_message(self) -> str | list[dict[str, Any]]:
        """本轮块在前、用户原文在后；含媒体时本轮块作为第一个 text part。"""
        if not self.turn_context:
            return self.user_content
        if isinstance(self.user_content, str):
            return f"{self.turn_context}\n\n{self.user_content}"
        return [{"type": "text", "text": self.turn_context}, *self.user_content]

    def to_body(self) -> dict[str, Any]:
        """拼出 POST /v1/chat/completions 的请求体。

        `max_turns` 仅 claude backend 携带；`effort`、`env_vars`、`resume_fallback`、
        `fork_session_id` 非空才带，`max_context_tokens` 为正整数才带（未配置时完全省略），
        `worktree`（连同 `worktree_on_demand`）、`sandbox`（连同 `transcript`）为真才带；
        `session_id` 原样透传（cron 与体检传空字符串）；`state_mirror` 不为 None 且不是沙箱里的
        一轮才带。
        """
        body: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": self.system_prompt},
                {"role": "user", "content": self.user_message()},
            ],
            "stream": True,
            "stream_options": {"include_usage": True},
            "working_dir": self.working_dir,
            "session_id": self.session_id,
        }
        if self.backend == "claude":
            body["max_turns"] = self.max_turns
        if self.resume_fallback:
            body["resume_fallback"] = self.resume_fallback
        if self.fork_session_id:
            body["fork_session_id"] = self.fork_session_id
        if self.effort:
            body["effort"] = self.effort
        if self.max_context_tokens is not None and self.max_context_tokens > 0:
            body["max_context_tokens"] = self.max_context_tokens
        if self.env_vars:
            body["env_vars"] = dict(self.env_vars)
        if self.worktree:
            body["worktree"] = True
            if self.worktree_on_demand:
                body["worktree_on_demand"] = True
        if self.sandbox:
            body["sandbox"] = True
            body["transcript"] = dict(self.transcript or {})
            if self.assistant_extensions is not None:
                body["assistant_extensions"] = self.assistant_extensions
        if self.backend == "claude" and self.live_owner:
            body["live_owner"] = self.live_owner
            if self.live_deadline is not None:
                body["live_deadline"] = self.live_deadline
            if self.live_join:
                body["live_join"] = True
        if self.state_mirror is not None and not self.sandbox:
            body["state_mirror"] = dict(self.state_mirror)
        if is_ext_model(self.model):
            if not self.provider_config:
                raise ExternalProviderUnavailable("外部模型缺少 provider_config")
            body["provider_config"] = dict(self.provider_config)
        return body


RUNTIME_BASE_URL = "http://runtime"


class RelayClient:
    """单个运行时实例的客户端。"""

    def __init__(
        self,
        base_url: str = RUNTIME_BASE_URL,
        *,
        http: httpx.AsyncClient | None = None,
        timeout: float = 5.0,
        transport: httpx.AsyncBaseTransport | None = None,
        assistant_pool: bool = False,
    ) -> None:
        """初始化客户端。

        Args:
            base_url: 请求基址；反向通道只取路径，主机名无意义
            http: 自定义 httpx.AsyncClient（外部注入的不由本类关闭）
            timeout: 默认客户端各阶段超时秒数
            transport: 自建客户端使用的传输层；运行时实例请用 `RelayClient.for_relay`
            assistant_pool: 目标是助理池实例：不带沙箱标记的对话请求一律拒绝

        Raises:
            ValueError: http 与 transport 都没给——不再按地址猜测传输方式
        """
        if http is None and transport is None:
            raise ValueError("RelayClient 需要 http 或 transport；运行时实例请用 for_relay")
        self._http = http or httpx.AsyncClient(
            base_url=base_url, timeout=httpx.Timeout(timeout), transport=transport, trust_env=False
        )
        self._owns = http is None
        self._assistant_pool = assistant_pool

    @classmethod
    def for_relay(cls, relay: RelayServer, *, timeout: float = 5.0) -> RelayClient:
        """按实例所属运行时节点建反向通道客户端。

        Raises:
            RelayError: 实例未绑定运行时节点（独立中继实例已不再支持）
        """
        if relay.runtime_node_id is None:
            raise RelayError("运行时实例未绑定节点")
        transport = ReverseTransport(relay.runtime_node_id, relay.model_provider)
        return cls(
            RUNTIME_BASE_URL,
            timeout=timeout,
            transport=transport,
            assistant_pool=relay.assistant_pool,
        )

    async def aclose(self) -> None:
        """关闭自建的连接；外部注入的 http 不关。"""
        if self._owns:
            await self._http.aclose()

    async def health(self) -> RelayHealth:
        """探测 /health，永不抛异常。

        Returns:
            RelayHealth：status 为 healthy / down / auth_fail / timeout
        """
        started = time.monotonic()
        try:
            r = await self._http.get("/health")
        except httpx.TimeoutException:
            return RelayHealth("timeout", "健康检查超时", _ms(started))
        except httpx.HTTPError as exc:
            return RelayHealth("down", f"连接失败: {type(exc).__name__}", _ms(started))
        latency = _ms(started)
        text = r.text[:200]
        if r.status_code >= 300:
            return RelayHealth("down", f"HTTP {r.status_code}: {text}", latency)
        try:
            body: Any = r.json()
        except ValueError:
            return RelayHealth("down", f"非 JSON 响应: {text}", latency)
        if not isinstance(body, dict):
            return RelayHealth("down", f"非 JSON 对象: {text}", latency)
        if body.get("status") == "healthy":
            return RelayHealth(
                "healthy",
                None,
                latency,
                backend=_str(body.get("backend")),
                version=_str(body.get("version")),
                mode=_str(body.get("mode")),
            )
        lowered = text.lower()
        status = "auth_fail" if any(m in lowered for m in _AUTH_MARKERS) else "down"
        return RelayHealth(status, text, latency)

    async def models(self) -> list[str]:
        """取 /v1/models 的 data[].id 列表。

        Returns:
            模型 id 列表；data 不是数组时视为空

        Raises:
            RelayError: HTTP 非 2xx、连接失败或响应无法解析时抛出
        """
        try:
            r = await self._http.get("/v1/models")
            if r.status_code >= 300:
                raise RelayError(f"HTTP {r.status_code}")
            data: Any = r.json().get("data", [])
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            raise RelayError(f"获取模型列表失败: {type(exc).__name__}") from exc
        if not isinstance(data, list):
            return []
        return [str(item["id"]) for item in data if isinstance(item, dict) and item.get("id")]

    async def chat_stream(
        self,
        request: ChatRequest,
        *,
        total_timeout: float,
        connect_timeout: float = 10.0,
        read_timeout: float = 120.0,
    ) -> AsyncGenerator[SseEvent, None]:
        """流式对话：逐行解析 SSE 并产出事件，见到 `[DONE]` 或流断即结束。

        调用方 `aclose()` 会退出 `self._http.stream(...)` 上下文，也就是断开连接——relay 把
        断连当作「停止任务」，所以想让任务继续跑就不要提前关生成器。

        Args:
            request: 请求内容
            total_timeout: 整条流的总时限（秒），在「等下一行」的间隙判定
            connect_timeout: 连接（含连接池）超时秒数
            read_timeout: 首字节与字节间空闲超时秒数

        Yields:
            SseEvent：正文/思考/工具/用量/错误/收尾事件，最后补上 flush 出的问卷事件

        Raises:
            RelayError: HTTP 非 200、连接失败、读超时或总时长超限
            IncompleteResultError: 流结束时没有 finish_reason，也没有 relay 回传的错误
        """
        if self._assistant_pool and not request.sandbox:
            # 助理池里没有普通员工：不带沙箱的请求在这里就停，body 都不拼。
            raise UnsandboxedPoolRequest
        parser = SseParser(request.backend)
        timeout = httpx.Timeout(
            connect=connect_timeout, read=read_timeout, write=30.0, pool=connect_timeout
        )
        deadline = time.monotonic() + total_timeout
        try:
            extensions: dict[str, Any] = {TOTAL_TIMEOUT_EXTENSION: total_timeout}
            if request.sandbox:
                extensions[SANDBOX_EXTENSION] = True
            if request.live_join and request.live_owner:
                # 写进已在后台阶段的进程，不另占节点槽位。
                extensions[SLOTLESS_EXTENSION] = True
            # 声明总时限：经反向通道时节点满载可以排队，调用期限也按它算（直连 relay 忽略）。
            async with self._http.stream(
                "POST",
                "/v1/chat/completions",
                json=request.to_body(),
                timeout=timeout,
                extensions=extensions,
            ) as resp:
                if resp.status_code != 200:
                    body = (await resp.aread())[:500].decode(errors="replace")
                    if resp.status_code == 409 and (code := _error_code(body)) in LIVE_CONFLICTS:
                        raise LiveConflictError(code)
                    if resp.status_code == 500 and (reason := _prepare_failure(body)) is not None:
                        raise WorkspacePrepareError(reason)
                    refused = RelayError(f"HTTP {resp.status_code}: {body}")
                    if resp.status_code == 503 and body in NODE_UNAVAILABLE:
                        # 提交时节点就不接单（离线、停用、排空）。
                        refused.unavailable = body
                    elif resp.status_code == 503 and _error_code(body) == CREDENTIAL_EXPIRING:
                        refused.unavailable = CREDENTIAL_EXPIRING
                    raise refused
                lines = aiter_lines(resp)
                while not parser.done:
                    line = await _next_line(lines, deadline)
                    if line is None:
                        break
                    for event in parser.feed_line(line):
                        yield event
        except TimeoutError as exc:
            raise RelayError(f"SSE timeout: 总时长超过 {total_timeout:.0f} 秒") from exc
        except httpx.ReadTimeout as exc:
            raise RelayError(f"SSE timeout: {read_timeout:.0f} 秒无字节") from exc
        except RuntimeQueueTimeout as exc:
            raise RelayBusyError(str(exc)) from exc
        except httpx.HTTPError as exc:
            if str(exc) in NODE_ERRORS:
                raise RelayInterruptedError(f"运行时中断: {exc}", code=str(exc)) from exc
            failed = RelayError(f"连接失败: {type(exc).__name__}")
            if str(exc) in NODE_UNAVAILABLE:
                # 排队期间发现节点不会再接单。
                failed.unavailable = str(exc)
            raise failed from exc
        for event in parser.flush():
            yield event
        # relay 已经以 x_relay_error 交代了失败原因（有的驱动失败时不补 finish chunk）：原因已经
        # 交给调用方按错误分类，再抛「未确认终态」只会让调用方丢掉这段原话。
        if not parser.saw_finish and not parser.saw_error:
            raise IncompleteResultError("incomplete_result: SSE 未返回确认终态")

    async def live_attach(
        self,
        session_id: str,
        *,
        total_timeout: float,
        read_timeout: float = 120.0,
    ) -> AsyncGenerator[SseEvent, None]:
        """接上后台阶段的输出（`POST /live/attach`）：逐行解析，见到 `[DONE]` 或流断即结束。

        和对话流不同，这条流没有 finish_reason，正常结束只看 `[DONE]`；断开连接不影响进程。

        Raises:
            LiveNotFoundError: 会话不在后台阶段（404）
            RelayError: 其余 HTTP 错误、连接失败、读超时或总时长超限
        """
        parser = SseParser("claude")
        timeout = httpx.Timeout(connect=10.0, read=read_timeout, write=30.0, pool=10.0)
        deadline = time.monotonic() + total_timeout
        try:
            async with self._http.stream(
                "POST",
                "/live/attach",
                json={"session_id": session_id},
                timeout=timeout,
                extensions={TOTAL_TIMEOUT_EXTENSION: total_timeout, SLOTLESS_EXTENSION: True},
            ) as resp:
                if resp.status_code == 404:
                    raise LiveNotFoundError("not_live")
                if resp.status_code != 200:
                    body = (await resp.aread())[:500].decode(errors="replace")
                    raise RelayError(f"HTTP {resp.status_code}: {body}")
                lines = aiter_lines(resp)
                while not parser.done:
                    line = await _next_line(lines, deadline)
                    if line is None:
                        break
                    for event in parser.feed_line(line):
                        yield event
        except TimeoutError as exc:
            raise RelayError(f"SSE timeout: 总时长超过 {total_timeout:.0f} 秒") from exc
        except httpx.ReadTimeout as exc:
            raise RelayError(f"SSE timeout: {read_timeout:.0f} 秒无字节") from exc
        except httpx.HTTPError as exc:
            raise RelayError(f"连接失败: {type(exc).__name__}: {exc}") from exc
        if not parser.done:
            raise RelayError("live_attach_eof")

    async def steer(
        self, session_id: str, steer_id: str, content: str | list[dict[str, Any]]
    ) -> bool:
        """`POST /steer`：把一句话送进会话正在跑的那一轮；返回 CLI 收下没有。

        收下不等于模型读到：读到时那一轮的流里会来一个 `SteeredEvent`。没有正在跑的一轮（404）、
        或这一轮此刻不收（409）返回 False。同一个 `steer_id` 重发不会插两次。带图片、文件时
        `content` 是 content parts，节点要声明 `turn_steer_media_v1`。

        Raises:
            RelayError: 其余 HTTP 错误或连接失败
        """
        try:
            r = await self._http.post(
                "/steer",
                json={
                    "session_id": session_id,
                    "steer_id": steer_id,
                    ("text" if isinstance(content, str) else "content"): content,
                },
                timeout=httpx.Timeout(30.0),
                extensions={SLOTLESS_EXTENSION: True},
            )
        except httpx.HTTPError as exc:
            raise RelayError(f"连接失败: {type(exc).__name__}") from exc
        if r.status_code in (404, 409):
            return False
        if r.status_code >= 300:
            raise RelayError(f"HTTP {r.status_code}: {r.text[:200]}")
        return True

    async def live_control(self, action: str, body: dict[str, Any]) -> bool:
        """`POST /live/stop_task` 或 `/live/close`；返回是否生效，会话不在后台阶段返回 False。

        Raises:
            RelayError: 其余 HTTP 错误或连接失败
        """
        if action not in ("stop_task", "close"):
            raise ValueError(action)
        try:
            r = await self._http.post(
                f"/live/{action}",
                json=body,
                timeout=httpx.Timeout(30.0),
                extensions={SLOTLESS_EXTENSION: True},
            )
        except httpx.HTTPError as exc:
            raise RelayError(f"连接失败: {type(exc).__name__}") from exc
        if r.status_code == 404:
            return False
        if r.status_code >= 300:
            raise RelayError(f"HTTP {r.status_code}: {r.text[:200]}")
        return True


def _error_code(body: str) -> str | None:
    """驱动错误体 `{"error":{"code":...}}` 里的错误码。"""
    import json

    try:
        parsed = json.loads(body)
    except ValueError:
        return None
    error = parsed.get("error") if isinstance(parsed, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) else None


async def _next_line(lines: AsyncIterator[str], deadline: float) -> str | None:
    """取下一行；流结束返回 None，超出总时限抛 TimeoutError。

    总时限只圈住「等下一行」这段 await，不跨 yield——跨 yield 的话超时会把取消抛进调用方
    两次取值之间正在做的事情里（写库、发消息），而不是变成这里的 RelayError。
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    async with asyncio.timeout(remaining):
        try:
            return await anext(lines)
        except StopAsyncIteration:
            return None


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def _str(value: Any) -> str | None:
    return str(value) if value is not None else None


def _prepare_failure(body: str) -> str | None:
    """节点回的 `workspace_prepare_failed` 错误体里的原因；不是这种错误时返回 None。"""
    import json

    try:
        parsed = json.loads(body)
    except ValueError:
        return None
    error = parsed.get("error") if isinstance(parsed, dict) else None
    if not isinstance(error, dict) or error.get("code") != "workspace_prepare_failed":
        return None
    return str(error.get("message") or "")
