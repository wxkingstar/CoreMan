"""运行时节点上 Agent 操作的请求：经反向通道送达节点，响应有大小上限，不记录请求内容。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

import httpx

from coreman.core.crypto import Cipher
from coreman.core.db.models import RelayServer
from coreman.core.logging import get_logger
from coreman.core.runtime_nodes.transport import (
    NODE_ERRORS,
    NODE_OFFLINE,
    SANDBOX_EXTENSION,
    SLOTLESS_EXTENSION,
    ReverseTransport,
)

log = get_logger(__name__)

OPERATIONS = {
    "workspace-info",
    "workspace-init",
    "workspace-list",
    "workspace-read",
    "workspace-personal",
    "workspace-write",
    "workspace-export",
    "workspace-import",
    "workspace-pack",
    "workspace-unpack",
    "workspace-finish",
    "workspace-clone",
    "workspace-git-status",
    "workspace-git-diff",
    "workspace-probe",
    # 增量同步（节点 ping 报 workspace_delta 才发）：目标比对并就地落位；换机后查技能文件在不在。
    "workspace-delta",
    "workspace-skills",
    # 工作目录里的依赖目录（节点 ping 报 workspace_env 才发）：源节点找出来，目标节点核对。只读。
    "workspace-env",
    # 个人助理停用或换走之后删它的工作目录（只有助理专用实例接）。
    "workspace-remove",
    # 员工换走之后留下的旧副本到期瘦身、删除（节点 ping 报 workspace_retire 才发）。
    "workspace-retire",
    "ping",
    "status",
    "probe-rate-limits",
    "health-check",
    "pull",
    "pr",
    "init",
    "install-skill",
    "assistant-skill-run",
    "mcp-login-start",
    "mcp-login-complete",
    "mcp-logout",
    "mcp-pool-login-start",
    "mcp-pool-login-complete",
    "collect-memory",
    "read-memory",
    "deploy-memory",
    "session-export",
    "session-read",
    "session-import",
    "session-purge",
    # 各会话在工作目录里的镜像是否可用（节点声明 session_mirror 才发）。
    "session-mirror-status",
    "seat-create",
    "seat-login-start",
    "seat-login-complete",
    "seat-login-refresh",
    "seat-login-verify",
    "seat-activate",
    "seat-remove",
    # 按席位读一次额度（节点声明 seat_quota_probe_v1 才发）。
    "seat-quota-probe",
}

# 可能跑上好几分钟的操作：Git 拉取克隆、装技能、换机导出/导入/打包/解包/落位（最多 32G）。
SLOW_OPERATIONS = {
    "pull",
    "pr",
    "init",
    "install-skill",
    "workspace-clone",
    "workspace-export",
    "workspace-import",
    "workspace-pack",
    "workspace-unpack",
    "workspace-finish",
    # 增量同步：比对要给目标目录里没缓存过的文件算哈希，落位要逐个核对收到的文件。
    "workspace-delta",
    # 旧副本瘦身：先列出要留的内容（被跟踪的文件、凭据文件），大目录要一两分钟。
    "workspace-retire",
}

# 不拿节点全局 operations_lock 的只读/探测操作不占并发槽位（排空中也照常可查）；
# 任何会抢节点锁或产生副作用的操作绝不进此集合，避免在重操作持锁期间占满节点工作线程池。
SLOTLESS_OPERATIONS = frozenset(
    {
        "ping",
        "status",
        "workspace-personal",
        "workspace-info",
        "workspace-probe",
        "workspace-list",
        "workspace-read",
        "workspace-skills",
        "workspace-env",
    }
)

# 响应可能很大的操作：换机清单最多 20 万条（局域网直连），增量同步的比对结果是其中要传的路径；
# 其他操作的响应都很小。控制通道单次响应上限 128MB。
LARGE_RESPONSES = {"workspace-export", "workspace-delta"}
# 慢操作这边最多等这么久（秒），其他操作 130 秒。
SLOW_TIMEOUT = 950
# 带 deadline（秒）的请求：节点到点就停下报错，这边最多多等这么久收它的回答。
DEADLINE_MARGIN = 15
# 平台给节点的 deadline 最多这么多：节点一定在这边放弃等待之前停下、放开操作锁（再留几秒余量），
# 不然这边不等了、节点还占着锁，接下来的命令排在它后面超时。
DEADLINE_SLACK = 5
MAX_DEADLINE = SLOW_TIMEOUT - DEADLINE_MARGIN - DEADLINE_SLACK


# 节点离线（没有接这条命令）时 AgentError 的 code。
OFFLINE = "node_offline"
# 节点接了命令、没做完就断了（重启、控制连接中断）：做到哪一步不知道。
INTERRUPTED = frozenset({"connection_lost", "control_lost"})
# 换机途中节点短暂离线（升级重启通常几十秒）时，整个换机合起来最多等这么久。
NODE_PATIENCE_SECONDS = 180.0
NODE_RETRY_SECONDS = 3.0
# 断在半路也能原样重发的操作：只读的，和重发一次等于从头再做的。
RESENDABLE = frozenset(
    {
        "ping",
        "workspace-info",
        "workspace-export",
        "workspace-pack",
        "workspace-skills",
        "workspace-env",
        "read-memory",
        "session-export",
        "session-read",
        "session-mirror-status",
    }
)
# 同上，只限这些动作。
RESENDABLE_ACTIONS = {
    "workspace-delta": frozenset({"plan", "abort"}),
    "workspace-unpack": frozenset({"fetch", "fetch-status"}),
}


@dataclass
class NodePatience:
    left: float
    # 这次换机里应答过的节点：只等它们回来；一开始就不在线的照旧马上报错。
    seen: set[uuid.UUID] = field(default_factory=set)


_patience: ContextVar[NodePatience | None] = ContextVar("coreman_node_patience", default=None)


@contextlib.contextmanager
def waiting_for_nodes(seconds: float = NODE_PATIENCE_SECONDS) -> Iterator[None]:
    """这段时间里（含其中新建的协程）`call_agent` 遇到应答过的节点短暂离线时等它回来再发。"""
    token = _patience.set(NodePatience(seconds))
    try:
        yield
    finally:
        _patience.reset(token)


def resendable(operation: str, request: dict[str, Any]) -> bool:
    return operation in RESENDABLE or request.get("action") in RESENDABLE_ACTIONS.get(
        operation, frozenset()
    )


class AgentError(Exception):
    """`str()` 是平台固定文案；`detail` 只来自节点 `operation_failed` 结果里的固定提示。"""

    def __init__(self, message: str, *, code: str | None = None, detail: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.detail = detail


def operation_detail(value: object) -> str | None:
    """节点回传的失败原因：去掉控制字符并限长，节点本身也可能被篡改。"""
    if not isinstance(value, str):
        return None
    text = "".join(c for c in value if c.isprintable()).strip()[:200]
    return text or None


def make_http(relay: RelayServer) -> httpx.AsyncClient:
    """按实例所属节点构造反向通道客户端；未绑定节点的实例不可用。"""
    if relay.runtime_node_id is None:
        raise AgentError("实例未绑定运行时节点")
    return httpx.AsyncClient(
        base_url="http://runtime",
        transport=ReverseTransport(relay.runtime_node_id, relay.model_provider),
        trust_env=False,
        follow_redirects=False,
    )


async def call_agent(
    relay: RelayServer,
    cipher: Cipher | None,
    operation: str,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """向实例所属节点下发一次 Agent 操作（见 `send_once`）。

    在 `waiting_for_nodes` 里时，应答过的节点短暂离线就等它回来：没接到命令的重发；接了没做完的
    只重发 `resendable` 的，别的照旧报错，由调用方决定从哪里重来。
    """
    while True:
        patience, node = _patience.get(), relay.runtime_node_id
        try:
            result = await send_once(relay, cipher, operation, payload)
        except AgentError as exc:
            if patience is None or node is None:
                raise
            if exc.code == "operation_failed":
                patience.seen.add(node)
            again = exc.code == OFFLINE or (
                exc.code in INTERRUPTED and resendable(operation, payload or {})
            )
            if not again or node not in patience.seen or patience.left <= 0:
                raise
            log.info("agent_call_waits_for_node", operation=operation, code=exc.code)
            patience.left -= NODE_RETRY_SECONDS
            await asyncio.sleep(NODE_RETRY_SECONDS)
            continue
        if patience is not None and node is not None:
            patience.seen.add(node)
        return result


async def send_once(
    relay: RelayServer,
    cipher: Cipher | None,
    operation: str,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """向实例所属节点下发一次 Agent 操作。

    `cipher` 仅为调用方兼容保留：反向通道由节点凭证鉴权，不再向节点下发实例令牌。
    """
    del cipher
    if operation not in OPERATIONS or not relay.is_active or relay.runtime_node_id is None:
        raise AgentError("实例未启用、未绑定运行时节点或操作不支持")
    # 换机导入/导出/打包/解包/落位对大目录都可能跑几分钟；增量同步丢掉暂存目录（abort）很快。
    request = payload or {}
    slow = operation in SLOW_OPERATIONS and not (
        operation == "workspace-delta" and request.get("action") == "abort"
    )
    timeout = SLOW_TIMEOUT if slow else 130
    deadline = request.get("deadline")
    if type(deadline) is int and deadline > 0:
        # 平台给这一步定了时限（换机迁移）：节点到点会停下，这边不必再按操作本来的上限等。
        timeout = min(timeout, deadline + DEADLINE_MARGIN)
    limit = 120 * 1024 * 1024 if operation in LARGE_RESPONSES else 4 * 1024 * 1024
    try:
        async with make_http(relay) as client:
            async with client.stream(
                "POST",
                "/assistant-skill-run" if operation == "assistant-skill-run" else "/",
                json={**(payload or {}), "type": operation},
                timeout=timeout,
                extensions={SANDBOX_EXTENSION: True}
                if operation == "assistant-skill-run"
                else {SLOTLESS_EXTENSION: True}
                if operation in SLOTLESS_OPERATIONS
                else None,
            ) as response:
                if response.status_code != 200:
                    offline = (
                        response.status_code == 503
                        and await response.aread() == NODE_OFFLINE.encode()
                    )
                    raise AgentError(
                        f"Agent 请求失败（HTTP {response.status_code}）",
                        code=OFFLINE if offline else None,
                    )
                data = bytearray()
                async for part in response.aiter_bytes():
                    data.extend(part)
                    if len(data) > limit:
                        raise AgentError("Agent 响应超过上限")
                result = json.loads(data)
                if not isinstance(result, dict) or result.get("success") is not True:
                    code = result.get("code") if isinstance(result, dict) else None
                    if code not in {"conflict", "instructions_conflict", "operation_failed"}:
                        code = None
                    raise AgentError(
                        "Agent 未完成操作，请查看该实例状态",
                        code=code,
                        # 只有 operation_failed 的 message 是节点固定提示；其它结果的文本不转发。
                        detail=operation_detail(result["message"])
                        if code == "operation_failed" and "message" in result
                        else None,
                    )
                return result
    except (httpx.HTTPError, ValueError) as exc:
        code = str(exc) if str(exc) in NODE_ERRORS else None
        if str(exc) == NODE_OFFLINE:
            code = OFFLINE
        if code is None and isinstance(exc, httpx.TimeoutException):
            code = "timeout"
        raise AgentError(
            f"Agent 连接失败（{type(exc).__name__}）",
            code=code,
        ) from exc
