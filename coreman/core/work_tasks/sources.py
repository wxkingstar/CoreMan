"""群里的事依据的消息被撤回、被改过：平台回头查，不靠飞书事件，不经模型。

每件群里的事记下它依据的消息（发起、补充、续上的话、发来的文件），调度器每分钟用收到那条消息的
机器人身份读一遍 48 小时内、事情还没结束的那些（`tick`，单独一条循环，读得慢不拖别的）：

- 撤回 = 暂停 + 复盘：撤回说明对刚发的那条不认可，可能重发，也可能不做了。先暂停这件事（停掉
  正在跑的那一轮、删掉那条消息带来的附件），`RESEND_WAIT` 后再看：同一个人在同一个群里、撤回
  之后发了新消息，就当是重发，按新内容交回员工接着做；没重发，就在群里问发起人还做不做
  （卡片上「继续」「不做了」），由人定。
- 改过：以改后的这版为准，作为补充交回员工；办完的事不打扰。两种不算改过，交回去员工会把同一条
  再回一遍：飞书在发出后一两秒内自己标的「已更新」（带图的富文本发出约 0.1 秒就被标上，人并没有
  编辑）；读回的文字和记下的只差 @、图片文件占位、空白（读回的版本 @ 是名字、不带图片占位）。

改的、重发的人不是现在的代表人时，和他在群里说的一样：以他自己的身份做，代表人锁定的（开发类任务
固定技术负责人）可能只进讨论，不借代表人的身份（见 `_pass_on`）。

飞书不给撤回时间：重发只认晚于「上一次看到原消息还在」的新消息，撤回之前就发出的不算。
"""

from __future__ import annotations

import asyncio
import re
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import outbox, tasks
from coreman.core.chat.collaboration_setup import credentials
from coreman.core.chat.identity import resolve_speaker
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    WORK_TASK_OPEN,
    Bot,
    InboundEvent,
    StoredObject,
    Task,
    User,
    WorkTask,
    WorkTaskAttachment,
    WorkTaskMessage,
)
from coreman.core.logging import failure_fields, get_logger
from coreman.core.platforms.feishu import FeishuClient, FeishuError
from coreman.core.platforms.feishu_content import mention_names, render
from coreman.core.prompting.system_prompt import Speaker
from coreman.core.work_tasks import one_by_one, waits
from coreman.core.work_tasks.service import add_event, borrows, clip, drive, name_of

log = get_logger(__name__)

TRACK = timedelta(hours=48)
CHECK_EVERY = timedelta(minutes=1)
RESEND_WAIT = timedelta(minutes=5)
PER_TICK = 60
# 同时读几条消息。
PARALLEL = 8
TEXT_MAX = 2000
# 飞书「消息已删除 / 已撤回」。
DELETED_CODES = frozenset({230110})
RECALL_KIND = "recall"
CHOICE_KEEP, CHOICE_DROP = "keep", "drop"
# 发出后这么久之内的「已更新」是飞书自己标的，不是人改的。
EDIT_AFTER_MS = 5000


@dataclass(frozen=True)
class Probe:
    deleted: bool
    updated: bool
    text: str
    # 消息里 @ 到的人的名字：比较「改了什么」时一并去掉。
    mentions: tuple[str, ...] = ()


# 只比文字：@ 谁（含没换成名字的 @_user_N、@所有人）、图片和文件占位、空白都不算内容。
_NOISE = re.compile(r"@_user_\d+|@_all|\[图片\]|\[(?:文件|视频): [^\]]*\]|\s+")


def _substance(text: str, mentions: tuple[str, ...]) -> str:
    for name in sorted(mentions, key=len, reverse=True):
        text = text.replace(f"@{name}", "")
    return _NOISE.sub("", text)


def substantively_changed(old: str | None, seen: Probe) -> bool:
    """改过的这版和记下的内容实质不同：只补了 @、动了空白不算。"""
    return bool(seen.text) and _substance(old or "", seen.mentions) != _substance(
        seen.text, seen.mentions
    )


