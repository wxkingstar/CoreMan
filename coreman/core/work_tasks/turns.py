"""任务会话里排的一轮断了以后，它的说明怎么再交出去。

说明（载荷 `work_note`）只在排队那一刻写进这一轮：人补的话、子任务的结果、GitHub 的动静都在里面，
那一轮没做完就断了，不管的话就没人再看到。人点完确认卡、存好凭证、审批有了结果之后续接的那一轮
也一样：做过什么只写在那一轮的载荷上。这里只管取出、并进后面排着的一轮、照原样再排一次、
暂停时留到继续那一轮；要不要重来、等多久由 `wakeups` 和 `recover` 定。
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from sqlalchemy import or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks import WORK_SYNTHETIC_PREFIX
from coreman.core.assistants.approvals import batch as assistant_writes
from coreman.core.bus import tasks
from coreman.core.chat.background_runs import OWNER_KINDS
from coreman.core.chat.dispatch import DISCUSSION, work_session_key
from coreman.core.cloud_proxy import confirm as cloud_confirm
from coreman.core.cloud_proxy.resume import RESUME_KIND as APPROVAL_KIND
from coreman.core.cloud_proxy.resume import resume_text
from coreman.core.db.models import (
    Bot,
    CloudPendingApproval,
    CredentialRequest,
    InboundEvent,
    Task,
    User,
    WorkTask,
    WorkTaskMessage,
)
from coreman.core.feishu_docs import resume as feishu_resume
from coreman.core.personal_credentials.cards import delivered_resume_text
from coreman.core.personal_credentials.service import RESUME_KIND as CREDENTIAL_KIND
from coreman.core.systems_catalog import confirm as systems_confirm
from coreman.core.work_tasks import gate, stand_in
from coreman.core.work_tasks.service import BORROWED, borrows, name_of, now

# 重来的一轮，说明开头固定是这句：做过的写操作可能已经生效，先核对再动手。
INTERRUPTED = "上一轮中断了，先核对上次做到哪，再接着做。"
KEPT_HEAD = "之前停下的那一轮还没做完，它原来的说明（先核对做到哪，没做的接着做）：\n"
NOTE_LIMIT = 20000
KEPT_LIMIT = 10000
# 平台自动接着做的几种触发方式（见 `wakeups`）。
RESUMED = ("quota", "retry", "runtime")
# 这一轮要办的事，不含平台写的开头：说明不只是要办的事时另记一份，又断了从这里取，不会一层套
# 一层，也不会漏掉重来之前后补的话。没有这个键的，说明本身就是要办的事。
ORIGINAL_KEY = "work_original"
# 说明里不是这一轮自己的那部分：并进来的、之前断掉的几轮要办的事，跟着一起交的 GitHub 动静。
# 这一轮依据的消息撤回时只留这些（见 `keep`）。
OTHERS_KEY = "work_others"
# 本人点了确认卡之后平台替他执行的结果，只写在续接那一轮的载荷上（各键在各自的模块里定义）。
RESULTS = {
    systems_confirm.RESULT_KEY: "业务系统写操作",
    cloud_confirm.RESULT_KEY: "云服务写操作",
    assistant_writes.RESULT_KEY: "飞书写操作",
    feishu_resume.CONFIRM_RESULT_KEY: "飞书操作",
}
WRITTEN_HEAD = "平台已经替他执行过这些，不要重做：\n"
# 定时复盘那一轮的说明，后面接任务编号（见 `patrol.judge`）：说的是当时的情况，后面那一轮自己
# 会看，不转达；过了截止、到了它自己定的时间这类只说一次的，写法不同，照样转达。
PATROL_HEAD = "这一轮是平台巡检："
# 之前没能叫起它、跟着这一轮一起交的 GitHub 动静，开头是这句（见 `github_hooks.with_missed`）。
MISSED_LEAD = "之前 GitHub 上有这些动静，没能及时交给你"
# 之前存着的子任务结果、子任务上的话（见 `flow.with_stored`）；排着时又并进来的（见 `folding`）。
CHILD_LEAD = "你忙着或停着的时候，子任务那边有这些，还没交给你"
MORE_LEAD = "这一轮开始前又来了这些："
# 子任务的结果在说明里从「### 编号」到这一句为止（见 `flow._child_result`）：说明太长时只省这一段里
# 的，人说的话、别的事不动；那一轮被停掉时也从这里认出它带着哪几件。问人的、合并卡发布卡的编号是
# T-12-Q1 这样，一样要认得。
RESULT_END = "（以上是 {} 的结果）"
_RESULT = re.compile(r"^### (T-\d+(?:-Q\d+)*) .*?^（以上是 \1 的结果）$", re.S | re.M)
_RESULT_MIN = 300
# 跟着这一轮一起交的、别人在子任务上说的话（见 `results.say`），和平台告诉它的动静（见 `news`），
# 那一轮被停掉时还回去。
SAID_KEY = "work_said"
# 说明已经交出去了：暂停、取消、换人时先收走，这一轮过一会儿才真的停下；停下时不再收一遍。
TAKEN_KEY = "work_note_taken"
# 暂停时停下、继续后另排的别人那几轮（见 `apart`）。断了再排的也带着。暂停期间别人说的、改的要求
# 另排的一轮记在触发人上（见 `execute._pass`）。
APART_KEY = "work_apart"
AUTHORIZED = "他刚完成了飞书授权，之前因为没授权没做成的接着做。"
# 再排一次时照搬的键：以谁的身份、什么方式做。其余的描述那一轮自己在队列里的状态，不带。
_CARRIED = (
    APART_KEY,
    "work_task_id",
    "work_trigger",
    "work_triggered_by",
    "work_silent",
    "work_quiet",
    "work_mode",
    "work_speakers",
    "work_readonly",
    OTHERS_KEY,
    SAID_KEY,
    "bot_key",
    "platform_user_id",
)


def _handed(turn: Task) -> bool:
    return turn.kind == "chat" and "work_task_id" in (turn.payload or {})


def from_platform(turn: Task) -> bool:
    """平台交给它的一轮（开工、交回结果、转达补充、续接），不是有人在群里直接 @ 它。"""
    return _handed(turn) or continues(turn)


def continues(turn: Task) -> bool:
    """他点完确认卡、完成授权、存好凭证，或审批有了结果之后，平台续接的一轮。"""
    if turn.kind != "chat":
        return turn.kind in OWNER_KINDS
    return any((turn.payload or {}).get(key) for key in (*RESULTS, feishu_resume.PAYLOAD_KEY))


def limited(turn: Task) -> bool:
    """讨论汇总、只读排查：不以谁的身份动手，重来时也只能照这个方式。"""
    payload = turn.payload or {}
    return payload.get("work_mode") == DISCUSSION or bool(payload.get("work_readonly"))


# ---- 这一轮要办的事 ---------------------


def join(*texts: str) -> str:
    return "\n\n".join(text for text in texts if text)


def results_in(text: str) -> list[str]:
    """说明里带着哪几件子任务的结果。"""
    return list(dict.fromkeys(found[1] for found in _RESULT.finditer(text)))


def without_results(text: str) -> str:
    """去掉说明里子任务的结果，只留一句：结果另外交一次。"""
    return _RESULT.sub(lambda found: f"（{found[1]} 的结果另附）", text)


def taken(turn: Task) -> bool:
    return bool((turn.payload or {}).get(TAKEN_KEY))


def take(turn: Task) -> None:
    turn.payload = {**(turn.payload or {}), TAKEN_KEY: True}


def fit(text: str, limit: int) -> str:
    """说明太长：从最旧的子任务结果省起，留开头几行，全文用工具看得到。人说的话、别的事一句不省，
    所以这些本身就超过上限时，返回的会比 `limit` 长。"""
    over = len(text) - limit

    def shorten(found: re.Match[str]) -> str:
        nonlocal over
        code, tail = found[1], "\n" + RESULT_END.format(found[1])
        cut = f"\n……（太长，后面省略了，全文用 get_task 查 {code}）"
        body = found[0].removesuffix(tail).removesuffix(cut)
        kept = body[: max(_RESULT_MIN, len(body) - over - len(cut))]
        if over <= 0 or len(kept) + len(cut) >= len(body):
            return found[0]
        short = kept + cut + tail
        over -= len(found[0]) - len(short)
        return short

    return _RESULT.sub(shorten, text) if over > 0 else text


async def _message(session: AsyncSession, turn: Task) -> InboundEvent | None:
    """带起这一轮的那条消息；平台自己写的开工消息不算。"""
    if turn.inbound_event_id is None:
        return None
    event = await session.get(InboundEvent, turn.inbound_event_id)
    if event is None or event.platform_msg_id.startswith(WORK_SYNTHETIC_PREFIX):
        return None
    return event


def _parts(event: InboundEvent) -> list[dict[str, Any]]:
    return [p for p in (event.payload or {}).get("parts") or [] if isinstance(p, dict)]


def _attached(event: InboundEvent) -> bool:
    """消息里带着图片、文件：转成文字就没有了，只能连那条消息一起再交一次。"""
    return any(
        p.get("type") in ("image", "file") or (p.get("type") == "quote" and p.get("refs"))
        for p in _parts(event)
    )


async def _own(session: AsyncSession, turn: Task) -> str:
    """这一轮自己要办的事，不含它那条消息的原文和点卡执行的结果（这两样它自己带着）。"""
    if turn.kind == "chat":
        return await _asked(session, turn)
    # 续接的一轮：它停着时先记下、开始时一起交的话写在 `work_note`（见 worker 的 `_with_kept`）。
    return join(await _asked(session, turn), str((turn.payload or {}).get("work_note") or ""))


async def _asked(session: AsyncSession, turn: Task) -> str:
    payload = turn.payload or {}
    if turn.kind == CREDENTIAL_KIND:
        return await _credentials(session, payload)
    if turn.kind == APPROVAL_KIND:
        approval = await session.get(CloudPendingApproval, str(payload.get("external_id") or ""))
        if approval is None:
            return ""
        return resume_text(
            approval_id=approval.approval_id or "",
            status=approval.status,
            product=approval.product,
            action=approval.action,
            reason=approval.reason or "",
        )
    if turn.kind == "choice_submit":
        # 那一轮没了，存着的答案也清掉了；多半已经写进会话。
        return "他刚答了你在选择卡上问的问题：看对话里他选了什么，找不到就再问他一次。"
    if ORIGINAL_KEY in payload:
        return str(payload[ORIGINAL_KEY] or "")
    if payload.get("work_trigger") in RESUMED:
        # 平台自动叫它接着做的一轮：说明只是平台写的那句开头，没有要转达的。
        return ""
    return str(payload.get("work_note") or "")


async def _credentials(session: AsyncSession, payload: dict[str, Any]) -> str:
    row = await session.get(CredentialRequest, uuid.UUID(str(payload.get("credential_request_id"))))
    if row is None:
        return ""
    if row.deliver is not None:
        return delivered_resume_text(row.deliver)
    keys = "、".join(str(f.get("key")) for f in row.fields)
    if row.save:
        return f"他已通过安全表单存好凭证 {keys}，在环境变量里，不用再要。接着做之前的事。"
    return (
        f"他通过安全表单给过一次性密钥 {keys}，只在断掉的那一轮里有效，现在已经没有了："
        "先核对用上没有，还需要就重新请他填。"
    )


async def original_note(session: AsyncSession, turn: Task, *, message: bool = True) -> str:
    """这一轮要办的事：那条消息的原文、平台写给它的说明、点卡之后已经执行过的。

    `message`：再排的一轮还挂在同一条消息上时传 False，原文它自己会读到。
    """
    payload = turn.payload or {}
    event = await _message(session, turn) if message else None
    said = "\n".join(
        str(p.get("text") or p.get("transcript"))
        for p in (_parts(event) if event is not None else [])
        if p.get("text") or p.get("transcript")
    )
    written = [f"- {name}：{payload[key]}" for key, name in RESULTS.items() if payload.get(key)]
    return join(
        WRITTEN_HEAD + "\n".join(written) if written else "",
        AUTHORIZED if payload.get(feishu_resume.PAYLOAD_KEY) else "",
        said,
        await _own(session, turn),
    )


def with_original(head: str, original: str) -> str:
    """重来那一轮的说明：开头写为什么又来一轮，后面接原来要办的事。"""
    return fit(
        head + (f"\n\n上一轮要办的事（原来的说明）：\n{original}" if original else ""), NOTE_LIMIT
    )


def _beside(*texts: str) -> dict[str, Any]:
    others = join(*texts)
    return {OTHERS_KEY: fit(others, NOTE_LIMIT)} if others else {}


def with_left_over(
    note: str, left: str, original: str | None = None, others: str = ""
) -> tuple[str, dict[str, Any]]:
    """新排一轮的说明（`note`）后面接上之前断掉的（`left`），返回说明和要写进载荷的键。

    `original`：说明里除了平台写的开头，真正要办的事；不传表示说明本身就是。
    `others`：说明里已经带着的、不是这一轮自己的那部分（见 `OTHERS_KEY`）。
    """
    extra = _beside(others.strip(), left)
    if left:
        original = join(left, note if original is None else original)
        note = join(note, with_original(INTERRUPTED, left))
    if original is not None:
        extra[ORIGINAL_KEY] = fit(original, NOTE_LIMIT)
    return note, extra


def _passed_on(row: WorkTask, original: str) -> str:
    """要转达给别的一轮的：巡检的话不转达，跟着它一起交的 GitHub 动静、子任务结果留下。"""
    if not original.startswith(f"{PATROL_HEAD}{row.code}"):
        return original
    found = [original.find(lead) for lead in (MISSED_LEAD, CHILD_LEAD, MORE_LEAD)]
    return original[min((at for at in found if at >= 0), default=len(original)) :]


def folded(row: WorkTask, later: Task, note: str, original: str | None) -> dict[str, Any]:
    """`note` 并进排着的 `later`（见 `folding`）：返回要改的载荷键。那一轮又断了、带起它的消息
    撤回了，并进来的都还在。`original`：`note` 里真正要办的事，不传就是它本身。"""
    payload = later.payload or {}
    out = _beside(str(payload.get(OTHERS_KEY) or ""), note)
    if ORIGINAL_KEY in payload or original is not None or payload.get("work_trigger") in RESUMED:
        own = payload.get(ORIGINAL_KEY)
        if own is None and payload.get("work_trigger") not in RESUMED:
            own = payload.get("work_note")
        both = join(_passed_on(row, str(own or "")), note if original is None else original)
        out[ORIGINAL_KEY] = fit(both, NOTE_LIMIT)
    return out


def news(text: str) -> list[dict[str, Any]]:
    """说明里平台告诉它的动静（PR 上的评论、检查、发布、等到了的事）：只说一次，另记一份。"""
    return [{"news": text.strip()}] if text.strip() else []


def said_in(*lost: Task) -> list[dict[str, Any]]:
    """这几轮带着的、别人在子任务上说的话和平台告诉它的动静：说明并进新的一轮时一起记过去，新的
    一轮再停下时才放得回来。"""
    return [item for turn in lost for item in (turn.payload or {}).get(SAID_KEY) or []]


def said_with(*payloads: dict[str, Any]) -> dict[str, Any]:
    """几轮并成一轮：各自带着的、别人在子任务上说的话合在一起。"""
    said = [item for payload in payloads for item in payload.get(SAID_KEY) or []]
    return {SAID_KEY: said} if said else {}


# ---- 并进别的一轮，或照原样再排 ---------------------


async def _folds(
    session: AsyncSession, turn: Task, *, platform_user_id: str, plain: bool, silent: bool
) -> bool:
    """断掉的这一轮能不能并进以 `platform_user_id` 的身份做的另一轮（`plain`：那一轮照常动手，
    不是讨论汇总、只读排查；`silent`：那一轮不出声）。

    不能用这个人的权限去办那个人说的事；并进不出声的一轮，说话的人就等不到答复；带着图片、文件的
    要连那条消息一起交，都另排一轮。
    """
    event = await _message(session, turn)
    speaker = (turn.payload or {}).get("platform_user_id") or (
        event.sender_platform_user_id if event is not None else None
    )
    by = (turn.payload or {}).get("work_triggered_by") or {}
    return (
        speaker == platform_user_id
        and plain
        # 他自己补的、没有权限写业务系统的（见 service.borrows），不并进他答了问他的那一轮。
        and not ("act_as" in by and BORROWED in by)
        and not limited(turn)
        and not (silent and not (turn.payload or {}).get("work_silent"))
        and not (event is not None and _attached(event))
    )


async def _folds_into(session: AsyncSession, turn: Task, later: Task) -> bool:
    payload = later.payload or {}
    return await _folds(
        session,
        turn,
        platform_user_id=str(payload.get("platform_user_id") or ""),
        plain=not limited(later),
        silent=bool(payload.get("work_silent")),
    )


async def merge(
    session: AsyncSession, row: WorkTask, turn: Task, *, postponed: bool = False
) -> bool:
    """后面已经排着一轮的，把断掉那一轮的说明并进去，返回并进去没有。

    只并进以同一个人的身份、同样方式做的一轮（见 `_folds`）。正被认领的跳过（锁不到），由调用方
    另排一轮。`postponed`：排在以后才重来的也算（同样断在额度上：一起等，不越排越多）。
    """
    later_on = ~tasks.not_postponed()
    waiting = await session.scalars(
        select(Task)
        .where(
            Task.bot_id == turn.bot_id,
            Task.session_key == work_session_key(row.code),
            Task.kind == "chat",
            Task.status == "queued",
            Task.id != turn.id,
            or_(Task.id > turn.id, later_on),
            true() if postponed else ~later_on,
            Task.cancel_requested_at.is_(None),
        )
        .order_by(Task.run_after, Task.id)
        .with_for_update(key_share=True, skip_locked=True)
        .execution_options(populate_existing=True)
    )
    for later in waiting:
        if not _handed(later) or not await _folds_into(session, turn, later):
            continue
        original = _passed_on(row, await original_note(session, turn))
        if original:
            own = _passed_on(row, await _own(session, later))
            both = join(original, own) if later.id > turn.id else join(own, original)
            later.payload = {
                **later.payload,
                "work_note": with_original(INTERRUPTED, both),
                ORIGINAL_KEY: fit(both, NOTE_LIMIT),
                **_beside(str(later.payload.get(OTHERS_KEY) or ""), original),
                **said_with(later.payload, turn.payload or {}),
            }
        return True
    return False


async def again(
    session: AsyncSession,
    row: WorkTask,
    turn: Task,
    *,
    head: str,
    before: str = "",
    said: list[dict[str, Any]] | None = None,
    run_after: datetime | None = None,
    extra: dict[str, Any] | None = None,
) -> bool:
    """照原样再排一次：同一条消息、同一个身份，说明换成 `head` 接上原来要办的事（`before` 是并给
    它的、更早断掉的，`said` 见 `said_in`）。一轮最多再排一次，返回这次排了没有。"""
    payload = {k: v for k, v in (turn.payload or {}).items() if k in _CARRIED}
    if not _handed(turn):
        # 直接找它说的、点完卡续接的：再排的是平台交给它的一轮，仍以原来那个人的身份做。
        payload["work_trigger"] = "retry"
        user = await session.get(User, turn.user_id) if turn.user_id else None
        if user is not None and user.id != (row.principal_user_id or row.requester_user_id):
            by = {"act_as": str(user.id), "act_as_name": name_of(user)}
            if row.principal_pinned:
                from coreman.core.systems_catalog import work_writes

                # 写上 act_as 就当他答过：原来那一轮不能写业务系统的，再排一次也不能。
                if await work_writes.refused(session, row, user.id, turn.payload or {}):
                    by[BORROWED] = str(user.id)
            payload["work_triggered_by"] = by
        event = (
            await session.get(InboundEvent, turn.inbound_event_id)
            if turn.inbound_event_id is not None
            else None
        )
        if event is not None and event.chat_id == work_session_key(row.code):
            # 来源那一轮就不出声，没有会话可回。
            payload["work_silent"] = True
    original = join(before, await original_note(session, turn, message=False))
    made = await tasks.enqueue(
        session,
        tasks.NewTask(
            bot_id=turn.bot_id,
            kind="chat",
            user_id=turn.user_id,
            inbound_event_id=turn.inbound_event_id,
            session_key=work_session_key(row.code),
            dedupe_key=f"work-again:{turn.id}",
            run_after=run_after,
            payload={
                **payload,
                "work_task_id": row.id,
                "work_note": with_original(head, original),
                ORIGINAL_KEY: fit(original, NOTE_LIMIT),
                **_beside(before, str(payload.get(OTHERS_KEY) or "")),
                **said_with({SAID_KEY: said}, payload),
                "serialize_session": True,
                **(extra or {}),
            },
        ),
    )
    return made is not None


async def regroup(
    session: AsyncSession, lost: Iterable[Task]
) -> list[tuple[Task, str, list[dict[str, Any]]]]:
    """断掉的几轮重来时，前面一轮能并进后面一轮的就并：返回要重来的每一轮，和并给它的话（后一样
    见 `said_in`）。"""
    groups: list[tuple[Task, str, list[dict[str, Any]]]] = []
    for turn in lost:
        before, said = "", []
        if groups and await _folds_into(session, groups[-1][0], turn):
            earlier, more, told = groups.pop()
            before = join(more, await original_note(session, earlier))
            said = [*told, *said_in(earlier)]
        groups.append((turn, before, said))
    return groups


async def replays(session: AsyncSession, turn: Task) -> bool:
    """重来时只能照原样再排一次，不能当成代表人的一轮新叫：讨论汇总、只读排查，挂着群里一条消息
    的（原话、附件都在那条消息上），点完卡、存好凭证续接的（要以他的身份做）。"""
    return limited(turn) or not _handed(turn) or await _message(session, turn) is not None


# ---- 暂停 ---------------------


async def keep(session: AsyncSession, row: WorkTask, turn: Task) -> None:
    """暂停了：这一轮的说明留着，和暂停期间攒的话一起交给继续推进那一轮
    （见 `github_hooks.take_wakes`）。调用方已锁住任务这一行。

    依据的消息撤回了的那一轮，它自己要办的不留，只留跟着它一起交的别人的话、别的动静；之前留过
    的也按这个改（先暂停、后撤回）。
    """
    data = dict(row.delivery or {})
    kept = list(data.get("github_wake") or [])
    if not from_platform(turn):
        # 有人直接找它说的：他那句不留，它带走的动静、结果放回任务上。
        from coreman.core.work_tasks import results  # 它引用本模块

        results.put_back(row, turn, own=True)
        return
    withdrawn = await _withdrawn(session, row, turn)
    if any(item.get("turn") == turn.id for item in kept):
        if not withdrawn:
            return
        kept = [item for item in kept if item.get("turn") != turn.id]
    elif taken(turn):
        return  # 留过，已经交给继续推进的那一轮；这一轮到这时才停下
    take(turn)
    if withdrawn:
        note = str((turn.payload or {}).get(OTHERS_KEY) or "")
    else:
        note = await original_note(session, turn)
    if note:
        item = {"at": now().isoformat(), "turn": turn.id, "note": KEPT_HEAD + fit(note, KEPT_LIMIT)}
        if row.principal_pinned and turn.user_id and (_others(row, turn) or limited(turn)):
            # 不并进代表人那一轮，另排（见 `apart`）。依据的消息撤回了的不能照原样再排。
            item |= {"apart": "words" if withdrawn else "again", "speakers": _speakers(turn)}
            if withdrawn:
                if not (note := _not_his(turn)):
                    row.delivery = {**data, "github_wake": kept}
                    return
                item["note"] = KEPT_HEAD + fit(note, KEPT_LIMIT)
        kept.append(item)
    row.delivery = {**data, "github_wake": kept}


def _not_his(turn: Task) -> str:
    """消息撤回了的一轮里不是它自己的那部分，平台先交代的一段（见 `folding.head`）不算谁说的话。"""
    from coreman.core.work_tasks.folding import PARTS_KEY  # 它引用本模块

    payload = turn.payload or {}
    note = str(payload.get(OTHERS_KEY) or "")
    for part in payload.get(PARTS_KEY) or []:
        if part.get("head"):
            note = note.replace(str(part["text"]), "")
    return note.strip()


def _others(row: WorkTask, turn: Task) -> bool:
    """这一轮不是以代表人的身份做的。"""
    return turn.user_id != row.principal_user_id


def _speakers(turn: Task) -> list[str]:
    """停下的那一轮里说话的人。"""
    said = [str(u) for u in (turn.payload or {}).get("work_speakers") or []]
    return said or [str(turn.user_id)]


def has_apart(row: WorkTask) -> bool:
    """暂停时停下的、别人说的话还留着没排（见 `apart`）。"""
    return any(item.get("apart") for item in (row.delivery or {}).get("github_wake") or [])


async def apart(session: AsyncSession, row: WorkTask) -> bool:
    """代表人锁定的事继续推进、那一轮开始了：暂停时停下的、别人说的话带起来的几轮和讨论，各自照
    原样再排一次，不借代表人的身份。和它正在做时有人补了话一样（见 worker 的 `mark_started`）：
    它定下来的先留着，由后面几轮决定改不改。调用方已锁住这一行，返回排了没有。

    照原样排不了的（消息撤回了、换了员工、他现在用不了这位员工）当成他说的话，见
    `execute.store_words`。
    """
    if not has_apart(row):
        return False
    made = False
    data = dict(row.delivery or {})
    kept = data.pop("github_wake", None) or []
    left = [item for item in kept if not item.get("apart")]
    row.delivery = {**data, "github_wake": left} if left else data
    for item in (item for item in kept if item.get("apart")):
        turn, note = await session.get(Task, item["turn"]), str(item["note"])
        withdrawn = item["apart"] == "words"
        if turn is not None and not withdrawn and await _withdrawn(session, row, turn):
            # 换过员工之后才撤回的，那时没去掉（见 `keep_open`）。
            withdrawn, note = True, _not_his(turn)
        same = turn is not None and not withdrawn and turn.bot_id == row.assignee_bot_id
        if same and turn is not None and await _still_his(session, row, turn):
            extra = {APART_KEY: True}
            made = await again(session, row, turn, head=INTERRUPTED, extra=extra) or made
        elif note:
            await _as_words(session, row, item["speakers"], note)
    return made


def is_apart(turn: Task | None) -> bool:
    payload = (turn.payload if turn is not None else None) or {}
    return APART_KEY in payload or APART_KEY in (payload.get("work_triggered_by") or {})


async def apart_behind(
    session: AsyncSession, row: WorkTask, turn_id: int, *, any_turn: bool = False
) -> bool:
    """另排的别人那几轮还有没做完的（不算 `turn_id` 这一轮）：这一轮定下来的先留着。`any_turn`：别的
    也算，这一轮本身就是另排的时用：之后又有人补了话、他填完表单续接的，也要等它做完。"""
    found = await session.scalar(
        select(Task.id)
        .where(
            Task.bot_id == row.assignee_bot_id,
            Task.session_key == work_session_key(row.code),
            Task.status.in_(tasks.OPEN),
            Task.id != turn_id,
            Task.cancel_requested_at.is_(None),
            Task.kind.in_(OWNER_KINDS),
            true()
            if any_turn
            else or_(
                Task.payload.has_key(APART_KEY),
                Task.payload["work_triggered_by"].has_key(APART_KEY),
            ),
        )
        .limit(1)
    )
    return found is not None


async def _still_his(session: AsyncSession, row: WorkTask, turn: Task) -> bool:
    """他现在还能用这位员工；讨论不看说话的人能不能用。"""
    user = await session.get(User, turn.user_id)
    bot = await session.get(Bot, turn.bot_id)
    if user is None or bot is None:
        return False
    return (turn.payload or {}).get("work_mode") == DISCUSSION or not await stand_in.needed(
        session, row, bot, user
    )


async def _as_words(session: AsyncSession, row: WorkTask, speakers: list[str], note: str) -> None:
    """停下的那一轮的说明当成说话的人的话存着。讨论里有几个人时，取用得了这位员工的那位，需求负责人
    的话会照着做、排在最后；都用不了、代表人自己也说了的，当成代表人那边的，写明里面有谁的话。"""
    from coreman.core.work_tasks import execute, results  # 它们引用本模块

    bot = await session.get(Bot, row.assignee_bot_id) if row.assignee_bot_id else None
    found = [await session.get(User, uuid.UUID(raw)) for raw in speakers]
    others = [u for u in found if u is not None and u.id != row.principal_user_id]
    free = {u.id for u in others if not await borrows(session, row, u)}
    # 话合在一起分不开是谁说的：先算给没有权限推进这件事的人，不多给权限。
    others.sort(key=lambda u: (str(u.id) in gate.requirement_owners(row), u.id in free))
    names = "、".join(name_of(u) for u in others)
    his = next((u for u in found if u is not None and u.id == row.principal_user_id), None)
    for user in others:
        if bot is None or not await stand_in.needed(session, row, bot, user):
            await execute.store_words(session, row, user, f"{names}之前说的，停下时还没办：{note}")
            return
    if his is not None and not others:
        results.say_on(row, his, note)
    elif his is not None:
        said = f"停下的一轮讨论，其中{names}的话不是代表人说的，要动手先请代表人确认：{note}"
        results.say_on(row, his, said)
    elif others:
        await execute.store_words(session, row, others[0], f"{names}之前说的，停下时还没办：{note}")


async def _withdrawn(session: AsyncSession, row: WorkTask, turn: Task) -> bool:
    """带起这一轮的那条消息已经撤回（见 `sources`）。"""
    event = await _message(session, turn)
    if event is None:
        return False
    found = await session.scalar(
        select(WorkTaskMessage.id).where(
            WorkTaskMessage.work_task_id == row.id,
            WorkTaskMessage.message_id == event.platform_msg_id,
            WorkTaskMessage.state != "alive",
        )
    )
    return found is not None


async def keep_open(session: AsyncSession, row: WorkTask, lost: list[int]) -> None:
    """暂停：还没做完的几轮（在跑的、排着的、中断了等着重来的）的说明都留着。

    `lost`：暂停之前任务上记着的、断了没重来的几轮（见 `parked`）。
    """
    found = await session.scalars(
        select(Task)
        .where(
            Task.bot_id == row.assignee_bot_id,
            Task.session_key == work_session_key(row.code),
            Task.kind.in_(OWNER_KINDS),
            or_(Task.status.in_(tasks.OPEN), Task.id.in_(lost)),
        )
        .order_by(Task.id)
    )
    for turn in found:
        await keep(session, row, turn)
        if turn.status == "queued" and tasks.postponed(turn):
            # 等着重来的一轮随暂停停掉：马上收走，不留在队列里等到原定的时间。
            turn.run_after = now()


# ---- 会话里还有没有别的 ---------------------


async def has_open(session: AsyncSession, row: WorkTask, turn: Task) -> bool:
    """除了这一轮，任务会话里还有排着、跑着的（排在以后才重来的不算）。"""
    found = await session.scalar(
        select(Task.id)
        .where(
            Task.bot_id == turn.bot_id,
            Task.session_key == work_session_key(row.code),
            Task.status.in_(tasks.OPEN),
            Task.id != turn.id,
            tasks.not_postponed(),
        )
        .limit(1)
    )
    return found is not None


async def behind(session: AsyncSession, row: WorkTask, turn_id: int) -> bool:
    """断掉的一轮还排着没重来（排在以后的，或带着它的说明刚排上的）：那一轮做完才算有结果，
    不能先把任务记成交付。只剩巡检一句话的不算，顺手收掉：任务交付了就不用再看。"""
    found = await session.scalars(
        select(Task)
        .where(
            Task.bot_id == row.assignee_bot_id,
            Task.session_key == work_session_key(row.code),
            Task.kind == "chat",
            Task.status.in_(tasks.OPEN),
            Task.id != turn_id,
            Task.cancel_requested_at.is_(None),
            Task.payload.has_key(ORIGINAL_KEY),
        )
        .order_by(Task.id)
        .execution_options(populate_existing=True)
    )
    left = False
    for turn in found:
        if tasks.postponed(turn) and not _passed_on(row, await original_note(session, turn)):
            await tasks.finish(session, turn.id, status="cancelled", error_code="work_inactive")
        else:
            left = True
    return left


def parked(row: WorkTask) -> list[int]:
    """任务因为这几轮断了停着（等平台重来，或重来的次数用完了等人）。"""
    return list((row.waiting_on or {}).get("turns") or []) if row.status == "waiting" else []


def remember(row: WorkTask, *turn_ids: int) -> None:
    """不再自动重来、停下等人了：记着断的是哪几轮，人叫它接着做时带上那几轮的说明。"""
    ids = list(dict.fromkeys([*parked(row), *turn_ids]))
    if ids:
        row.waiting_on = {**(row.waiting_on or {}), "turns": ids}


async def parked_turns(session: AsyncSession, row: WorkTask) -> list[Task]:
    found = [await session.get(Task, turn_id) for turn_id in parked(row)]
    return [turn for turn in found if turn is not None]


async def left_over(
    session: AsyncSession,
    row: WorkTask,
    *,
    platform_user_id: str,
    silent: bool,
    plain: bool = True,
    spoken: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    """要新排一轮：任务上记着的、断了还没重来的几轮，说明并进新的这一轮，返回并进来的
    （没有返回空串）和它们的 `said_in`。并不进去的（见 `_folds`）照原样另排一轮，排在新的这一轮
    前面。

    `spoken`：这一轮是人说了话才排的：插进来断了、排在以后重来的那些也一起（见 `wakeups.redo`），
    不能让他后说的话先办、之前说的反而放到以后。平台自己叫的不管它们，到时间照样重来。
    """
    told: list[str] = []
    said: list[dict[str, Any]] = []
    for turn in await parked_turns(session, row):
        if await _folds(
            session, turn, platform_user_id=platform_user_id, plain=plain, silent=silent
        ):
            told.append(await original_note(session, turn))
            said += said_in(turn)
        else:
            await again(session, row, turn, head=INTERRUPTED)
    for turn in await _postponed(session, row) if spoken else []:
        if await _folds(
            session, turn, platform_user_id=platform_user_id, plain=plain, silent=silent
        ):
            told.append(await original_note(session, turn))
            said += said_in(turn)
            await tasks.finish(session, turn.id, status="cancelled", error_code="merged")
        elif (turn.payload or {}).get("platform_user_id") == platform_user_id:
            turn.run_after = now()
    return join(*told), said


async def _postponed(session: AsyncSession, row: WorkTask) -> list[Task]:
    # 换账号、换运行时先锁员工、再提前他等额度的几轮（见 `tasks.wake_quota_waiters`）；这里之后
    # 还要排新的一轮，外键会锁员工：先锁上，和那边同一个顺序，同时发生时不会互相等。
    await session.execute(
        select(Bot.id)
        .where(Bot.id == row.assignee_bot_id)
        .with_for_update(read=True, key_share=True)
    )
    found = await session.scalars(
        select(Task)
        .where(
            Task.bot_id == row.assignee_bot_id,
            Task.session_key == work_session_key(row.code),
            Task.status == "queued",
            Task.cancel_requested_at.is_(None),
            ~tasks.not_postponed(),
        )
        .order_by(Task.id)
        .with_for_update(key_share=True, skip_locked=True)
        .execution_options(populate_existing=True)
    )
    return list(found)
