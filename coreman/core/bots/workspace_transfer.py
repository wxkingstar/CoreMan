"""Bounded workspace preparation, durable migration fencing and recovery snapshots."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import secrets
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core import session_states
from coreman.core.api_tasks.service import CLIENT_SESSION_PREFIX, active_client_session_keys
from coreman.core.assistants.records import (
    ASSISTANT_NOT_ACTIVE_MESSAGE,
    inactive_assistant,
    is_assistant,
    unsupported,
)
from coreman.core.bots.relay_policy import relay_available
from coreman.core.bots.workspace import reserve_workspace
from coreman.core.chat import sessions
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, ChatSession, RelayServer, RuntimeNode
from coreman.core.errors import ApiError
from coreman.core.knowledge import memory_transfer
from coreman.core.logging import failure_fields, get_logger
from coreman.core.relay import node_links
from coreman.core.relay.agent_client import (
    INTERRUPTED,
    MAX_DEADLINE,
    OFFLINE,
    AgentError,
    call_agent,
    operation_detail,
)
from coreman.core.runtime_nodes import state_mirror
from coreman.core.timeutils import utcnow

if TYPE_CHECKING:
    from coreman.core.bots.workspace_restore import Place

log = get_logger(__name__)

WorkspaceMode = Literal["copy", "existing"]
# 旧运行时只认 256KB 分块；新运行时在 ping 里报 workspace_chunk。
CHUNK_SIZE = 256 * 1024
MAX_CHUNK = 2 * 1024 * 1024
# 不报 workspace_read_raw 的源运行时读文本块时还会附原文，JSON 转义最坏一个字节变六个：
# 512KB 的块 base64 加原文仍在 call_agent 的 4MB 响应上限内，2MB 的块会超出、换机失败。
LEGACY_READ_CHUNK = 512 * 1024
MAX_FILES = 50000
# 经平台中转时的总大小上限，与节点一致；直连失败后只有在这个范围内才退回中转。
MAX_TOTAL = 4 * 1024**3
# 局域网直连（两台节点在同一网络区）时放宽到 20 万个文件、32G，与节点一致。
DIRECT_MAX_FILES = 200000
# 直连拉取的进度轮询间隔；连续这么久没有新字节就判定卡住。
DIRECT_POLL_SECONDS = 1.0
DIRECT_STALL_SECONDS = 120
SESSION_COPY_TIMEOUT = 5 * 60
# 换运行时从开始准备目标到收尾的总时限；增量同步没做成改走整包复制时，整包复制重新拿到这么多。
SWITCH_TIMEOUT = 25 * 60
# 隔离的期限：每进一步（隔离、等手上的一轮结束、增量没做成改走整包复制）从当时起往后算这么久。
FENCE_WINDOW = timedelta(minutes=30)
# 整包复制第一步的提示（增量同步没做成、改走整包复制时也回到这一句）。
COPY_PHASE = "准备目标工作文件"
# 节点打包时发现源文件（含会话状态镜像）在复制途中变了，报的固定提示。
SOURCE_CHANGED = "源文件在复制时发生变化，请重试"
# 节点重启、或源文件又变了，同一遍最多做这么多次（含第一次）。
PASS_ATTEMPTS = 3
# 直连拉取断了之后最多再接着拉几次。
FETCH_RESUMES = 3
# 各会话的文件互不相干，并行搬；每个会话内部仍按块串行。
SESSION_COPY_CONCURRENCY = 4
# 会话随换机迁移所需的节点能力位，按后端区分。
SESSION_CAPABILITY = {
    "claude": "session_transfer",
    "codex": "session_transfer_codex",
    "opencode": "session_transfer_opencode",
}


# 直连拉取进度上报节流间隔：至少隔这么久才更新一次 workspace_phase 并提交。
PROGRESS_THROTTLE_SECONDS = 2.0


def failure_message(exc: BaseException, *, phase: str | None = None) -> str:
    """换机失败给人看的原因：节点报的固定提示原样带上，并标注停在哪一步（不暴露原始异常文本）。"""
    step = f"（{phase}）" if phase else ""
    if isinstance(exc, ApiError):
        return exc.message
    if isinstance(exc, TimeoutError):
        return "迁移超过 25 分钟未完成，原绑定已保留；请稍后重试或在管理台清理大文件后重试"
    if isinstance(exc, AgentError) and exc.detail:
        return f"迁移失败：{exc.detail}"
    if isinstance(exc, AgentError) and exc.code in {"execution_failed", OFFLINE, *INTERRUPTED}:
        return "迁移中运行时连接中断，原绑定已保留，请确认两端运行时在线后重试"
    if isinstance(exc, AgentError) and exc.code == "timeout":
        return f"迁移超时{step}，原绑定已保留，请检查运行时负载或清理大文件后重试"
    return f"文件或记忆迁移失败{step}，请检查运行时后重试"


def instruction_content(bot: Bot) -> str:
    return (
        f"# {bot.name}\n\n## 职责\n{bot.description or '协助团队完成工作任务。'}\n\n"
        "## 工作约定\n在当前员工工作目录中保存工作文件。遵循平台提供的任务说明和授权范围。\n"
        "不要把口令、令牌和环境变量写入文件或 Git。\n\n"
        "## 记忆\n持久记忆在本目录的 `.coreman-memory/`（`MEMORY.md` 为索引），换运行时也保留。\n"
    )


def claimable(info: dict[str, Any]) -> bool:
    """已有目录能否「使用已有目录」：本员工的，或没有任何员工的所有权标记（如另一套机器人系统
    在用的目录，接管时原有文件与指令布局不动，只写入标记）。旧运行时不报告 marked，按有标记处理。"""
    return bool(info.get("owned")) or info.get("marked", True) is False


async def require_workspace(relay: RelayServer, cipher: Cipher | None) -> dict[str, Any]:
    result = await call_agent(relay, cipher, "ping")
    if result.get("workspace_protocol") != 1:
        raise ApiError(409, 409, "请先升级运行时，以支持工作目录管理")
    return result


async def node_call(
    relay: RelayServer,
    cipher: Cipher | None,
    operation: str,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """给 workspace_delta 用的节点调用：经本模块里 `call_agent` 这个名字发出去，测试替换它就接管
    换运行时的全部节点调用（workspace_delta 自己不导入 call_agent）。"""
    return await call_agent(relay, cipher, operation, payload)


async def shared_directory(
    bot: Bot,
    source: RelayServer,
    target: RelayServer,
    directory: str,
    cipher: Cipher | None,
    *,
    source_ping: dict[str, Any] | None = None,
    target_ping: dict[str, Any] | None = None,
) -> bool:
    """源节点的当前目录与目标节点的 `directory` 是不是共享盘上的同一份：源节点在当前目录建随机名
    文件，目标节点在 `directory` 找得到就是。不要求两边路径相同：同一块盘在各节点可以挂在不同路径。

    任一端不支持探测、或探测本身出错都抛出，调用方不能当成不共享去复制——共享盘上的整目录
    替换会删掉不随迁移的 .env、依赖目录和开发模式 worktree。
    """
    for relay, cached in ((source, source_ping), (target, target_ping)):
        ping = cached if cached is not None else await call_agent(relay, cipher, "ping")
        if ping.get("workspace_probe") != 1:
            raise ApiError(
                409,
                409,
                "目标目录已有内容，但运行时版本较旧、无法确认是否与当前目录共享，为避免误覆盖"
                "已停止换机；请先升级两端运行时，或改用「使用已有目录」",
            )
    token, owner = uuid.uuid4().hex, str(bot.id)
    here = {"working_dir": bot.working_dir, "bot_id": owner, "token": token}
    await call_agent(source, cipher, "workspace-probe", {**here, "action": "create"})
    try:
        result = await call_agent(
            target,
            cipher,
            "workspace-probe",
            {"working_dir": directory, "bot_id": owner, "token": token, "action": "check"},
        )
    finally:
        # 目标只查不删，由建文件的源节点删；删不掉不影响结论。
        with contextlib.suppress(AgentError, TimeoutError):
            await call_agent(source, cipher, "workspace-probe", {**here, "action": "remove"})
    return result.get("found") is True


async def require_new_assistant_directory(
    relay: RelayServer, bot: Bot, cipher: Cipher | None
) -> None:
    """助理只在开通时初始化：目录已在（里面可能有助理在沙箱里写的链接、Git 配置）就拒绝，
    因为初始化由守护进程在沙箱外读写这个目录。拒绝时不改工作目录状态，就绪的助理照常干活。"""
    try:
        info = await call_agent(
            relay, cipher, "workspace-info", {"working_dir": bot.working_dir, "bot_id": str(bot.id)}
        )
    except (AgentError, TimeoutError) as exc:
        raise ApiError(502, 502, "工作目录初始化失败，请检查运行时后重试") from exc
    if info.get("exists") is not False:
        raise ApiError(422, 422, unsupported("在已有工作目录上重新初始化"))


async def initialize_workspace(session: AsyncSession, bot: Bot, cipher: Cipher | None) -> None:
    if not bot.relay_server_id:
        bot.workspace_state, bot.workspace_phase = "pending", "等待分配运行时"
        return
    relay = await session.get(RelayServer, bot.relay_server_id)
    if relay is None:
        raise ApiError(422, 422, "运行时不存在")
    from coreman.core.bots import workspace_delta

    if workspace_delta.presync_in_flight(bot):
        # 切换正在预同步：重新初始化会清掉它的进度与时限，让别的切换以为它不在了。
        raise ApiError(409, 409, "工作目录操作正在进行，请等待完成")
    await memory_transfer.ensure_idle(session, bot)
    if is_assistant(bot):
        if inactive_assistant(bot):
            raise ApiError(409, 409, "个人助理还没开通好或已停用，不能初始化工作目录")
        await require_new_assistant_directory(relay, bot, cipher)
    bot.workspace_state, bot.workspace_phase = "initializing", "初始化工作说明"
    try:
        await require_workspace(relay, cipher)
        await call_agent(
            relay,
            cipher,
            "workspace-init",
            {
                "working_dir": bot.working_dir,
                "bot_id": str(bot.id),
                "content": instruction_content(bot),
            },
        )
    except (ApiError, AgentError, TimeoutError) as exc:
        bot.workspace_state, bot.workspace_error = "failed", str(exc)
        if isinstance(exc, AgentError) and exc.code == "instructions_conflict":
            bot.workspace_error = "AGENTS.md 与 CLAUDE.md 内容不一致，请在文件管理中合并内容后重试"
            bot.workspace_phase = "工作说明需要合并"
            raise ApiError(409, 409, bot.workspace_error) from exc
        bot.workspace_phase = "初始化失败，可重试"
        if isinstance(exc, ApiError):
            raise
        raise ApiError(502, 502, "工作目录初始化失败，请检查运行时后重试") from exc
    bot.workspace_target_relay_id, bot.workspace_target_dir = None, None
    bot.workspace_state, bot.workspace_error = "ready", None
    bot.workspace_phase, bot.workspace_operation_id, bot.workspace_deadline = None, None, None


async def planned_path(
    session: AsyncSession,
    bot: Bot,
    target: RelayServer,
    requested: str | None = None,
) -> str:
    """换到 `target` 时落在哪个目录：只算路径、做格式校验，不占用目录，也不取任何锁。"""
    node = await session.get(RuntimeNode, target.runtime_node_id)
    if node is None:
        raise ApiError(422, 422, "目标运行时未注册")
    relative = PurePosixPath(bot.bot_key)
    old = await session.get(RelayServer, bot.relay_server_id) if bot.relay_server_id else None
    source = await session.get(RuntimeNode, old.runtime_node_id) if old else None
    if source and PurePosixPath(bot.working_dir).is_relative_to(source.workspace_root):
        relative = PurePosixPath(bot.working_dir).relative_to(source.workspace_root)
    value = requested or str(PurePosixPath(node.workspace_root) / relative)
    path = PurePosixPath(value)
    if not path.is_absolute() or ".." in path.parts or "\x00" in value:
        raise ApiError(422, 422, "目标目录须为无上级跳转的绝对路径")
    return str(path)


async def target_path(
    session: AsyncSession,
    bot: Bot,
    target: RelayServer,
    requested: str | None = None,
) -> str:
    path = await planned_path(session, bot, target, requested)
    await reserve_workspace(session, target.id, path, bot_id=bot.id, moving=True)
    return path


def direct_route(source: dict[str, Any], target: dict[str, Any]) -> dict[str, Any] | None:
    """两台节点都在 config.json 配了同一个网络区（如同一间办公室的局域网）且都支持整包传：
    返回源节点的直连信息，压缩包由目标节点直接拉取；否则 None，照旧经平台中转。"""
    here, there = source.get("workspace_direct"), target.get("workspace_direct")
    if not (isinstance(here, dict) and isinstance(there, dict)):
        return None
    if not (source.get("workspace_pack") and target.get("workspace_pack")):
        return None
    zone = here.get("zone")
    if not zone or zone != there.get("zone") or not here.get("address"):
        return None
    if not isinstance(here.get("fingerprint"), str):
        return None
    return here


def resumable(source: dict[str, Any], target: dict[str, Any]) -> bool:
    """两端节点都能在换机中途接着做（重取变了的文件、断点续传）。"""
    return source.get("workspace_resume") == 1 and target.get("workspace_resume") == 1


def changed_file(exc: AgentError) -> str | None:
    """节点说「源文件在复制时变化」时点名的文件：没点名（旧节点）是空串，别的错误是 None。"""
    if not (exc.detail or "").startswith(SOURCE_CHANGED):
        return None
    return (exc.detail or "").removeprefix(SOURCE_CHANGED).removeprefix("：")


def mirror_changed(exc: AgentError) -> bool:
    """带着会话状态镜像打包时变了的是不是镜像：旧节点说不出是哪个文件，按是算。"""
    name = changed_file(exc)
    return name is not None and (not name or name.startswith(".coreman-state/"))


def worth_again(exc: AgentError) -> bool:
    """这一遍从头再做可能就成：节点中途断了，或节点点名的那个文件当时正在变。"""
    return exc.code in INTERRUPTED or bool(changed_file(exc))


def revision(repo: dict[str, Any] | None) -> dict[str, Any] | None:
    """仓库描述里决定克隆结果的部分；bundle 的字节每次打包可能不同，不参与比较。"""
    return {k: v for k, v in repo.items() if k != "bundle"} if repo else None


async def transfer_chunks(
    steps: list[tuple[dict[str, Any], int]],
    read: Any,
    write: Any,
) -> None:
    """按块从源读、往目标写；写当前块的同时预读下一块，两端各自串行。"""
    if not steps:
        return
    pending = asyncio.ensure_future(read(*steps[0]))
    try:
        for index, step in enumerate(steps):
            chunk = await pending
            if index + 1 < len(steps):
                pending = asyncio.ensure_future(read(*steps[index + 1]))
            await write(*step, chunk)
    finally:
        if not pending.done():
            pending.cancel()


async def copy_files(
    bot: Bot,
    source: RelayServer,
    target: RelayServer,
    directory: str,
    cipher: Cipher | None,
    operation_id: uuid.UUID,
    *,
    occupied: bool,
    capability: dict[str, Any],
    with_state: bool = False,
    progress: Callable[[str], Awaitable[None]] | None = None,
    until: float | None = None,
) -> set[tuple[str, str]]:
    """用源目录完全覆盖目标目录（含 .git）；目标原有内容整体替换掉。

    两端都支持时，有远端的仓库由目标节点重新克隆，只复制改动、未跟踪文件和未推送的提交；
    克隆不了的仓库（没有凭证、远端不可达）退回整仓复制。

    with_state（会话状态镜像开着）且两端都报 workspace_state 时，请源节点把工作目录里的
    `.coreman-state/` 一并带走。返回镜像真的随文件到了目标的会话（后端, relay 会话 id）：
    源节点带不下、或整个会话文件夹被节点略过的不在里面。
    打包时镜像在复制途中变了（旧节点说不出是哪个文件，都按镜像算）就不带镜像重来一次，镜像不能让
    本来能成的换机失败；重来后没有会话算带到。节点中途断了、别的文件当时正在变，也从头再来，
    合起来最多 PASS_ATTEMPTS 次。
    """
    attempt = 1
    while True:
        try:
            return await copy_files_once(
                bot,
                source,
                target,
                directory,
                cipher,
                operation_id,
                occupied=occupied,
                capability=capability,
                with_state=with_state,
                progress=progress,
                until=until,
            )
        except MirrorChanged:
            log.warning("workspace_state_changed_retry", bot_id=str(bot.id))
            with_state = False
        except AgentError as exc:
            if attempt >= PASS_ATTEMPTS or not worth_again(exc):
                raise
            attempt += 1
            log.warning(
                "workspace_copy_retry", bot_id=str(bot.id), code=exc.code, detail=exc.detail
            )
            # 目标上那份没传完的可能很大，先删掉再重来（旧节点删不了，等过期清理）。
            from coreman.core.bots.workspace_delta import discard_stage

            await discard_stage(bot, target, directory, cipher, str(operation_id))
        # 重来换新的传输标识：目标暂存区里留着上一次的清单。
        operation_id = uuid.uuid4()


def carried_mirrors(manifest: list[dict[str, Any]]) -> set[tuple[str, str]]:
    """实际随换机传过去的会话镜像：清单里有它的 manifest.json 的（后端, relay 会话 id）。"""
    found: set[tuple[str, str]] = set()
    for entry in manifest:
        parts = PurePosixPath(str(entry.get("path"))).parts
        if len(parts) == 4 and parts[0] == ".coreman-state" and parts[3] == "manifest.json":
            found.add((parts[1], parts[2]))
    return found


class MirrorChanged(Exception):
    """带着会话状态镜像打包时，节点发现源文件在复制途中变了。"""


async def copy_files_once(
    bot: Bot,
    source: RelayServer,
    target: RelayServer,
    directory: str,
    cipher: Cipher | None,
    operation_id: uuid.UUID,
    *,
    occupied: bool,
    capability: dict[str, Any],
    with_state: bool = False,
    progress: Callable[[str], Awaitable[None]] | None = None,
    until: float | None = None,
) -> set[tuple[str, str]]:
    started = time.monotonic()
    deadline_at = started + SWITCH_TIMEOUT if until is None else until

    def remaining() -> dict[str, Any]:
        return {"deadline": min(MAX_DEADLINE, max(1, int(deadline_at - time.monotonic())))}

    async def report(text: str) -> None:
        if progress is not None:
            await progress(text)

    src: dict[str, Any] = {"working_dir": bot.working_dir, "bot_id": str(bot.id)}
    dst: dict[str, Any] = {
        "working_dir": directory,
        "bot_id": str(bot.id),
        "transfer_id": str(operation_id),
    }
    source_capability = await require_workspace(source, cipher)
    git_aware = bool(source_capability.get("workspace_git") and capability.get("workspace_git"))
    chunk_size = min(
        int(source_capability.get("workspace_chunk") or CHUNK_SIZE),
        int(capability.get("workspace_chunk") or CHUNK_SIZE),
        MAX_CHUNK,
    )
    if not source_capability.get("workspace_read_raw"):
        chunk_size = min(chunk_size, LEGACY_READ_CHUNK)
    route = direct_route(source_capability, capability)
    if route is not None:
        # 直连时两端按放宽后的上限导出、校验清单与压缩包。
        src = {**src, "limits": "direct"}
        dst = {**dst, "limits": "direct"}
    if (
        with_state
        and source_capability.get("workspace_state")
        and capability.get("workspace_state")
    ):
        # 两端每一步都带上：源节点导出、打包，目标节点校验清单、解包时才放行这个目录。
        src = {**src, "state_mirror": True}
        dst = {**dst, "state_mirror": True}
    log.info(
        "workspace_transfer_route",
        bot_id=str(bot.id),
        route="direct" if route else "relay",
        zone=route.get("zone") if route else None,
    )
    await report("扫描源文件清单")
    t0 = time.monotonic()
    export = await call_agent(
        source, cipher, "workspace-export", {**src, "git": git_aware, **remaining()}
    )
    export_s = time.monotonic() - t0
    cloned: list[dict[str, Any]] = []
    failed: list[str] = []
    t_clone = time.monotonic()
    for repo in export.get("repos") or []:
        try:
            await call_agent(
                target, cipher, "workspace-clone", {**dst, "repo": repo, **remaining()}
            )
        except AgentError as exc:
            log.warning("workspace_clone_failed", bot_id=str(bot.id), detail=exc.detail)
            failed.append(repo["path"])
        else:
            cloned.append(repo)
    clone_s = time.monotonic() - t_clone
    if failed:
        t1 = time.monotonic()
        export = await call_agent(
            source,
            cipher,
            "workspace-export",
            {**src, "git": True, "expand": failed, **remaining()},
        )
        export_s += time.monotonic() - t1
        again = {repo["path"]: repo for repo in export.get("repos") or []}
        if any(revision(again.get(repo["path"])) != revision(repo) for repo in cloned):
            raise ApiError(409, 409, "源文件在复制时发生变化，请重试")
    manifest = export.get("manifest")
    if not isinstance(manifest, list) or len(manifest) > (DIRECT_MAX_FILES if route else MAX_FILES):
        raise ApiError(502, 502, "源文件清单无效")
    if not capability.get("workspace_replace") and (
        occupied or any(".git" in PurePosixPath(entry["path"]).parts for entry in manifest)
    ):
        raise ApiError(409, 409, "目标运行时版本较旧，不能覆盖已有目录或复制 .git，请先升级运行时")
    t_imp = time.monotonic()
    await call_agent(
        target, cipher, "workspace-import", {**dst, "manifest": manifest, **remaining()}
    )
    import_s = time.monotonic() - t_imp
    pack_timings: dict[str, float] = {}
    raw_pack = bool(
        route is not None
        and source_capability.get("workspace_pack_raw") == 1
        and capability.get("workspace_pack_raw") == 1
    )
    try:
        if source_capability.get("workspace_pack") and capability.get("workspace_pack"):
            manifest = await transfer_pack(
                source,
                target,
                cipher,
                src,
                dst,
                manifest,
                chunk_size,
                route=route,
                extra=remaining,
                raw_pack=raw_pack,
                resume=resumable(source_capability, capability),
                timings=pack_timings,
                progress=progress,
            )
        else:
            await transfer_each_file(source, target, cipher, src, dst, manifest, chunk_size)
    except AgentError as exc:
        if src.get("state_mirror") and mirror_changed(exc):
            raise MirrorChanged from exc
        raise
    await report("校验并落位工作文件")
    t_fin = time.monotonic()
    await call_agent(
        target,
        cipher,
        "workspace-finish",
        {
            **dst,
            "manifest": manifest,
            "content": instruction_content(bot),
            "replace": True,
            "repos": cloned,
            **remaining(),
        },
    )
    finish_s = time.monotonic() - t_fin
    log.info(
        "workspace_copy_done",
        bot_id=str(bot.id),
        route="direct" if route else "relay",
        files=len(manifest),
        raw_pack=raw_pack,
        export_s=round(export_s, 1),
        clone_s=round(clone_s, 1),
        import_s=round(import_s, 1),
        pack_s=round(pack_timings.get("pack_s", 0.0), 1),
        fetch_s=round(pack_timings.get("fetch_s", 0.0), 1),
        unpack_s=round(pack_timings.get("unpack_s", 0.0), 1),
        finish_s=round(finish_s, 1),
        total_s=round(time.monotonic() - started, 1),
    )
    if export.get("state_included") is not True:
        return set()
    return carried_mirrors(manifest)


def _format_mb(nbytes: int) -> str:
    if nbytes < 1024 * 1024:
        return f"{max(1, nbytes // 1024)} KB"
    return f"{nbytes / (1024 * 1024):.1f} MB"


async def transfer_pack(
    source: RelayServer,
    target: RelayServer,
    cipher: Cipher | None,
    src: dict[str, Any],
    dst: dict[str, Any],
    manifest: list[dict[str, Any]],
    chunk_size: int,
    *,
    route: dict[str, Any] | None = None,
    extra: Callable[[], dict[str, Any]] | None = None,
    raw_pack: bool = False,
    resume: bool = False,
    timings: dict[str, float] | None = None,
    progress: Callable[[str], Awaitable[None]] | None = None,
) -> list[dict[str, Any]]:
    """两端都支持时整包传：源节点把清单里的文件打成包，按块读走或局域网直连拉取到目标，目标
    核对后按清单解开。

    `route` 是同一网络区里源节点的直连信息：包由目标节点直接从源节点拉取，平台只下发令牌
    与核对结果。拉不通且目录在中转上限之内时退回按块中转，超出上限就停下（绑定不变）。
    `raw_pack` 为真且走直连时，协商不压缩纯 tar 并省掉整包二次哈希（由解包内联逐文件核对）。

    `resume` 为真（两端都报 workspace_resume）时，直连断了从断点接着拉；不是宽容模式的打包途中
    变了的文件由源节点重取一份、删掉的去掉。返回实际传过去的清单（没有变的就是原样）。

    `extra()` 给的字段并进这里发的每一条命令（给每一步带上剩下的时限 deadline）。"""
    file_count = sum(1 for entry in manifest if "link" not in entry)
    if not file_count:
        return manifest

    def more() -> dict[str, Any]:
        return extra() if extra is not None else {}

    async def report(text: str) -> None:
        if progress is not None:
            await progress(text)

    use_raw = bool(route is not None and raw_pack)
    pack_opts: dict[str, Any] = {"compress": False, "skip_pack_hash": True} if use_raw else {}
    job = {**src, "transfer_id": dst["transfer_id"]}
    token = secrets.token_hex(32) if route else None
    try:
        await report(f"打包文件（{file_count} 项）")
        t_pack = time.monotonic()
        create: dict[str, Any] = {
            **job,
            "action": "create",
            "manifest": manifest,
            **pack_opts,
            **more(),
        }
        if token:
            create["serve_token"] = token
        if resume and not src.get("tolerant"):
            create["refresh"] = True
        packed = await call_agent(source, cipher, "workspace-pack", create)
        if timings is not None:
            timings["pack_s"] = time.monotonic() - t_pack
        if packed.get("unsettled"):
            raise AgentError(
                "Agent 未完成操作",
                code="operation_failed",
                detail=operation_detail(f"{SOURCE_CHANGED}：{packed['unsettled']}"),
            )
        size, pack_hash = packed.get("size"), packed.get("hash")
        if (
            not isinstance(size, int)
            or size <= 0
            or (not use_raw and not isinstance(pack_hash, str))
        ):
            raise ApiError(502, 502, "源文件压缩包无效")
        refreshed, gone = packed.get("refreshed") or [], packed.get("gone") or []
        moved: dict[str, Any] = {}
        if refreshed or gone:
            log.info(
                "workspace_pack_refreshed",
                bot_id=src.get("bot_id"),
                refreshed=len(refreshed),
                gone=len(gone),
            )
            moved = {"refreshed": refreshed, "gone": gone}
            latest = {entry["path"]: entry for entry in refreshed}
            manifest = [
                latest.get(entry["path"], entry) for entry in manifest if entry["path"] not in gone
            ]
        t_fetch = time.monotonic()
        if route is not None and token is not None:
            if await direct_fetch(
                source,
                target,
                cipher,
                dst,
                route,
                token,
                packed,
                manifest,
                job=job if resume else None,
                progress=progress,
            ):
                if timings is not None:
                    timings["fetch_s"] = time.monotonic() - t_fetch
                await report(f"解包文件（{file_count} 项）")
                t_unpack = time.monotonic()
                await call_agent(
                    target,
                    cipher,
                    "workspace-unpack",
                    {
                        **dst,
                        "action": "extract",
                        "size": size,
                        "hash": pack_hash,
                        **pack_opts,
                        **moved,
                        **more(),
                    },
                )
                if timings is not None:
                    timings["unpack_s"] = time.monotonic() - t_unpack
                return manifest
            log.info(
                "workspace_pack_relay_fallback",
                bot_id=src.get("bot_id"),
                size=size,
                raw_pack=use_raw,
            )

        last_report = 0.0

        async def read(_: dict[str, Any], offset: int) -> dict[str, Any]:
            return await call_agent(
                source,
                cipher,
                "workspace-pack",
                {**job, "action": "read", "offset": offset, "length": chunk_size, **more()},
            )

        async def write(_: dict[str, Any], offset: int, chunk: dict[str, Any]) -> None:
            nonlocal last_report
            raw = base64.b64decode(chunk["data"], validate=True)
            if len(raw) != min(chunk_size, size - offset):
                raise ApiError(502, 502, "文件传输校验失败")
            await call_agent(
                target,
                cipher,
                "workspace-unpack",
                {**dst, "action": "write", "offset": offset, "data": chunk["data"], **more()},
            )
            now_mono = time.monotonic()
            if progress is not None and now_mono - last_report >= PROGRESS_THROTTLE_SECONDS:
                last_report = now_mono
                await progress(f"传输中（{_format_mb(offset + len(raw))} / {_format_mb(size)}）")

        steps: list[tuple[dict[str, Any], int]] = [
            ({}, offset) for offset in range(0, size, chunk_size)
        ]
        await transfer_chunks(steps, read, write)
        if timings is not None:
            timings["fetch_s"] = time.monotonic() - t_fetch
        await report(f"解包文件（{file_count} 项）")
        t_unpack = time.monotonic()
        await call_agent(
            target,
            cipher,
            "workspace-unpack",
            {
                **dst,
                "action": "extract",
                "size": size,
                "hash": pack_hash,
                **pack_opts,
                **moved,
                **more(),
            },
        )
        if timings is not None:
            timings["unpack_s"] = time.monotonic() - t_unpack
        return manifest
    finally:
        # 源节点的暂存压缩包用完就删；删不掉也会被过期清理扫掉，不影响结果。
        with contextlib.suppress(AgentError, TimeoutError):
            await call_agent(
                source, cipher, "workspace-pack", {**job, "action": "remove", **more()}
            )


def within_relay_limits(manifest: list[dict[str, Any]]) -> bool:
    total = sum(int(entry.get("size") or 0) for entry in manifest if "link" not in entry)
    return len(manifest) <= MAX_FILES and total <= MAX_TOTAL


async def direct_fetch(
    source: RelayServer,
    target: RelayServer,
    cipher: Cipher | None,
    dst: dict[str, Any],
    route: dict[str, Any],
    token: str,
    packed: dict[str, Any],
    manifest: list[dict[str, Any]],
    *,
    job: dict[str, Any] | None = None,
    progress: Callable[[str], Awaitable[None]] | None = None,
) -> bool:
    """让目标节点直接从源节点拉压缩包；拉齐返回 True。拉不通时目录在中转上限之内返回 False
    （调用方接着按块从头中转），否则抛出。

    `job`（源节点打包命令的公共字段，两端都能续传时才给）：拉到一半断了，请源节点把包重新开放、
    目标节点从断点接着拉。两端都没重启过、这一次又一点没多拉到的，是网络不通，不再试。"""
    problem: str | None = "源节点没能开启局域网下载口"
    if packed.get("served"):
        best = 0
        for attempt in range(FETCH_RESUMES + 1):
            problem, received, restarted = await run_direct_fetch(
                target,
                cipher,
                dst,
                route,
                token,
                int(packed["size"]),
                keep=job is not None,
                resume=attempt > 0,
                progress=progress,
            )
            if problem is None:
                return True
            if job is None or attempt == FETCH_RESUMES:
                break
            try:
                served = await call_agent(
                    source,
                    cipher,
                    "workspace-pack",
                    {**job, "action": "serve", "serve_token": token},
                )
            except AgentError:
                break
            stuck = served.get("known") and not restarted and received <= best
            if not served.get("served") or stuck:
                break
            best = max(best, received)
            log.info("workspace_direct_resumed", detail=problem, received=received)
    log.warning(
        "workspace_direct_failed",
        source=str(source.id),
        target=str(target.id),
        zone=route.get("zone"),
        detail=problem,
    )
    if within_relay_limits(manifest):
        return False
    raise ApiError(
        502,
        502,
        f"局域网直连传输失败（{problem}），工作目录又超过经平台中转的上限（5 万个文件或 4G），"
        "原绑定已保留；请确认两台节点在同一网络、源节点的直连端口已放行后重试",
    )


async def run_direct_fetch(
    target: RelayServer,
    cipher: Cipher | None,
    dst: dict[str, Any],
    route: dict[str, Any],
    token: str,
    size: int,
    *,
    keep: bool = False,
    resume: bool = False,
    progress: Callable[[str], Awaitable[None]] | None = None,
) -> tuple[str | None, int, bool]:
    """启动目标节点的后台拉取并等它结束；返回（失败原因，成功是 None；拉到了多少字节；目标节点
    是不是途中重启过）。卡住不动时直接抛出：后台还在写同一个文件，不能接着按块中转。"""
    try:
        await call_agent(
            target,
            cipher,
            "workspace-unpack",
            {
                **dst,
                "action": "fetch",
                "address": route["address"],
                "fingerprint": route["fingerprint"],
                "token": token,
                "size": size,
                **({"keep": True, "resume": resume} if keep else {}),
            },
        )
    except AgentError as exc:
        return exc.detail or "目标节点没能开始拉取", 0, False
    received: object = -1
    moved_at = asyncio.get_running_loop().time()
    last_report = 0.0
    while True:
        await asyncio.sleep(DIRECT_POLL_SECONDS)
        state = await call_agent(
            target, cipher, "workspace-unpack", {**dst, "action": "fetch-status"}
        )
        if state.get("done"):
            return None, size, False
        if state.get("error"):
            got = max(int(state.get("received") or 0), received if isinstance(received, int) else 0)
            return str(state["error"])[:200], got, state.get("restarted") is True
        now = asyncio.get_running_loop().time()
        if state.get("received") != received:
            received, moved_at = state.get("received"), now
            if (
                progress is not None
                and isinstance(received, int)
                and now - last_report >= PROGRESS_THROTTLE_SECONDS
            ):
                last_report = now
                await progress(f"局域网直连传输中（{_format_mb(received)} / {_format_mb(size)}）")
        elif now - moved_at > DIRECT_STALL_SECONDS:
            raise ApiError(
                502,
                502,
                "局域网直连传输卡住超过 2 分钟，原绑定已保留；请确认两台节点之间的网络后重试",
            )


async def transfer_each_file(
    source: RelayServer,
    target: RelayServer,
    cipher: Cipher | None,
    src: dict[str, Any],
    dst: dict[str, Any],
    manifest: list[dict[str, Any]],
    chunk_size: int,
) -> None:
    """旧运行时：逐个文件按块读、写。"""
    steps: list[tuple[dict[str, Any], int]] = []
    for entry in manifest:
        if "link" in entry:
            continue
        size = entry["size"]
        if not isinstance(size, int) or size < 0:
            raise ApiError(502, 502, "源文件大小无效")
        # Empty files also need creation in staging.
        steps += [(entry, offset) for offset in range(0, max(size, 1), chunk_size)]
    digests: dict[str, Any] = {}

    async def read(entry: dict[str, Any], offset: int) -> dict[str, Any]:
        return await call_agent(
            source,
            cipher,
            "workspace-read",
            {
                **src,
                "transfer_id": dst["transfer_id"],
                "path": entry["path"],
                "offset": offset,
                "length": chunk_size,
            },
        )

    async def write(entry: dict[str, Any], offset: int, chunk: dict[str, Any]) -> None:
        raw = base64.b64decode(chunk["data"], validate=True)
        size = entry["size"]
        if len(raw) != min(chunk_size, size - offset) or chunk["hash"] != entry["hash"]:
            raise ApiError(409, 409, "源文件在复制时发生变化，请重试")
        digest = digests.setdefault(entry["path"], hashlib.sha256())
        digest.update(raw)
        await call_agent(
            target,
            cipher,
            "workspace-import",
            {**dst, "path": entry["path"], "offset": offset, "data": chunk["data"]},
        )
        if offset + chunk_size >= size and digest.hexdigest() != entry["hash"]:
            raise ApiError(502, 502, "文件传输校验失败")

    await transfer_chunks(steps, read, write)


async def copy_sessions(
    session: AsyncSession,
    bot: Bot,
    source: RelayServer,
    target: RelayServer,
    source_dir: str,
    target_dir: str,
    cipher: Cipher | None,
    progress: Callable[[int, int], Awaitable[None]] | None = None,
    *,
    mirror_visible: bool = False,
    carried: set[tuple[str, str]] | None = None,
    only: set[uuid.UUID] | None = None,
    stored: set[uuid.UUID] | None = None,
    budget: float = SESSION_COPY_TIMEOUT,
) -> set[uuid.UUID]:
    """把会话文件搬到目标运行时，返回搬成功的 relay 会话；搬不了的由调用方改为文本续接。

    mirror_visible：目标看得到这份工作目录里的会话状态镜像（同一份目录，或镜像已随文件搬过去）。
    这时先问源节点哪些会话的镜像与原生文件一致，再问目标节点其中哪些它打得开（available），两边都
    认可的不用再搬，直接算带到了：目标节点下一轮开始前会从镜像恢复。哪一端问不到或回得不像样，
    一个都不跳过。
    carried：镜像随文件搬过去时，实际带到目标的会话（后端, 会话 id）；只有同时在这里的才跳过
    （节点会整个略过有问题的会话文件夹）。None 表示目标直接看得到源这份目录（同一份目录或共享盘）。

    只做同后端：Claude → Claude 搬对话记录，Codex → Codex 搬 thread 的 rollout 与绑定（Codex
    凭 rollout 自行补上本机状态库），OpenCode → OpenCode 搬导出的会话与绑定（目标机驱动导入）。
    两端都要报对应能力位，老节点不报就全部文本续接。
    尽力而为，失败不影响换机。`progress(已完成, 总数)` 在每个会话搬完后调用。
    only：只搬这几个 relay 会话（只改绑定之后接手单个会话、换运行时跳过还没接过来的会话时用）；
    给了就不读库，`session` 用不到；给的是空集合时什么都不搬。
    stored：最近一轮已经存进对象存储、目标节点会取的会话（见 `session_states.latest_on`），源节点
    也认可就不用搬。
    budget：整个过程的时限（秒）。
    """
    provider = source.model_provider
    if provider not in SESSION_CAPABILITY or target.model_provider != provider:
        return set()
    if only is None:
        all_rows = [
            row for row in await sessions.list_for_bot(session, bot.id) if row.backend == provider
        ]
        active_api = await active_client_session_keys(
            session, bot.id, (row.session_key for row in all_rows)
        )
        rows = [
            row
            for row in all_rows
            if not row.session_key.startswith(CLIENT_SESSION_PREFIX)
            or row.session_key in active_api
        ]
        ids = [row.relay_session_id for row in rows]
    else:
        ids = sorted(only)
    if not ids:
        return set()
    copied: set[uuid.UUID] = set()
    transfer_id = str(uuid.uuid4())
    try:
        async with asyncio.timeout(budget):
            copied |= await stored_current(
                bot, source, source_dir, set(ids) & (stored or set()), cipher
            )
            wanted = [str(sid) for sid in ids if sid not in copied]
            if not wanted:
                return copied
            pings = [await call_agent(relay, cipher, "ping") for relay in (source, target)]
            if mirror_visible and all(
                ping.get("session_mirror") == 1 and ping.get("workspace_state") == 1
                for ping in pings
            ):
                try:
                    status = await call_agent(
                        source,
                        cipher,
                        "session-mirror-status",
                        {"working_dir": source_dir, "bot_id": str(bot.id), "sessions": wanted},
                    )
                    reported = status.get("current")
                    if not isinstance(reported, list):
                        raise ValueError("镜像状态无效")
                    candidates = [
                        sid
                        for sid in wanted
                        if sid in reported and (carried is None or (provider, sid) in carried)
                    ]
                    current: set[str] = set()
                    if candidates:
                        # 目标也要打得开这份镜像（共享盘上两台节点用户不同时打不开）：文件此时
                        # 已落到目标，问它自己。
                        answer = await call_agent(
                            target,
                            cipher,
                            "session-mirror-status",
                            {
                                "working_dir": target_dir,
                                "bot_id": str(bot.id),
                                "sessions": candidates,
                            },
                        )
                        readable = answer.get("available")
                        if not isinstance(readable, list):
                            raise ValueError("镜像状态无效")
                        current = {sid for sid in candidates if sid in readable}
                except (AgentError, ValueError) as exc:
                    # 哪一端问不到、回得不像样：一个都不跳过，照旧逐个搬。
                    log.warning(
                        "session_mirror_status_failed",
                        bot_id=str(bot.id),
                        error=type(exc).__name__,
                        **({"code": exc.code} if isinstance(exc, AgentError) else {}),
                    )
                else:
                    copied |= {uuid.UUID(sid) for sid in current}
                    wanted = [sid for sid in wanted if sid not in current]
            if not wanted or any(ping.get(SESSION_CAPABILITY[provider]) != 1 for ping in pings):
                return copied
            listing = await call_agent(
                source,
                cipher,
                "session-export",
                {
                    "working_dir": source_dir,
                    "bot_id": str(bot.id),
                    "sessions": wanted,
                    # 开发模式的 Claude 会话记录按 worktree 路径存：目标认得这个区域才导出。
                    "worktree": pings[1].get("session_worktree") == 1,
                },
            )
            if listing.get("skipped"):
                # 超过单会话上限的不搬（如几百 MB 的长会话），它们首轮改为文本续接。
                log.warning(
                    "session_copy_oversized",
                    bot_id=str(bot.id),
                    sessions=[item.get("session") for item in listing["skipped"]],
                )
            grouped: dict[str, list[dict[str, Any]]] = {}
            for item in listing.get("files") or []:
                # 老节点不报 session，Claude 的路径以会话 id 开头。
                sid = item.get("session") or str(item["path"]).split("/", 1)[0].removesuffix(
                    ".jsonl"
                )
                grouped.setdefault(sid, []).append(item)
            limit = asyncio.Semaphore(SESSION_COPY_CONCURRENCY)

            async def one(sid: str, items: list[dict[str, Any]]) -> str | None:
                async with limit:
                    try:
                        await copy_session_files(
                            bot, source, target, source_dir, target_dir, cipher, transfer_id, items
                        )
                    except (AgentError, ApiError, ValueError, KeyError) as exc:
                        log.warning(
                            "session_copy_failed",
                            bot_id=str(bot.id),
                            **failure_fields(exc),
                            detail=getattr(exc, "detail", None),
                        )
                        return None
                    return sid

            # 进度回调会提交数据库会话，只在这一个协程里调，不进并行的搬运协程。
            jobs = [asyncio.ensure_future(one(sid, items)) for sid, items in grouped.items()]
            try:
                for done, finished in enumerate(asyncio.as_completed(jobs), 1):
                    sid = await finished
                    if sid is not None:
                        copied.add(uuid.UUID(sid))
                    if progress is not None:
                        await progress(done, len(jobs))
            finally:
                for job in jobs:
                    job.cancel()
    except (AgentError, ApiError, TimeoutError, ValueError, KeyError) as exc:
        log.warning("session_copy_skipped", bot_id=str(bot.id), **failure_fields(exc))
    return copied


async def stored_current(
    bot: Bot,
    source: RelayServer,
    source_dir: str,
    wanted: set[uuid.UUID],
    cipher: Cipher | None,
) -> set[uuid.UUID]:
    """`wanted`（平台记着最近一轮已存进对象存储的会话）里，源节点也说存的与它的原生文件一致的。
    源节点连不上时按平台记的算：存的就是最近一轮结束时的样子。"""
    if not wanted:
        return set()
    try:
        status = await call_agent(
            source,
            cipher,
            "session-mirror-status",
            {
                "working_dir": source_dir,
                "bot_id": str(bot.id),
                "sessions": sorted(str(sid) for sid in wanted)[:500],
                "stored": True,
            },
        )
    except AgentError as exc:
        log.info("session_store_status_failed", bot_id=str(bot.id), code=exc.code)
        return set(wanted) if exc.code in {OFFLINE, *INTERRUPTED} else set()
    current = status.get("current")
    if not isinstance(current, list):
        return set()
    return {sid for sid in wanted if str(sid) in current}


async def mirrored_on_both(
    bot: Bot,
    source: RelayServer,
    target: RelayServer,
    source_dir: str,
    target_dir: str,
    wanted: set[uuid.UUID],
    cipher: Cipher | None,
    stored: set[uuid.UUID] | None = None,
) -> set[uuid.UUID]:
    """`wanted` 里两头节点都认可镜像的会话：源节点说镜像与它的原生文件一致、镜像本身完好
    （current），目标节点说这份镜像它打得开、恢复不会被拒（available）。与换机时「不用逐个搬」
    用的是同一条判断。哪一头回得不像样都算一个也没有；连不上抛 `AgentError`。
    `stored` 里的（见 `copy_sessions`）只问源节点，不看工作目录里的镜像。"""
    found = await stored_current(bot, source, source_dir, wanted & (stored or set()), cipher)
    ids = sorted(str(sid) for sid in wanted - found)
    if not ids:
        return found
    status = await call_agent(
        source,
        cipher,
        "session-mirror-status",
        {"working_dir": source_dir, "bot_id": str(bot.id), "sessions": ids},
    )
    current = status.get("current")
    if not isinstance(current, list):
        return found
    candidates = [sid for sid in ids if sid in current]
    if not candidates:
        return found
    answer = await call_agent(
        target,
        cipher,
        "session-mirror-status",
        {"working_dir": target_dir, "bot_id": str(bot.id), "sessions": candidates},
    )
    readable = answer.get("available")
    if not isinstance(readable, list):
        return found
    return found | {uuid.UUID(sid) for sid in candidates if sid in readable}


async def pending_elsewhere(
    session: AsyncSession, bot: Bot, provider: str
) -> tuple[set[uuid.UUID], dict[uuid.UUID, tuple[str, sessions.Rebound]]]:
    """这位员工这种 AI 的全部 relay 会话，以及其中只改绑定之后还没接过来、原生记录不在正要离开的
    实例上的（relay 会话 →（会话键，记号））。按库里此刻的值读（等完手上那一轮之后），只认还有效的
    记号（见 `sessions.rebound_of`）。只在调用方读到过记号时调用。"""
    rows = list(
        await session.scalars(
            select(ChatSession)
            .where(ChatSession.bot_id == bot.id, ChatSession.backend == provider)
            .execution_options(populate_existing=True)
        )
    )
    active_api = await active_client_session_keys(
        session, bot.id, (row.session_key for row in rows)
    )
    elsewhere: dict[uuid.UUID, tuple[str, sessions.Rebound]] = {}
    keep_rows = [
        row
        for row in rows
        if not row.session_key.startswith(CLIENT_SESSION_PREFIX) or row.session_key in active_api
    ]
    for row in keep_rows:
        note = sessions.rebound_of(row)
        if note is not None and note.relay_id != bot.relay_server_id:
            elsewhere[row.relay_session_id] = (row.session_key, note)
    return {row.relay_session_id for row in keep_rows}, elsewhere


async def fetch_rebound(
    session: AsyncSession,
    bot: Bot,
    target: RelayServer,
    target_dir: str,
    cipher: Cipher | None,
    *,
    pending: dict[uuid.UUID, tuple[str, sessions.Rebound]],
    budget: float,
) -> dict[uuid.UUID, str]:
    """换运行时（原来的流程）时，只改绑定之后还没接过来的会话（`pending`，见 `pending_elsewhere`）：
    原生记录在记号里那个实例上，从那里搬到目标。返回原生记录已在目标上的会话（relay 会话 →
    会话键），调用方把它们算作带过去了，并在最后的事务里去掉记号。

    记号指的就是目标、目录也相同（换回原生记录所在的地方）：不用搬。目标上的目录换了路径时照样
    搬：节点按工作目录存原生会话，同一台节点上也经导出、读、导入搬一遍。实例没了、停用了、连不上、
    超时、搬不出来的都不算，与原来一样由调用方改为文字续接。`budget` 是整个过程的时限（秒），
    一个实例最多等 `rebind.CATCH_UP_SECONDS`。不持有员工行锁时调用。
    """
    from coreman.core.bots import rebind

    found: dict[uuid.UUID, str] = {}
    by_relay: dict[uuid.UUID, dict[str, dict[uuid.UUID, str]]] = {}
    for sid, (key, note) in pending.items():
        if note.relay_id == target.id and note.directory == target_dir:
            found[sid] = key
        else:
            by_relay.setdefault(note.relay_id, {}).setdefault(note.directory, {})[sid] = key
    deadline = time.monotonic() + budget
    for relay_id, directories in by_relay.items():
        source = await session.get(RelayServer, relay_id)
        if source is None or not relay_available(source):
            continue
        # 一台连不上、迟迟不回的实例不能把隔离拖到整个搬会话的时限。
        until = min(deadline, time.monotonic() + rebind.CATCH_UP_SECONDS)
        for directory, keys in directories.items():
            left = until - time.monotonic()
            if left <= 0:
                break
            copied = await copy_sessions(
                session,
                bot,
                source,
                target,
                directory,
                target_dir,
                cipher,
                only=set(keys),
                budget=left,
            )
            found.update({sid: keys[sid] for sid in copied if sid in keys})
    return found


async def copy_session_files(
    bot: Bot,
    source: RelayServer,
    target: RelayServer,
    source_dir: str,
    target_dir: str,
    cipher: Cipher | None,
    transfer_id: str,
    items: list[dict[str, Any]],
) -> None:
    steps = [
        (item, offset)
        for item in items
        for offset in range(0, max(int(item["size"]), 1), MAX_CHUNK)
    ]

    async def read(item: dict[str, Any], offset: int) -> dict[str, Any]:
        return await call_agent(
            source,
            cipher,
            "session-read",
            {
                "working_dir": source_dir,
                "bot_id": str(bot.id),
                "area": item["area"],
                "path": item["path"],
                "offset": offset,
                "length": MAX_CHUNK,
            },
        )

    async def write(item: dict[str, Any], offset: int, chunk: dict[str, Any]) -> None:
        if chunk["hash"] != item["hash"]:
            raise ApiError(409, 409, "会话文件在复制时发生变化")
        await call_agent(
            target,
            cipher,
            "session-import",
            {
                "working_dir": target_dir,
                "bot_id": str(bot.id),
                "transfer_id": transfer_id,
                "area": item["area"],
                "path": item["path"],
                "offset": offset,
                "size": item["size"],
                "hash": item["hash"],
                "data": chunk["data"],
            },
        )

    await transfer_chunks(steps, read, write)


async def prepare_assistant_directory(
    session: AsyncSession,
    bot: Bot,
    target: RelayServer,
    cipher: Cipher | None,
    *,
    directory: str,
    operation_id: uuid.UUID,
    reused: bool,
    exists: bool,
) -> tuple[str, bool, set[uuid.UUID]]:
    """助理换运行时：原目录里的东西一样不带（不导出、不克隆、不迁会话与记忆），这些都会由守护进程
    在沙箱外读写助理写过的目录。还是原来那个目录（同一节点同一路径，或共享盘上的同一份）就原样留着、
    节点上什么都不做；否则目标目录必须还不存在，建一个全新的空目录。抛出的错误由调用方走迁移失败的
    收尾：绑定不变、回到 ready、清掉迁移标记。"""
    if not reused:
        if exists:
            raise ApiError(422, 422, unsupported("换到已有内容的工作目录"))
        bot.workspace_phase = "初始化全新的工作目录"
        await session.commit()
        await call_agent(
            target,
            cipher,
            "workspace-init",
            {"working_dir": directory, "bot_id": str(bot.id), "content": instruction_content(bot)},
        )
    await session.refresh(bot, with_for_update=True)
    if bot.workspace_operation_id != operation_id:
        raise ApiError(409, 409, "迁移状态已变化，请刷新后重试")
    if inactive_assistant(bot):
        # 建目录期间放开了行锁，停用（或别的流程）趁这时开始了：不换过去。刚建的目录没人会用，
        # 登记待删；原绑定与原目录照旧，由停用流程收拾。
        if not reused:
            from coreman.core.assistants import retired_dirs

            await retired_dirs.retire(
                session, bot_id=bot.id, relay_id=target.id, working_dir=directory
            )
        raise ApiError(409, 409, ASSISTANT_NOT_ACTIVE_MESSAGE)
    await reserve_workspace(session, target.id, directory, bot_id=bot.id)
    bot.workspace_phase = "完成切换"
    return "not_transferred", reused, set()


async def prepare_switch(
    session: AsyncSession,
    bot: Bot,
    target: RelayServer,
    cipher: Cipher | None,
    *,
    mode: WorkspaceMode = "copy",
    directory: str,
    allow_stored_memory: bool = False,
    drain: bool = False,
    cancelled: asyncio.Event | None = None,
    rebound: set[uuid.UUID] | None = None,
    notes: dict[str, Any] | None = None,
    presync: bool = False,
    place: Place | None = None,
) -> tuple[str, bool, set[uuid.UUID]]:
    """Caller owns bot row lock. Intermediate commits persist fence and recovered memory.

    返回记忆状态、目标是不是原来那个目录（同一节点同一目录，或共享盘上的同一份：是的话文件
    一个没动，技能也都还在），以及会话文件已搬到目标运行时的 relay 会话。
    每一步都写进 workspace_phase 并提交，管理台据此显示进度。

    Final binding and ready state remain caller-transactional. A process crash leaves a
    durable fence; retry is allowed after the 30 minute deadline (work has a 25m timeout).

    `drain=True`（后台切换作业）：不要求员工空闲，先隔离（不再认领新任务），再等已在跑的
    这一轮结束；`cancelled` 置位时放弃。同步调用仍要求空闲，有任务在跑直接 409。

    `rebound`：调用方已经读到的、带着「原生记录还在更早的实例上」记号的会话（只改绑定之后还
    没接过来的）。搬会话那一步按库里此刻的值重读：记号仍有效、指向别的实例的不从正要离开的实例
    导出，从记号里的实例取（`fetch_rebound`）；没有就不多查也不多问。

    `notes`：调用方给一个字典，这里把换过去之后文件已经在目标目录里的技能记进
    `notes["skills_present"]`（见 workspace_delta.skills_present），调用方据此不再重装它们。
    环境跟着走的开关开着、两端节点支持时，还把没带过去的依赖目录记进 `notes["env"]`（见
    workspace_env.Outcome.left；都带到了是 None），调用方随绑定一起存到员工身上。

    `presync=True`（管理台发起的后台切换）：隔离之前先增量同步一遍，员工照常工作（见
    workspace_delta.presync）。额度引发的切换不传它：那时员工已经干不了活，一开始就隔离，改在等
    手上这一轮结束时先同步一遍（见 workspace_delta.drain_and_sync）。

    `place`：原节点断了、接着用目标上他现成的一份目录时给（见 workspace_restore）。就是共享盘上
    正在用的那一份的（`place.live`）：当共享存储办，不探测（原节点连不上），也不部署平台存的记忆
    （目录里的更新）。以前留下的：初始化之前先把工作说明与文档换成备份里的（瘦过身的旧目录里没有
    工作说明，初始化会给它写一份默认的）；记忆部署时，那里比平台存的还新的文件不动。
    """
    # 这几个模块顶层导入了本模块，反过来只能在函数里导入。
    from coreman.core.bots import workspace_delta, workspace_env, workspace_restore

    if bot.workspace_state in {"migrating", "initializing", "busy"}:
        if bot.workspace_deadline is None or bot.workspace_deadline > utcnow():
            raise ApiError(409, 409, "工作目录操作正在进行，请等待完成")
    if workspace_delta.presync_in_flight(bot):
        # 另一个切换正在预同步（还没隔离）：与隔离中的员工一样拒绝。
        raise ApiError(409, 409, "工作目录操作正在进行，请等待完成")
    if not drain:
        await memory_transfer.ensure_idle(session, bot)
    old = await session.get(RelayServer, bot.relay_server_id) if bot.relay_server_id else None
    same_directory = bool(
        old and old.runtime_node_id == target.runtime_node_id and directory == bot.working_dir
    )
    presynced = None
    # 等手上这一轮时那一遍同步等到了时限：隔离之内不再做增量，直接整包复制。
    late = False
    moves_files = drain and old is not None and not same_directory and mode == "copy"
    if presync and moves_files and old is not None:
        # 增量同步的第一遍：隔离之前做，员工照常工作（用不上时什么都不做，见 workspace_delta）。
        presynced = await workspace_delta.presync(
            session, bot, old, target, directory, cipher, cancelled=cancelled
        )
    operation_id = uuid.uuid4()
    bot.workspace_eta = None
    bot.workspace_state, bot.workspace_error = "migrating", None
    bot.workspace_phase = "等待进行中的任务结束" if drain else "检查目标目录"
    bot.workspace_operation_id = operation_id
    bot.workspace_target_relay_id, bot.workspace_target_dir = target.id, directory
    bot.workspace_deadline = utcnow() + FENCE_WINDOW
    await session.commit()
    copy_commits: list[asyncio.Future[None]] = []
    try:
        if drain:
            if moves_files and old is not None and not presync:
                presynced, late = await workspace_delta.drain_and_sync(
                    session, bot, old, target, directory, cipher, cancelled=cancelled
                )
            else:
                await memory_transfer.drain(session, bot, cancelled=cancelled)
            bot.workspace_phase = "检查目标目录"
            bot.workspace_deadline = utcnow() + FENCE_WINDOW
            await session.commit()
        async with asyncio.timeout(SWITCH_TIMEOUT) as budget:
            capability = await require_workspace(target, cipher)
            info = await call_agent(
                target,
                cipher,
                "workspace-info",
                {
                    "working_dir": directory,
                    "bot_id": str(bot.id),
                },
            )
            occupied = bool(info.get("exists") and not info.get("empty"))
            if not same_directory:
                if mode == "existing":
                    if not info.get("exists") or not claimable(info):
                        raise ApiError(409, 409, "目标目录不存在或属于其他员工，请选择复制当前文件")
                    if info.get("partial") is True:
                        # 被一遍没收尾的增量同步动过：既不是员工上次留下的样子，也不是现在的。
                        raise ApiError(
                            409,
                            409,
                            "目标目录里是一次没做完的增量同步留下的内容，不能直接使用，"
                            "请选择复制当前文件",
                        )
                elif occupied and not claimable(info):
                    raise ApiError(409, 409, "目标目录属于其他员工，不能覆盖，请选择其他目录")
                elif occupied and not old:
                    raise ApiError(409, 409, "目标目录已有内容，请明确复用本员工目录或选择新的目录")
            # 目标目录可能就是共享盘上的同一份（路径可以不同，归属标记也可能被 git clean -x 删掉），
            # 先探测：是就不复制、不重装技能，两种处理方式结果一样。限流卡片的自动切换默认就是复制。
            live = place is not None and place.live
            shared = live
            if not same_directory and old and occupied and not live:
                bot.workspace_phase = "确认是否为共享存储"
                await session.commit()
                # 只有默认会用的那个目录说明得了这两台节点的工作区是不是共用的，自选的说明不了。
                usual = directory == await planned_path(session, bot, target)
                probed = True
                try:
                    shared = await shared_directory(bot, old, target, directory, cipher)
                except AgentError as exc:
                    # 使用已有目录不复制文件，探测只决定要不要重装技能、部署记忆：原运行时离线
                    # （配合平台记忆快照换机）时看以前探明过没有，没有的按不共享处理，也不记
                    # 节点关系。
                    if mode != "existing":
                        raise ApiError(
                            502,
                            502,
                            "无法确认目标目录是否与当前目录共享，为避免误覆盖已停止换机；"
                            "请确认两端运行时在线后重试",
                        ) from exc
                    probed = False
                    if usual:
                        known = await workspace_restore.find(session, bot, target)
                        live = shared = known is not None and known.live
                if probed and usual and old.runtime_node_id and target.runtime_node_id:
                    # 记下这两台节点是不是同一份目录：自动切换据此判断换过去要不要搬文件。
                    try:
                        async with session.begin_nested():
                            await node_links.record(
                                session,
                                old.runtime_node_id,
                                target.runtime_node_id,
                                shared,
                                utcnow(),
                            )
                    except Exception:
                        log.warning("runtime_node_link_not_recorded", exc_info=True)
            if is_assistant(bot):
                return await prepare_assistant_directory(
                    session,
                    bot,
                    target,
                    cipher,
                    directory=directory,
                    operation_id=operation_id,
                    reused=same_directory or shared,
                    exists=info.get("exists") is not False,
                )
            bot.workspace_phase = "回收最新记忆"
            await session.commit()
            status = await memory_transfer.recover(
                session,
                bot,
                cipher,
                allow_stored=allow_stored_memory and mode != "copy",
            )
            await memory_transfer.require_shared_layout(session, bot, target, capability)
            bot.workspace_phase = "共享存储，跳过文件复制" if shared else COPY_PHASE
            await session.commit()  # Snapshot survives subsequent transfer failure.
            # 会话状态镜像开着时，目标看得到镜像（同一份目录，或镜像随文件搬了过去）的会话
            # 不用逐个搬。
            mirroring = await state_mirror.enabled(session)
            mirror_visible = mirroring and (same_directory or shared)
            mirrors: set[tuple[str, str]] | None = None
            if same_directory or shared or mode == "existing":
                if place is not None and not (same_directory or shared):
                    bot.workspace_phase = "恢复工作说明与文档"
                    await session.commit()
                    await workspace_restore.bring_rules(bot, target, cipher, directory, place)
                await call_agent(
                    target,
                    cipher,
                    "workspace-init",
                    {
                        "working_dir": directory,
                        "bot_id": str(bot.id),
                        "content": instruction_content(bot),
                    },
                )
            elif old:
                # 目标目录里有本员工上次留下的副本、两端节点都支持时只传有变化的文件；用不上或
                # 没做成（返回 None）照旧整包复制。能原样带走的依赖目录随这一遍走：见
                # workspace_env.sync_fenced，用不上时它就是原样调一次增量同步的那个函数。
                mirrors, env_outcome = await workspace_env.sync_fenced(
                    session,
                    bot,
                    old,
                    target,
                    directory,
                    cipher,
                    operation_id,
                    capability=capability,
                    baseline=occupied and bool(info.get("owned")) and not late,
                    presynced=presynced,
                    with_state=mirroring,
                    # 做过一遍又没做成：整包复制重新拿到完整的时限，不被那一遍用掉的时间饿着。
                    restart=lambda: budget.reschedule(
                        asyncio.get_running_loop().time() + SWITCH_TIMEOUT
                    ),
                )
                # 整包复制把目标目录整个换掉：原来留在那里的依赖目录一个都不在了。
                replaced = mirrors is None
                if mirrors is None:

                    async def copy_progress(detail: str) -> None:
                        # 整包复制的时限可能正好在提交进度时到：shield 让提交收完，避免 except
                        # 分支里再刷库时会话已损坏。
                        bot.workspace_phase = f"{COPY_PHASE}：{detail}"
                        commit = asyncio.ensure_future(session.commit())
                        copy_commits.append(commit)
                        await asyncio.shield(commit)

                    when = budget.when()
                    remaining_until = (
                        None
                        if when is None
                        else time.monotonic() + max(1.0, when - asyncio.get_running_loop().time())
                    )
                    mirrors = await copy_files(
                        bot,
                        old,
                        target,
                        directory,
                        cipher,
                        operation_id,
                        occupied=occupied,
                        capability=capability,
                        with_state=mirroring,
                        progress=copy_progress,
                        until=remaining_until,
                    )
                mirror_visible = mirroring and bool(mirrors)
                if notes is not None:
                    notes["skills_present"] = await workspace_delta.skills_present(
                        session, bot, target, directory, cipher, capability
                    )
                    if env_outcome is not None:
                        notes["env"] = env_outcome.left(replaced=replaced)
            else:
                await call_agent(
                    target,
                    cipher,
                    "workspace-init",
                    {
                        "working_dir": directory,
                        "bot_id": str(bot.id),
                        "content": instruction_content(bot),
                    },
                )
            if not live:
                bot.workspace_phase = "部署并校验记忆"
                await session.commit()
                await memory_transfer.deploy(
                    session,
                    bot,
                    target,
                    cipher,
                    target_directory=directory,
                    overwrite=True,
                    keep_newer=mode == "existing",
                )
            carried: set[uuid.UUID] = set()
            fetched: dict[uuid.UUID, str] = {}
            if old is not None:
                bot.workspace_phase = "迁移会话记录"
                await session.commit()

                async def report(done: int, total: int) -> None:
                    bot.workspace_phase = f"迁移会话记录（{done}/{total}）"
                    await session.commit()

                copy_started = time.monotonic()
                # 还没接过来的会话不从正要离开的实例导出：那里至多是一份更旧的副本。
                only: set[uuid.UUID] | None = None
                elsewhere: dict[uuid.UUID, tuple[str, sessions.Rebound]] = {}
                if rebound:
                    every, elsewhere = await pending_elsewhere(session, bot, old.model_provider)
                    if elsewhere:
                        only = every - set(elsewhere)
                carried = await copy_sessions(
                    session,
                    bot,
                    old,
                    target,
                    bot.working_dir,
                    directory,
                    cipher,
                    report,
                    mirror_visible=mirror_visible,
                    carried=mirrors,
                    only=only,
                    stored=await session_states.latest_on(session, bot.id, old, target, utcnow()),
                )
                if elsewhere:
                    # 同一个时限之内：搬会话这一步总共不超过 SESSION_COPY_TIMEOUT。
                    fetched = await fetch_rebound(
                        session,
                        bot,
                        target,
                        directory,
                        cipher,
                        pending=elsewhere,
                        budget=SESSION_COPY_TIMEOUT - (time.monotonic() - copy_started),
                    )
                    carried |= set(fetched)
            # Reacquire lock before final binding, fail closed on stale operation identity.
            await session.refresh(bot, with_for_update=True)
            if bot.workspace_operation_id != operation_id:
                raise ApiError(409, 409, "迁移状态已变化，请刷新后重试")
            await reserve_workspace(session, target.id, directory, bot_id=bot.id)
            for sid, key in fetched.items():
                # 原生记录已在目标上：与绑定同一事务去掉记号。
                await sessions.settle_rebound(
                    session, bot_id=bot.id, session_key=key, relay_session_id=sid
                )
            bot.workspace_phase = "完成切换"
            bot.workspace_eta = None
            return status, same_directory or shared, carried
    except (ApiError, AgentError, TimeoutError, ValueError, KeyError, OSError) as exc:
        for commit in copy_commits:
            with contextlib.suppress(Exception):
                await commit
        failed_phase = bot.workspace_phase
        log.warning(
            "workspace_migration_failed",
            bot_id=str(bot.id),
            phase=failed_phase,
            **failure_fields(exc),
            code=getattr(exc, "code", None),
            detail=getattr(exc, "detail", None),
        )
        await session.refresh(bot, with_for_update=True)
        if bot.workspace_operation_id != operation_id:
            raise ApiError(409, 409, "迁移状态已更新，请刷新后查看") from exc
        # 绑定和原目录都没动过，员工继续在原运行时上干活：回到 ready（任务认领只认它），
        # 原因留在 workspace_error / workspace_phase 给工作目录面板看，重试仍走切换运行时。
        # 目标预留一并释放，不然目标运行时会一直显示「有员工正在迁移过来」。
        bot.workspace_state, bot.workspace_phase = "ready", "迁移失败，原绑定已保留"
        bot.workspace_error = failure_message(exc, phase=failed_phase)
        bot.workspace_eta = None
        bot.workspace_deadline, bot.workspace_operation_id = None, None
        bot.workspace_target_relay_id, bot.workspace_target_dir = None, None
        await session.commit()
        if isinstance(exc, ApiError):
            raise
        raise ApiError(502, 502, bot.workspace_error) from exc


async def release_fence(
    session: AsyncSession, bot_id: uuid.UUID, reason: str, *, presync: bool = False
) -> bool:
    """切换作业中途没了（worker 被杀、发布重启、未预期的异常）时解除迁移隔离。

    绑定只在作业最后一个事务里改，中途断掉时员工仍在原运行时上：回到 ready 让任务照常认领，
    原因留给工作目录面板。不在迁移中的不动。返回是否解除了。

    `presync`：断掉的是会做预同步的作业（管理台发起的后台切换；同一个员工同时只会有一个）。
    只有它、或者预同步的时限已经过了，才把「预同步」那句进度换掉；别的作业（如限流卡片的切换被
    拒绝后出了错）不碰正在预同步的那一个。
    """
    from coreman.core.bots.workspace_delta import PRESYNC_PHASE

    bot = await session.get(Bot, bot_id, with_for_update=True, populate_existing=True)
    if (
        bot is not None
        and bot.workspace_state == "ready"
        and (bot.workspace_phase or "").startswith(PRESYNC_PHASE)
    ):
        expired = bot.workspace_deadline is None or bot.workspace_deadline <= utcnow()
        if presync or expired:
            # 断在增量同步的第一遍：那时还没隔离，只把「预同步」这句进度换掉。
            bot.workspace_phase, bot.workspace_error = "切换中断，原绑定已保留", reason
            bot.workspace_deadline = None
        return False
    if bot is None or bot.workspace_state != "migrating":
        return False
    bot.workspace_state, bot.workspace_phase = "ready", "切换中断，原绑定已保留"
    bot.workspace_error = reason
    bot.workspace_eta = None
    bot.workspace_deadline, bot.workspace_operation_id = None, None
    bot.workspace_target_relay_id, bot.workspace_target_dir = None, None
    return True