def _plain(parts: list[Any]) -> str:
    texts = [
        str(p.get("text") or "")
        for p in parts
        if isinstance(p, dict) and p.get("type") == "text" and p.get("text")
    ]
    names = [
        f"[文件: {p.get('filename') or '文件'}]" if p.get("type") == "file" else "[图片]"
        for p in parts
        if isinstance(p, dict) and p.get("type") in ("file", "image")
    ]
    return clip(" ".join([*texts, *names]).strip(), TEXT_MAX)


def trackable(event: InboundEvent) -> bool:
    """群里真人发的一条消息（不是平台合成的开工消息、卡片点击）。"""
    from coreman.core.api_tasks import WORK_SYNTHETIC_PREFIX

    return (
        event.platform == "feishu"
        and event.chat_type == "group"
        and event.kind == "message"
        and bool(event.chat_id)
        and not event.platform_msg_id.startswith(WORK_SYNTHETIC_PREFIX)
        and ((event.payload or {}).get("sender") or {}).get("sender_type", "user") == "user"
    )


async def remember(session: AsyncSession, root: WorkTask, event: InboundEvent) -> None:
    """记下这件事依据的一条群消息；记过的不重复。"""
    if not trackable(event):
        return
    await session.execute(
        insert(WorkTaskMessage)
        .values(
            work_task_id=root.id,
            bot_id=event.bot_id,
            event_id=event.id,
            chat_id=event.chat_id,
            message_id=event.platform_msg_id,
            sender_pid=event.sender_platform_user_id,
            content=_plain((event.payload or {}).get("parts") or []),
            alive_at=event.received_at,
        )
        .on_conflict_do_nothing(constraint="uq_work_task_messages_task_message")
    )


async def probe(
    bot: Bot,
    cipher: Cipher,
    message_id: str,
    clients: dict[uuid.UUID, FeishuClient] | None = None,
) -> Probe | None:
    """用机器人身份读一条消息；读不到（权限、网络）返回 None，不当成撤回。

    `clients`：一起读好几条时按机器人共用的客户端（令牌只取一次），由调用方关。
    """
    client = clients.get(bot.id) if clients is not None else None
    if client is None:
        try:
            config = credentials(bot, cipher)
        except ValueError:
            return None
        client = FeishuClient(config["app_id"], config["app_secret"])
        if clients is not None:
            clients[bot.id] = client
    try:
        body = await client.call("GET", f"/open-apis/im/v1/messages/{message_id}")
    except FeishuError as exc:
        if exc.code in DELETED_CODES:
            return Probe(True, False, "")
        log.info("work_task_source_probe_failed", code=exc.code)
        return None
    except Exception as exc:  # noqa: BLE001 网络、超时、畸形响应都当没读到
        log.info("work_task_source_probe_failed", **failure_fields(exc))
        return None
    finally:
        if clients is None:
            await client.aclose()
    items = ((body or {}).get("data") or {}).get("items") or []
    item = next(
        (i for i in items if isinstance(i, dict) and i.get("message_id") == message_id), None
    )
    if item is None:
        return None
    if item.get("deleted"):
        return Probe(True, False, "")
    names = mention_names(item.get("mentions"))
    rendered = render(
        str(item.get("msg_type") or ""), (item.get("body") or {}).get("content"), names=names
    )
    text = ""
    if rendered is not None:
        text = clip(" ".join(s for s in rendered.segments if isinstance(s, str)).strip(), TEXT_MAX)
    return Probe(False, _edited_by_someone(item), text, tuple(names.values()))


def _edited_by_someone(item: dict[str, Any]) -> bool:
    """飞书标了「已更新」、且更新时间晚于发出 `EDIT_AFTER_MS`；时间读不出来时信飞书的标记。"""
    if not item.get("updated"):
        return False
    try:
        return int(item["update_time"]) - int(item["create_time"]) >= EDIT_AFTER_MS
    except (KeyError, TypeError, ValueError):
        return True


async def handled(session: AsyncSession, root: WorkTask, event: InboundEvent) -> str | None:
    """这条消息改过、已经处理过的那一版；没改过的返回 None。"""
    kept = await session.scalar(
        select(WorkTaskMessage.content).where(
            WorkTaskMessage.work_task_id == root.id,
            WorkTaskMessage.message_id == event.platform_msg_id,
        )
    )
    return kept if kept != _plain((event.payload or {}).get("parts") or []) else None


