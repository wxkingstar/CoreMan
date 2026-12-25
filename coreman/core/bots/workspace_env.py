"""换运行时时环境跟着走（平台一侧）：工作目录里的依赖目录。

换运行时默认不带依赖目录（`node_modules`、Python 虚拟环境）。设置项 `workspace_env_carry` 为
`on`、两端节点的心跳都声明 `workspace_env_v1`、`ping` 都报 `workspace_env` 时：

- 先问源节点工作目录里有哪些依赖目录，再问目标节点它那边的情况（`ask`）。两端的系统、CPU
  架构、C 库相同，工作目录的绝对路径相同，（虚拟环境）解释器也是同一个：这个依赖目录可以随增量
  同步原样带走（`decide`）。
- 带走是增量同步的一个参数（`carry`）。预同步那一遍在隔离之外，能带的都带；隔离之内的那一遍
  只带合计不超过 `FENCED_MAX_*` 的（预同步带过的先挑）——不让依赖目录把隔离时间拖长；预同步
  带过、这一遍放不下的记成可能不全。带着依赖目录的一遍没做成，就不带再做一遍（`sync_fenced`）。
- 没带过去的记下来（`Outcome.left`），由调用方随绑定一起存到员工身上，员工在自己的轮次里重装。
- 名字不叫 `.venv`、`venv` 的虚拟环境节点也会报上来：它们从不带走（节点只认这几个名字），
  只记进没带过去的那一份里。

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
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants.records import is_assistant
from coreman.core.bots import workspace_delta
from coreman.core.bots import workspace_transfer as transfer
from coreman.core.chat import chat_logs
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, RelayServer, RuntimeNode, Setting
from coreman.core.errors import ApiError
from coreman.core.logging import get_logger
from coreman.core.relay.agent_client import AgentError
from coreman.core.timeutils import utcnow

log = get_logger(__name__)

SETTING_KEY = "workspace_env_carry"
# 节点 ping 里的能力位（换机时现问，按实例）；心跳里对应的是 workspace_env_v1。
PING_CAPABILITY = "workspace_env"
RUNTIME_CAPABILITY = "workspace_env_v1"
# 问两端节点（找依赖目录、核对目标）总共最多等这么久；问不到就和没有这项功能时一样。
ASK_SECONDS = 30
# 隔离之内带走的依赖目录合计不超过这么多（预同步带过的也算在里面）；超过的不带。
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
# 没带过去的依赖目录记到员工身上之后，这么久以内各会话的第一轮开头说一次。
NOTE_HOURS = 24
# 写进提示词的路径只用这些字符：名字出自员工写得到的目录（也可能出自它克隆来的仓库），别的
# 不原样放进去。
NOTE_PATH = re.compile(r"[A-Za-z0-9._@+-]+(?:/[A-Za-z0-9._@+-]+)*")
MAX_NOTE_PATH = 200
# 这次换运行时没有复制文件，用的是目标上已有的一份目录：记到员工身上的是这个（见
# `bound_note`），说的是另外一句。
NOT_COPIED: dict[str, Any] = {"old": True}
# 有锁文件时建议员工用的重装命令：由它自己在轮次里执行，平台与节点都不执行。
REINSTALL = {"npm": "npm ci", "pnpm": "pnpm install --frozen-lockfile", "uv": "uv sync --frozen"}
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
    files: int | None  # 里面有多少项；太大没数完的、换了名字的虚拟环境为 None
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

        每项的 `state`：`missing` 目标上没有；`stale` 目标上有一份以前留下的、或这次没带完的；
        `unknown` 没问过目标（换了名字的虚拟环境：增量同步不碰目标上的那一份，有没有不知道）。
        """
        items = []
        for entry in self.plan.entries:
            if entry.path in self.carried:
                continue
            there = not replaced and (
                entry.path in self.plan.present or entry.path in self.attempted
            )
            asked = replaced or standard_name(entry.path)
            items.append(
                {
                    "path": entry.path,
                    "manager": entry.manager,
                    "lock": entry.lock,
                    "state": ("stale" if there else "missing") if asked else "unknown",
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


def standard_name(path: str) -> bool:
    """这个依赖目录叫的是节点认得的名字（`node_modules`、`.venv`、`venv`）：只有它们能点名带走、
    能问目标节点在不在。"""
    return path.rsplit("/", 1)[-1] in KINDS


def clean_entries(raw: object) -> list[Entry]:
    """节点回传的清单只留认得的字段与类型，别的丢掉：里面的名字出自员工写得到的目录，节点本身
    也可能出错。换了名字的虚拟环境（节点报 `kind` 为 `python`）只留路径与锁文件。"""
    result: dict[str, Entry] = {}
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        path = item.get("path")
        if not isinstance(path, str) or not 0 < len(path) <= MAX_PATH or path in result:
            continue
        parts = path.split("/")
        named = parts[-1] in KINDS
        if any(part in ("", ".", "..") for part in parts) or not (
            named or item.get("kind") == "python"
        ):
            continue
        manager, lock = item.get("manager"), item.get("lock")
        known = isinstance(lock, str) and (
            (manager == "pip" and bool(REQUIREMENTS.fullmatch(lock)))
            or (isinstance(manager, str) and LOCKS.get(manager) == lock)
        )
        files, size = item.get("files"), item.get("bytes")
        counted = (
            named
            and item.get("capped") is not True
            and all(type(value) is int and value >= 0 for value in (files, size))
        )
        interpreter, real = item.get("interpreter"), item.get("real")
        linked = named and all(
            isinstance(value, str) and value.startswith("/") and len(value) <= MAX_PATH
            for value in (interpreter, real)
        )
        result[path] = Entry(
            path=path,
            kind=KINDS[parts[-1]] if named else "python",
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
    太大没数完的、换了名字的虚拟环境不带；虚拟环境还要求目标节点上那个解释器路径存在、指向的
    是同一个可执行文件（`interpreters` 是目标节点对各解释器路径的回答：真实路径）。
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
    with_target: bool = True,
) -> EnvPlan | None:
    """问源节点有哪些依赖目录、问目标节点它那边的情况。只读，不改任何东西，不用数据库会话。

    任一端不报 `workspace_env`、问不到、超时、答得不像样：返回 None（和没有这项功能时一样）。
    `with_target` 为假时只问源节点（反正不带、只为告诉员工有哪些）：结论里没有能带的，也不知道
    目标上有哪些。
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
            if not entries or not with_target:
                # 没有依赖目录、或这次反正不带：不用问目标。
                return EnvPlan(tuple(entries), (), frozenset(), truncated)
            interpreters = sorted({e.interpreter for e in entries if e.interpreter})
            probe = {
                "working_dir": directory,
                **base,
                "action": "probe",
                "paths": [entry.path for entry in entries if standard_name(entry.path)],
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
    """隔离之内那一遍带哪些：合计不超过 `FENCED_MAX_*`，预同步带过的先挑（要传的差别通常很小），
    再挑小目录，都从小的挑起。目标节点每一遍都要把带的目录重新列一遍、按内容算一遍哈希，所以
    预同步带过的也算在上限里：放不下的不带——不让依赖目录把隔离时间拖长。"""
    done = set(presynced.carried) if presynced is not None else set()
    sizes = {entry.path: entry for entry in plan.entries}
    again = within(plan, FENCED_MAX_FILES, FENCED_MAX_BYTES, skip=set(plan.eligible) - done)
    files = sum(sizes[path].files or 0 for path in again)
    size = sum(sizes[path].size or 0 for path in again)
    small = within(plan, FENCED_MAX_FILES - files, FENCED_MAX_BYTES - size, skip=done)
    chosen = set(again) | set(small)
    return tuple(path for path in plan.eligible if path in chosen)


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
    前者就是原样调一次 `workspace_delta.sync_fenced`（预同步带过依赖目录的除外：那时后者记下
    它们可能不全）。带着依赖目录的一遍没做成时，它不带再做一遍（见那边的说明）；还不成返回
    (None, …)，调用方照旧整包复制。增量同步本来就做不成时只问源节点，不问目标。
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
        # 增量同步做不做得成（与 workspace_delta.sync_fenced 开头同样的条件；源节点的那一条
        # 下面问过再看）：做不成就是整包复制，依赖目录反正不带，只问源节点有哪些。
        delta = (
            baseline
            and capability.get(workspace_delta.PING_CAPABILITY) == 1
            and await workspace_delta.enabled(session)
        )
        # 读完库里的条件就结束这个事务：问节点期间不留着一个空闲的事务。
        await session.commit()
        try:
            source_ping = await transfer.require_workspace(source, cipher)
        except (AgentError, ApiError):
            source_ping = {}
        else:
            # 增量同步本来也要问这一句：把回答传过去，不再问一次。
            common["source_ping"] = source_ping
        delta = delta and workspace_delta.supported(source_ping, capability)
        plan = await ask(
            bot,
            source,
            target,
            directory,
            cipher,
            source_ping=source_ping,
            target_ping=capability,
            with_target=delta,
        )
        if not delta:
            # 问源节点的这点时间不从整包复制的时限里扣：与增量同步没做成改走整包复制时一样，
            # 整包复制重新拿到完整的时限，隔离的期限跟着延长。
            bot.workspace_deadline = utcnow() + transfer.FENCE_WINDOW
            await session.commit()
            if restart is not None:
                restart()
    if plan is None:
        synced = await workspace_delta.sync_fenced(*args, **common)
        if presynced is None or not presynced.carried:
            return synced, None
        # 预同步带过依赖目录，这一遍却没法再看（问不到、开关刚关掉、节点不再支持）：目标上留着
        # 预同步那份，再没有谁管它，可能不全——记下来让员工核对。
        known = tuple(entry for entry in presynced.entries if isinstance(entry, Entry))
        return synced, Outcome(
            EnvPlan(known, (), frozenset(), False), carried=(), attempted=presynced.carried
        )
    carry = fenced_carry(plan, presynced)
    report: dict[str, Any] = {}
    synced = await workspace_delta.sync_fenced(*args, **common, carry=carry, report=report)
    carried = tuple(report.get("carried", ())) if synced is not None else ()
    # 想带而没带成的、预同步带过这一遍又放不下的：目标上可能留着带到一半的（整包复制会把它们
    # 连目录一起换掉）。
    unfinished = tuple(p for p in presynced.carried if p not in carry) if presynced else ()
    outcome = Outcome(
        plan,
        carried=carried,
        attempted=tuple(p for p in carry if p not in carried) + unfinished,
    )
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


def bound_note(
    left: dict[str, Any] | None, *, relay_id: uuid.UUID | str, directory: str, now: datetime
) -> dict[str, Any] | None:
    """`Outcome.left` 的结果记到员工身上（`bots.workspace_env_note`）的样子。

    这是写给以后的轮次看的记号，所以带着作废的依据：绑在这次换到的实例与目录上，并记下时刻。
    员工之后不在这个实例、这个目录上了（不管是哪个版本的进程换的），或过了 `NOTE_HOURS`，
    它就不再作数（见 `current_note`）。都带到了返回 None。
    """
    if left is None:
        return None
    return {**left, "relay": str(relay_id), "dir": directory, "at": now.isoformat()}


def current_note(bot: Bot, now: datetime) -> dict[str, Any] | None:
    """员工身上那条说明此刻还作不作数：它还在记下时的实例与目录上，没过时限，不是个人助理。"""
    note = bot.workspace_env_note
    if (
        is_assistant(bot)
        or not isinstance(note, dict)
        or note.get("relay") != str(bot.relay_server_id)
        or note.get("dir") != bot.working_dir
    ):
        return None
    try:
        at = datetime.fromisoformat(str(note.get("at")))
    except ValueError:
        return None
    if at.tzinfo is None or now >= at + timedelta(hours=NOTE_HOURS):
        return None
    return note


def note_text(note: dict[str, Any]) -> str | None:
    """本轮块里的那一条。没有可说的返回 None。"""
    if note.get("old") is True:
        return (
            "- 环境：这次换运行时没有把文件带过来，用的是这台机器上已有的一份工作目录，可能是"
            "好几天前的样子。原来那份里没推送的改动、没交付的文件，这边没有：先 git fetch，从"
            "已经推送的分支接着做（仓库不在就先拉下来），缺的重新做，不要当它还在。"
        )
    items = note.get("left")
    more = note.get("more")
    hidden = more if type(more) is int and more > 0 else 0
    named = []
    for item in (items if isinstance(items, list) else [])[:MAX_NOTE_PATHS]:
        path = item.get("path") if isinstance(item, dict) else None
        if not isinstance(path, str) or len(path) > MAX_NOTE_PATH or not NOTE_PATH.fullmatch(path):
            hidden += 1
            continue
        state = {
            "stale": "这台机器上有一份以前留下的或没带完的，可能与现在的锁文件对不上",
            "unknown": "这台机器上要是有，是以前留下的，可能与现在的锁文件对不上",
        }.get(item.get("state"), "这台机器上没有")
        manager, lock = item.get("manager"), item.get("lock")
        if manager in REINSTALL and LOCKS[manager] == lock:
            how = f"旁边有 {lock}，可用 `{REINSTALL[manager]}` 重装"
        elif manager == "pip" and isinstance(lock, str) and REQUIREMENTS.fullmatch(lock):
            how = f"旁边有 {lock}，可重建虚拟环境后用 `pip install -r {lock}` 重装"
        else:
            how = "旁边没有认得的锁文件，按项目自己的办法装"
        named.append(f"`{path}`（{state}；{how}）")
    truncated = note.get("truncated") is True
    if not named and not hidden and not truncated:
        return None
    text = (
        "- 环境：换运行时的时候，工作目录里的依赖目录没有全部带过来（只有两台机器的系统、架构、"
        "目录路径、解释器都相同，目录又不太大时才带）。"
    )
    if named:
        text += "没带过来的：" + "；".join(named) + "。"
    if hidden:
        text += f"另有 {hidden} 个依赖目录没带过来，这里没有列出名字。"
    if truncated:
        text += "工作目录里的依赖目录没有看全，可能还有别的。"
    return text + "用到之前先重装；换过来之后已经装过的不用再管。"


async def take_note(
    session: AsyncSession,
    bot: Bot,
    *,
    session_key: str,
    relay_session_id: uuid.UUID,
    task_id: int,
    now: datetime,
) -> str | None:
    """这一轮开头要不要说、说什么。每个会话换过来之后的第一轮说一次：这个 relay 会话从记下的
    时刻起已经有别的轮次开过流的，不再说（本轮自己重新开流不算）。只读，不改员工那一行。"""
    note = current_note(bot, now)
    text = note_text(note) if note is not None else None
    if note is None or text is None:
        return None
    if await chat_logs.turned_since(
        session,
        bot_id=bot.id,
        session_key=session_key,
        relay_session_id=relay_session_id,
        since=datetime.fromisoformat(note["at"]),
        except_task=task_id,
    ):
        return None
    return text


async def preview(
    session: AsyncSession,
    bot: Bot,
    source: RelayServer,
    target: RelayServer,
    directory: str,
    *,
    source_ping: dict[str, Any] | None,
    target_ping: dict[str, Any],
    baseline: bool,
) -> str:
    """预检里依赖目录预计怎么处理。只是预计：按两端的 `ping`、设置与库里的状态估，不为它多连
    节点；有哪些依赖目录、解释器是不是同一个、目录有多大，都要到切换时才问。

    `off`：这项功能用不上（开关关着、节点不支持、原运行时不在线、个人助理），不提。
    `carry`：预计能带——增量同步也开着且两端支持、平台标签相同、目录路径相同（按平台记的路径
    比，切换时按两个节点各自报的比）、目标上有可比对的副本（`baseline`）。
    `reinstall`：预计不带，员工换过去之后要重装。
    """
    if (
        source_ping is None
        or not supported(source_ping, target_ping)
        or not await wanted(session, bot, source, target)
    ):
        return "off"
    if (
        baseline
        and directory == bot.working_dir
        and same_platform(source_ping, target_ping)
        and workspace_delta.supported(source_ping, target_ping)
        and await workspace_delta.enabled(session)
    ):
        return "carry"
    return "reinstall"
