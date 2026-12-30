"""业务系统用调用方签名建任务（交给人或 AI 员工），并查自己建的任务做到哪了。

创建人只能是调用方 `task_creator_ids` 里登记的成员：名义上是他提的，执行人不接、有话要问、
做完都找他。同一个调用方的 `request_id` 只建一件，重复请求返回已有的那件，不管内容变没变。

交给 AI 员工的，创建人就是代表人，员工用他的权限做：调用方要能驱动这位员工（`bot_ids`），创建人
自己也要能用它。指定群时由调度员在群里牵头，它和创建人都要在这个群里。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks.service import bot_by_key, check_bot, feishu_user_id, resolve_member
from coreman.core.api_tasks.tokens import TokenError
from coreman.core.chat.collaboration_setup import credentials
from coreman.core.crypto import Cipher
from coreman.core.db.models import ApiClient, Bot, User, WorkTask, WorkTaskEvent
from coreman.core.logging import get_logger
from coreman.core.platforms.feishu import FeishuClient, FeishuError
from coreman.core.work_tasks import cards, execute, flow, merge_review, service
from coreman.core.work_tasks.group_create import is_dispatcher

log = get_logger(__name__)

CLIENT_SCOPE = "work_tasks"
# 飞书会话里算群的类型：普通群、话题群。
GROUP_MODES = ("group", "topic")
# 查询时最多列这么多件子任务（最近建的）。
SUBTASKS_MAX = 50


async def _existing(session: AsyncSession, client: ApiClient, request_id: str) -> WorkTask | None:
    row: WorkTask | None = await session.scalar(
        select(WorkTask).where(
            WorkTask.client_key == client.app_key, WorkTask.client_request_id == request_id
        )
    )
    return row


async def _chat_mode(bot: Bot, chat_id: str, cipher: Cipher) -> str | None:
    """用 AI 员工自己的飞书应用问这个会话的类型（group、topic、p2p）。不在会话里时飞书只返回群名
    这类公开信息、没有类型：和查不到一样是 None。"""
    try:
        config = credentials(bot, cipher)
    except ValueError:
        return None
    client = FeishuClient(config["app_id"], config["app_secret"])
    try:
        async with asyncio.timeout(10):
            body = await client.call("GET", f"/open-apis/im/v1/chats/{quote(chat_id, safe='')}")
        mode = (body.get("data") or {}).get("chat_mode")
    except (FeishuError, TimeoutError, TypeError, AttributeError) as exc:
        log.warning("client_task_chat_check_failed", error=type(exc).__name__)
        return None
    finally:
        await client.aclose()
    return mode if isinstance(mode, str) and mode else None


async def _check_group(
    session: AsyncSession, bot: Bot, owner: User, chat_id: str, cipher: Cipher
) -> None:
    """任务能不能归到这个群：调度员和创建人都在群里，等同于创建人本人在群里叫它做事。查不到的
    一律当不在。

    成员列表也用 AI 员工自己的凭证查，它不在群里时飞书直接报错（232011），`in_group` 返回 False；
    但那样分不清是谁不在，而且飞书没有写明私聊会话能不能查成员，所以先看会话类型。"""
    from coreman.core.chat.human_collaboration import in_group

    if not is_dispatcher(bot):
        raise TokenError(422, f"「{bot.name}」不是调度员，不能在群里牵头，请不要带 chat_id")
    mode = await _chat_mode(bot, chat_id, cipher)
    if mode is None:
        raise TokenError(403, f"「{bot.name}」不在这个群里，或查不到这个群")
    if mode not in GROUP_MODES:
        raise TokenError(422, "chat_id 只能是群，不能是私聊")
    pid = await feishu_user_id(session, owner.id)
    if not pid or not await in_group(bot, chat_id, pid, cipher):
        raise TokenError(403, "创建人不在这个群里，或查不到群成员")


async def create(
    session: AsyncSession,
    client: ApiClient,
    *,
    request_id: str,
    creator: str,
    assignee_type: str,
    assignee: str,
    title: str,
    summary: str,
    brief: str,
    priority: str,
    due_at: datetime | None,
    chat_id: str | None,
    start: bool,
    base_url: str,
    cipher: Cipher,
) -> tuple[WorkTask, bool]:
    """建一件任务，返回任务和是不是新建的。调用方负责提交。

    `assignee`：交给人时是邮箱前缀，交给 AI 员工时是 `bot_key`。`start`：交给 AI 员工的建好就
    开工，开不了任务照样留着，原因见 `view` 的 `start_error`。"""
    existing = await _existing(session, client, request_id)
    if existing is not None:
        return existing, False
    owner = await resolve_member(session, creator)
    if owner.id not in client.task_creator_ids:
        raise TokenError(403, f"调用方没有登记可以用「{creator[:64]}」的名义建任务")
    if assignee_type == "bot":
        bot = await bot_by_key(session, assignee.strip())
        await check_bot(session, client.bot_ids, bot, owner, "调用方没有授权驱动该 AI 员工")
        if chat_id is not None:
            await _check_group(session, bot, owner, chat_id, cipher)
        target = service.Assignee("bot", bot.id)
    else:
        target = service.Assignee("human", (await resolve_member(session, assignee)).id)
    # 锁住调用方行：同一个 request_id 并发到达时排队，后到的看得到先建的那件。
    await session.execute(
        select(ApiClient.app_key).where(ApiClient.app_key == client.app_key).with_for_update()
    )
    existing = await _existing(session, client, request_id)
    if existing is not None:
        return existing, False
    row = await service.create(
        session,
        owner,
        title=title,
        summary=summary,
        brief=brief,
        assignee=target,
        priority=priority,
        due_at=due_at,
        source="system",
        via=client.name,
    )
    row.client_key, row.client_request_id = client.app_key, request_id
    if chat_id is not None:
        # 要在开工之前写好：开工时没有牵头调度员的会当成没有群，回复发到代表人的私聊。
        row.platform, row.chat_id, row.dispatcher_bot_id = "feishu", chat_id, target.id
    if start:
        await execute.start_now(session, row, owner)
    await flow.settle(
        session, row, before_ask=None, before_status="", actor_id=owner.id, base_url=base_url
    )
    return row, True


async def find(session: AsyncSession, client: ApiClient, code: str) -> WorkTask | None:
    row: WorkTask | None = await session.scalar(
        select(WorkTask).where(
            WorkTask.code == code.strip().upper(), WorkTask.client_key == client.app_key
        )
    )
    return row


def _login(user: User | None) -> str | None:
    return (user.email or "").split("@", 1)[0].lower() or None if user else None


async def _assignees(
    session: AsyncSession, rows: list[WorkTask]
) -> dict[uuid.UUID, dict[str, Any]]:
    """执行人的 id → 给调用方看的样子。"""
    people = {row.assignee_user_id for row in rows if row.assignee_user_id}
    bots = {row.assignee_bot_id for row in rows if row.assignee_bot_id}
    out: dict[uuid.UUID, dict[str, Any]] = {}
    if people:
        for person in await session.scalars(select(User).where(User.id.in_(people))):
            out[person.id] = {
                "type": "human",
                "login": _login(person),
                "name": service.name_of(person),
            }
    if bots:
        for bot_id, name in await session.execute(select(Bot.id, Bot.name).where(Bot.id.in_(bots))):
            out[bot_id] = {"type": "bot", "login": None, "name": name}
    return out


async def _start_error(session: AsyncSession, row: WorkTask) -> str | None:
    """建好时要求开工、没开成的原因；开工了，或之后又转交过的是 None。"""
    if row.assignee_bot_id is None or row.claimed_at is not None:
        return None
    last = await session.scalar(
        select(WorkTaskEvent)
        .where(
            WorkTaskEvent.work_task_id == row.id,
            WorkTaskEvent.kind.in_(("start_failed", "handoff")),
        )
        .order_by(WorkTaskEvent.id.desc())
        .limit(1)
    )
    if last is None or last.kind != "start_failed":
        return None
    return str(last.agent_detail["reason"])


def _delivery(row: WorkTask) -> dict[str, Any] | None:
    """开发类任务走到哪一步。`delivery` 里还有拍板人、审批卡和平台自己的记号，只挑这几项给。"""
    data = row.delivery or {}
    if not data.get("stage"):
        return None
    prs: dict[str, str] = {}
    for entry in data.get("history") or []:
        url = str(entry.get("url") or "")
        if entry.get("stage") in ("pr_open", "merged") and (key := merge_review.pr_key(url)):
            prs.setdefault(key, url)
    return {
        "stage": data["stage"],
        "pr_urls": list(prs.values()),
        "release_url": data.get("release_url"),
        "version": data.get("version"),
    }


def _waiting_on(row: WorkTask) -> str | None:
    return (row.waiting_on or {}).get("human_text")


async def view(session: AsyncSession, row: WorkTask, base_url: str) -> dict[str, Any]:
    creator = await session.get(User, row.requester_user_id) if row.requester_user_id else None
    below = (WorkTask.parent_id == row.id, WorkTask.status != "shadow")
    total = await session.scalar(select(func.count()).select_from(WorkTask).where(*below))
    latest = await session.scalars(
        select(WorkTask).where(*below).order_by(WorkTask.id.desc()).limit(SUBTASKS_MAX)
    )
    children = list(latest)[::-1]
    assignees = await _assignees(session, [row, *children])

    def assignee(item: WorkTask) -> dict[str, Any] | None:
        held_by = item.assignee_user_id or item.assignee_bot_id
        return assignees.get(held_by) if held_by else None

    return {
        "code": row.code,
        "request_id": row.client_request_id,
        "title": row.title,
        "summary": row.summary,
        "status": row.status,
        "waiting_on": _waiting_on(row),
        "priority": row.priority,
        "creator": _login(creator),
        "assignee": assignee(row),
        "start_error": await _start_error(session, row),
        "delivery": _delivery(row),
        "subtasks": [
            {
                "code": child.code,
                "title": child.title,
                "status": child.status,
                "assignee": assignee(child),
                "waiting_on": _waiting_on(child),
            }
            for child in children
        ],
        "subtasks_total": int(total or 0),
        "url": cards.task_url(base_url, row.code),
        "due_at": row.due_at.astimezone(UTC).isoformat() if row.due_at else None,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
        "closed_at": row.closed_at.isoformat() if row.closed_at else None,
    }