def _root_open(root: WorkTask | None) -> bool:
    return root is not None and root.status in WORK_TASK_OPEN


async def _cancel_turns(session: AsyncSession, root: WorkTask, reason: str) -> None:
    from coreman.core.chat.dispatch import work_session_key

    if root.assignee_bot_id is None:
        return
    live = await session.scalars(
        select(Task.id).where(
            Task.bot_id == root.assignee_bot_id,
            Task.session_key == work_session_key(root.code),
            Task.status.in_(tasks.OPEN),
        )
    )
    for turn_id in live:
        await tasks.request_cancel(session, turn_id, reason)
    from coreman.core.chat import background_runs

    # 说完一句、后台任务还在跑的那一轮：后台阶段一并关掉。
    await background_runs.close_for_session(
        session, root.assignee_bot_id, work_session_key(root.code), "user"
    )


async def recalled(
    session: AsyncSession, root: WorkTask, row: WorkTaskMessage, now: datetime, base_url: str
) -> None:
    """依据的消息被撤回：先暂停这件事，删掉那条消息带来的附件，等 `RESEND_WAIT` 再复盘。"""
    from coreman.core.work_tasks import progress, turns

    row.state, row.recalled_at = "recalled", now
    attached = list(
        await session.scalars(
            select(WorkTaskAttachment).where(
                WorkTaskAttachment.work_task_id == root.id,
                WorkTaskAttachment.message_id == row.message_id,
            )
        )
    )
    for item in attached:
        stored = await session.get(StoredObject, item.object_id)
        if stored is not None:
            stored.expires_at = now  # 对象存储清理时删掉；附件行先删
        await session.delete(item)
    if not _root_open(root):
        return
    turns.unsay(root, f"edited:{row.id}:")
    who = await _sender_name(session, row)
    # 停下的几轮留到继续之后，只去掉撤回的这一条自己的话（见 `turns.keep`）；已经暂停着的，之前
    # 留过的也去掉。
    noted = (root.delivery or {}).get("github_wake") or []
    lost = [*turns.parked(root), *(item["turn"] for item in noted if item.get("turn"))]
    await turns.keep_open(session, root, lost)
    if not progress.is_paused(root):
        await _cancel_turns(session, root, "依据的消息被撤回")
        root.ask = None
        root.waiting_on = waits.keep(
            root, {"kind": "paused", "by": RECALL_KIND, "human_text": "原消息已撤回，先暂停"}
        )
        root.status = "waiting"
    add_event(
        session,
        root,
        kind="comment",
        actor_type="system",
        actor_id=None,
        human_text=clip(f"{who}撤回了一条消息，先暂停：{row.content or '（内容未知）'}", 200),
        detail={"recalled": row.message_id, "files_removed": len(attached)},
    )
    await progress.refresh(session, root, base_url=base_url)


async def _sender_name(session: AsyncSession, row: WorkTaskMessage) -> str:
    from coreman.core.db.models import UserIdentity

    if not row.sender_pid:
        return "有人"
    user = await session.scalar(
        select(User)
        .join(UserIdentity, UserIdentity.user_id == User.id)
        .where(UserIdentity.platform == "feishu", UserIdentity.platform_user_id == row.sender_pid)
    )
    return name_of(user) if user else "有人"


async def _resends(session: AsyncSession, row: WorkTaskMessage) -> list[InboundEvent]:
    """撤回之后，同一个人在同一个群里发的新消息（按消息去重，取最早收到的那份）。"""
    if not row.sender_pid or row.recalled_at is None:
        return []
    events = await session.scalars(
        select(InboundEvent)
        .where(
            InboundEvent.platform == "feishu",
            InboundEvent.chat_id == row.chat_id,
            InboundEvent.kind == "message",
            InboundEvent.sender_platform_user_id == row.sender_pid,
            InboundEvent.received_at > row.alive_at,
            InboundEvent.received_at <= row.recalled_at + RESEND_WAIT,
            InboundEvent.platform_msg_id != row.message_id,
        )
        .order_by(InboundEvent.received_at)
    )
    seen: dict[str, InboundEvent] = {}
    for event in events:
        seen.setdefault(event.platform_msg_id, event)
    return list(seen.values())


