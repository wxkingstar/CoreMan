"""任务处理上下文：一个任务一份，跨处理器共享取消信号与依赖。"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.auth.external_key import ExternalKey
from coreman.core.auth.provider_config import HTTPTokenProviderConfig
from coreman.core.auth.token_providers import Prefetched
from coreman.core.bus import tasks as bus_tasks
from coreman.core.chat import redaction
from coreman.core.chat.chat_logs import ChatLogWriter
from coreman.core.crypto import Cipher
from coreman.core.db.models import RelayServer, Task
from coreman.core.logging import get_logger
from coreman.core.relay.client import RelayClient
from coreman.core.settings_store import SettingsStore

if TYPE_CHECKING:  # 只用于类型标注，避免 worker 启动时连带拉起企微与解析器模块。
    from coreman.core.assistants.approvals.attachments import Store
    from coreman.core.chat.handoff import Summarizer
    from coreman.core.chat.openuserid import OpenUseridResolver
    from coreman.core.chat.transcribe import Transcriber
    from coreman.core.cloud_proxy.risk_policy import CloudProxyPolicy
    from coreman.core.wecom.media import MediaFetcher


@dataclass
class TaskContext:
    task: Task
    instance_id: str
    session_factory: async_sessionmaker[AsyncSession]
    settings_store: SettingsStore
    cipher: Cipher
    relay_client_factory: Callable[[RelayServer], RelayClient]
    chat_logs: ChatLogWriter
    clock: Callable[[], float] = time.monotonic
    locale: str = "zh"
    # 管理台对外地址：会话查看链接指向管理台对运行时节点的反向代理。
    public_base_url: str = ""
    # 云服务代理的部署配置齐全；不齐则不下发代理地址与令牌。
    cloud_proxy_ready: bool = False
    # 部署配了 S3 存储：会话状态可以存进去（见 core/session_states.py）。
    session_store_ready: bool = False
    # 云服务代理的放行策略（地域服务的 endpoint 等）；个人助理的能力清单按它列放行的产品。
    cloud_proxy_policy: CloudProxyPolicy | None = None
    # 部署配置的外部签发方密钥（BOT_JWT_*）；有则业务系统令牌用它签。
    external_jwt_key: ExternalKey | None = None
    business_token_providers: dict[str, HTTPTokenProviderConfig] = field(
        default_factory=dict, repr=False
    )
    # 两个共享依赖由 WorkerService 建一份传下来：解析器的缓存、媒体客户端的连接池都靠这份复用。
    openuserid: OpenUseridResolver | None = None
    media_fetcher: MediaFetcher | None = None
    # 飞书语音转文字；部署没配 OPENAI_API_KEY 时为 None（语音照旧回「暂不支持」）。
    transcriber: Transcriber | None = None
    # 跨底座换运行时的接续摘要模型；部署没配 HANDOFF_SUMMARY_* 时为 None（换过去照旧带原文）。
    handoff_summarizer: Summarizer | None = None
    # 文件中转站的临时桶（ASSISTANT_TMP_S3_*）；API 任务多出来的图片经它给节点下载链接。
    tmp_store: Store | None = None
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    cancel_reason: str | None = None
    stream_id: str | None = None
    # 收尾定下的终稿：等库恢复超过了上限、没写上时，`WorkerService._fail` 拿它补写。
    final_text: str | None = field(default=None, repr=False)
    # 本轮注入 CLI 的凭据；开流阶段按最终 env 填好，出站文本与对话记录都按它过滤。
    secrets: frozenset[str] = frozenset()
    # 这一轮挂了本人的企业微信工具：对话记录只给本人看。
    private_turn: bool = False
    # 这一轮挂了本人的飞书或企业微信个人工具（不管调没调）：对话记录的工具轨迹上记一个记号，
    # 这样的会话不写接续摘要。
    personal_tools_turn: bool = False
    personal_credentials_injected: bool = False
    assistant_offline: bool = False
    # 开流时节点上这种 AI 的当前席位：节点不在流里报席位时，撞限按它记到账号上。
    dispatch_seat_id: str | None = None
    # 这一轮已经判断过是不是单人群（`chat.solo.apply`）：入站阶段判断过，开流前不再问一次飞书。
    solo_checked: bool = False
    # 各能力写给本轮块的状态（授权状态、已保存的凭证、续接阶段等），一条一段。会变的内容只能
    # 放这里，不能拼进 system prompt：稳定段一变，Codex 要换 thread、Claude 要重写缓存。
    turn_notes: list[str] = field(default_factory=list)
    # 开轮前从知识库找到的线索（见 core/kb/clues.py）：开轮时持有锁，不能再去查群信息。
    knowledge_clue: str | None = None
    # 开轮前回头查到触发消息被改过或撤回时的说明。单独存：turn_notes 每次开流都从头攒。
    trigger_note: str | None = None
    # 调度回合开流时给调度员看的员工名录与任务编号；收尾校验决定用同一份，不重新查。
    dispatch_staff: list[Any] = field(default_factory=list)
    dispatch_codes: set[str] = field(default_factory=set)
    # 消息提到、不在本群最近任务里的任务编号：adopt 只能接手这些。
    dispatch_referenced: set[str] = field(default_factory=set)
    # 调度回合处理的这一批消息都是谁发的（认不出的是 None），见 `dispatch.record` 的 speakers。
    dispatch_speakers: list[Any] = field(default_factory=list)
    # 任务会话这一轮用的模型（见 core/work_tasks/tiers.py）：开始时写进运行记录、锁在任务上。
    work_choice: Any = None
    # 只改绑定之后接手会话原生记录的结果：（relay 会话，原实例，接到的实例，接没接到）。
    # `rebound_tried` 为真表示这一轮已经过了「先接过来再重开一次」的机会，之后不再重开。
    rebound_result: tuple[uuid.UUID, uuid.UUID, uuid.UUID, bool] | None = None
    rebound_tried: bool = False
    # 开轮之前（还没拿 bot 行锁）先向外面要好的，开轮时对得上就取用（见 `OpenStage._open`）：
    # 外部签发方的业务系统令牌；牵头任务的群公告，键是（员工，群）；调度回合里在群的员工与
    # 查不清的原因，键是（群，发起人）。
    issued_ahead: Prefetched | None = None
    work_board: dict[tuple[uuid.UUID, str], str | None] = field(default_factory=dict)
    dispatch_present: dict[tuple[str, uuid.UUID | None], tuple[list[Any], list[str]]] = field(
        default_factory=dict
    )
    # 被 @ 时从飞书补拉的群聊记录（见 `core/chat/group_history`）；None = 没补，用平台自己存的。
    group_history: list[Any] | None = None
    # init=False：由 __post_init__ 绑好任务字段再交出去，调用方不该也不能自己传。
    log: structlog.stdlib.BoundLogger = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        self.log = get_logger("coreman.runtime.worker.task").bind(
            task_id=self.task.id, bot_id=str(self.task.bot_id)
        )

    def redact(self, text: str | None) -> str | None:
        """出站文本的统一过滤口：凡是用户看得到、或要进 chat_logs 的正文都过这里。"""
        return redaction.redact(text, self.secrets)

    def redact_json(self, value: Any) -> Any:
        """递归过滤结构里的字符串：会落库、之后再渲染给用户的模型产物走这里。"""
        return redaction.redact_value(value, self.secrets)

    def redact_text(self, text: str) -> redaction.Redacted:
        """带下标换算的版本，给同时要挪 `segment_boundaries` 的调用方。"""
        return redaction.redact_text(text, self.secrets)

    def request_cancel(self, reason: str) -> None:
        if not self.cancel_event.is_set():
            self.cancel_reason = reason
            self.cancel_event.set()

    async def heartbeat(self) -> None:
        async with self.session_factory() as session:
            state, reason = await bus_tasks.heartbeat(session, self.task.id)
            await session.commit()
        self.on_heartbeat(state, reason)

    def on_heartbeat(self, state: bus_tasks.Heartbeat, reason: str | None) -> None:
        """按一次心跳读回的结论决定要不要停手；自己写的心跳和服务整批写的心跳都走这里。"""
        if state is bus_tasks.Heartbeat.CANCELLED:
            self.request_cancel(reason or "cancelled")
        elif state is bus_tasks.Heartbeat.LOST:
            # 行被按失联收走了：库抖动让两路心跳都超了 60 秒，reaper 已经判我失联、替我写了
            # 终态并通知了用户。继续跑就是白烧 relay，收尾还会把任务改回 succeeded、把终稿
            # 改写成永远送不出去的文本，所以就地走取消路径把这一轮断掉。
            # 自己写了终态、协程还在收尾的是 ENDED，不走这里。
            self.log.warning("task_row_lost", task_id=self.task.id)
            self.request_cancel("reaper")

    def bind_task(self) -> None:
        """任务一开始就绑进日志上下文：之后这个任务里打出的每一行日志都带任务号与员工 id，
        开流之前的、不经 `self.log` 打的也一样。"""
        structlog.contextvars.bind_contextvars(task_id=self.task.id, bot_id=str(self.task.bot_id))

    def bind_stream(self, stream_id: str) -> None:
        self.stream_id = stream_id
        # task_id 已经由 `bind_task` 绑好，这里只补流 id。
        structlog.contextvars.bind_contextvars(stream_id=stream_id)

    def unbind_task(self) -> None:
        """任务结束时清掉 `bind_task` 与 `bind_stream` 绑的字段，不带到别的任务的日志上。"""
        structlog.contextvars.unbind_contextvars("task_id", "bot_id", "stream_id")
