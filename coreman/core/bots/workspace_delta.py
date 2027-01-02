"""换运行时的增量同步（平台一侧的编排）。

员工换走之后，原来那台节点上的工作目录原样留着。再换回去时它就是基准：源节点出清单，目标节点
拿清单跟自己那份比，只有新增和变了的文件经现有的整包通道传过去，源上已经没有的由目标删掉
（节点一侧见 runtime_daemon/delta.py）。

分两遍：第一遍（`presync`）在隔离之前做，员工照常干活，只增不删；第二遍（`sync_fenced`）在隔离、
等手上这一轮结束之后做，补第一遍之后的变化并删掉源上已经没有的，所以隔离多久只看这段时间改了
多少。第一遍只在管理台发起的切换里做：额度引发的切换（限流卡片、自动切换）时员工已经干不了活，
不隔离只会让新来的消息再撞一次限或者没有回音，它们一开始就隔离；隔离之后还要等手上这一轮时，
趁等的工夫把第一遍做了（`drain_and_sync`）。

设置项 `workspace_delta_sync` 为 `on`、两端节点 `ping` 都报 `workspace_delta`、目标目录里已经
有本员工的副本，三样都满足才走这条路；否则、或者中途任何一步没做成，照旧整包复制
（workspace_transfer.copy_files）——它把目标目录整个换掉，增量做到一半留下的东西不碍事。
个人助理不走（它的目录在沙箱里，换运行时本来就不带内容）。

对节点的调用一律经 `transfer.node_call`（它调的是 workspace_transfer 模块里 `call_agent` 那个
名字），不在这里另外导入 `call_agent`：测试替换那一个名字就接管全部节点调用。
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import math
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants.records import is_assistant
from coreman.core.bots import workspace_transfer as transfer
from coreman.core.bots.workspace import reserve_workspace
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, BotSkill, RelayServer, Setting, Skill
from coreman.core.errors import ApiError
from coreman.core.knowledge import memory_transfer
from coreman.core.knowledge.skill_policy import mcp_server_name
from coreman.core.logging import failure_fields, get_logger
from coreman.core.relay.agent_client import MAX_DEADLINE, AgentError
from coreman.core.timeutils import utcnow

log = get_logger(__name__)

SETTING_KEY = "workspace_delta_sync"
# 节点 ping 里的能力位（换机时现问，按实例）；心跳里对应的是 workspace_delta_v1。
PING_CAPABILITY = "workspace_delta"
RUNTIME_CAPABILITY = "workspace_delta_v1"
# 预同步期间员工不隔离，工作目录面板上显示这一句。
PRESYNC_PHASE = "预同步文件（员工照常工作）"
PRESYNC_TIMEOUT = 20 * 60
# 隔离之后那一遍开始传文件之前（出清单、比对）的时限：到点就当没做成，改走整包复制（整包复制
# 另有完整的时限）。已经在传就不再按它掐断：丢掉等于从头再传一遍更多的东西，改按 SWITCH_TIMEOUT 算。
DELTA_BUDGET = 600.0
# 等手上的活时做的那一遍，从开始传文件起最多这么久：活还没做完时传多久都不耽误谁。
MOVING_LIMIT = 2 * transfer.SWITCH_TIMEOUT
# 丢掉目标暂存目录（abort）最多等这么久：等不到也不要紧，节点会把过期的暂存目录扫掉。
ABORT_TIMEOUT = 30.0
# 带着依赖目录的那一遍最多用掉所在时限（DELTA_BUDGET、PRESYNC_TIMEOUT）的这一部分，没做成就
# 不带再做一遍：隔离之内不带的那一遍从它开始起重新拿到完整的 DELTA_BUDGET（不比没有这项功能时
# 少）；预同步的两遍合起来仍在同一个 PRESYNC_TIMEOUT 之内（它只为省时间，做不完由隔离之内补齐）。
CARRY_SHARE = 0.5
# 第一遍至少传了这么多，测出来的速度才拿来估第二遍。
MIN_SAMPLE_BYTES = 256 * 1024
# 文件之外的收尾（部署记忆、会话、改绑定）估这么多秒；估出来的数按 5 秒取整。
ETA_OVERHEAD_SECONDS = 10
ETA_STEP = 5
# 节点只认这样的技能名与服务名（与 install-skill 同一条规则）；别的不问，照旧重装。
SKILL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}")
# 一次最多问这么多个（节点的上限）；装得更多的不问，照旧全部重装。
MAX_SKILLS = 500


def presync_in_flight(bot: Bot) -> bool:
    """员工正在做预同步（还没隔离，只有进度那一句和时限）：别的切换、只改绑定、只换模型都要
    等它做完，与隔离中的员工一样拒绝。时限过了（作业没了、旧版本的回收没清掉）就不作数。"""
    return (
        bot.workspace_state == "ready"
        and (bot.workspace_phase or "").startswith(PRESYNC_PHASE)
        and bot.workspace_deadline is not None
        and bot.workspace_deadline > utcnow()
    )


def clock() -> float:
    """一遍同步各段的计时（time.monotonic()）：测试替换它就能拨钟，不动整个进程的时钟。"""
    return time.monotonic()


@dataclass(frozen=True)
class Pass:
    """一遍同步的结果。"""

    files: int  # 传了几项（文件与链接）
    size: int  # 其中文件的总字节数
    removed: int  # 目标上删了几项
    skipped: int  # 预同步时途中变了、留给第二遍的
    seconds: float  # 整遍用时
    transfer_seconds: float  # 其中打包与传输用时
    mirrors: frozenset[tuple[str, str]]  # 会话状态镜像随这一遍到了目标的会话（后端, 会话 id）
    carried: tuple[str, ...] = ()  # 这一遍原样带走的依赖目录（见 workspace_env）
    # 预同步带走的那些依赖目录在源节点上的样子（workspace_env.Entry）：隔离之后那一遍没法再看
    # 时，据此告诉员工它们可能不全。
    entries: tuple[Any, ...] = ()
    route: str = "relay"
    raw_pack: bool = False
    export_s: float = 0.0
    plan_s: float = 0.0
    pack_s: float = 0.0
    fetch_s: float = 0.0
    unpack_s: float = 0.0
    apply_s: float = 0.0


async def enabled(session: AsyncSession) -> bool:
    """全平台开关，直接读库：换运行时是低频流程，改了立刻生效。"""
    row = await session.get(Setting, SETTING_KEY, populate_existing=True)
    return row is not None and row.value == "on"


def supported(source: dict[str, Any], target: dict[str, Any]) -> bool:
    """两端节点都能增量同步（要传的文件走整包通道，所以也都要能整包传）。"""
    return all(
        ping.get(PING_CAPABILITY) == 1 and bool(ping.get("workspace_pack"))
        for ping in (source, target)
    )


def estimate_seconds(pending: int, sample: Pass | None) -> int | None:
    """第二遍大约还要多久：按第一遍测出来的速度估。第一遍没做、或传得太少测不准时返回 None。"""
    if sample is None or sample.size < MIN_SAMPLE_BYTES or sample.transfer_seconds <= 0:
        return None
    seconds = pending / (sample.size / sample.transfer_seconds) + ETA_OVERHEAD_SECONDS
    return max(ETA_STEP, math.ceil(seconds / ETA_STEP) * ETA_STEP)


async def run_pass(
    bot: Bot,
    source: RelayServer,
    target: RelayServer,
    directory: str,
    cipher: Cipher | None,
    *,
    transfer_id: str,
    source_ping: dict[str, Any],
    target_ping: dict[str, Any],
    final: bool,
    with_state: bool,
    planned: Callable[[int, int], Awaitable[float | None]] | None = None,
    progress: Callable[[str], Awaitable[None]] | None = None,
    until: float | None = None,
    carry: Sequence[str] = (),
) -> Pass:
    """一遍同步：源出清单 → 目标比对 → 只传有变化的 → 目标就地落位。

    `final=False` 是预同步：员工还在改文件，打包途中变了的跳过不算失败。`final=True` 是隔离之后
    那一遍：打包途中变了的文件重取一份（两端都报 workspace_resume 时），仍对不上就失败，做完目标
    写标记、整理指令文件、修好 worktree 的路径。
    `planned(字节数, 项数)` 在算出要传多少之后、开始传之前调用；返回一个时刻时，从这里往后改用它
    作时限（见 `until`）。

    会话状态镜像只随最后一遍走（那时手上的轮次都结束了，没有谁还会改它），而且要两端都报
    `workspace_state`：这一遍的每一步都带 `state_mirror`，源节点照整包复制的规矩挑会话镜像。
    带着镜像打包时镜像变了（见 `transfer.mirror_changed`），抛 `transfer.MirrorChanged`。

    `until`（clock() 的时刻）是这一遍的时限：每条命令都带上剩下的整秒数 deadline（至少 1，
    至多 MAX_DEADLINE），节点到点就停下，平台按它定这条命令等多久（见 agent_client.call_agent）。
    """
    started = clock()

    def remaining() -> dict[str, Any]:
        if until is None:
            return {}
        # 不超过 MAX_DEADLINE：节点在平台放弃等这一条之前停下（预同步整体的时限比它长）。
        return {"deadline": min(MAX_DEADLINE, max(1, int(until - clock())))}

    src: dict[str, Any] = {"working_dir": bot.working_dir, "bot_id": str(bot.id), "delta": True}
    dst: dict[str, Any] = {
        "working_dir": directory,
        "bot_id": str(bot.id),
        "transfer_id": transfer_id,
        "delta": True,
    }
    route = transfer.direct_route(source_ping, target_ping)
    if route is not None:
        src["limits"] = dst["limits"] = "direct"
    state = bool(
        final
        and with_state
        and source_ping.get("workspace_state")
        and target_ping.get("workspace_state")
    )
    if state:
        src["state_mirror"] = dst["state_mirror"] = True
    if not final:
        src["tolerant"] = dst["tolerant"] = True
    # 源节点把会话 worktree 没提交的改动存成提交随 .git 走、目标用到时放回：两端都能做时有改动的
    # worktree 也只带 .git，不再整棵带（几百个 worktree 时整棵带会超出迁移上限）。只影响出清单。
    listing = (
        {"worktree_uncommitted": True}
        if source_ping.get("worktree_uncommitted") and target_ping.get("worktree_uncommitted")
        else {}
    )
    if carry:
        # 这一遍原样带走的依赖目录（见 workspace_env）：两端节点的每一步都要带着同一份名单，两边的
        # 排除规则才对得上。为空时什么都不加。
        src["carry"] = dst["carry"] = list(carry)
    chunk_size = min(
        int(source_ping.get("workspace_chunk") or transfer.CHUNK_SIZE),
        int(target_ping.get("workspace_chunk") or transfer.CHUNK_SIZE),
        transfer.MAX_CHUNK,
    )
    if not source_ping.get("workspace_read_raw"):
        # 与整包复制同一条规则（copy_files_once）：旧源节点读块时还附原文，块大了会超出响应上限。
        chunk_size = min(chunk_size, transfer.LEGACY_READ_CHUNK)
    t_export = clock()
    export = await transfer.node_call(
        source, cipher, "workspace-export", {**src, **listing, **remaining()}
    )
    export_s = clock() - t_export
    manifest = export.get("manifest")
    limit = transfer.DIRECT_MAX_FILES if route else transfer.MAX_FILES
    if not isinstance(manifest, list) or len(manifest) > limit:
        raise ApiError(502, 502, "源文件清单无效")
    t_plan = clock()
    plan = await transfer.node_call(
        target,
        cipher,
        "workspace-delta",
        {**dst, "action": "plan", "final": final, "manifest": manifest, **remaining()},
    )
    plan_s = clock() - t_plan
    wanted = plan.get("need")
    if not isinstance(wanted, list):
        raise ApiError(502, 502, "目标节点的比对结果无效")
    names = set(wanted)
    need = [entry for entry in manifest if entry["path"] in names]
    if len(need) != len(names):
        # 目标要的东西不在源清单里：比对结果不可信，这一遍不做。
        raise ApiError(502, 502, "目标节点的比对结果无效")
    size = sum(int(entry["size"]) for entry in need if "link" not in entry)
    if planned is not None:
        later = await planned(size, len(need))
        if later is not None:
            until = later
    raw_pack = bool(
        route is not None
        and source_ping.get("workspace_pack_raw") == 1
        and target_ping.get("workspace_pack_raw") == 1
    )
    pack_timings: dict[str, float] = {}
    moving = clock()
    try:
        need = await transfer.transfer_pack(
            source,
            target,
            cipher,
            src,
            dst,
            need,
            chunk_size,
            route=route,
            extra=remaining,
            raw_pack=raw_pack,
            resume=transfer.resumable(source_ping, target_ping),
            timings=pack_timings,
            progress=progress,
        )
    except AgentError as exc:
        if state and transfer.mirror_changed(exc):
            raise transfer.MirrorChanged from exc
        raise
    moved = clock() - moving
    if progress is not None:
        await progress("落位并清理旧文件")
    t_apply = clock()
    applied = await transfer.node_call(
        target,
        cipher,
        "workspace-delta",
        {
            **dst,
            "action": "apply",
            "final": final,
            "content": transfer.instruction_content(bot),
            **remaining(),
        },
    )
    apply_s = clock() - t_apply
    # 最后一遍是严格的：清单里的每一项要么目标上原来就一样（比对时按哈希认的），要么这一遍落了位
    # （落位前核对过哈希）。源节点说带了镜像（state_included），清单里列着的会话镜像就都到了。
    mirrors = (
        transfer.carried_mirrors(manifest)
        if state and export.get("state_included") is True
        else set()
    )
    return Pass(
        files=len(need),
        size=size,
        removed=int(applied.get("removed") or 0),
        skipped=int(applied.get("skipped") or 0),
        seconds=clock() - started,
        transfer_seconds=moved,
        mirrors=frozenset(mirrors),
        carried=tuple(carry),
        route="direct" if route else "relay",
        raw_pack=raw_pack,
        export_s=export_s,
        plan_s=plan_s,
        pack_s=pack_timings.get("pack_s", 0.0),
        fetch_s=pack_timings.get("fetch_s", 0.0),
        unpack_s=pack_timings.get("unpack_s", 0.0),
        apply_s=apply_s,
    )


async def steady_pass(bot: Bot, *args: Any, **kwargs: Any) -> Pass:
    """`run_pass`，节点中途断了、或有文件当时正在变时从头再做（最多 `transfer.PASS_ATTEMPTS` 次）。
    已经落位的不用再传；沿用同一个迁移标识，目标比对时会把上一次的暂存清掉。"""
    attempt = 1
    while True:
        try:
            return await run_pass(bot, *args, **kwargs)
        except AgentError as exc:
            if attempt >= transfer.PASS_ATTEMPTS or not transfer.worth_again(exc):
                raise
            attempt += 1
            log.warning(
                "workspace_delta_retry", bot_id=str(bot.id), code=exc.code, detail=exc.detail
            )


async def discard_stage(
    bot: Bot, target: RelayServer, directory: str, cipher: Cipher | None, transfer_id: str
) -> None:
    """一遍没做完：让目标节点把暂存目录删掉。删不掉、等不到（最多等 ABORT_TIMEOUT）都不要紧，
    节点会把过期的暂存目录扫掉；它的失败从不盖住原来的错误。"""
    with contextlib.suppress(AgentError, TimeoutError):
        async with asyncio.timeout(ABORT_TIMEOUT):
            await transfer.node_call(
                target,
                cipher,
                "workspace-delta",
                {
                    "working_dir": directory,
                    "bot_id": str(bot.id),
                    "transfer_id": transfer_id,
                    "delta": True,
                    "action": "abort",
                },
            )


async def first_pass_pings(
    bot: Bot, source: RelayServer, target: RelayServer, directory: str, cipher: Cipher | None
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """第一遍做不做得成：两端节点都支持、目标上有本员工的副本、而且不是同一份目录（共享盘）。
    做得成返回两端的 ping，否则返回 None。不碰数据库会话。"""
    source_ping = await transfer.node_call(source, cipher, "ping")
    target_ping = await transfer.node_call(target, cipher, "ping")
    if not supported(source_ping, target_ping):
        return None
    info = await transfer.node_call(
        target, cipher, "workspace-info", {"working_dir": directory, "bot_id": str(bot.id)}
    )
    if not info.get("exists") or info.get("empty") or not info.get("owned"):
        return None
    if await transfer.shared_directory(bot, source, target, directory, cipher):
        return None
    return source_ping, target_ping


def log_presynced(bot: Bot, result: Pass, *, while_waiting: bool) -> None:
    log.info(
        "workspace_presynced",
        bot_id=str(bot.id),
        while_waiting=while_waiting,
        route=result.route,
        raw_pack=result.raw_pack,
        files=result.files,
        size=result.size,
        skipped=result.skipped,
        seconds=round(result.seconds, 1),
        export_s=round(result.export_s, 1),
        plan_s=round(result.plan_s, 1),
        pack_s=round(result.pack_s, 1),
        fetch_s=round(result.fetch_s, 1),
        unpack_s=round(result.unpack_s, 1),
        apply_s=round(result.apply_s, 1),
    )


async def presync(
    session: AsyncSession,
    bot: Bot,
    source: RelayServer,
    target: RelayServer,
    directory: str,
    cipher: Cipher | None,
    *,
    cancelled: asyncio.Event | None = None,
) -> Pass | None:
    """隔离之前先同步一遍，员工照常工作。调用方持有员工的行锁；用不上这条路时什么都不做。

    要做的话先提交一次（把行锁放掉，员工继续接任务；之后的节点调用都不在持锁时做），做完重新
    加锁并核对员工还在原处。没做成返回 None（隔离之后那一遍会把该传的都传了）；取消了、或这期间
    员工被别的操作动过，抛 409，这时员工没有被隔离，绑定也没变。

    这一遍不带会话状态镜像，目标节点只增不删。目标目录就是源目录本身（共享盘）时绝不能做：
    两边是同一份，员工还在往里写。
    """
    if is_assistant(bot) or bot.workspace_state != "ready" or not await enabled(session):
        return None
    # workspace_env 顶层导入了本模块，反过来只能在函数里导入。
    from coreman.core.bots import workspace_env

    # 依赖目录能带的第一遍就带（它们通常是最大的一块，放在隔离之外传）。库里的条件趁还持有会话
    # 读好；节点那边的到 first_pass 里再问（那里不碰数据库会话）。
    env_wanted = await workspace_env.wanted(session, bot, source, target)
    origin = (bot.relay_server_id, bot.working_dir, bot.model)
    bot.workspace_phase = PRESYNC_PHASE
    # 记成一次有时限的操作：这期间别的切换看得到它（见 presync_in_flight）。
    bot.workspace_deadline = utcnow() + timedelta(seconds=PRESYNC_TIMEOUT + 300)
    await session.commit()
    transfer_id = str(uuid.uuid4())
    started: list[bool] = []

    async def first_pass() -> Pass | None:
        nonlocal transfer_id
        pings = await first_pass_pings(bot, source, target, directory, cipher)
        if pings is None:
            return None
        source_ping, target_ping = pings
        started.append(True)

        async def one(carry: Sequence[str], limit: float) -> Pass:
            return await steady_pass(
                bot,
                source,
                target,
                directory,
                cipher,
                transfer_id=transfer_id,
                source_ping=source_ping,
                target_ping=target_ping,
                final=False,
                with_state=False,
                until=limit,
                carry=carry,
            )

        carry: Sequence[str] = ()
        found: tuple[Any, ...] = ()
        if env_wanted:
            env = await workspace_env.ask(
                bot,
                source,
                target,
                directory,
                cipher,
                source_ping=source_ping,
                target_ping=target_ping,
            )
            if env is not None:
                direct = transfer.direct_route(source_ping, target_ping) is not None
                carry = workspace_env.presync_carry(env, direct=direct)
                found = tuple(entry for entry in env.entries if entry.path in carry)
        if carry:
            # 带着依赖目录的这一遍最多用掉预同步时限的一部分，节点也按它停下。不带重做的那一遍
            # 只用剩下的（PRESYNC_TIMEOUT 是预同步整体的上限，员工的预同步期限按它记）。
            share = PRESYNC_TIMEOUT * CARRY_SHARE
            part: asyncio.Timeout | None = None
            try:
                async with asyncio.timeout(share) as part:
                    done = await one(carry, min(until, clock() + share))
                return dataclasses.replace(done, entries=found)
            except (ApiError, AgentError, TimeoutError, ValueError, KeyError, TypeError) as exc:
                if isinstance(exc, TimeoutError) and not (part is not None and part.expired()):
                    raise
                # 带着依赖目录没做成：不带再做一遍（只这一次）。不能因为它丢掉预同步、把本来在
                # 隔离之外传的文件都压进隔离里。
                log.warning(
                    "workspace_env_carry_dropped",
                    bot_id=str(bot.id),
                    stage="presync",
                    **failure_fields(exc),
                    detail=getattr(exc, "detail", None),
                )
                await discard_stage(bot, target, directory, cipher, transfer_id)
                # 重做的那一遍换一个迁移标识：上一遍的丢弃没等到、晚到时删不着它的暂存。
                transfer_id = str(uuid.uuid4())
        return await one((), until)

    result: Pass | None = None
    stopped = False
    # 节点那边按同一个时限停下（PRESYNC_TIMEOUT 到点时平台不再等，节点也不再占着操作锁）。
    until = clock() + PRESYNC_TIMEOUT
    work = asyncio.ensure_future(first_pass())
    waiter = asyncio.ensure_future(cancelled.wait()) if cancelled is not None else None
    try:
        async with asyncio.timeout(PRESYNC_TIMEOUT):
            await asyncio.wait(
                {work} if waiter is None else {work, waiter},
                return_when=asyncio.FIRST_COMPLETED,
            )
        if work.done():
            result = work.result()
        else:
            stopped = True
    except Exception as exc:
        # 预同步只是省时间：出什么错都不能让本来能成的切换失败，照常进隔离（取消仍往外传）。
        log.warning(
            "workspace_presync_failed",
            bot_id=str(bot.id),
            error=type(exc).__name__,
            detail=getattr(exc, "detail", None),
            exc_info=True,
        )
    finally:
        for pending in (work, waiter):
            if pending is not None and not pending.done():
                pending.cancel()
        await asyncio.gather(work, *([waiter] if waiter else []), return_exceptions=True)
    if result is None and started:
        await discard_stage(bot, target, directory, cipher, transfer_id)
    try:
        await session.refresh(bot, with_for_update=True)
    except InvalidRequestError as exc:
        # 这期间员工被删掉了。
        raise ApiError(409, 409, "迁移状态已变化，请刷新后重试") from exc
    moved = (bot.relay_server_id, bot.working_dir, bot.model) != origin
    if (bot.workspace_phase or "").startswith(PRESYNC_PHASE):
        bot.workspace_phase, bot.workspace_deadline = None, None
    if stopped or moved or bot.workspace_state != "ready":
        await session.commit()
        raise ApiError(
            409, 409, "切换已取消，原绑定已保留" if stopped else "迁移状态已变化，请刷新后重试"
        )
    # 提交时放掉了目标目录的占用检查锁：重新占上，和没做预同步时进入隔离的状态一样。
    await reserve_workspace(session, target.id, directory, bot_id=bot.id, moving=True)
    if result is not None:
        log_presynced(bot, result, while_waiting=False)
    return result


async def drain_and_sync(
    session: AsyncSession,
    bot: Bot,
    source: RelayServer,
    target: RelayServer,
    directory: str,
    cipher: Cipher | None,
    *,
    cancelled: asyncio.Event | None = None,
) -> Pass | None:
    """隔离之后等手上这一轮结束（`memory_transfer.drain`），趁等的工夫先同步一遍文件。

    没做过预同步的切换（自动切换、限流卡片）用。手上没有活、开关关着、是个人助理时只等，什么都
    不传。这一遍与预同步一样：只增不删，不带会话状态镜像，途中变了的文件留给 `sync_fenced`；也
    不带依赖目录（它们在隔离之内另有上限，不能为它们多等）。它不碰数据库会话，会话归 `drain` 用。

    手上的活先结束时：还没开始传（在出清单、比对）就放弃，直接做 `sync_fenced`，不让员工多等一次
    扫描；已经在传就等它传完，丢掉等于从头再传。最多再等 SWITCH_TIMEOUT，还没传完就抛 504，这次
    切换作废（与整包复制到了时限一样）。

    返回这一遍的结果，没做成是 None：失败只记日志，由 `sync_fenced` 照常补齐。取消时抛 409，与
    `drain` 相同。
    """
    if (
        is_assistant(bot)
        or not await enabled(session)
        or not await memory_transfer.active_counts(session, bot.id)
    ):
        await memory_transfer.drain(session, bot, cancelled=cancelled)
        return None
    transfer_id = str(uuid.uuid4())
    started = asyncio.Event()
    moving = asyncio.Event()

    async def first_pass() -> Pass | None:
        async with asyncio.timeout(PRESYNC_TIMEOUT) as limit:

            async def planned(size: int, count: int) -> float:
                # 开始传了：时限放宽到够「手上的活做完之后再等 SWITCH_TIMEOUT」。
                moving.set()
                limit.reschedule(asyncio.get_running_loop().time() + MOVING_LIMIT)
                return clock() + MOVING_LIMIT

            pings = await first_pass_pings(bot, source, target, directory, cipher)
            if pings is None:
                return None
            started.set()
            return await steady_pass(
                bot,
                source,
                target,
                directory,
                cipher,
                transfer_id=transfer_id,
                source_ping=pings[0],
                target_ping=pings[1],
                final=False,
                with_state=False,
                planned=planned,
                until=clock() + PRESYNC_TIMEOUT,
            )

    work = asyncio.ensure_future(first_pass())
    waiter = asyncio.ensure_future(cancelled.wait()) if cancelled is not None else None

    async def stop() -> None:
        for pending in (work, waiter):
            if pending is not None and not pending.done():
                pending.cancel()
        await asyncio.gather(work, *([waiter] if waiter else []), return_exceptions=True)

    try:
        await memory_transfer.drain(session, bot, cancelled=cancelled)
        if moving.is_set() and not work.done():
            bot.workspace_phase = "同步改动的文件（等任务结束时已经开始）"
            bot.workspace_deadline = utcnow() + transfer.FENCE_WINDOW
            await session.commit()
            await asyncio.wait(
                {work} if waiter is None else {work, waiter},
                timeout=transfer.SWITCH_TIMEOUT,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if cancelled is not None and cancelled.is_set():
                raise ApiError(409, 409, "切换已取消，原绑定已保留")
            if not work.done():
                raise ApiError(504, 504, "传输工作文件超过时限，原绑定已保留")
    except ApiError:
        await stop()
        if started.is_set():
            await discard_stage(bot, target, directory, cipher, transfer_id)
        raise
    finally:
        await stop()
    if not work.cancelled():
        exc = work.exception()
        if exc is None:
            result = work.result()
            if result is not None:
                log_presynced(bot, result, while_waiting=True)
                return result
        else:
            # 与预同步一样只是省时间：出什么错都照常往下换。
            log.warning(
                "workspace_presync_failed",
                bot_id=str(bot.id),
                error=type(exc).__name__,
                detail=getattr(exc, "detail", None),
                exc_info=exc,
            )
    if started.is_set():
        await discard_stage(bot, target, directory, cipher, transfer_id)
    return None


async def sync_fenced(
    session: AsyncSession,
    bot: Bot,
    source: RelayServer,
    target: RelayServer,
    directory: str,
    cipher: Cipher | None,
    operation_id: uuid.UUID,
    *,
    capability: dict[str, Any],
    baseline: bool,
    presynced: Pass | None,
    with_state: bool,
    restart: Callable[[], None] | None = None,
    carry: Sequence[str] = (),
    report: dict[str, Any] | None = None,
    source_ping: dict[str, Any] | None = None,
) -> set[tuple[str, str]] | None:
    """隔离之后的那一遍。返回会话状态镜像随文件到了目标的会话（与 copy_files 的返回值同义）。

    用不上这条路（开关关着、节点不支持、目标没有基准）或中途没做成时返回 None，调用方照旧整包
    复制——整包复制会把目标目录整个换掉，增量做到一半留下的东西不碍事。
    `baseline`：目标目录里已经有本员工的副本。`presynced` 是预同步的结果，用来估这一遍要多久。
    带着镜像的一遍因为源文件途中变了没做成时，不带镜像再做一遍（与整包复制同一条规则）。

    开始传文件之前有自己的时限 DELTA_BUDGET（不与整包复制共用调用方的时限）：到点、或任何一步没
    做成，丢掉目标的暂存目录，把提示改回整包复制的第一步，调用 `restart()`（调用方据此让整包复制
    重新拿到完整的时限），返回 None。

    一开始传就不再按 DELTA_BUDGET 掐断（传了一半丢掉、再整包重传只会更久）：同样调用一次
    `restart()`，从这时起传输与落位共用调用方的完整时限，到点由调用方按整次切换超时处理。带着
    依赖目录的那一遍除外，它仍按下面说的时间窗停下。

    `carry`：这一遍原样带走的依赖目录（见 workspace_env.sync_fenced，它包着这个函数）。带着它们的
    一遍没做成、或用掉了时限的 `CARRY_SHARE` 还没做完，就不带再做一遍（只这一次）；不带的那一遍
    从它开始起重新拿到完整的 DELTA_BUDGET，不比没有这项功能时少。所以这一遍最长是
    `CARRY_SHARE·DELTA_BUDGET` + 丢弃暂存（ABORT_TIMEOUT）+ DELTA_BUDGET，约 15 分半，仍在隔离的
    期限（FENCE_WINDOW，30 分钟）之内；没做成改走整包复制时期限再从那时起延长。`report`：调用方
    给一个字典，做成时这里记下 `report["carried"]`（最后做成的那一遍带了哪些）。`source_ping`：
    调用方刚问过源节点（`transfer.require_workspace` 的回答）时传进来，这里就不再问一次。
    """
    if (
        not baseline
        or is_assistant(bot)
        or capability.get(PING_CAPABILITY) != 1
        or not await enabled(session)
    ):
        return None
    before = round(presynced.seconds) if presynced is not None else None
    transfer_id: str | None = None
    commits: list[asyncio.Future[None]] = []
    try:
        if source_ping is None:
            source_ping = await transfer.require_workspace(source, cipher)
        if not supported(source_ping, capability):
            return None
        opening = (
            "同步改动的文件" if before is None else f"同步改动的文件（预同步已用 {before} 秒）"
        )
        bot.workspace_phase = opening
        await session.commit()

        async def commit_phase() -> None:
            # 这一遍的时限可能正好在提交时到：提交照样做完（改走整包复制之前等它），会话还能用。
            commit = asyncio.ensure_future(session.commit())
            commits.append(commit)
            await asyncio.shield(commit)

        async def planned(size: int, count: int) -> float | None:
            later: float | None = None
            if budget is not None and not using:
                budget.reschedule(None)
                if restart is not None:
                    restart()
                bot.workspace_deadline = utcnow() + transfer.FENCE_WINDOW
                later = clock() + transfer.SWITCH_TIMEOUT
            seconds = estimate_seconds(size, presynced)
            if seconds is not None:
                # 网关据此在「正在换运行时」的提示里说大约还要多久。
                bot.workspace_eta = utcnow() + timedelta(seconds=seconds)
                bot.workspace_phase = f"同步改动的文件（{count} 项，预计 {seconds} 秒）"
            if later is not None or seconds is not None:
                await commit_phase()
            return later

        async def stage_progress(detail: str) -> None:
            bot.workspace_phase = f"同步改动的文件：{detail}"
            await commit_phase()

        result: Pass | None = None
        budget: asyncio.Timeout | None = None
        using: tuple[str, ...] = tuple(carry)
        try:
            async with asyncio.timeout(DELTA_BUDGET) as budget:
                until = clock() + DELTA_BUDGET
                state = with_state
                # 带着依赖目录的时间窗只算一次（终点固定）：不管重来几遍，带着它们的总共只用这个
                # 时限的 CARRY_SHARE；不带的那一遍另有完整的时限（见 fresh）。
                carry_until = until - DELTA_BUDGET * (1 - CARRY_SHARE)
                carry_end = asyncio.get_running_loop().time() + DELTA_BUDGET * CARRY_SHARE

                def fresh(budget: asyncio.Timeout) -> float:
                    # 不带的那一遍从现在起重新拿到完整的 DELTA_BUDGET（节点的时限跟着算），
                    # 与没有这项功能时一样。
                    budget.reschedule(asyncio.get_running_loop().time() + DELTA_BUDGET)
                    return clock() + DELTA_BUDGET

                async def drop_carry(exc: BaseException, transfer_id: str) -> None:
                    # 依赖目录不能让本来能成的同步失败：不带再做一遍（只这一次）。先等上一遍里
                    # 还没做完的提交，会话才能接着用；那一遍估的时间不作数，提示回到这一遍开头的
                    # 样子。
                    log.warning(
                        "workspace_env_carry_dropped",
                        bot_id=str(bot.id),
                        stage="fenced",
                        **failure_fields(exc),
                        detail=getattr(exc, "detail", None),
                    )
                    for commit in commits:
                        with contextlib.suppress(Exception):
                            await commit
                    await discard_stage(bot, target, directory, cipher, transfer_id)
                    bot.workspace_eta = None
                    bot.workspace_phase = opening
                    await session.commit()

                # 最多三遍：带着镜像与依赖目录的、去掉其中一样的、两样都去掉的。
                for attempt in range(3):
                    # 暂存目录按迁移标识分开：重来一遍、或这条路没做成改走整包复制时，各自的暂存
                    # 互不相干。
                    transfer_id = str(uuid.uuid5(operation_id, f"delta-{attempt}"))
                    part: asyncio.Timeout | None = None
                    try:
                        # 带着依赖目录的那一遍只用到上面那个时间窗的终点（节点也按它停下）。
                        async with asyncio.timeout_at(carry_end if using else None) as part:
                            result = await steady_pass(
                                bot,
                                source,
                                target,
                                directory,
                                cipher,
                                transfer_id=transfer_id,
                                source_ping=source_ping,
                                target_ping=capability,
                                final=True,
                                with_state=state,
                                planned=planned,
                                progress=stage_progress,
                                until=min(until, carry_until) if using else until,
                                carry=using,
                            )
                        break
                    except transfer.MirrorChanged as exc:
                        if not state:
                            break
                        # 镜像不能让本来能成的同步失败：丢掉这一遍的暂存，不带镜像重来（只这一次）。
                        log.warning(
                            "workspace_state_changed_retry", bot_id=str(bot.id), route="delta"
                        )
                        if using:
                            # 带着依赖目录时连它们一起去掉：重来的那一遍两样都不带。
                            await drop_carry(exc, transfer_id)
                            using, until = (), fresh(budget)
                        else:
                            await discard_stage(bot, target, directory, cipher, transfer_id)
                        state = False
                    except (
                        ApiError,
                        AgentError,
                        TimeoutError,
                        ValueError,
                        KeyError,
                        TypeError,
                    ) as exc:
                        own = part is not None and part.expired()
                        if not using or (isinstance(exc, TimeoutError) and not own):
                            # 没带依赖目录的一遍没做成、或到点的是整个时限：照原样往外传。
                            raise
                        await drop_carry(exc, transfer_id)
                        using, until = (), fresh(budget)
        except TimeoutError:
            # 只有这一遍自己的时限到了才算没做成；调用方的时限、取消照常往外传。
            if budget is None or not budget.expired():
                raise
            raise ApiError(504, 504, "增量同步超过时限") from None
        if result is None:
            raise ApiError(409, 409, transfer.SOURCE_CHANGED)
    except (ApiError, AgentError, ValueError, KeyError, TypeError) as exc:
        log.warning(
            "workspace_delta_fallback",
            bot_id=str(bot.id),
            **failure_fields(exc),
            detail=getattr(exc, "detail", None),
        )
        for commit in commits:
            with contextlib.suppress(Exception):
                await commit
        if transfer_id is not None:
            await discard_stage(bot, target, directory, cipher, transfer_id)
        # 估的是增量这一遍；改走整包复制就不作数了，提示回到整包复制的第一步（失败日志据此
        # 说得出是哪一步）。
        bot.workspace_eta = None
        bot.workspace_phase = transfer.COPY_PHASE
        # 整包复制从现在起重新拿到完整的时限（restart），隔离的期限跟着延长：增量这一遍用掉的
        # 时间不能让别的切换在整包复制还在做时就把隔离当成作废。
        bot.workspace_deadline = utcnow() + transfer.FENCE_WINDOW
        await session.commit()
        if transfer_id is not None and restart is not None:
            restart()
        return None
    if report is not None:
        report["carried"] = result.carried
    spent = round(result.seconds)
    log.info(
        "workspace_delta_synced",
        bot_id=str(bot.id),
        route=result.route,
        raw_pack=result.raw_pack,
        files=result.files,
        size=result.size,
        removed=result.removed,
        mirrors=len(result.mirrors),
        presync_seconds=before,
        fenced_seconds=spent,
        export_s=round(result.export_s, 1),
        plan_s=round(result.plan_s, 1),
        pack_s=round(result.pack_s, 1),
        fetch_s=round(result.fetch_s, 1),
        unpack_s=round(result.unpack_s, 1),
        apply_s=round(result.apply_s, 1),
    )
    bot.workspace_phase = (
        f"文件已同步（{spent} 秒）"
        if before is None
        else f"文件已同步（预同步 {before} 秒，隔离内 {spent} 秒）"
    )
    await session.commit()
    return set(result.mirrors)


async def skills_present(
    session: AsyncSession,
    bot: Bot,
    target: RelayServer,
    directory: str,
    cipher: Cipher | None,
    capability: dict[str, Any],
) -> set[uuid.UUID]:
    """换过去之后，哪些装着的技能文件已经在目标目录里：它们随文件到了（内容与源一致），不用重装。

    开关关着、目标节点不支持、问不到或答得不像样时返回空集合，调用方照旧全部重装。
    """
    if capability.get(PING_CAPABILITY) != 1 or not await enabled(session):
        return set()
    rows = (
        await session.execute(
            select(Skill)
            .join(BotSkill, BotSkill.skill_id == Skill.id)
            .where(
                BotSkill.bot_id == bot.id,
                BotSkill.status == "installed",
                Skill.deleted_at.is_(None),
            )
        )
    ).scalars()
    asked: list[dict[str, str]] = []
    for skill in rows:
        item = {"id": str(skill.id), "name": skill.name, "kind": skill.install_type}
        if skill.install_type == "mcp":
            item["server"] = mcp_server_name(skill, bot.id)
        if all(SKILL_NAME.fullmatch(item[key]) for key in ("name", "server") if key in item):
            asked.append(item)
    if not asked or len(asked) > MAX_SKILLS:
        return set()
    try:
        result = await transfer.node_call(
            target,
            cipher,
            "workspace-skills",
            {"working_dir": directory, "bot_id": str(bot.id), "skills": asked},
        )
    except (AgentError, TimeoutError) as exc:
        log.info("workspace_skills_check_failed", bot_id=str(bot.id), error=type(exc).__name__)
        return set()
    known = {item["id"] for item in asked}
    present = result.get("present")
    if not isinstance(present, list):
        return set()
    return {uuid.UUID(key) for key in present if isinstance(key, str) and key in known}