async def hand_back(
    session: AsyncSession, root: WorkTask, event_id: int, note: str, *, kept: str = ""
) -> bool:
    """作为补充交回执行员工（回复挂在 `event_id` 那条消息上）。`kept` 见 `hand_off`。"""
    from coreman.core.chat.dispatch import hand_off
    from coreman.core.db.models import UserIdentity

    if root.assignee_bot_id is None:
        return False
    pid = ""
    principal = root.principal_user_id or root.requester_user_id
    if principal is not None:
        pid = (
            await session.scalar(
                select(UserIdentity.platform_user_id).where(
                    UserIdentity.user_id == principal, UserIdentity.platform == "feishu"
                )
            )
            or ""
        )
    await hand_off(
        session,
        root,
        event_id=event_id,
        requester_pid=pid,
        note=note,
        dedupe=uuid.uuid4().hex,
        kept=kept,
    )
    return True


async def _someone_else(
    session: AsyncSession, root: WorkTask, row: WorkTaskMessage
) -> Speaker | None:
    """发这条消息的不是代表人：返回他是谁（认不出的没有 `user_id`）；是代表人的返回空。"""
    principal = root.principal_user_id or root.requester_user_id
    if principal is None:
        return None
    sender = await resolve_speaker(
        session, platform="feishu", platform_user_id=row.sender_pid or ""
    )
    return sender if sender.user_id != principal else None


async def _able(session: AsyncSession, bot: Bot, sender: Speaker) -> User | None:
    """认得出、又用得了这位员工的人。"""
    from coreman.core.api_tasks.service import allowed_to_use

    user = await session.get(User, sender.user_id) if sender.user_id else None
    if user is None or user.status != "active" or not await allowed_to_use(session, bot, user.id):
        return None
    return user


async def _pass_on(
    session: AsyncSession,
    root: WorkTask,
    sender: Speaker,
    row: WorkTaskMessage,
    event_id: int,
    note: str,
) -> None:
    """别人改过、重发的话，和他在群里说的一样交（见 `dispatch.record`）：以他自己的身份做，他成为
    代表人。代表人锁定的不换：需求负责人以他自己的身份做，其他人的只进讨论。

    没锁定、又认不出他或他用不了这位员工的：不交，经过里记着改后的内容。"""
    from coreman.core.chat.dispatch import hand_off, speaks_directly

    bot = await session.get(Bot, root.assignee_bot_id) if root.assignee_bot_id else None
    if bot is None:
        return
    user = await session.get(User, sender.user_id) if sender.user_id else None
    able = await _able(session, bot, sender) is not None
    if not root.principal_pinned:
        if user is None or not able:
            return
        borrowed = await borrows(session, root, user)
        drive(root, user.id)
        add_event(
            session,
            root,
            kind="comment",
            actor_type="system",
            actor_id=None,
            human_text=f"{name_of(user)}改了自己说的话，之后以{name_of(user)}的身份做",
            detail=borrowed,
        )
        await hand_off(
            session,
            root,
            event_id=event_id,
            requester_pid=row.sender_pid or "",
            note=note,
            dedupe=uuid.uuid4().hex,
        )
        return
    direct = able and user is not None and speaks_directly(root, user.id)
    await hand_off(
        session,
        root,
        event_id=event_id,
        requester_pid=row.sender_pid or "",
        note=note,
        dedupe=uuid.uuid4().hex,
        discussion=None if direct else [str(user.id)] if user is not None else [],
        act_as=(str(user.id), name_of(user)) if direct and user is not None else None,
    )


