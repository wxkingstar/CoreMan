"""换运行时时环境跟着走（平台一侧）：工作目录里的依赖目录。

换运行时默认不带依赖目录（`node_modules`、Python 虚拟环境）。设置项 `workspace_env_carry` 为
`on`、两端节点的心跳都声明 `workspace_env_v1`、`ping` 都报 `workspace_env` 时：

- 先问源节点工作目录里有哪些依赖目录，再问目标节点它那边的情况（`ask`）。两端的系统、CPU
  架构、C 库相同，工作目录的绝对路径相同，（虚拟环境）解释器也是同一个：这个依赖目录可以随增量
  同步原样带走（`decide`）。
- 带走是增量同步的一个参数（`carry`）。预同步那一遍在隔离之外，能带的都带；隔离之内的那一遍
  只带预同步带过的，和合计不超过 `FENCED_MAX_*` 的小目录——不让依赖目录把隔离时间拖长。
  带着依赖目录的一遍没做成，就不带再做一遍（`sync_fenced`）。
- 没带过去的记下来（`Outcome.left`），由调用方随绑定一起存到员工身上，员工在自己的轮次里重装。

平台和节点都不执行包管理器：清单与锁文件是员工写的，替它在没有人看着的时候安装，等于让工作
目录里的文件借守护进程的权限执行。个人助理不走这条路。节点一侧见 runtime_daemon/envsync.py。

对节点的调用一律经 `transfer.node_call`，不在这里另外导入 `call_agent`（理由见 workspace_delta）。
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants.records import is_assistant
from coreman.core.bots import workspace_delta
from coreman.core.bots import workspace_transfer as transfer
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, RelayServer, RuntimeNode, Setting
from coreman.core.errors import ApiError
from coreman.core.logging import get_logger
from coreman.core.relay.agent_client import AgentError

log = get_logger(__name__)

SETTING_KEY = "workspace_env_carry"
# 节点 ping 里的能力位（换机时现问，按实例）；心跳里对应的是 workspace_env_v1。
PING_CAPABILITY = "workspace_env"
RUNTIME_CAPABILITY = "workspace_env_v1"
# 问两端节点（找依赖目录、核对目标）总共最多等这么久；问不到就和没有这项功能时一样。
ASK_SECONDS = 30
# 隔离之内带走的依赖目录合计不超过这么多；超过的（预同步已经带过的除外）不带。
FENCED_MAX_FILES = 20000
FENCED_MAX_BYTES = 512 * 1024 * 1024
# 预同步带走的依赖目录合计不超过整次迁移上限的这一部分，给别的文件留出余量。
PRESYNC_SHARE = 0.5
# 直连时整次迁移的大小上限，与节点一致（runtime_daemon/workspace.py 的 DIRECT_MAX_TOTAL）。
DIRECT_MAX_TOTAL = 32 * 1024**3
MAX_ENTRIES = 50
MAX_PATH = 400
# 没带过去的依赖目录最多记这么多个，再多只记个数。
MAX_NOTE_PATHS = 20
KINDS = {"node_modules": "node", ".venv": "python", "venv": "python"}
LOCKS = {"npm": "package-lock.json", "pnpm": "pnpm-lock.yaml", "uv": "uv.lock"}
REQUIREMENTS = re.compile(r"requirements[A-Za-z0-9._-]{0,60}\.txt")


@dataclass(frozen=True)
class Entry:
    """源目录里的一个依赖目录。"""

    path: str
    kind: str  # node / python
    manager: str | None  # 旁边的锁文件是哪种包管理器的：npm / pnpm / uv / pip
    lock: str | None
    files: int | None  # 里面有多少项；太大没数完的为 None
    size: int | None
    interpreter: str | None = None  # 虚拟环境的 bin/python 指向的解释器路径
    real: str | None = None  # 那个路径在源节点上的真实路径


@dataclass(frozen=True)
class EnvPlan:
    """两端节点的回答，和据此算出的结论。"""

    entries: tuple[Entry, ...]
    eligible: tuple[str, ...]  # 条件都满足、可以原样带走的（还没按大小筛）
    present: frozenset[str]  # 目标目录里原来就有的
    truncated: bool  # 源节点没看全（依赖目录太多，或到了时限）


@dataclass(frozen=True)
class Outcome:
    """一次切换里依赖目录的结局。"""

    plan: EnvPlan
    carried: tuple[str, ...]  # 随最后一遍增量同步带到了目标
    attempted: tuple[str, ...]  # 带了但那一遍没做成（目标上可能留着半截）

    def left(self, *, replaced: bool) -> dict[str, Any] | None:
        """没带过去的依赖目录；都带到了返回 None。`replaced`：这次最后走的是整包复制（目标
        目录整个换掉了，原来的依赖目录一个都不在了）。

        每项的 `state`：`missing` 目标上没有；`stale` 目标上有一份以前留下的、或这次没带完的。
        """
        items = []
        for entry in self.plan.entries:
            if entry.path in self.carried:
                continue
            there = not replaced and (
                entry.path in self.plan.present or entry.path in self.attempted
            )
            items.append(
                {
                    "path": entry.path,
                    "manager": entry.manager,
                    "lock": entry.lock,
                    "state": "stale" if there else "missing",
                }
            )
        if not items and not self.plan.truncated:
            return None
        return {
            "left": items[:MAX_NOTE_PATHS],
            "more": max(0, len(items) - MAX_NOTE_PATHS),
            "truncated": self.plan.truncated,
        }


async def enabled(session: AsyncSession) -> bool:
    """全平台开关，直接读库：换运行时是低频流程，改了立刻生效。"""
    row = await session.get(Setting, SETTING_KEY, populate_existing=True)
    return row is not None and row.value == "on"


def node_capable(node: RuntimeNode | None, backend: str) -> bool:
    """这台节点上的这种后端有没有声明 `workspace_env_v1`（心跳里的，不用连节点）。"""
    capability = ((node.capabilities if node else None) or {}).get(backend) or {}
    return isinstance(capability, dict) and capability.get(RUNTIME_CAPABILITY) is True


async def wanted(session: AsyncSession, bot: Bot, source: RelayServer, target: RelayServer) -> bool:
    """只看库里的条件：不是个人助理、开关开着、两端节点的心跳都声明了这项能力。

    任何一条不满足就不为这件事多连一次节点——发给节点的命令和没有这项功能时完全一样。
    """
    if is_assistant(bot) or not await enabled(session):
        return False
    for relay in (source, target):
        node = (
            await session.get(RuntimeNode, relay.runtime_node_id) if relay.runtime_node_id else None
        )
        if not node_capable(node, relay.model_provider):
            return False
    return True


def supported(source: dict[str, Any], target: dict[str, Any]) -> bool:
    return all(ping.get(PING_CAPABILITY) == 1 for ping in (source, target))


def same_platform(source: dict[str, Any], target: dict[str, Any]) -> bool:
    """两端的平台标签（系统、架构、C 库）都报了并且完全相同。"""
    a, b = source.get("platform"), target.get("platform")
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    return (
        all(isinstance(tag.get(key), str) for tag in (a, b) for key in ("os", "arch", "libc"))
        and bool(a["os"] and a["arch"])
        and all(a[key] == b[key] for key in ("os", "arch", "libc"))
    )


def clean_entries(raw: object) -> list[Entry]:
    """节点回传的清单只留认得的字段与类型，别的丢掉：里面的名字出自员工写得到的目录，节点本身
    也可能出错。"""
    result: dict[str, Entry] = {}
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        path = item.get("path")
        if not isinstance(path, str) or not 0 < len(path) <= MAX_PATH or path in result:
            continue
        parts = path.split("/")
        if any(part in ("", ".", "..") for part in parts) or parts[-1] not in KINDS:
            continue
        manager, lock = item.get("manager"), item.get("lock")
        known = isinstance(lock, str) and (
            (manager == "pip" and bool(REQUIREMENTS.fullmatch(lock)))
            or (isinstance(manager, str) and LOCKS.get(manager) == lock)
        )
        files, size = item.get("files"), item.get("bytes")
        counted = item.get("capped") is not True and all(
            type(value) is int and value >= 0 for value in (files, size)
        )
        interpreter, real = item.get("interpreter"), item.get("real")
        linked = all(
            isinstance(value, str) and value.startswith("/") and len(value) <= MAX_PATH
            for value in (interpreter, real)
        )
        result[path] = Entry(
            path=path,
            kind=KINDS[parts[-1]],
            manager=manager if known else None,
            lock=lock if known else None,
            files=files if counted else None,
            size=size if counted else None,
            interpreter=interpreter if linked else None,
            real=real if linked else None,
        )
        if len(result) >= MAX_ENTRIES:
            break
    return list(result.values())


def decide(
    entries: Iterable[Entry],
    *,
    same_platform: bool,
    same_root: bool,
    interpreters: dict[str, str],
) -> tuple[str, ...]:
    """哪些依赖目录可以原样带走。

    系统、架构、C 库相同（`same_platform`）并且两端工作目录的绝对路径相同（`same_root`）才考虑；
    太大没数完的不带；虚拟环境还要求目标节点上那个解释器路径存在、指向的是同一个可执行文件
    （`interpreters` 是目标节点对各解释器路径的回答：真实路径）。
    """
    if not (same_platform and same_root):
        return ()
    carry = []
    for entry in entries:
        if entry.files is None or entry.size is None:
            continue
        if entry.kind == "python" and (
            not entry.interpreter
            or not entry.real
            or interpreters.get(entry.interpreter) != entry.real
        ):
            continue
        carry.append(entry.path)
    return tuple(carry)


def within(
    plan: EnvPlan, max_files: float, max_bytes: float, skip: Iterable[str] = ()
) -> tuple[str, ...]:
    """从能带的里面挑，合计不超过上限：从小的挑起，放不下的跳过。`skip` 里的不算也不挑。"""
    skipped = set(skip)
    sizes = {entry.path: entry for entry in plan.entries}
    chosen, files, size = [], 0, 0
    for path in sorted(plan.eligible, key=lambda p: (sizes[p].files or 0, p)):
        entry = sizes[path]
        if path in skipped or entry.files is None or entry.size is None:
            continue
        if files + entry.files > max_files or size + entry.size > max_bytes:
            continue
        chosen.append(path)
        files, size = files + entry.files, size + entry.size
    return tuple(path for path in plan.eligible if path in chosen)


def presync_carry(plan: EnvPlan, *, direct: bool) -> tuple[str, ...]:
    """预同步那一遍带哪些：在隔离之外，能带的都带，只是合计不超过整次迁移上限的一部分。"""
    files = transfer.DIRECT_MAX_FILES if direct else transfer.MAX_FILES
    size = DIRECT_MAX_TOTAL if direct else transfer.MAX_TOTAL
    return within(plan, files * PRESYNC_SHARE, size * PRESYNC_SHARE)


async def ask(
    bot: Bot,
    source: RelayServer,
    target: RelayServer,
    directory: str,
    cipher: Cipher | None,
    *,
    source_ping: dict[str, Any],
    target_ping: dict[str, Any],
) -> EnvPlan | None:
    """问源节点有哪些依赖目录、问目标节点它那边的情况。只读，不改任何东西，不用数据库会话。

    任一端不报 `workspace_env`、问不到、超时、答得不像样：返回 None（和没有这项功能时一样）。
    """
    if not supported(source_ping, target_ping):
        return None
    base = {"bot_id": str(bot.id)}
    try:
        async with asyncio.timeout(ASK_SECONDS):
            scanned = await transfer.node_call(
                source,
                cipher,
                "workspace-env",
                {"working_dir": bot.working_dir, **base, "action": "scan"},
            )
            entries = clean_entries(scanned.get("entries"))
            truncated = scanned.get("truncated") is True
            if not entries:
                # 没有依赖目录：不用问目标。
                return EnvPlan((), (), frozenset(), truncated)
            interpreters = sorted({e.interpreter for e in entries if e.interpreter})
            probe = {
                "working_dir": directory,
                **base,
                "action": "probe",
                "paths": [entry.path for entry in entries],
            }
            try:
                probed = await transfer.node_call(
                    target, cipher, "workspace-env", {**probe, "interpreters": interpreters}
                )
            except AgentError:
                if not interpreters:
                    raise
                # 目标不接受其中某个解释器路径：不问解释器再问一次，虚拟环境经 decide 落选，
                # node_modules 仍可带。
                probed = await transfer.node_call(
                    target, cipher, "workspace-env", {**probe, "interpreters": []}
                )
    except (AgentError, ApiError, TimeoutError) as exc:
        log.info(
            "workspace_env_skipped",
            bot_id=str(bot.id),
            error=type(exc).__name__,
            detail=getattr(exc, "detail", None),
        )
        return None
    here, there = scanned.get("root"), probed.get("root")
    answer, present = probed.get("interpreters"), probed.get("present")
    found = (
        {key: value for key, value in answer.items() if isinstance(value, str)}
        if isinstance(answer, dict)
        else {}
    )
    known = {entry.path for entry in entries}
    eligible = decide(
        entries,
        same_platform=same_platform(source_ping, target_ping),
        # 两个节点各自报的、解析过链接的绝对路径：虚拟环境和不少包里写死了它。
        same_root=isinstance(here, str) and bool(here) and here == there,
        interpreters=found,
    )
    return EnvPlan(
        entries=tuple(entries),
        eligible=eligible,
        present=frozenset(p for p in present if isinstance(p, str) and p in known)
        if isinstance(present, list)
        else frozenset(),
        truncated=truncated,
    )


def fenced_carry(plan: EnvPlan, presynced: workspace_delta.Pass | None) -> tuple[str, ...]:
    """隔离之内那一遍带哪些：预同步带过的（剩下的差别很小），加上合计不超过 `FENCED_MAX_*`
    的小目录。大的、又没有预同步过的不带——不让依赖目录把隔离时间拖长。"""
    done = set(presynced.carried) if presynced is not None else set()
    small = set(within(plan, FENCED_MAX_FILES, FENCED_MAX_BYTES, skip=done))
    return tuple(path for path in plan.eligible if path in done or path in small)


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
    presynced: workspace_delta.Pass | None,
    with_state: bool,
    restart: Callable[[], None] | None = None,
) -> tuple[set[tuple[str, str]] | None, Outcome | None]:
    """隔离之后那一遍增量同步（`workspace_delta.sync_fenced`），带上可以原样带走的依赖目录。

    返回（`workspace_delta.sync_fenced` 的结果，依赖目录的结局）。用不上这项功能时后者为 None，
    前者就是原样调一次 `workspace_delta.sync_fenced`。带着依赖目录的一遍没做成时，它在同一个
    时限里不带再做一遍（见那边的说明）；还不成返回 (None, …)，调用方照旧整包复制。
    """
    args = (session, bot, source, target, directory, cipher, operation_id)
    common: dict[str, Any] = {
        "capability": capability,
        "baseline": baseline,
        "presynced": presynced,
        "with_state": with_state,
        "restart": restart,
    }
    plan: EnvPlan | None = None
    if capability.get(PING_CAPABILITY) == 1 and await wanted(session, bot, source, target):
        try:
            source_ping = await transfer.require_workspace(source, cipher)
        except (AgentError, ApiError):
            source_ping = {}
        plan = await ask(
            bot, source, target, directory, cipher, source_ping=source_ping, target_ping=capability
        )
    if plan is None:
        return await workspace_delta.sync_fenced(*args, **common), None
    carry = fenced_carry(plan, presynced)
    report: dict[str, Any] = {}
    synced = await workspace_delta.sync_fenced(*args, **common, carry=carry, report=report)
    carried = tuple(report.get("carried", ())) if synced is not None else ()
    # 想带而没带成的：目标上可能留着带到一半的（整包复制会把它们连目录一起换掉）。
    outcome = Outcome(plan, carried=carried, attempted=tuple(p for p in carry if p not in carried))
    log.info(
        "workspace_env_decided",
        bot_id=str(bot.id),
        found=len(plan.entries),
        eligible=len(plan.eligible),
        carried=len(carried),
        attempted=len(outcome.attempted),
        truncated=plan.truncated,
    )
    return synced, outcome
