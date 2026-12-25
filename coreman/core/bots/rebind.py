"""只改绑定的切换：目标实例看得到员工的同一份工作目录、会话状态又镜像在这份目录里时，换运行时
不隔离、不等手上这一轮、不搬文件，只把员工改绑到目标实例。

条件（缺一条就照原来的流程换，见 `switch_relay`）：

- 设置项 `session_state_mirror` 为 `on`；
- 不是个人助理（它的目录在沙箱里，不做状态镜像）；
- 目标与当前实例是同一种 AI，而且是节点能把原生会话换到另一台上续的那两种（Claude、Codex）。
  OpenCode 的镜像比不出是不是最新的、Antigravity 不镜像，它们都照原来的流程换；
- 目标在另一台节点上，两头的节点都对这种 AI 声明了 `state_mirror_v1`；
- 目标看得到同一份目录：每次都现场探测。`runtime_node_links` 里记的只用来排候选的先后。

会话怎么带过去（规则与原来的流程在同一份目录上换时一样，只是不靠隔离来保证会话是静止的）：

- 改绑之前，平台记着最近一轮做过镜像、此刻又没有任务在手上的会话，问两头节点：源节点说镜像与
  它的原生文件一致，目标节点说它打得开，这样的会话直接续用（`Ready.confirmed`），目标实例开轮前
  从镜像恢复。带锁改绑时再核对一遍：确认之后又开过轮的不算。
- 其余的会话也原样留着，但记下「原生记录还在上一个实例上」（`sessions.mark_rebound`）。它在新
  实例上的第一轮开轮前（这时平台按会话串行，没有别的轮次在写它）再接过来，见 `catch_up`。
- 接不过来的（上一个实例连不上、太大、它的后台任务还在写这个会话）换新会话、首轮带上原对话。

手上还在跑的轮次留在原实例上跑完；还在后台阶段的会话不关。
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core import session_states
from coreman.core.api_tasks.service import CLIENT_SESSION_PREFIX, active_client_session_keys
from coreman.core.assistants.records import is_assistant
from coreman.core.bots import workspace_transfer
from coreman.core.bus import tasks
from coreman.core.chat import chat_logs, sessions
from coreman.core.crypto import Cipher
from coreman.core.db.models import BackgroundRun, Bot, ChatSession, RelayServer, RuntimeNode
from coreman.core.errors import ApiError
from coreman.core.logging import failure_fields, get_logger
from coreman.core.relay import node_links
from coreman.core.relay.agent_client import AgentError
from coreman.core.runtime_nodes import state_mirror
from coreman.core.timeutils import utcnow

log = get_logger(__name__)

# 现场探测「是不是同一份目录」最多等这么久；等不到就照原来的流程换。
PROBE_SECONDS = 20.0
# 改绑之前问两头节点「镜像能不能直接用」最多等这么久；等不到就一个都不算确认过，各会话留到
# 自己的第一轮再接。
CONFIRM_SECONDS = 10.0
# 一次最多问这么多个会话（节点一次最多答 500 个），按最近活跃的取。
CONFIRM_MAX = 500
# 改绑之后一个会话在新实例上的第一轮开轮前，把它的原生记录接过来最多用这么久；超过就退回
# 文字续接。
CATCH_UP_SECONDS = 45.0
# 只对这两种 AI 只改绑定：节点比得出它们的镜像是不是与原生文件一致。OpenCode 比不出（从不报
# current），Antigravity 不镜像；即使哪台节点为它们报了能力位也不认。
BACKENDS = ("claude", "codex")


@dataclass(frozen=True)
class Ready:
    """动手之前（不持有任何锁时）确认过的事实：从哪个实例、哪个目录换，换过去落在哪个目录；
    `confirmed` 是两头节点都认可镜像的 relay 会话，值是确认之前各自的活跃时间（带锁改绑时
    核对：之后又开过轮的不算）。"""

    source_relay_id: uuid.UUID
    source_dir: str
    directory: str
    confirmed: dict[uuid.UUID, datetime] = field(default_factory=dict)


def matches(
    bot: Bot,
    old: RelayServer,
    here: RuntimeNode | None,
    target: RelayServer,
    there: RuntimeNode | None,
) -> bool:
    """不看开关、不看目录的那几条：不是个人助理，同一种 AI 且在 `BACKENDS` 里，在另一台节点上，
    两头节点都声明了状态镜像。排候选时用它做「只改绑定」的提示，动手前还会带锁再看一遍。"""
    if is_assistant(bot) or old.id == target.id:
        return False
    provider = old.model_provider
    if provider not in BACKENDS or target.model_provider != provider:
        return False
    if here is None or there is None or here.id == there.id:
        return False
    return state_mirror.node_capable(here, provider) and state_mirror.node_capable(there, provider)


async def qualifies(session: AsyncSession, bot: Bot, old: RelayServer, target: RelayServer) -> bool:
    """只改绑定的条件里不用连节点的那几条，读的都是库里此刻的值。开关关着时只读一行设置。"""
    if not await state_mirror.enabled(session):
        return False
    if old.runtime_node_id is None or target.runtime_node_id is None:
        return False
    here = await session.get(RuntimeNode, old.runtime_node_id, populate_existing=True)
    there = await session.get(RuntimeNode, target.runtime_node_id, populate_existing=True)
    return matches(bot, old, here, target, there)


async def confirm(
    session: AsyncSession,
    bot: Bot,
    old: RelayServer,
    target: RelayServer,
    directory: str,
    cipher: Cipher | None,
) -> dict[uuid.UUID, datetime]:
    """改绑之前就能确认「目标实例开轮前从镜像恢复得出来」的会话，以及确认之前各自的活跃时间。

    只问这样的会话：平台记着它最近一轮由节点确认做了镜像；此刻没有任务在手上；没有记着原生
    记录还在更早一个实例上。员工有轮次正在原实例或目标实例上跑时不问（节点要等这个目录空闲才
    答，会占住它的操作锁半分钟）。问不到、超时都当作一个也没确认：这些会话留到各自的第一轮再接。
    """
    provider = old.model_provider
    acknowledged = await state_mirror.mirrored_sessions(session, bot.id, provider)
    if not acknowledged:
        return {}
    busy = await tasks.active_session_keys(session, bot.id)
    rows = list(
        await session.scalars(
            select(ChatSession)
            .where(ChatSession.bot_id == bot.id, ChatSession.backend == provider)
            .order_by(ChatSession.last_active_at.desc())
            .execution_options(populate_existing=True)
        )
    )
    active_api = await active_client_session_keys(
        session, bot.id, (row.session_key for row in rows)
    )
    stamps = {
        row.relay_session_id: row.last_active_at
        for row in rows
        if row.relay_session_id in acknowledged
        and row.session_key not in busy
        and (not row.session_key.startswith(CLIENT_SESSION_PREFIX) or row.session_key in active_api)
        and sessions.rebound_of(row) is None
    }
    stamps = dict(list(stamps.items())[:CONFIRM_MAX])
    if (
        not stamps
        or await chat_logs.running_on(session, bot.id, old.id)
        or await chat_logs.running_on(session, bot.id, target.id)
    ):
        return {}
    stored = await session_states.latest_on(session, bot.id, old, target, utcnow())
    try:
        async with asyncio.timeout(CONFIRM_SECONDS):
            both = await workspace_transfer.mirrored_on_both(
                bot, old, target, bot.working_dir, directory, set(stamps), cipher, stored
            )
    except (AgentError, ApiError, TimeoutError, ValueError) as exc:
        log.info("rebind_confirm_failed", bot_id=str(bot.id), error=type(exc).__name__)
        return {}
    return {sid: stamps[sid] for sid in both}


async def ready(
    session: AsyncSession,
    *,
    bot: Bot,
    target: RelayServer | None,
    requested: str | None,
    cipher: Cipher | None,
) -> Ready | None:
    """这次切换能不能只改绑定。能就返回确认过的事实；不能返回 None，调用方照原来的流程换。

    不取任何锁。现场探测一次是不是同一份目录（两台节点各一次 ping，再建、查、删一个探测文件）；
    探测出错、超时、节点太旧都按「不能」算，原来的流程会自己再探测并报错。是同一份目录时再问
    两头节点哪些会话的镜像可以直接用（见 `confirm`；问不到不影响结论）。对节点只读、只动探测
    文件：这一步在切换的权限校验之前，不能往目标节点上写员工的东西。
    """
    if (
        target is None
        or bot.relay_server_id is None
        or target.id == bot.relay_server_id
        or bot.workspace_state != "ready"
    ):
        return None
    old = await session.get(RelayServer, bot.relay_server_id)
    if old is None or not await qualifies(session, bot, old, target):
        return None
    try:
        directory = await workspace_transfer.planned_path(session, bot, target, requested)
    except ApiError:
        return None
    try:
        async with asyncio.timeout(PROBE_SECONDS):
            same = await workspace_transfer.shared_directory(bot, old, target, directory, cipher)
    except (AgentError, ApiError, TimeoutError) as exc:
        log.info("rebind_probe_failed", bot_id=str(bot.id), error=type(exc).__name__)
        return None
    assert old.runtime_node_id is not None and target.runtime_node_id is not None
    # 先问镜像、最后才记探测结论：记录那一行的锁要到调用方提交才放，不能带着它去连节点。
    confirmed = await confirm(session, bot, old, target, directory, cipher) if same else {}
    if directory == await workspace_transfer.planned_path(session, bot, target):
        try:
            # 记下这两台节点是不是同一份目录：自动切换排候选时据此分层。自选的目录说明不了。
            async with session.begin_nested():
                await node_links.record(
                    session, old.runtime_node_id, target.runtime_node_id, same, utcnow()
                )
        except Exception:  # noqa: BLE001 记不上不影响这次切换
            log.warning("runtime_node_link_not_recorded", exc_info=True)
    if not same:
        return None
    return Ready(old.id, bot.working_dir, directory, confirmed)


async def carry_sessions(
    session: AsyncSession, bot: Bot, backend: str, ready: Ready
) -> tuple[int, int]:
    """改绑时处理这位员工的会话（调用方持有员工行锁，不连节点）。返回（会话总数，原样留着的
    个数）。

    - 这种 AI（`backend`）的会话都原样留着、首轮把原对话交给驱动备用；只有后台任务还在跑的
      例外：那个进程留在原实例上接着写它，换新会话、首轮带上原对话。
    - 留着的里面，`ready.confirmed` 确认过、确认之后又没开过轮（活跃时间没变）的直接续用；其余
      记下原生记录还在原实例上，各自的第一轮开轮前再接（`catch_up`）。早先已经记着更早一个实例
      的不改。
    """
    rows = list(
        await session.scalars(
            select(ChatSession)
            .where(ChatSession.bot_id == bot.id)
            .execution_options(populate_existing=True)
        )
    )
    background = set(
        await session.scalars(
            select(BackgroundRun.relay_session_id).where(
                BackgroundRun.bot_id == bot.id, BackgroundRun.state == "running"
            )
        )
    )
    active_api = await active_client_session_keys(
        session, bot.id, (row.session_key for row in rows)
    )
    keep = {
        row.relay_session_id
        for row in rows
        if row.backend == backend
        and row.relay_session_id not in background
        and (not row.session_key.startswith(CLIENT_SESSION_PREFIX) or row.session_key in active_api)
    }
    waiting = {
        row.relay_session_id
        for row in rows
        if row.relay_session_id in keep
        and ready.confirmed.get(row.relay_session_id) != row.last_active_at
    }
    await sessions.carry_over(session, bot.id, backend=backend, keep=keep)
    await sessions.mark_rebound(
        session,
        bot.id,
        relay_sessions=waiting,
        relay_id=ready.source_relay_id,
        directory=ready.source_dir,
    )
    return len(rows), len(keep)


async def catch_up(
    factory: async_sessionmaker[AsyncSession],
    cipher: Cipher | None,
    *,
    bot_id: uuid.UUID,
    relay_session_id: uuid.UUID,
    origin: sessions.Rebound,
    target_relay_id: uuid.UUID,
) -> bool:
    """只改绑定之后，一个会话在新实例上的第一轮开轮前：把它的原生记录从上一个实例接过来。
    返回接没接到；没接到的由调用方让这个会话换新、退回文字续接。

    调用时平台已经按会话串行（同会话更早的任务都结束了），这个会话在哪个实例上都没有轮次在
    写——原来的流程靠隔离和等待保证的就是这一点，所以这里用同一套办法，只是推迟到用到它的时候：

    - 平台记着它最近一轮做过镜像、两个实例上此刻都没有这位员工的轮次在跑（节点要等目录空闲才
      答；正在开的这一轮还没写进行中的记录，不算）：
      问两头节点，都认可镜像就不用搬，目标节点开轮前从镜像恢复；
    - 否则照原来的方式把这个会话的文件从原实例搬到目标实例（`copy_sessions`）。

    不持有任何锁，连节点时不占数据库连接。实例没了、连不上、超过 `CATCH_UP_SECONDS` 都算没接到。
    开关此刻关着也照搬：只是不再凭镜像省掉这一步。
    """
    try:
        async with factory() as session:
            bot = await session.get(Bot, bot_id)
            source = await session.get(RelayServer, origin.relay_id)
            target = await session.get(RelayServer, target_relay_id)
            if bot is None or source is None or target is None:
                return False
            provider = target.model_provider
            if bot.relay_server_id != target.id or source.model_provider != provider:
                return False
            mirrored = (
                await state_mirror.enabled(session)
                and relay_session_id
                in await state_mirror.mirrored_sessions(session, bot.id, provider)
                and not await chat_logs.running_on(session, bot.id, source.id)
                and not await chat_logs.running_on(session, bot.id, target.id)
            )
            stored = await session_states.latest_on(session, bot.id, source, target, utcnow())
            # 读完就把连接还回去：下面连节点可能要几十秒。
            await session.commit()
            async with asyncio.timeout(CATCH_UP_SECONDS):
                if mirrored:
                    try:
                        if await workspace_transfer.mirrored_on_both(
                            bot,
                            source,
                            target,
                            origin.directory,
                            bot.working_dir,
                            {relay_session_id},
                            cipher,
                            stored,
                        ):
                            return True
                    except AgentError:
                        # 镜像问不到：不凭镜像，照原来的方式搬。
                        pass
                carried = await workspace_transfer.copy_sessions(
                    session,
                    bot,
                    source,
                    target,
                    origin.directory,
                    bot.working_dir,
                    cipher,
                    only={relay_session_id},
                    stored=stored,
                    budget=CATCH_UP_SECONDS,
                )
            return relay_session_id in carried
    except (AgentError, ApiError, TimeoutError, ValueError, KeyError) as exc:
        log.info(
            "rebind_catch_up_failed",
            bot_id=str(bot_id),
            session=str(relay_session_id),
            **failure_fields(exc),
        )
        return False