async def _go_on(session: AsyncSession, root: WorkTask, who: str, sender: Speaker) -> None:
    """别人撤回后重发了：停下前代表人没做完的先接着做，仍以代表人的身份；重发的内容另外交。

    代表人这时起不来：锁定的照旧留着；没锁定的接下来要换成重发的人时，留着的话不能并进他那一轮。"""
    from coreman.core.chat.dispatch import is_lead
    from coreman.core.work_tasks import execute, github_hooks, progress, turns
    from coreman.core.work_tasks.service import WorkTaskError

    bot = await session.get(Bot, root.assignee_bot_id) if root.assignee_bot_id else None
    if bot is None:
        return
    paused, before = root.waiting_on, root.delivery
    root.waiting_on = waits.keep(root, {"kind": "queue", "human_text": "排队等下一轮开始"})
    kept = github_hooks.take_wakes(root)
    note = (
        f"{who}撤回了一条消息，又重发了，这件事接着做。撤回的那条不再作数，"
        "这一轮只接着做停下前没做完的；重发的内容平台另外交给你，没有交的就是用不了你，不用管。"
    )
    try:
        async with session.begin_nested():
            await execute.start(
                session,
                root,
                bot=bot,
                trigger="patrol" if is_lead(root) else "retry",
                triggered_by={"auto": RECALL_KIND},
                note=note + kept,
                original=None if is_lead(root) else kept.strip(),
                silent=root.requester_bot_id is not None or progress.group_root(root),
                said=turns.news(kept),
            )
    except WorkTaskError as exc:
        # 代表人这时用不了它：留着的不丢，重发的内容仍然交。
        await session.refresh(root)
        root.waiting_on, root.delivery = paused, before
        log.warning("work_task_resend_resume_failed", code=root.code, reason=exc.message)
        held = (root.delivery or {}).get("github_wake") or []
        if (
            not root.principal_pinned
            and any(item.get("turn") for item in held)
            and await _able(session, bot, sender)
        ):
            left = [item for item in held if not item.get("turn")]
            root.delivery = {**(root.delivery or {}), "github_wake": left}
            add_event(
                session,
                root,
                kind="comment",
                actor_type="system",
                actor_id=None,
                human_text=clip(f"停下前没做完的没能接着做：{exc.message}；要做请再说一次", 200),
            )


async def review(
    session: AsyncSession, root: WorkTask, row: WorkTaskMessage, base_url: str
) -> None:
    """撤回 `RESEND_WAIT` 之后：重发了就按新内容接着做，没重发就问发起人还做不做。"""
    from coreman.core.work_tasks import github_hooks, progress

    # 这件事是没锁着读出来的：先锁住重读，人刚点了暂停、取消的以他为准，攒着的话也取最新的。
    await session.refresh(root, with_for_update=True)
    if not _root_open(root) or not progress.is_paused(root):
        # 这期间已经有人点了继续、取消，或事情结束了：以人的处理为准。
        row.state = "settled"
        return
    if (root.waiting_on or {}).get("by") != RECALL_KIND:
        row.state = "settled"
        return
    found = await _resends(session, row)
    if found:
        for event in found:
            await remember(session, root, event)
        sender = await _someone_else(session, root, row)
        who = "发起人" if sender is None else await _sender_name(session, row)
        new = "；".join(_plain((e.payload or {}).get("parts") or []) for e in found)
        note = clip(
            f"{who}撤回了原来那条，重发了：旧「{row.content or '（内容未知）'}」→ 新「{new}」。"
            "按新内容重新判断怎么做（之前按旧内容做的，该改的改）。",
            1500,
        )
        row.state = "resent"
        add_event(
            session,
            root,
            kind="comment",
            actor_type="system",
            actor_id=None,
            human_text=clip(
                f"撤回后重发，按新内容接着做：{new}"
                if sender is None
                else f"{who}撤回后重发：{new}",
                200,
            ),
            detail={"recalled": row.message_id, "resent": [e.platform_msg_id for e in found]},
        )
        if sender is None:
            await hand_back(session, root, found[-1].id, note, kept=github_hooks.take_wakes(root))
        else:
            await _go_on(session, root, who, sender)
            await _pass_on(session, root, sender, row, found[-1].id, note)
        await progress.refresh(session, root, base_url=base_url)
        return
    row.state = "asked"
    await _ask(session, root, row)


