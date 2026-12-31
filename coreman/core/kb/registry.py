"""由平台登记生成的页：读的时候现查，不存句子，所以不会过时。

归属、能用哪些系统、谁放行、什么时候自动跑这几类问题，以这里为准。只给名字：不给地址、发布步骤、
提示词和备注。定时任务只列结果发到知识库可读的群里的。
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import (
    Bot,
    BotMember,
    BotSystemGrant,
    BusinessSystem,
    CronJob,
    RepoGate,
    Team,
    User,
)
from coreman.core.kb import activity, filters
from coreman.core.kb.sources import clip
from coreman.core.text_search import tokens

PREFIX = "registry/"
SOURCE = "平台登记"
TEXT_CHARS = 300
ENVIRONMENTS = {"test": "测试环境", "sand": "仿真环境"}
GATE_KINDS = {"external": "面向外部用户", "internal": "内部系统"}
# 问「谁批准、谁放行」又没点名仓库时，给出默认的放行人。
_RELEASE = re.compile(r"放行|审批|批准|合并|上线|发布")


@dataclass(frozen=True)
class Entry:
    names: tuple[str, ...]
    text: str


@dataclass
class Registry:
    path: str
    title: str
    summary: str
    topic: str
    entries: list[Entry] = field(default_factory=list)

    def render(self) -> str:
        return "\n".join(f"- {entry.text}" for entry in self.entries) + "\n"


def _say(text: str | None) -> str:
    """登记里的自由文本：一行、不超长，带手机号、密钥、地址一类的整段不要。"""
    text = clip(" ".join((text or "").split()), TEXT_CHARS)
    return "" if filters.hit(text) else text


async def load(session: AsyncSession) -> list[Registry]:
    names: dict[uuid.UUID, str] = {
        user_id: name
        for user_id, name in (
            await session.execute(
                select(User.id, User.display_name).where(
                    User.status == "active", User.source != "service"
                )
            )
        ).all()
        if name
    }
    bots = (
        (
            await session.execute(
                select(Bot).where(Bot.kind == "standard", Bot.enabled).order_by(Bot.name)
            )
        )
        .scalars()
        .all()
    )
    pages = [
        await _bots(session, bots, names),
        await _systems(session),
        await _releases(session, names),
        await _schedules(session, names),
    ]
    return [page for page in pages if page.entries]


async def _bots(
    session: AsyncSession, bots: Sequence[Bot], names: dict[uuid.UUID, str]
) -> Registry:
    teams = {
        team_id: name
        for team_id, name in (await session.execute(select(Team.id, Team.name_zh))).all()
    }
    members: dict[uuid.UUID, list[str]] = {}
    for bot_id, user_id in (
        await session.execute(select(BotMember.bot_id, BotMember.user_id))
    ).all():
        if user_id in names:
            members.setdefault(bot_id, []).append(names[user_id])
    page = Registry(
        PREFIX + "bots", "AI 员工名录", "每个 AI 员工做什么、谁创建、谁管理、属于哪个团队", "bots"
    )
    for bot in bots:
        parts = [f"AI 员工「{bot.name}」（{bot.bot_key}）"]
        if bot.group_role == "dispatcher":
            parts.append("调度员")
        if text := _say(bot.description):
            parts.append(f"说明：{text}")
        if text := _say(bot.group_observe_scope):
            parts.append(f"群聊职责：{text}")
        if bot.team_id in teams:
            parts.append(f"团队：{teams[bot.team_id]}")
        if bot.created_by in names:
            parts.append(f"创建人：{names[bot.created_by]}")
        if bot.id in members:
            parts.append(f"管理成员：{'、'.join(sorted(members[bot.id]))}")
        page.entries.append(Entry((bot.name, bot.bot_key), "；".join(parts)))
    return page


async def _systems(session: AsyncSession) -> Registry:
    granted: dict[str, list[str]] = {}
    for key, name in (
        await session.execute(
            select(BotSystemGrant.system_key, Bot.name)
            .join(Bot, Bot.id == BotSystemGrant.bot_id)
            .where(Bot.kind == "standard", Bot.enabled)
            .order_by(Bot.name)
        )
    ).all():
        granted.setdefault(key, []).append(name)
    page = Registry(
        PREFIX + "systems", "业务系统名录", "有哪些业务系统、哪些 AI 员工能用", "systems"
    )
    rows = await session.execute(
        select(BusinessSystem)
        .where(BusinessSystem.enabled)
        .order_by(BusinessSystem.sort_order, BusinessSystem.key)
    )
    for system in rows.scalars():
        parts = [f"业务系统「{system.name}」（{system.key}）"]
        if system.environment in ENVIRONMENTS:
            parts.append(ENVIRONMENTS[system.environment])
        if text := _say(system.description):
            parts.append(f"说明：{text}")
        if system.default_for_all_bots:
            parts.append("所有 AI 员工都能用")
        elif system.key in granted:
            parts.append(f"能用的 AI 员工：{'、'.join(granted[system.key])}")
        page.entries.append(Entry((system.name, system.key), "；".join(parts)))
    return page


async def _releases(session: AsyncSession, names: dict[uuid.UUID, str]) -> Registry:
    page = Registry(
        PREFIX + "releases", "合并与上线放行人", "每个代码仓库的合并、上线由谁点同意", "roles"
    )
    for gate in (await session.execute(select(RepoGate).order_by(RepoGate.repo))).scalars():
        who = "、".join(names[item] for item in gate.approvers if item in names)
        if not who:
            continue
        default = gate.repo == "*"
        repo = "没有单独登记的仓库" if default else f"仓库 {gate.repo}"
        kind = "" if default else f"（{GATE_KINDS.get(gate.kind, gate.kind)}）"
        page.entries.append(
            Entry(
                () if default else (gate.repo, gate.repo.rsplit("/", 1)[-1]),
                f"{repo}{kind}：合并、上线由 {who} 放行，任何一位同意都算数",
            )
        )
    return page


async def _schedules(session: AsyncSession, names: dict[uuid.UUID, str]) -> Registry:
    page = Registry(
        PREFIX + "schedules", "定时任务", "各 AI 员工按时自动发到群里的报表和提醒", "playbooks"
    )
    readable = await activity.readable_chats(session)
    rows = await session.execute(
        select(CronJob, Bot)
        .join(Bot, Bot.id == CronJob.bot_id)
        .where(
            CronJob.enabled,
            CronJob.schedule_kind == "recurring",
            Bot.kind == "standard",
            Bot.enabled,
        )
        .order_by(Bot.name, CronJob.name, CronJob.id)
    )
    for job, bot in rows.all():
        name = _say(job.name)
        if (
            not name
            or not job.target_chats
            or any((bot.platform, chat) not in readable for chat in job.target_chats)
        ):
            continue
        text = f"「{name}」：{bot.name} 执行；时间表 {job.cron_expression}（时区 {job.timezone}）"
        if job.created_by in names:
            text += f"；创建人：{names[job.created_by]}"
        page.entries.append(Entry((name,), text))
    return page


ROUTES_CHARS = 3_000
ROUTES_HEAD = (
    "# 归属速查\n\n"
    "由平台登记生成。你的 `AGENTS.md` 里旧的路由摘要和 `docs/` 下的知识页已经停止更新，不要再读，"
    "也不要改；以这里和 knowledge_search 查到的为准。\n\n"
)


async def routes(session: AsyncSession) -> str:
    """给调度员的短表：每个 AI 员工管什么、每个业务系统谁能用。放不下的用工具查。"""
    bots = (
        await session.execute(
            select(Bot.name, Bot.description)
            .where(
                Bot.kind == "standard", Bot.enabled, Bot.group_role.is_distinct_from("dispatcher")
            )
            .order_by(Bot.name)
        )
    ).all()
    lines = [
        f"- {name}：{clip(_say(description), 40)}"
        for name, description in bots
        if _say(description)
    ]
    # 所有员工都能用的系统分不出归属，不列。
    lines += [
        f"- {'；'.join(part for part in entry.text.split('；') if not part.startswith('说明：'))}"
        for entry in (await _systems(session)).entries
        if "能用的 AI 员工" in entry.text
    ]
    out = ROUTES_HEAD
    for line in lines:
        if len(out) + len(line) > ROUTES_CHARS:
            return out + "- 其余的用 knowledge_search 查。"
        out += line + "\n"
    return out.rstrip()


def match(pages: Sequence[Registry], query: str, limit: int) -> list[tuple[Registry, Entry]]:
    """查询里点了名的登记。名字整个出现在查询里，或查询整个是名字的一部分，才算点名。"""
    wanted = "".join(query.split()).casefold()
    asked = set(tokens(query))
    found: list[tuple[float, int, Registry, Entry]] = []
    for page in pages:
        for entry in page.entries:
            best = 0.0
            for name in entry.names:
                plain = "".join(name.split()).casefold()
                if len(plain) < 2:
                    continue
                words = set(tokens(name))
                if plain in wanted if not plain.isascii() else words and words <= asked:
                    best = max(best, 1.0 + len(plain) / 100)
                elif len(wanted) >= 2 and wanted in plain:
                    best = max(best, len(wanted) / len(plain))
            if not entry.names and _RELEASE.search(query):
                best = 0.5
            if best:
                found.append((-best, len(found), page, entry))
    return [(page, entry) for _, _, page, entry in sorted(found, key=lambda f: f[:2])[:limit]]
