"""任务附件：挂在顶层任务上的文件，存在对象存储里，做这件事的 AI 员工随时可以再取。

- 群里发来的：每个任务回合开始前，平台把触发这一轮的消息里的文件，连同同一个人在这之前
  `WINDOW` 内在这个群发的文件，一起存成附件（用当时收到那条消息的机器人身份下载）。
- 任务页上传的。

AI 员工用 `list_attachments` 看有哪些，`read_attachment` 取一个限时下载链接（`LINK_TTL`）。
任务没结束一直留着；结束（完成或取消）后再留 `CLOSED_KEEP`，重新打开又一直留着；结束后才传的从传的
那天算起。
同一件事里内容相同的文件只存一份。

上传的人、能管这件事的人可以删（`remove`）：附件行马上删，文件交给对象存储清理。
群里来的文件删掉后在时间线上记下是哪条消息的哪个文件，之后的回合不再收回来。
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.chat.collaboration_setup import credentials
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    WORK_TASK_OPEN,
    Bot,
    InboundEvent,
    StoredObject,
    User,
    WorkTask,
    WorkTaskAttachment,
    WorkTaskEvent,
)
from coreman.core.logging import failure_fields, get_logger
from coreman.core.object_store import MAX_SIZE, object_store
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import delivery
from coreman.core.work_tasks.service import WorkTaskError, add_event, can_manage, clip

if TYPE_CHECKING:
    from coreman.core.config import Settings

log = get_logger(__name__)

WINDOW = timedelta(minutes=30)
MAX_PER_TASK = 50
# 一轮最多收这么多个（下载要时间，剩下的下一轮再收）。
MAX_PER_ROUND = 10
OPEN_KEEP = timedelta(days=3650)
CLOSED_KEEP = timedelta(days=90)
LINK_TTL = timedelta(minutes=30)
LINK_AAD = "work_task_attachment_link.v1"
DOWNLOAD_PATH = "/api/runtime/work-tasks/attachment"
NOTE_NAMES = 8
# 删附件那条时间线记录里 `agent_detail` 的键。
REMOVED = "removed_attachment"


@dataclass(frozen=True)
class Pending:
    """群里一条消息里的一个文件，还没存成附件。"""

    bot_id: uuid.UUID
    message_id: str
    file_key: str
    kind: str  # image / file
    filename: str | None
    sender_pid: str | None
    event_id: int


async def root_of(session: AsyncSession, row: WorkTask) -> WorkTask:
    if row.root_id is None or row.root_id == row.id:
        return row
    return await session.get(WorkTask, row.root_id) or row


async def listed(session: AsyncSession, root_id: int) -> list[WorkTaskAttachment]:
    return list(
        await session.scalars(
            select(WorkTaskAttachment)
            .where(WorkTaskAttachment.work_task_id == root_id)
            .order_by(WorkTaskAttachment.id)
        )
    )


def can_remove(root: WorkTask, row: WorkTaskAttachment, user: User) -> bool:
    """上传的人，或能管这件事的人（发起人、代表人、执行人、验收人、管理员）。"""
    return row.added_by_user_id == user.id or can_manage(root, user)


async def remove(
    session: AsyncSession, root: WorkTask, row: WorkTaskAttachment, user: User, now: datetime
) -> None:
    """删一个附件：附件行马上删，文件交给对象存储清理；没权限抛 WorkTaskError。"""
    if root.origin_ref:
        raise WorkTaskError(409, "这是自动记下的记录，请在原处处理")
    if not can_remove(root, row, user):
        raise WorkTaskError(403, "只有上传的人、发起人、代表人、执行人、验收人或管理员能删附件")
    stored = await session.get(StoredObject, row.object_id)
    if stored is not None:
        stored.expires_at = now
    gone: dict[str, Any] = {"id": row.id, "filename": row.filename}
    if row.message_id and row.file_key:
        gone |= {"message_id": row.message_id, "file_key": row.file_key}
    await session.delete(row)
    add_event(
        session,
        root,
        kind="comment",
        actor_type="human",
        actor_id=str(user.id),
        human_text=clip(f"删了附件：{row.filename}", 200),
        detail={REMOVED: gone},
    )


def _keep_until(root: WorkTask, now: datetime) -> datetime:
    if root.status in WORK_TASK_OPEN or root.closed_at is None:
        return now + OPEN_KEEP
    return max(root.closed_at, now) + CLOSED_KEEP


async def _chunks(data: bytes) -> AsyncIterator[bytes]:
    yield data


async def add(
    session: AsyncSession,
    cfg: Settings,
    root: WorkTask,
    data: bytes,
    *,
    filename: str,
    content_type: str,
    source: str,
    message_id: str | None = None,
    file_key: str | None = None,
    user_id: uuid.UUID | None = None,
    by_name: str = "",
) -> WorkTaskAttachment:
    """存一个附件；同一件事里内容相同的已经有了就返回原来那个。超出上限抛 WorkTaskError。"""
    import hashlib

    if not data:
        raise WorkTaskError(422, "文件是空的")
    if len(data) > MAX_SIZE:
        raise WorkTaskError(413, f"单个文件不能超过 {MAX_SIZE // 1024 // 1024}MB")
    digest = hashlib.sha256(data).hexdigest()
    same = await session.scalar(
        select(WorkTaskAttachment).where(
            WorkTaskAttachment.work_task_id == root.id, WorkTaskAttachment.sha256 == digest
        )
    )
    if same is not None:
        return same
    count = await session.scalar(
        select(func.count())
        .select_from(WorkTaskAttachment)
        .where(WorkTaskAttachment.work_task_id == root.id)
    )
    if (count or 0) >= MAX_PER_TASK:
        raise WorkTaskError(409, f"一件事最多 {MAX_PER_TASK} 个附件")
    now = utcnow()
    stored = await object_store(cfg).put(
        session, _chunks(data), filename=filename, content_type=content_type, now=now
    )
    stored.expires_at = _keep_until(root, now)
    row = WorkTaskAttachment(
        work_task_id=root.id,
        object_id=stored.id,
        filename=stored.filename,
        content_type=stored.content_type,
        size=stored.size,
        sha256=digest,
        source=source,
        message_id=message_id,
        file_key=file_key,
        added_by_user_id=user_id,
        added_by_name=clip(by_name, 60),
    )
    session.add(row)
    await session.flush()
    add_event(
        session,
        root,
        kind="comment",
        actor_type="human" if user_id else "system",
        actor_id=str(user_id) if user_id else None,
        human_text=clip(f"加了附件：{row.filename}", 200),
        detail={"attachment_id": row.id},
    )
    return row


def _media(event: InboundEvent) -> list[tuple[str, str, str, str | None]]:
    """一条消息里的文件和图片：(消息 ID, 资源 key, image/file, 文件名)。"""
    found = []
    for part in (event.payload or {}).get("parts") or []:
        if not isinstance(part, dict) or part.get("type") not in ("image", "file"):
            continue
        ref = part.get("ref") or {}
        mid, key = ref.get("message_id"), ref.get("file_key")
        if isinstance(mid, str) and isinstance(key, str) and mid and key:
            name = part.get("filename")
            found.append((mid, key, str(part["type"]), str(name) if name else None))
    return found


async def pending(session: AsyncSession, root: WorkTask, event: InboundEvent) -> list[Pending]:
    """这一轮该收、还没收的群文件：触发消息里的，和同一个人之前 `WINDOW` 内发的。"""
    if event.platform != "feishu" or event.chat_type != "group" or not event.chat_id:
        return []
    sender = event.sender_platform_user_id
    events = [event]
    if sender:
        events += list(
            await session.scalars(
                select(InboundEvent)
                .where(
                    InboundEvent.platform == "feishu",
                    InboundEvent.chat_id == event.chat_id,
                    InboundEvent.kind == "message",
                    InboundEvent.sender_platform_user_id == sender,
                    InboundEvent.received_at >= event.received_at - WINDOW,
                    InboundEvent.received_at <= event.received_at,
                    InboundEvent.id != event.id,
                )
                .order_by(InboundEvent.received_at.desc())
                .limit(50)
            )
        )
    known = {
        (mid, key)
        for mid, key in await session.execute(
            select(WorkTaskAttachment.message_id, WorkTaskAttachment.file_key).where(
                WorkTaskAttachment.work_task_id == root.id,
                WorkTaskAttachment.message_id.is_not(None),
            )
        )
    }
    for detail in await session.scalars(
        select(WorkTaskEvent.agent_detail).where(
            WorkTaskEvent.work_task_id.in_(delivery.batches(root)),
            WorkTaskEvent.agent_detail.has_key(REMOVED),
        )
    ):
        gone = detail.get(REMOVED) or {}
        if gone.get("message_id") and gone.get("file_key"):
            known.add((gone["message_id"], gone["file_key"]))
    found: dict[tuple[str, str], Pending] = {}
    for item in events:
        for mid, key, kind, name in _media(item):
            if (mid, key) in known or (mid, key) in found:
                continue
            found[(mid, key)] = Pending(item.bot_id, mid, key, kind, name, sender, item.id)
    return list(found.values())[:MAX_PER_ROUND]


async def _download(bot: Bot, cipher: Cipher, item: Pending) -> tuple[bytes, str, str | None]:
    from coreman.core.platforms.feishu import FeishuClient
    from coreman.core.platforms.feishu_media import FeishuMediaFetcher

    config = credentials(bot, cipher)
    fetcher = FeishuMediaFetcher(
        FeishuClient(config["app_id"], config["app_secret"]),
        message_id=item.message_id,
        max_bytes=MAX_SIZE,
    )
    ref = {"message_id": item.message_id, "file_key": item.file_key, "type": item.kind}
    try:
        if item.kind == "image":
            media = await fetcher.fetch_image(ref)
        else:
            media = await fetcher.fetch_file(ref, filename=item.filename)
    finally:
        await fetcher.aclose()
    return media.data, media.mime, media.filename


def _image_name(mime: str, index: str) -> str:
    ext = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}
    return f"image-{index}.{ext.get(mime, 'img')}"


async def collect(
    factory: async_sessionmaker[AsyncSession],
    settings: Callable[[], Settings],
    cipher: Cipher,
    *,
    code: str,
    event_id: int | None,
) -> int:
    """开轮前把群里发给这件事的文件存成附件。不拦这一轮：下载失败的跳过、下一轮再试。"""
    if event_id is None:
        return 0
    async with factory() as session:
        row = await session.scalar(select(WorkTask).where(WorkTask.code == code))
        event = await session.get(InboundEvent, event_id)
        if row is None or event is None:
            return 0
        root = await root_of(session, row)
        todo = await pending(session, root, event)
        # 文件来自的消息也是这件事的依据：撤回时连附件一起处理（见 sources）。
        from coreman.core.work_tasks import sources

        for item_event_id in {p.event_id for p in todo}:
            found = await session.get(InboundEvent, item_event_id)
            if found is not None:
                await sources.remember(session, root, found)
        await session.commit()
        wanted = {p.bot_id for p in todo}
        bots = {b.id: b for b in await session.scalars(select(Bot).where(Bot.id.in_(wanted)))}
        root_id = root.id
    if not todo:
        return 0
    cfg = settings()
    saved = 0
    for item in todo:
        bot = bots.get(item.bot_id)
        if bot is None:
            continue
        try:
            data, mime, name = await _download(bot, cipher, item)
        except Exception as exc:  # noqa: BLE001 拿不到就跳过，下一轮再试
            log.warning(
                "work_task_attachment_download_failed", code_task=code, **failure_fields(exc)
            )
            continue
        filename = name or (
            _image_name(mime, item.file_key[-6:]) if item.kind == "image" else "file"
        )
        async with factory() as session:
            locked = await session.get(WorkTask, root_id, with_for_update=True)
            if locked is None:
                return saved
            try:
                await add(
                    session,
                    cfg,
                    locked,
                    data,
                    filename=filename,
                    content_type=mime,
                    source="feishu",
                    message_id=item.message_id,
                    file_key=item.file_key,
                )
                await session.commit()
                saved += 1
            except WorkTaskError as exc:
                await session.rollback()
                log.info("work_task_attachment_skipped", code_task=code, reason=exc.message)
                if exc.status == 409:
                    return saved
    return saved


def link(cipher: Cipher, base_url: str, attachment_id: int, now: datetime) -> str:
    expires = int((now + LINK_TTL).timestamp())
    token = cipher.encrypt(f"{attachment_id}:{expires}", LINK_AAD)
    return f"{base_url.rstrip('/')}{DOWNLOAD_PATH}?{urlencode({'token': token})}"


def link_target(cipher: Cipher, token: str, now: datetime) -> int | None:
    """链接指向的附件 ID；伪造、过期都返回 None。"""
    try:
        plain = cipher.decrypt(token, LINK_AAD)
    except (ValueError, TypeError):
        return None
    raw_id, _, raw_expires = plain.partition(":")
    if not raw_id.isdecimal() or not raw_expires.isdecimal():
        return None
    if now.timestamp() >= int(raw_expires):
        return None
    return int(raw_id)


def brief(row: WorkTaskAttachment) -> dict[str, Any]:
    return {
        "id": row.id,
        "filename": row.filename,
        "content_type": row.content_type,
        "size": row.size,
        "from": row.added_by_name or ("群里发的" if row.source == "feishu" else "任务页上传"),
        "added_at": row.created_at.isoformat() if row.created_at else None,
    }


def _size(n: int) -> str:
    if n >= 1024 * 1024:
        return f"{n / 1024 / 1024:.1f}MB"
    return f"{max(1, n // 1024)}KB"


async def note(session: AsyncSession, row: WorkTask) -> str | None:
    """本轮提示里的一行：这件事有哪些附件、怎么看。"""
    root = await root_of(session, row)
    rows = await listed(session, root.id)
    if not rows:
        return None
    names = "、".join(f"{a.filename}（{_size(a.size)}）" for a in rows[:NOTE_NAMES])
    more = f" 等 {len(rows)} 个" if len(rows) > NOTE_NAMES else f"，共 {len(rows)} 个"
    return (
        f"这件事的附件：{names}{more}（群里发给这件事的文件、任务页上传的都在这里）。"
        "要看哪个就用 read_attachment 取下载链接，不要让人重新发。"
    )


async def sweep(session: AsyncSession, now: datetime) -> None:
    """附件的保留期跟着任务走：结束后再留 `CLOSED_KEEP`（结束后才传的从传的
    那天算起），重新打开又一直留着。"""
    open_statuses = list(WORK_TASK_OPEN)
    await session.execute(
        text(
            """
            UPDATE stored_objects so
               SET expires_at = greatest(wt.closed_at, a.created_at)
                                + make_interval(days => :closed_days)
              FROM work_task_attachments a
              JOIN work_tasks wt ON wt.id = a.work_task_id
             WHERE so.id = a.object_id
               AND wt.status <> ALL(:open_statuses)
               AND wt.closed_at IS NOT NULL
               AND so.expires_at > greatest(wt.closed_at, a.created_at)
                                + make_interval(days => :closed_days)
            """
        ),
        {"closed_days": CLOSED_KEEP.days, "open_statuses": open_statuses},
    )
    await session.execute(
        text(
            """
            UPDATE stored_objects so
               SET expires_at = :far
              FROM work_task_attachments a
              JOIN work_tasks wt ON wt.id = a.work_task_id
             WHERE so.id = a.object_id
               AND (wt.status = ANY(:open_statuses) OR wt.closed_at IS NULL)
               AND so.expires_at < :threshold
            """
        ),
        {
            "far": now + OPEN_KEEP,
            "threshold": now + OPEN_KEEP - timedelta(days=30),
            "open_statuses": open_statuses,
        },
    )