async def _ask(session: AsyncSession, root: WorkTask, row: WorkTaskMessage) -> None:
    """没重发：在群里问发起人这件事还做不做。"""
    from coreman.core.api_tasks.service import feishu_user_id
    from coreman.core.work_tasks.progress import CONTROL_EVENT, sender_id

    bot_id = sender_id(root) or row.bot_id
    principal = root.principal_user_id or root.requester_user_id
    pid = await feishu_user_id(session, principal) if principal else None
    mention = f"<at id={pid}></at> " if pid else ""
    text = (
        f"{mention}你撤回了 {root.code}（{clip(root.title, 30)}）依据的那条消息"
        f"「{clip(row.content or '（内容未知）', 80)}」，这件事先暂停了。还要继续吗？"
    )

    def button(label: str, verb: str, kind: str) -> dict[str, Any]:
        return {
            "tag": "button",
            "text": {"tag": "plain_text", "content": label},
            "type": kind,
            "behaviors": [
                {
                    "type": "callback",
                    "value": {
                        "task_id": f"personal:{root.id}",
                        "event_key": CONTROL_EVENT,
                        "level": verb,
                    },
                }
            ],
        }

    card = {
        "schema": "2.0",
        "task_id": f"personal:{root.id}",
        "header": {
            "template": "orange",
            "title": {"tag": "plain_text", "content": clip(f"{root.code} 原消息已撤回", 60)},
        },
        "body": {
            "elements": [
                {"tag": "markdown", "content": text},
                button("继续", CHOICE_KEEP, "primary"),
                button("不做了", CHOICE_DROP, "default"),
            ]
        },
    }
    await outbox.add(
        session,
        bot_id=bot_id,
        platform="feishu",
        kind="send",
        dedupe_key=f"work-task:{root.id}:recall:{row.id}",
        target={"chat_id": row.chat_id},
        payload={"card": card},
    )
    add_event(
        session,
        root,
        kind="comment",
        actor_type="system",
        actor_id=None,
        human_text="原消息撤回后没重发：在群里问发起人还做不做",
        detail={"recalled": row.message_id},
    )


async def edited(
    session: AsyncSession, root: WorkTask, row: WorkTaskMessage, new: str, base_url: str
) -> None:
    """依据的消息改过：以这版为准，作为补充交回员工；暂停中、已结束的只记下新内容。"""
    from coreman.core.work_tasks import progress, turns

    old, row.content = row.content, new
    if not _root_open(root):
        return
    sender = await _someone_else(session, root, row)
    who = "发起人" if sender is None else await _sender_name(session, row)
    add_event(
        session,
        root,
        kind="comment",
        actor_type="system",
        actor_id=None,
        human_text=clip(
            f"发起人改过原消息，以这版为准：{new}"
            if sender is None
            else f"{who}改过自己发的消息，改后是：{new}",
            200,
        ),
        detail={"edited": row.message_id},
    )
    if progress.is_paused(root) and sender is not None and sender.user_id is not None:
        # 继续推进那一轮不按别人改后的做，请他继续后再说一次。
        turns.say_later(root, f"edited:{row.id}:{uuid.uuid4().hex[:8]}", [str(sender.user_id)])
    if progress.is_paused(root) or row.event_id is None:
        return
    note = clip(
        f"{who}改过这条消息，以这版为准：「{new}」（原来是「{old or '（内容未知）'}」）。"
        "按改后的内容接着做，之前按旧内容做的该改的改。",
        1500,
    )
    if sender is None:
        await hand_back(session, root, row.event_id, note)
    else:
        await _pass_on(session, root, sender, row, row.event_id, note)
    await progress.refresh(session, root, base_url=base_url)


