"""派活时选的模型档位：换算成模型和思考强度，锁在这件子任务的会话上。

牵头的调度员只选档位（`work_tasks.tier`），用哪个模型由模型目录里标的 `work_tier` 定，只在员工当前
绑定的实例里挑。第一次开轮时锁定，之后各轮沿用：每个模型的提示词缓存是分开的，中途换模型等于把
整段历史重新算一遍。员工自己的模型配置从不改动。

全平台设置 `work_task_tier_mode`：`off` 不提供；`observe` 只记下会用哪个模型；`on` 生效。改成 `on`
只影响还没开过轮的任务，改回来时已锁定的用到结束。

见 docs/superpowers/specs/2026-12-26-work-task-model-tiers-design.md。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.chat import background_runs
from coreman.core.chat.dispatch import work_session_key
from coreman.core.db.models import (
    EFFORT_LEVELS,
    Bot,
    ModelCatalog,
    RelayServer,
    WorkTask,
    WorkTaskRun,
)
from coreman.core.relay.custom_providers import is_ext_model
from coreman.core.relay.models import effective_models, fit_effort, load_catalog
from coreman.core.settings_store import SettingsStore

MODE_KEY = "work_task_tier_mode"
MODES = ("off", "observe", "on")
TIERS = ("fast", "standard", "deep")
NAMES = {"fast": "快速", "standard": "标准", "deep": "深度"}
EFFORTS = {"fast": "low", "standard": "medium", "deep": "high"}
# 距上一轮结束不到这么久不换模型：缓存还在。Claude Code 在订阅额度内主会话的缓存就是 1 小时，也是
# 它的上限；其他底座先用同一个数。
CACHE_TTL = timedelta(hours=1)
REASON_MAX = 60

# 这一轮和档位不一致的原因（`work_task_runs.model_note`）。
OBSERVED = "observed"  # 只记录，没有生效
PINNED = "pinned"  # 员工固定了模型
EXTERNAL = "external"  # 员工用的是外部供应商的模型，不换到订阅模型
FLOOR = "floor"  # 开发员工不用快速档，按标准档算
NO_MODEL = "no_model"  # 目录里没有这一档能用的模型，照员工配置
CACHE_WARM = "cache_warm"  # 要升档，等缓存过期再换模型
BACKEND_CHANGED = "backend_changed"  # 员工换到了另一种 AI，重新选过
MODEL_GONE = "model_gone"  # 锁定的模型用不了了，重新选过
KEPT = "kept"  # 沿用锁定的模型，和现在按档位算的不同


@dataclass(frozen=True)
class Lock:
    """锁在任务上的值；`tier` 是锁定模型时用的档位。"""

    tier: str
    provider: str
    model: str
    effort: str | None


@dataclass(frozen=True)
class Choice:
    """这一轮用什么。`model` 为空表示用员工配置的模型。"""

    model: str | None
    effort: str | None
    # 按档位应该用的；任务没带档位、或没在记录时都为空。
    tier: str | None = None
    planned_model: str | None = None
    planned_effort: str | None = None
    note: str | None = None
    lock: Lock | None = None
    # 任务带档位：开始这一轮时把 `lock` 写回任务（为空就清掉，如换过人）。
    tiered: bool = False


async def mode(store: SettingsStore) -> str:
    """认不出的值按 observe（只记不改）。"""
    value = await store.get(MODE_KEY, default="observe")
    return value if value in MODES else "observe"


def rank(tier: str) -> int:
    return TIERS.index(tier)


def floored(tier: str, bot: Bot) -> str:
    """开发员工改代码，最低用标准档。"""
    return "standard" if tier == "fast" and bot.dev_mode else tier


def _usable(relay: RelayServer, catalog: Sequence[ModelCatalog]) -> list[ModelCatalog]:
    """实例上能用、没退役的模型，按目录顺序。"""
    allowed = set(effective_models(relay, catalog))
    return [
        row
        for row in catalog
        if row.provider == relay.model_provider and row.model in allowed and not row.retired
    ]


def _effort(tier: str, bot: Bot, model: str, catalog: Sequence[ModelCatalog]) -> str:
    level = EFFORTS[tier]
    if tier == "deep" and bot.effort_level is not None:
        # 深度档不会比员工平时想得更浅。
        level = max(level, bot.effort_level, key=EFFORT_LEVELS.index)
    return fit_effort(model, level, catalog)


def _target(
    tier: str, bot: Bot, relay: RelayServer, catalog: Sequence[ModelCatalog]
) -> tuple[Lock, bool]:
    """这一档在这个实例上用什么；第二项是目录里有没有这一档的模型，没有就照员工配置。"""
    found = next((row.model for row in _usable(relay, catalog) if row.work_tier == tier), None)
    if found is None:
        return Lock(tier, relay.model_provider, bot.model, bot.effort_level), False
    return Lock(tier, relay.model_provider, found, _effort(tier, bot, found, catalog)), True


async def _previous(session: AsyncSession, row: WorkTask, chat_task_id: int) -> WorkTaskRun | None:
    """这件任务上一次真正开了的一轮（没开始就断了的没有模型，不算）。"""
    found: WorkTaskRun | None = await session.scalar(
        select(WorkTaskRun)
        .where(
            WorkTaskRun.work_task_id == row.id,
            WorkTaskRun.chat_task_id != chat_task_id,
            WorkTaskRun.model.is_not(None),
        )
        .order_by(WorkTaskRun.id.desc())
        .limit(1)
    )
    return found


def _cold(previous: WorkTaskRun, now: datetime) -> bool:
    """上一轮的缓存已经过期；说不清什么时候结束的按还在算。"""
    return previous.ended_at is not None and now - previous.ended_at >= CACHE_TTL


async def choose(
    session: AsyncSession,
    *,
    bot: Bot,
    relay: RelayServer,
    code: str,
    chat_task_id: int,
    mode: str,
    now: datetime | None = None,
) -> Choice:
    """任务会话的一轮用什么模型。只读：锁定值在 `settle` 里和运行记录一起写。

    按会话里的任务编号查，不看载荷：审批、凭证、选择卡、同事答复之后的续轮都在同一个会话里，但载荷
    上不一定写了任务。漏掉一种，那一轮就悄悄换回员工的模型，丢两次缓存。
    """
    plain = Choice(None, bot.effort_level)
    row = await session.scalar(select(WorkTask).where(WorkTask.code == code))
    if row is None or row.tier is None or row.assignee_bot_id != bot.id:
        return plain
    if bot.model_pinned or is_ext_model(bot.model):
        recorded = None if mode == "off" else row.tier
        reason = PINNED if bot.model_pinned else EXTERNAL
        return replace(plain, tier=recorded, note=reason if recorded else None, tiered=True)
    catalog = await load_catalog(session, relay.model_provider)
    tier = floored(row.tier, bot)
    target, marked = _target(tier, bot, relay, catalog)
    note = NO_MODEL if not marked else FLOOR if tier != row.tier else None
    previous = await _previous(session, row, chat_task_id)
    first = previous is None or previous.bot_id != bot.id
    if first or row.run_model is None:
        # 换过人的，之前那位锁定的不算数。
        if mode == "on" and first:
            return _use(target, tier, target, note)
        if mode == "off":
            return replace(plain, tiered=True)
        # 只记录；或打开之前就开过轮的，照旧用员工的模型做完，不在中途换。
        return replace(
            plain,
            tier=tier,
            planned_model=target.model,
            planned_effort=target.effort,
            note=note or OBSERVED,
            tiered=True,
        )
    lock = Lock(row.run_tier or tier, row.run_provider or "", row.run_model, row.run_effort)
    if lock.provider != relay.model_provider:
        return _use(target, tier, target, BACKEND_CHANGED)
    if lock.model != bot.model and lock.model not in {m.model for m in _usable(relay, catalog)}:
        return _use(target, tier, target, MODEL_GONE)
    if mode == "on" and rank(tier) > rank(lock.tier):
        if await background_runs.running_for(session, bot.id, work_session_key(code)) is not None:
            # 后台阶段的进程带着原来的模型在跑，这一轮可能写进它：先都不动。
            return _use(lock, tier, target, CACHE_WARM)
        assert previous is not None
        if target.model == lock.model or _cold(previous, now or datetime.now(UTC)):
            return _use(target, tier, target, note)
        # 思考强度这一轮就提高，模型等缓存过期。
        effort = _effort(tier, bot, lock.model, catalog) if marked else bot.effort_level
        return _use(replace(lock, effort=effort), tier, target, CACHE_WARM)
    return _use(lock, tier, target, KEPT if lock.model != target.model else note)


def _use(lock: Lock, tier: str, target: Lock, note: str | None) -> Choice:
    return Choice(
        lock.model, lock.effort, tier, target.model, target.effort, note, lock, tiered=True
    )


def settle(row: WorkTask, choice: Choice) -> None:
    """这一轮开始了：把锁定值写回任务。调用方锁着任务行。"""
    if not choice.tiered:
        return
    lock = choice.lock
    row.run_tier = lock.tier if lock else None
    row.run_provider = lock.provider if lock else None
    row.run_model = lock.model if lock else None
    row.run_effort = lock.effort if lock else None


async def drop_model(session: AsyncSession, code: str, bot: Bot) -> bool:
    """锁定的模型单独用完了额度、账号还有余量：这件任务改用员工配置的模型。"""
    row = await session.scalar(select(WorkTask).where(WorkTask.code == code).with_for_update())
    if (
        row is None
        or row.tier is None
        or row.assignee_bot_id != bot.id
        or row.run_model in (None, bot.model)
    ):
        return False
    row.run_model, row.run_effort = bot.model, bot.effort_level
    # 档位记成现在这一档：不算还在等着升，下一轮不会又换回去。
    row.run_tier = floored(row.tier, bot)
    return True


# ---- 调度员的工具 ----------------------------------------------------------

_WHAT = (
    "fast 快速：查信息、整理、核对状态，不改代码、不写业务系统；"
    "standard 标准：边界清楚的修改、照明确步骤执行、复测；"
    "deep 深度：调研、方案、疑难排查、跨模块改动，涉及钱、权限、改表的一律选它"
)
CREATE_SCHEMA: dict[str, Any] = {
    "tier": {
        "type": "string",
        "enum": list(TIERS),
        "description": f"派给 AI 员工时按难度选一档，平台据此定模型和思考强度。{_WHAT}。"
        "看判断错了代价多大，不看改多少行；拿不准选高的一档",
    },
    "tier_reason": {
        "type": "string",
        "description": f"为什么选这一档，≤{REASON_MAX} 字，写了 tier 就要写",
    },
}
RESTART_SCHEMA: dict[str, Any] = {
    "tier": {
        "type": "string",
        "enum": list(TIERS),
        "description": "派的时候选低了、做不动时升到更高的一档，可选，只能升。下一轮就想得更深，"
        "模型等距上一轮满 1 小时再换；急着换模型的，cancel_task 后用高一档另派一件",
    }
}


def raise_to(child: WorkTask, tier: str) -> tuple[bool, str]:
    """升档：返回升没升，和告诉调度员的一句。"""
    if child.tier is None:
        return False, "这件派的时候没选档位，照员工自己的配置做，中途不改"
    if rank(tier) <= rank(child.tier):
        return False, f"已经是{NAMES[child.tier]}档，只能往上升，档位没变"
    child.tier = tier
    return True, (
        f"升到{NAMES[tier]}档：下一轮思考强度先提高，模型在距上一轮满 1 小时后换；"
        "急着换模型就 cancel_task 后另派一件"
    )
