"""人在任务页上改了要求、传了附件、重开：交给正在做这件事的员工，不等它碰巧再开一轮。

- 改了标题、说明、背景与要求、截止时间，或传了附件：叫执行员工接着做，说明里写清改了什么。
  同一个人接连改、接连传的合成一轮：那一轮排在 `GATHER` 以后，等着的时候还能往里并。
- 重开：当场开工，不用再点一次「开工」；接手的是人就重新发一张卡问他。
- 暂停中、停着等额度或等人办一件有时限的事时只记，跟着之后那一轮一起交（见 later）。

谁改的就以谁的身份做，和补充一样（见 `execute.resume`）；管不了这件事的人传的附件只记在经过里。
员工在自己这一轮里用他登录过的命令行改的、传的，不把自己再叫起来（见 `by_itself`）。
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import tasks
from coreman.core.chat.dispatch import work_session_key
from coreman.core.db.models import WORK_TASK_OPEN, Bot, Task, User, WorkTask, WorkTaskEvent
from coreman.core.work_tasks import (
    execute,
    feishu_access,
    flow,
    gate,
    later,
    progress,
    service,
    turns,
    unsettled,
    view,
    waits,
    wakeups,
)
from coreman.core.work_tasks.service import WorkTaskError, add_event, clip, name_of, now

TRIGGER = "edited"
# 接连改几处、传几个文件时合成一轮：最后一次之后再等这么久才开始，从第一次算起不超过 GATHER_MAX。
GATHER = timedelta(seconds=30)
GATHER_MAX = timedelta(minutes=2)
SINCE = "since"
# 那一轮里有他传的附件：接着传的也交给那一件。
FILES = "files"
OLD_MAX = 200
NEW_MAX = 600
# 员工停下来要材料时，`waiting_on` 里给人看的那句的开头（见 worker 的 `settle_turn`）。
WANTS = "等补充："
# 重新问的卡上背景放多少字，和 ask_human 发的一样。
CONTEXT_MAX = 300
STATED = {"title": "标题", "summary": "一句话说明", "brief": "背景与要求"}


# ---- 改要求、说明、截止时间 ---------------------


@dataclass(frozen=True)
class Stated:
    """改之前是什么样。"""

    title: str
    summary: str
    brief: str
    due_at: datetime | None


def stated(row: WorkTask) -> Stated:
    return Stated(row.title, row.summary or "", row.brief or "", row.due_at)


def _cut(text: str, limit: int) -> str:
    text = text.strip()
    if not text:
        return "（空）"
    return text if len(text) <= limit else f"{text[:limit]}…（共 {len(text)} 字）"


def _when(at: datetime | None) -> str:
    return f"{at.astimezone(waits.WAKE_ZONE):%Y-%m-%d %H:%M}（北京时间）" if at else "没有截止时间"


def _changes(was: Stated, row: WorkTask) -> list[str]:
    lines = []
    for key, label in STATED.items():
        old, new = getattr(was, key), str(getattr(row, key) or "")
        if old != new:
            lines.append(f"- {label}：\n  原来：{_cut(old, OLD_MAX)}\n  现在：{_cut(new, NEW_MAX)}")
    if was.due_at != row.due_at:
        lines.append(f"- 截止时间：{_when(was.due_at)} → {_when(row.due_at)}")
    return lines


async def by_itself(session: AsyncSession, rows: list[WorkTask], user: User) -> bool:
    """不是在页面上来的一次改动（命令行、令牌都可能在员工手里）：这几件里正有一轮以他的身份在跑，
    多半是员工自己动的手。没有在跑的就当是他本人。"""
    found = await session.scalar(
        select(Task.id)
        .where(
            Task.session_key.in_([work_session_key(row.code) for row in rows]),
            Task.status.in_(tasks.ACTIVE),
            Task.user_id == user.id,
        )
        .limit(1)
    )
    return found is not None


async def edited(
    session: AsyncSession, row: WorkTask, user: User, was: Stated, *, on_page: bool = True
) -> None:
    """改完之后：做这件事的员工看得到的几样变了，叫它按新的接着做。优先级、验收这些不叫。"""
    lines = _changes(was, row)
    if not lines:
        return
    if row.status == "review" and all(line.startswith("- 截止时间") for line in lines):
        return  # 已经交付、在等验收：只改了截止时间，没有要重做的。
    said = (
        f"{name_of(user)}在任务页改了这件事，按现在的接着做，已经做了的、和现在的要求对不上的改过来：\n"
        + "\n".join(lines)
    )
    if not on_page and await by_itself(session, [row], user):
        later.keep(row, f"{TRIGGER}:{uuid.uuid4().hex}", said)
        return
    await _tell(session, row, user, said)


# ---- 附件 ---------------------


async def attached(
    session: AsyncSession,
    root_id: int,
    code: str,
    user: User,
    filename: str,
    *,
    base_url: str,
    on_page: bool = True,
) -> None:
    """任务页上传了附件（调用方已提交）：交给正在等材料的那件，没有就交给整件事的执行员工。

    附件都记在顶层的事上，不知道是给谁的：先看他传的时候停在哪件的页面、哪件在等他。
    一件一件锁、各自提交：和子任务收尾同一时刻发生时不会互相等。
    """
    root = await session.get(WorkTask, root_id)
    if root is None:
        return
    tree = await view.subtree(session, root)
    if not on_page and await by_itself(session, tree, user):
        return
    targets = await _for_material(session, tree, code, user) or [root]
    ids = [row.id for row in targets]
    await session.commit()
    said = (
        f"{name_of(user)}在任务页传了附件《{clip(filename, 100)}》：用 list_attachments 找到它、"
        "read_attachment 取来看，和你在做的有关就用上。"
    )
    for row_id in ids:
        row = await session.get(WorkTask, row_id, with_for_update=True, populate_existing=True)
        assert row is not None
        if row.status != "review" and (
            service.can_manage(row, user) or (_wants(row) and service.wakeable(row, user))
        ):
            before_ask, before_status = row.ask, row.status
            await _tell(session, row, user, said, files=True)
            await flow.settle(
                session,
                row,
                before_ask=before_ask,
                before_status=before_status,
                actor_id=user.id,
                base_url=base_url,
            )
        await session.commit()


def _wants(row: WorkTask) -> bool:
    """员工停下来在等人补材料。"""
    waiting = row.waiting_on or {}
    return (
        row.assignee_bot_id is not None
        and row.status == "waiting"
        and waiting.get("kind") == "human"
        and str(waiting.get("human_text") or "").startswith(WANTS)
    )


async def _for_material(
    session: AsyncSession, tree: list[WorkTask], code: str, user: User
) -> list[WorkTask]:
    # 他刚改过、传过，那一轮还没开始的几件（值：里面有没有他传的附件），接着传的能并进去。
    gathering: dict[str, bool] = {}
    for key, by in await session.execute(
        select(Task.session_key, Task.payload["work_triggered_by"]).where(
            Task.session_key.in_([work_session_key(row.code) for row in tree]),
            *_gathered_by(user),
        )
    ):
        gathering[key] = gathering.get(key, False) or bool(by.get(FILES))
    # 停在哪件的页面传的：它在等材料，或他刚改过它（一改就排上了，不再算「等补充」）。
    # 顶层的页面上谁的材料都会传，刚改过它不算。
    here = [
        row
        for row in tree
        if row.code == code
        and (_wants(row) or (row.parent_id is not None and work_session_key(row.code) in gathering))
    ]
    asking = [row for row in tree if _wants(row)]
    his = [row for row in asking if (row.waiting_on or {}).get("user_id") == str(user.id)]
    sent = [row for row in tree if gathering.get(work_session_key(row.code))]
    return here or his or sent or asking


# ---- 叫执行员工 ---------------------


async def _tell(
    session: AsyncSession, row: WorkTask, user: User, said: str, *, files: bool = False
) -> None:
    """把这段话交给 `row` 的执行员工，排在它在跑的那一轮后面。调用方已锁住这一行、核对过权限。

    在等的子任务、CI、约好的时间、没答的卡照旧等（见 waits）。没开工的、已结束的不用叫：开工时
    自己会读到。
    """
    bot = await session.get(Bot, row.assignee_bot_id) if row.assignee_bot_id else None
    if (
        bot is None
        or row.origin_ref
        or row.claimed_at is None
        or row.status not in ("in_progress", "waiting", "review")
    ):
        return
    if _not_now(row):
        later.keep(row, f"{TRIGGER}:{uuid.uuid4().hex}", said)
        return
    if await _join(session, row, user, said, files):
        return
    note = said
    if service.waiting_for_children(row):
        note = await execute.waiting_note(session, row, said)
    elif service.waiting_approval(row):
        note += (
            f"\n你原来停着{(row.waiting_on or {}).get('human_text') or '等审批'}："
            "还要等就再调一次 wait_for_approval。"
        )
    # 改在保存点外面、失败时自己改回：保存点回滚会让改过的行过期，之后再读要重新加载。
    before = row.principal_user_id
    service.drive(row, user.id)
    try:
        async with session.begin_nested():
            await execute.start(
                session,
                row,
                bot=bot,
                trigger=TRIGGER,
                triggered_by={
                    "user_id": str(user.id),
                    "name": name_of(user),
                    SINCE: now().isoformat(),
                    **({FILES: True} if files else {}),
                },
                note=note,
                silent=row.requester_bot_id is not None or progress.group_root(row),
                wake=True,
                run_after=now() + GATHER,
            )
    except WorkTaskError as exc:
        row.principal_user_id = before
        later.keep(row, f"{TRIGGER}:{uuid.uuid4().hex}", said)
        add_event(
            session,
            row,
            kind="resume_failed",
            actor_type="system",
            actor_id=None,
            human_text=clip(f"没能告诉{bot.name}：{exc.message}；它下次开工时一起交给它", 200),
            detail={"reason": exc.message},
        )


def _not_now(row: WorkTask) -> bool:
    """只记、不叫：暂停了；在等额度、等节点，叫了也跑不成；停着等人填凭证、点写操作的确认卡、
    点飞书授权，插进来一轮之后就没人记得还在等他，他办完（或过期，见 expiry）那一轮一起交。"""
    waiting = row.waiting_on or {}
    return progress.is_paused(row) or (
        row.status == "waiting"
        and (
            waiting.get("kind") in (wakeups.RETRY, feishu_access.WAITING_KIND)
            or bool(waiting.get("write_card") or waiting.get("credential"))
        )
    )


def _gathered_by(user: User, triggers: tuple[str, ...] = (TRIGGER,)) -> tuple[Any, ...]:
    return (
        Task.kind == "chat",
        Task.status == "queued",
        Task.cancel_requested_at.is_(None),
        Task.payload["work_trigger"].astext.in_(triggers),
        # 按谁动的手认，不按以谁的身份做认：代表人锁定时每个人的都以代表人的身份做。
        Task.payload["work_triggered_by"]["user_id"].astext == str(user.id),
        # 断了排在以后重来的不算：到时间才能做，并进去、提前了都不对。
        ~Task.payload.has_key(tasks.REDO_KEY),
    )


async def _gathering(
    session: AsyncSession, row: WorkTask, user: User, triggers: tuple[str, ...] = (TRIGGER,)
) -> Task | None:
    """他改了、传了之后排着、还没开始的那一轮，锁住返回；正被认领的不算。"""
    if row.assignee_bot_id is None:
        return None
    found: Task | None = await session.scalar(
        select(Task)
        .where(
            Task.bot_id == row.assignee_bot_id,
            Task.session_key == work_session_key(row.code),
            *_gathered_by(user, triggers),
        )
        .order_by(Task.id.desc())
        .limit(1)
        .with_for_update(key_share=True, skip_locked=True)
        .execution_options(populate_existing=True)
    )
    return found


async def _join(session: AsyncSession, row: WorkTask, user: User, said: str, files: bool) -> bool:
    """他刚改过、那一轮还没开始：并进去，再等一会儿看他还改不改。"""
    turn = await _gathering(session, row, user)
    if turn is None:
        return False
    _write(turn, lambda note: turns.join(note, said))
    by = turn.payload["work_triggered_by"]
    if files:
        turn.payload = {**turn.payload, "work_triggered_by": {**by, FILES: True}}
    since = datetime.fromisoformat(by[SINCE])
    turn.run_after = min(now() + GATHER, since + GATHER_MAX)
    return True


# ---- 重开 ---------------------


async def reopened(session: AsyncSession, row: WorkTask, user: User, reason: str) -> str:
    """重开之后：AI 员工当场接着做，接手的是人就重新发卡问他。返回没能开工的原因，开成了是空串。"""
    parent = await session.get(WorkTask, row.parent_id) if row.parent_id else None
    why = ""
    if parent is not None and parent.status not in WORK_TASK_OPEN:
        why = f"上级任务 {parent.code} 已结束，没人等这件的结果"
    if why and progress.is_question(row):
        _not_started(session, row, why)
        return why
    if row.assignee_user_id is not None:
        # 他自己重开自己手上的事，不用再问他接不接；重开他答过的问题是要重新答。
        if row.assignee_user_id != user.id or progress.is_question(row):
            await _ask_again(session, row, user, reason)
        return ""
    bot = await session.get(Bot, row.assignee_bot_id) if row.assignee_bot_id else None
    if bot is None:
        return ""
    if not why:
        note = f"{name_of(user)}把这件事重开了" + (
            f"：{reason.strip()}" if reason.strip() else "。"
        )
        note += "\n先看之前做到哪、交付了什么，在那上面接着做，做过的不用重做。"
        before = row.principal_user_id
        service.drive(row, user.id)
        try:
            async with session.begin_nested():
                await execute.start(
                    session,
                    row,
                    bot=bot,
                    trigger="web",
                    triggered_by={"user_id": str(user.id), "name": name_of(user)},
                    note=note,
                    silent=row.requester_bot_id is not None,
                )
        except WorkTaskError as exc:
            row.principal_user_id = before
            why = exc.message
    if why:
        # 开不了：留着等人叫它，任务页上有「开工」。
        row.start_mode = "manual"
        _not_started(session, row, why)
    return why


def _not_started(session: AsyncSession, row: WorkTask, why: str) -> None:
    add_event(
        session,
        row,
        kind="start_failed",
        actor_type="system",
        actor_id=None,
        human_text=clip(
            f"重开后没有{'重新问他' if progress.is_question(row) else '自动开工'}：{why}", 200
        ),
        detail={"reason": why},
    )


async def _ask_again(session: AsyncSession, row: WorkTask, user: User, reason: str) -> None:
    """接手的是别人：重开前的卡已经收了，重新发一张要他做的。

    问人的问题按原来的问法再问一遍。合并卡、发布卡、验收卡说的是当时那几个提交，照旧发会让他
    点到过时的东西：不发，停在他手里，由牵头的员工重新问。
    """
    assert row.assignee_user_id is not None
    if not progress.is_question(row):
        row.status = "todo"
        row.ask = service.ask_accept(row, row.assignee_user_id, name_of(user), reason.strip())
        return
    asked = await session.scalar(
        select(WorkTaskEvent.agent_detail)
        .where(WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == "asked")
        .order_by(WorkTaskEvent.id.desc())
        .limit(1)
    )
    if not asked or any(asked.get(key) for key in ("merge", "release", "acceptance", "notice")):
        return
    ask = service.make_ask(
        kind="question",
        to_user_id=row.assignee_user_id,
        question=str(asked["question"]),
        options=[o for o in asked.get("options") or [] if o != service.FORWARD],
        why=str(asked.get("why") or ""),
    )
    if items := asked.get("items"):
        ask["items"], ask["options"] = items, [dict(service.ITEMS_OPTION)]
    ask["options"] = [*ask["options"], dict(service.FORWARD)]
    ask["context"] = clip(" ".join(str(asked.get("context") or "").split()), CONTEXT_MAX)
    root = await session.get(WorkTask, row.root_id) if row.root_id else None
    if decide := gate.deciders(root):
        ask["deciders"] = decide
    row.status, row.ask = "todo", ask


# ---- 评论 ---------------------


async def added(session: AsyncSession, row: WorkTask, user: User, said: str, silent: bool) -> bool:
    """他在评论里又补了一句：前面有他排着、还没开始的一轮就并进去，不用再等，返回并进去没有。"""
    turn = await _gathering(session, row, user, ("comment", TRIGGER))
    if turn is None:
        return False
    # 攒着的那一轮是等他把话说全的：他已经另外说了话，不用再等。
    turn.run_after = min(turn.run_after, now())
    if bool(turn.payload.get("work_silent")) != silent:
        return False  # 那一轮不出声，并进去他就看不到答复：另排一轮，跟在它后面
    if waits.answered_by(row, user.id):
        return False  # 手里的卡问的正是他，这句当他答了：另排一轮，排的时候把卡收回
    _write(turn, lambda note: turns.join(note, said))
    return True


async def following(session: AsyncSession, row: WorkTask, turn_id: int) -> Task | None:
    """排在 `turn_id` 后面、还没开始的下一轮，锁住返回。"""
    found: Task | None = await session.scalar(
        select(Task)
        .where(
            Task.bot_id == row.assignee_bot_id,
            Task.session_key == work_session_key(row.code),
            Task.kind == "chat",
            Task.status == "queued",
            Task.id > turn_id,
            Task.cancel_requested_at.is_(None),
        )
        .order_by(Task.id)
        .limit(1)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    return found


async def kept_for_next(
    session: AsyncSession,
    row: WorkTask,
    turn_id: int,
    turn: Task,
    decided: str,
    *,
    reply: str,
    status: str,
    waiting: dict[str, Any] | None,
) -> None:
    """这一轮收尾时后面已经排着一轮（`turn`）：它定下来的（`decided`）先留着，写在后面那一轮说明的
    最前面。那一轮只答一句就照留着的办，要改就重新收尾（见 `unsettled`）。"""
    _, delivered, result = decided.partition("刚交付过：")
    if delivered:
        row.summary = clip(result, service.SUMMARY_MAX)
    event = add_event(
        session,
        row,
        kind="comment",
        actor_type="system",
        actor_id=None,
        human_text=clip(f"这一轮{decided}；之后又有新的话，处理完再定", 200),
        detail={"reply": reply},
        chat_task_id=turn_id,
    )
    await session.flush()
    unsettled.hold(row, turn=turn_id, event=event.id, status=status, waiting=waiting)
    head = (
        f"你上一轮{decided}。\n那一轮开始之后又有下面的事。要改、或能接着往下做了，就做完重新收尾"
        "（交付、请批准、报卡住都按新的再来一次）；不用改就直接回答，平台照上一轮的办，不用再写一遍。"
    )
    _write(turn, lambda note: turns.join(head, note))


async def ended_with_more(
    session: AsyncSession,
    row: WorkTask,
    turn_id: int,
    turn: Task | None,
    *,
    result: str,
    asked: str,
) -> None:
    """同上，但那一轮不留（牵头的、没跑成的）：以后面那一轮（`turn`）为准，只把这一轮的事告诉它。

    `result`：这一轮交付的结果，照样记下；`asked`：这一轮发出去、还没人处理的卡或表单。
    """
    heads = []
    if result:
        row.summary = clip(result, service.SUMMARY_MAX)
        add_event(
            session,
            row,
            kind="comment",
            actor_type="system",
            actor_id=None,
            human_text=clip(f"交付过：{result}；之后又有新的话，处理完再定稿", 200),
            detail={"result": result},
            chat_task_id=turn_id,
        )
        heads.append(
            f"你上一轮刚交付过：{result}\n那一轮开始之后又有下面的事。要改就改完重新交付；"
            "不用改就照原样再交一次（结果、汇报、交付后的安排都写上），不然不算交付。"
        )
    if asked:
        heads.append(
            f"你上一轮发出的{asked}还没人处理，仍然有效，他处理完平台会交回你：没处理之前不算做完，"
            "还要等就在回复第一行写「还缺：…」。"
        )
    if turn is not None and heads:
        _write(turn, lambda note: turns.join(*heads, note))


def _write(turn: Task, change: Callable[[str], str]) -> None:
    """改排着的那一轮的说明；另记着要办的事的（又断了从那里取），一起改。"""
    payload = dict(turn.payload)
    for key in ("work_note", turns.ORIGINAL_KEY):
        if key in payload:
            payload[key] = change(str(payload[key] or ""))[: turns.NOTE_LIMIT]
    turn.payload = payload