async def tick(session: AsyncSession, now: datetime, cipher: Cipher, base_url: str) -> int:
    """查一轮：读该查的依据消息，处理撤回、改过；撤回满 `RESEND_WAIT` 的复盘。返回处理了几件。

    读消息时不占着事务，几条一起读；读完一条一个短事务写回，写之前锁住重读：读的这几秒里事情可能
    结束了，或这条已经由开工前的核对处理过了。
    """
    due = list(
        await session.execute(
            select(WorkTaskMessage.id, WorkTaskMessage.message_id, WorkTask.id, Bot)
            .join(WorkTask, WorkTask.id == WorkTaskMessage.work_task_id)
            .join(Bot, Bot.id == WorkTaskMessage.bot_id, isouter=True)
            .where(
                WorkTaskMessage.state == "alive",
                WorkTaskMessage.created_at >= now - TRACK,
                WorkTask.status.in_(WORK_TASK_OPEN),
                or_(
                    WorkTaskMessage.checked_at.is_(None),
                    WorkTaskMessage.checked_at <= now - CHECK_EVERY,
                ),
            )
            .order_by(WorkTaskMessage.checked_at.asc().nulls_first())
            .limit(PER_TICK)
        )
    )
    await session.commit()
    read = await _probe_all([(message_id, bot) for _, message_id, _, bot in due], cipher)
    found = {
        mark_id: (root_id, seen) for (mark_id, _, root_id, _), seen in zip(due, read, strict=True)
    }

    async def checked(mark_id: int) -> int:
        root_id, seen = found[mark_id]
        if seen is None or not (seen.deleted or seen.updated):
            # 没变、没读到：只记查过了，不用动这件事。
            await _mark_checked(session, mark_id, now, alive=seen is not None)
            return 0
        root = await one_by_one.lock(session, root_id)
        if root is None:
            return 0
        mark = await _lock_mark(session, mark_id, root_id, "alive")
        if mark is None or not _root_open(root):
            return 0
        mark.checked_at = now
        if seen.deleted:
            await recalled(session, root, mark, now, base_url)
            return 1
        mark.alive_at = now
        # 记下的那版 @ 过、改后去掉了的人，读回的消息里没有名字，要从原事件里取。
        event = await session.get(InboundEvent, mark.event_id) if mark.event_id else None
        raw = ((event.payload if event else None) or {}).get("raw") or {}
        before = mention_names(((raw.get("event") or {}).get("message") or {}).get("mentions"))
        known = replace(seen, mentions=(*seen.mentions, *before.values()))
        if not substantively_changed(mark.content, known):
            return 0
        await edited(session, root, mark, seen.text, base_url)
        return 1

    changed = await one_by_one.each(session, found, "source", checked)
    waiting = {
        mark_id: root_id
        for mark_id, root_id in await session.execute(
            select(WorkTaskMessage.id, WorkTaskMessage.work_task_id)
            .where(
                WorkTaskMessage.state == "recalled",
                WorkTaskMessage.recalled_at <= now - RESEND_WAIT,
            )
            .limit(PER_TICK)
        )
    }
    await session.commit()

    async def reviewed(mark_id: int) -> int:
        root = await one_by_one.lock(session, waiting[mark_id])
        if root is None:
            return 0
        mark = await _lock_mark(session, mark_id, root.id, "recalled")
        if mark is None:
            return 0
        await review(session, root, mark, base_url)
        return 1

    return changed + await one_by_one.each(session, waiting, "recall", reviewed)


async def _probe_all(items: list[tuple[str, Bot | None]], cipher: Cipher) -> list[Probe | None]:
    """一起读这些消息，同时最多 `PARALLEL` 条；同一个机器人共用一个客户端。没读到的是 None。"""
    clients: dict[uuid.UUID, FeishuClient] = {}
    slots = asyncio.Semaphore(PARALLEL)

    async def one(message_id: str, bot: Bot | None) -> Probe | None:
        if bot is None or bot.platform != "feishu":
            return None
        async with slots:
            try:
                return await probe(bot, cipher, message_id, clients)
            except Exception as exc:  # noqa: BLE001 一条出错不拖累别的
                log.warning("work_task_source_probe_failed", **failure_fields(exc))
                return None

    try:
        return await asyncio.gather(*(one(message_id, bot) for message_id, bot in items))
    finally:
        for client in clients.values():
            await client.aclose()


async def _mark_checked(session: AsyncSession, mark_id: int, now: datetime, *, alive: bool) -> None:
    await session.execute(
        update(WorkTaskMessage)
        .where(WorkTaskMessage.id == mark_id, WorkTaskMessage.state == "alive")
        .values(checked_at=now, **({"alive_at": now} if alive else {}))
    )


async def _lock_mark(
    session: AsyncSession, mark_id: int, root_id: int, state: str
) -> WorkTaskMessage | None:
    """锁住这条依据的消息并重读；状态变了、转到了别的任务名下的返回 None。先锁任务再锁它。"""
    mark: WorkTaskMessage | None = await session.scalar(
        select(WorkTaskMessage)
        .where(
            WorkTaskMessage.id == mark_id,
            WorkTaskMessage.work_task_id == root_id,
            WorkTaskMessage.state == state,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return mark
