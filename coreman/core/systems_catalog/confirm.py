"""Writes through the platform proxy wait for the member's confirmation.

`systems_call` on a `write`/`destructive`/`financial` operation only stages the checked request.
All writes a turn stages form one batch (a `financial` operation is alone on its card); when the
turn ends the member gets one card listing them, rendered
from the staged requests (the model's own explanation is shown separately, as unverified text).
Confirming runs exactly what was staged, as the member, without the model in between (see
`worker/systems_write_cards.py`). Turns nobody can confirm on the spot stage nothing.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import outbox
from coreman.core.chat import solo_group
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    Bot,
    BusinessSystem,
    InboundEvent,
    InteractionState,
    OutboxItem,
    Task,
    User,
    UserReached,
)
from coreman.core.systems_catalog import card_view, uploads
from coreman.core.systems_catalog.context import Context
from coreman.core.systems_catalog.proxy import SINGLE_RISKS, Call, Prepared, record
from coreman.core.timeutils import aware_utc, utcnow

KIND = "systems_write"
CARD_EVENT = "systems_write"
# Task payload key of the turn that continues after the card was answered.
RESULT_KEY = "systems_write_result"
TTL = timedelta(minutes=60)
# A sent batch is kept this long after its first card: an expired card can be sent again with the
# same staged content until then; afterwards the content is purged (`sweep`).
KEEP = timedelta(hours=24)
# A business system asks what became of the writes of a task it started for as long as the task is
# kept: past `KEEP` such a batch loses its content but keeps its outcome this much longer.
OUTCOME_KEEP = timedelta(days=90)
OUTCOME_ONLY = "outcome_only"
# Receipt lookup only. Neither website nor card approval is extended.
FILE_RECEIPT_GRACE = timedelta(minutes=2)
# The confirmation cards that share expiry, resending and purging. Each kind is also its card's
# `event_key`; its outbox dedupe keys start with the kind spelled with dashes.
CARD_KINDS = (
    KIND,
    "cloud_write",
    "assistant_write",
    "systems_batch",
    "member_write",
    "browser_file",
)
# Kept for good after `KEEP` (with their items) instead of purged, for troubleshooting; past `KEEP`
# they can no longer be sent again or continued, only viewed.
RETAINED_KINDS = ("systems_batch",)
# A member's own agent's write (`member_writes`): sent to the member's private chat with the public
# bot, never sent again once expired.
MEMBER_KIND = "member_write"
RESEND = "resend"
# Set on an expired batch of a work task once the AI employee was told: it decides whether to submit
# the writes again, so the old card can no longer be sent again (see `work_tasks.expiry`).
HANDED_BACK = "handed_back"
SWEEP_BATCH = 50
MAX_ITEMS = 50
MAX_VALUE = 500
# Items after this many characters are listed by operation and path only.
CARD_TEXT_MAX = 12_000
# Feishu refuses a card over 30 KB of JSON; a longer card is shortened step by step.
CARD_BYTES_MAX = 28_000
# The summary at the top of the card: short values, the first few changes of each item.
SHOW_MAX = 80
SHOW_CHANGES = 3
# The values each item of a longer card lists; a lone item shows up to `TABLE_ROWS_MAX` in a
# field | before | after table (all on one page), more as lines.
SHOW_ROWS = 5
TABLE_ROWS_MAX = 10
IMPACT_MAX = 200
_HIDDEN = ("Cc", "Cf", "Zl", "Zp")
# Shown after the operation's name; such cards are red with a red confirm button.
WARNINGS = {"destructive": "（删除后无法恢复）", "financial": "（涉及资金）"}
DETAIL_TITLE = "查看详情（实际发出的请求）"
AAD = "systems_write.v1"

PENDING_HINT = (
    "已加入本轮的待确认列表，没有执行。本轮还要做的写操作继续提交；本轮结束时平台给提问人发一张"
    "确认卡，点确认后才执行。告诉用户需要在卡片上确认，不要说已经完成。"
)
SCHEDULED_HINT = (
    "已加入这次定时执行的待确认列表，没有执行。还要做的写操作继续提交；执行结束后平台把确认卡"
    "私聊发给任务执行人，有效期到下一次执行前（最长 24 小时），点确认后才执行，执行结果显示在"
    "卡片上。在结果里写明哪些修改在等确认，不要说已经完成。"
)
WORK_HINT = (
    "已加入本轮的待确认列表，没有执行。本轮还要做的写操作继续提交；本轮结束时平台把确认卡发给"
    "这一轮以其身份做事的人（这一轮在群里回复就发到那个群，否则发到他和你的私聊；没私聊过或发"
    "不到时在任务群里 @ 他，或由调度员私聊他），只有他能点，点确认后才执行，执行结果交回你接着做。"
    "卡这时还没发出，不要说「已发给他」，没送到时平台会告诉你原因。任务会停在等确认：这一轮不要"
    "提交结果，也不要说已经完成。"
)
# 整批都写测试系统的，能替他点的人（见 `work_writes.stands_in`）也说清楚。
ONLY_HE = "只有他能点"
SHARED = "他和这件事的需求负责人、技术负责人都能点（有任务群就发在任务群里），以他的身份执行"


def work_hint(text: str, staged: dict[str, Any]) -> str:
    return text.replace(ONLY_HE, SHARED) if staged.get("test_systems") else text


# 定时执行的确认卡有效期：到下一次执行前，但不短于 `TTL`、不长于暂存内容的保留期 `KEEP`。
SCHEDULED_TTL_MAX = timedelta(hours=24)
UNAVAILABLE = (
    "这一轮无人能确认（AI 员工之间的协作、点确认卡等操作按钮开的回合、非飞书会话、"
    "执行人没私聊过这个机器人的定时任务等），不执行写操作。告诉用户应该怎么做，或请提问人直接发一条消息说明要做的事。"
)
BATCH_FULL = (
    f"一次最多确认 {MAX_ITEMS} 个写操作，这一个没有加入。更多的修改请让用户在业务系统里用批量"
    "导入或批量编辑完成，不要拆成多轮逐条提交。"
)
FINANCIAL_ALONE = (
    "涉及资金的操作（financial）只能单独一张确认卡、一次一个，这一个没有加入。先结束本轮让提问人"
    "确认已暂存的部分，这项请提问人另发一条消息再做。"
)
NOTE_REQUIRED = (
    "写操作必须带 note，没有加入待确认列表。note.title 用一句话写这一次做什么（动作 + 对象 + 关键"
    "数值，例如「发布 Collection 318，关闭可视化筛选」），note.target 写用户认得出的对象名称；"
    "改已有的值时先读出原值，在 note.changes 里每项写 key（请求里的字段路径）和 before。"
    "补上后重新提交同一个请求。"
)


def note_missing(note: Any, fields: tuple[str, ...]) -> list[str]:
    """The note fields a write must carry and does not (`note.<field>`)."""
    return [f"note.{name}" for name in fields if not getattr(note, name, None)]


BATCH_TOO_LONG = (
    "这批写操作的内容已经放不进一张确认卡，这一个没有加入。先结束本轮让用户确认已暂存的部分，"
    "剩下的请用户另发一条消息再做。"
)


def _aad(task_id: int) -> str:
    return f"{AAD}:{task_id}"


def seal(cipher: Cipher, task_id: int, items: list[dict[str, Any]]) -> str:
    """Staged requests may carry business data: kept encrypted, bound to the turn."""
    return cipher.encrypt(json.dumps(items, ensure_ascii=False), _aad(task_id))


def unseal(cipher: Cipher, task_id: int, state: dict[str, Any]) -> list[dict[str, Any]]:
    items = json.loads(cipher.decrypt(str(state["enc"]), _aad(task_id)))
    assert isinstance(items, list)
    return items


def _referenced(schema: Any, defs: dict[str, Any]) -> dict[str, Any]:
    """The shared definitions a schema reaches through `$ref`, directly or through another one."""
    used: dict[str, Any] = {}
    stack = [schema]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            ref = value.get("$ref")
            if isinstance(ref, str) and ref in defs and ref not in used:
                used[ref] = defs[ref]
                stack.append(defs[ref])
            stack.extend(value.values())
        elif isinstance(value, list):
            stack.extend(value)
    return used


def op_digest(op: dict[str, Any], defs: dict[str, Any]) -> str:
    """What the member confirms: a catalog refresh that changes any of this voids the card.
    `defs` are the catalog's shared definitions; those the operation refers to count too."""
    basis = {k: op.get(k) for k in ("method", "path", "risk", "validate")}
    if used := _referenced(op.get("validate"), defs):
        basis["defs"] = used
    return hashlib.sha256(
        json.dumps(basis, sort_keys=True, ensure_ascii=False, default=str).encode()
    ).hexdigest()


def _digest(args: Call) -> str:
    basis = [args.system, args.operation_id, args.path_params, args.query, args.body]
    if args.headers:
        basis.append(args.headers)
    return hashlib.sha256(
        json.dumps(basis, sort_keys=True, ensure_ascii=False, default=str).encode()
    ).hexdigest()[:32]


async def confirmable_origin(
    session: AsyncSession,
    task_id: int,
    user_id: uuid.UUID,
    *,
    api_tasks: bool = False,
    scheduled: bool = False,
    work_tasks: bool = False,
) -> tuple[str, str] | None:
    """(chat_id, chat_type) when the member typed this turn's message in a Feishu chat and can
    click a card there; None for turns nobody can confirm on the spot. Locks the task row so a
    turn's proposals are staged one at a time.

    With `api_tasks`, a turn a business system started for the member (and its follow-ups) counts
    too: its card goes to the member's private chat with the AI employee, where its reply is.

    With `scheduled`, a scheduled run counts too: nobody is there during the run, so its card goes
    to the private chat of the person it runs as once the run ends (`scheduled_origin`).

    With `work_tasks`, a work task's turn counts too (someone answered its question card, added a
    note or started it on the task page): its card goes to the task's group, or the private chat of
    the person the turn runs as (`work_origin`)."""
    from coreman.core.feishu_personal.policy import verified_origin_scope
    from coreman.core.personal_schedules import verified_group_origin

    task = await session.get(Task, task_id, with_for_update=True, populate_existing=True)
    if scheduled and task is not None and task.kind == "cron_run":
        return await scheduled_origin(session, task, user_id)
    if task is None or task.kind != "chat" or task.inbound_event_id is None:
        return None
    payload = task.payload or {}
    if work_tasks and payload.get("work_task_id"):
        return await work_origin(session, task, user_id)
    if api_tasks and payload.get("api_client"):
        from coreman.core.api_tasks import writes

        return await writes.confirm_origin(session, task, user_id)
    # Interjections, dispatch, alerts, API tasks and collaboration turns: no asker at the keyboard.
    if any(payload.get(key) for key in ("origin", "collaboration_id", "collaboration_phase")):
        return None
    bot = await session.get(Bot, task.bot_id)
    event = await session.get(InboundEvent, task.inbound_event_id)
    if bot is None or bot.platform != "feishu" or event is None or event.kind != "message":
        return None
    try:
        if event.chat_type == "group" and not solo_group.marked(task):
            group = await verified_group_origin(session, task, str(user_id))
            return group.chat_id, "group"
        # 单人群按私聊：卡片仍发回这个群，核验与私聊同一套。
        if event.chat_type == "single" or solo_group.marked(task):
            scope = await verified_origin_scope(session, task, str(user_id))
            return scope.chat_id, "single"
    except ValueError:
        return None
    return None


async def scheduled_origin(
    session: AsyncSession, task: Task, user_id: uuid.UUID
) -> tuple[str, str] | None:
    """A scheduled run's card goes to the private chat (a real one, `UserReached`) of the person
    it runs as: the owner for a scheduled run, whoever pressed 「立即运行」 for a manual one."""
    bot = await session.get(Bot, task.bot_id)
    if bot is None or bot.platform != "feishu" or task.user_id is None:
        return None
    if str(task.user_id) != str(user_id):
        return None
    reached = await session.get(UserReached, (bot.id, task.user_id), populate_existing=True)
    if reached is None or not reached.platform_chat_id:
        return None
    return reached.platform_chat_id, "single"


async def work_origin(
    session: AsyncSession, task: Task, user_id: uuid.UUID
) -> tuple[str, str] | None:
    """A work task's turn: its card goes where the person it runs as can click it.

    The turn's own message is the platform's, not typed by anyone; only the person the turn runs
    as (`Task.user_id`: whoever answered, added a note or started it, else the task's principal)
    counts, and not when all they did was add a note to work that is not theirs to move along.
    A turn that replies in the task's group sends the card there; any other goes to that person's
    real private chat with the bot (`UserReached`), else to the task's group or a dispatcher's
    private chat (`work_writes`; chat_id is empty for the last one). Discussion turns act as
    nobody."""
    from coreman.core.systems_catalog import work_writes

    place = await work_writes.where(session, task, user_id)
    if place is None:
        return None
    return str(place.get("chat_id") or ""), str(place["chat_type"])


async def staged_where(
    session: AsyncSession,
    task_id: int,
    user_id: uuid.UUID,
    origin: tuple[str, str],
    systems: list[BusinessSystem | None],
) -> dict[str, Any]:
    """What a batch keeps about where its card goes; `origin` is what `confirmable_origin` said.

    In a work task, a batch that only writes test systems (`systems`: those it writes) is marked:
    the task's deciders may confirm it too (`work_writes.stands_in`)."""
    from coreman.core.systems_catalog import work_writes
    from coreman.core.work_tasks.service import name_of

    task = await session.get(Task, task_id)
    if task is not None and task.kind == "chat" and (task.payload or {}).get("work_task_id"):
        keys = sorted({one.key for one in systems if one is not None and one.environment == "test"})
        test = bool(keys) and all(one is not None and one.key in keys for one in systems)
        if (place := await work_writes.where(session, task, user_id, test=test)) is not None:
            if test:
                name = name_of(await session.get(User, user_id))
                return {**place, "test_systems": keys, "runs_as": name}
            return place
    return {"chat_id": origin[0], "chat_type": origin[1]}


async def unavailable(session: AsyncSession, task_id: int, user_id: uuid.UUID) -> str:
    """Why this turn cannot stage a write, as told to the AI employee."""
    from coreman.core.systems_catalog import work_writes

    task = await session.get(Task, task_id)
    if task is not None and task.kind == "chat" and (task.payload or {}).get("work_task_id"):
        return await work_writes.why_not(session, task, user_id) or UNAVAILABLE
    return UNAVAILABLE


async def _unsent(session: AsyncSession, task_id: int) -> InteractionState | None:
    """The writes this turn staged and has not sent yet (single writes or a batch).

    A turn may stage both: what waits for someone to confirm comes before a batch that runs by
    itself, else the task would not say it is waiting for him."""
    found = await session.scalars(
        select(InteractionState).where(
            InteractionState.kind.in_((KIND, "systems_batch")),
            InteractionState.scope_key == str(task_id),
            InteractionState.status == "open",
        )
    )
    unsent = [state for state in found if not state.state.get("sent")]
    return min(unsent, key=lambda state: bool(state.state.get("direct")), default=None)


async def awaiting_where(session: AsyncSession, task_id: int) -> str:
    """Where the card for this turn's unsent writes will go: `direct` (no card: a batch on a test
    system that runs once the turn ends), `group` (the chat the turn replied in) or `single` (the
    person's private chat with the bot); `mention` (the task's group, by its dispatcher) or `dm` (a
    dispatcher's private chat); empty when it staged none."""
    state = await _unsent(session, task_id)
    if state is None:
        return ""
    if state.state.get("direct"):
        return "direct"
    if via := state.state.get("via"):
        return "mention" if via == "group" else str(via)
    return str(state.state.get("chat_type") or "")


async def awaiting(session: AsyncSession, task_id: int) -> uuid.UUID | None:
    """Who must confirm the writes this turn staged and has not sent yet (single writes or a
    batch), or None when it staged none."""
    state = await _unsent(session, task_id)
    if state is None:
        return None
    try:
        return uuid.UUID(str(state.state.get("user_id")))
    except ValueError:
        return None


def scheduled_ttl(next_run_at: datetime | None, now: datetime) -> timedelta:
    """Until the next run, within [`TTL`, `SCHEDULED_TTL_MAX`]."""
    if next_run_at is None:
        return SCHEDULED_TTL_MAX
    return min(max(aware_utc(next_run_at) - now, TTL), SCHEDULED_TTL_MAX)


async def _batch(
    session: AsyncSession, bot_id: Any, task_id: int, *, kind: str = KIND
) -> InteractionState | None:
    """This turn's batch, locked; `kind` lets the cloud proxy's card reuse it."""
    state: InteractionState | None = await session.scalar(
        select(InteractionState)
        .where(
            InteractionState.kind == kind,
            InteractionState.bot_id == bot_id,
            InteractionState.scope_key == str(task_id),
        )
        .with_for_update()
    )
    return state


async def propose(ctx: Context, p: Prepared, args: Call) -> dict[str, Any]:
    """Stage a checked write into this turn's batch."""
    session, member = ctx.session, ctx.member
    assert member.task_id is not None
    origin = await confirmable_origin(
        session, member.task_id, member.user.id, api_tasks=True, scheduled=True, work_tasks=True
    )
    if origin is None:
        message = await unavailable(session, member.task_id, member.user.id)
        await session.commit()
        return {"error": "confirmation_unavailable", "message": message}
    if missing := note_missing(args.note, ("title", "target")):
        await session.commit()
        return {"error": "note_required", "missing": missing, "message": NOTE_REQUIRED}
    state = await _batch(session, member.bot_id, member.task_id)
    if state is not None and (state.status != "open" or state.state.get("sent")):
        await session.commit()
        return {
            "error": "confirmation_closed",
            "message": "本轮的确认卡已经发出，不能再追加写操作。请用户另发一条消息再做。",
        }
    cipher = ctx.issuance.cipher
    items = unseal(cipher, member.task_id, state.state) if state is not None else []
    digest = _digest(args)
    if any(item["digest"] == digest for item in items):
        await session.commit()
        return {"status": "pending_confirmation", "pending": len(items), "hint": PENDING_HINT}
    if len(items) >= MAX_ITEMS:
        await session.commit()
        return {"error": "confirmation_batch_full", "message": BATCH_FULL}
    single = p.op["risk"] in SINGLE_RISKS
    if items and (single or any(item["risk"] in SINGLE_RISKS for item in items)):
        await session.commit()
        return {"error": "confirmation_single_only", "message": FINANCIAL_ALONE}
    staged = len(items)
    items.append(
        {
            "system": p.system.key,
            "system_name": p.system.name,
            "operation_id": p.operation_id,
            "summary": p.op.get("summary") or "",
            "method": p.op["method"],
            "path": p.op["path"],
            "risk": p.op["risk"],
            "op_digest": op_digest(p.op, p.defs),
            "path_params": args.path_params,
            "query": args.query,
            "headers": p.headers or None,
            "body": args.body,
            "note": args.note.model_dump(exclude_none=True) if args.note else None,
            # The API description's names of the fields this request sets, for the card.
            "labels": card_view.labels(
                p.op,
                {path for path, _ in card_view.fields({"query": args.query, "body": args.body})},
            ),
            # What the card shows for each file; the request itself keeps the upload IDs.
            "files": [{"field": name, **uploads.describe(row)} for name, row in p.files],
            # Fixed now, so running the item twice reaches the system with the same key.
            "key": str(uuid.uuid4()),
            "digest": digest,
        }
    )
    if staged and not fits(items):
        await session.commit()
        return {"error": "confirmation_batch_full", "message": BATCH_TOO_LONG}
    sealed = {
        "origin_task_id": member.task_id,
        "user_id": str(member.user.id),
        **await staged_where(
            session,
            member.task_id,
            member.user.id,
            origin,
            [ctx.system(item["system"]) for item in items],
        ),
        "count": len(items),
        "enc": seal(cipher, member.task_id, items),
    }
    if state is None:
        session.add(
            InteractionState(
                bot_id=member.bot_id,
                kind=KIND,
                scope_key=str(member.task_id),
                state=sealed,
                status="open",
                # Sent cards get their own deadline; an unsent batch outlives its turn only briefly.
                expires_at=utcnow() + timedelta(seconds=ctx.token_ttl) + TTL,
            )
        )
    else:
        state.state = sealed
    await record(ctx, p.system, p.operation_id, p.op, "proposed")
    task = await session.get(Task, member.task_id)
    if task is not None and task.kind == "cron_run":
        hint = SCHEDULED_HINT
    elif task is not None and (task.payload or {}).get("work_task_id"):
        hint = work_hint(WORK_HINT, sealed)
    else:
        hint = PENDING_HINT
    return {"status": "pending_confirmation", "pending": len(items), "hint": hint}


def _value(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text[:MAX_VALUE] + ("…" if len(text) > MAX_VALUE else "")


def _plain(value: Any, limit: int = SHOW_MAX) -> str:
    """A value for the summary: one line without control or format characters, so it can neither
    forge another line nor flip the text direction; strings are shown without quotes."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    text = "".join(ch for ch in text if unicodedata.category(ch) not in _HIDDEN)
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    # Cut in the middle: the end of a link or a name often matters as much as its start.
    tail = limit // 3
    return text[: limit - tail - 1] + "…" + text[-tail:]


def title(item: dict[str, Any]) -> str:
    """The catalog's name for the operation, without the technical remark in brackets."""
    name = str(item.get("summary") or item["operation_id"])
    short = re.split(r"[（(]", name, maxsplit=1)[0].strip()
    return _plain(short or name, 40)


def lead(item: dict[str, Any]) -> str:
    """What this request does: the AI's one sentence, else the operation's name."""
    given = (item.get("note") or {}).get("title")
    return _plain(given, 40) if given else title(item)


def params(item: dict[str, Any]) -> str:
    return "，".join(
        f"{_plain(k, 30)}={_plain(v)}" for k, v in (item.get("path_params") or {}).items()
    )


def target(item: dict[str, Any]) -> str:
    """The object: the AI's name for it, never without the real path parameters beside it, so a
    name matched to the wrong object can be seen on the card."""
    name = (item.get("note") or {}).get("target")
    real = params(item)
    if name:
        return _plain(name) + (f"［{real}］" if real else "")
    return real


def headline(index: int, item: dict[str, Any], *, numbered: bool = True) -> str:
    mark = WARNINGS.get(item["risk"], "")
    return (f"{index}. " if numbered else "") + lead(item) + mark


def _change(change: dict[str, Any]) -> str | None:
    field = _plain(change.get("field"), 30)
    before, after = change.get("before"), change.get("after")
    if before is None and after is None:
        return None
    if before is None:
        return f"{field}：{_plain(after)}"
    if after is None:
        return f"{field}：原为 {_plain(before)}"
    return f"{field}：{_plain(before)} → {_plain(after)}"


def table_rows(item: dict[str, Any]) -> list[tuple[str, str, str]] | None:
    """The rows of a lone item's field table; None when it has none or too many for one."""
    rows = card_view.rows(item, item.get("labels") or {})
    return rows if 0 < len(rows) <= TABLE_ROWS_MAX else None


def _parts(
    index: int, item: dict[str, Any], *, numbered: bool, brief: bool, tabled: bool
) -> tuple[list[str], list[str]]:
    """What the member decides on, as (lines above the field table, lines below it): the
    operation, the object, each value the request sets, the AI's other notes and the impact.
    `brief` keeps the operation and its object only, for batches too long for one card;
    `tabled` leaves the values to the table."""
    # A single item's sentence is the card title already; only its warning is repeated.
    if numbered:
        head = [headline(index, item)]
    else:
        head = [f"⚠️ {WARNINGS[item['risk']].strip('（）')}"] if item["risk"] in WARNINGS else []
    indent = "   " if numbered else ""
    if obj := target(item):
        head.append(f"{indent}对象：{obj}")
    if brief:
        return head, []
    if not tabled:
        shown = SHOW_ROWS if numbered else TABLE_ROWS_MAX
        rows = card_view.rows(item, item.get("labels") or {})
        head += [indent + card_view.line(row) for row in rows[:shown]]
        if len(rows) > shown:
            head.append(f"{indent}…另有 {len(rows) - shown} 个字段，见详情")
    tail: list[str] = []
    others = [line for change in card_view.unmatched(item) if (line := _change(change))]
    tail += [f"{indent}改动（AI 说明）：{line}" for line in others[:SHOW_CHANGES]]
    if len(others) > SHOW_CHANGES:
        tail.append(f"{indent}…另有 {len(others) - SHOW_CHANGES} 项改动说明，见详情")
    for file in item.get("files") or []:
        tail.append(f"{indent}文件：{_plain(file['filename'])}（{_size(file['bytes'])}）")
    impact = (item.get("note") or {}).get("impact")
    if impact:
        tail.append(f"{indent}影响（AI 说明）：{_plain(impact, IMPACT_MAX)}")
    return head, tail


def summary_text(items: list[dict[str, Any]], *, brief: bool = False) -> str:
    numbered = len(items) > 1
    return "\n".join(
        line
        for index, item in enumerate(items, 1)
        for part in _parts(index, item, numbered=numbered, brief=brief, tabled=False)
        for line in part
    )


def _detail_lines(index: int, item: dict[str, Any], *, full: bool) -> list[str]:
    lines = [f"{index}. {item['system_name']} · {item['method']} {item['path']}"]
    for key, value in (item.get("path_params") or {}).items():
        lines.append(f"   {key} = {_value(value)}")
    if not full:
        return lines
    for key, value in (item.get("query") or {}).items():
        lines.append(f"   ?{key} = {_value(value)}")
    for key, value in (item.get("headers") or {}).items():
        lines.append(f"   请求头 {key} = {_value(value)}")
    files = item.get("files") or []
    body = item.get("body")
    if files and uploads.is_ref(body):
        body = None  # the whole body is the file listed below
    elif files and isinstance(body, dict):
        named = {file["field"] for file in files}
        body = {key: value for key, value in body.items() if key not in named} or None
    if body is not None:
        lines.append(f"   请求体 = {_value(body)}")
    for file in files:
        lines.append(
            f"   文件 {file['field']} = {_value(file['filename'])}（{_size(file['bytes'])}，"
            f"sha256 {file['sha256'][:12]}）"
        )
    note = item.get("note") or {}
    if note.get("impact"):
        lines.append(f"   影响（AI 说明）：{_value(note['impact'])}")
    if note.get("rollback"):
        lines.append(f"   恢复方法（AI 说明）：{_value(note['rollback'])}")
    return lines


def _size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def card_text(items: list[dict[str, Any]], *, full: bool = True) -> str:
    """The exact requests, rendered from what was staged, never from model-written text alone.
    JSON keeps each value on one line, so a value cannot forge another item. Without `full`
    every item shows only its endpoint and path parameters."""
    rows: list[str] = []
    size = 0
    for index, item in enumerate(items, 1):
        text = "\n".join(_detail_lines(index, item, full=full))
        if full and size + len(text) > CARD_TEXT_MAX:
            text = "\n".join(_detail_lines(index, item, full=False))
        rows.append(text)
        size += len(text)
    return "\n".join(rows)


def full_text(items: list[dict[str, Any]]) -> str:
    """Everything the staged requests change, uncut, for the page only its member can open."""
    blocks = []
    for index, item in enumerate(items, 1):
        lines = [headline(index, item)]
        if obj := target(item):
            lines.append(f"   对象：{obj}")
        lines += ["   " + card_view.line(r) for r in card_view.rows(item, item.get("labels") or {})]
        request = {k: item[k] for k in ("path_params", "query", "headers", "body") if item.get(k)}
        lines.append(f"   {item['system_name']} · {item['method']} {item['path']}")
        lines.append(json.dumps(request, ensure_ascii=False, indent=2, default=str))
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _bytes(body: dict[str, Any]) -> int:
    return len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode())


ONLY_ASKER = "只有发起人能确认"
FOOTER = (
    "一句话说明、对象名称、原值和影响由 AI 整理，新值取自实际发出的请求，以详情为准。"
    f"{ONLY_ASKER}，60 分钟内有效。"
)


def card(
    origin_task_id: int,
    state_id: uuid.UUID,
    items: list[dict[str, Any]],
    *,
    ref: str | None = None,
    event: str = CARD_EVENT,
    preface: str | None = None,
    footer: str = FOOTER,
) -> dict[str, Any]:
    """The confirmation card, shortened until it fits: first the request details lose their
    bodies, then the summary keeps only each operation and its object.

    `ref` is the card's `task_id` (`personal:<origin task>` by default) and `event` its buttons'
    event key; `preface` is a plain line above the summary."""
    body: dict[str, Any] = {}
    for full, brief in ((True, False), (False, False), (False, True)):
        body = _card(
            ref or f"personal:{origin_task_id}",
            state_id,
            items,
            full=full,
            brief=brief,
            event=event,
            preface=preface,
            footer=footer,
        )
        if _bytes(body) <= CARD_BYTES_MAX:
            break
    return body


def fits(items: list[dict[str, Any]]) -> bool:
    """The batch still fits one card once shortened as far as `card` goes."""
    return _bytes(card(0, uuid.UUID(int=0), items)) <= CARD_BYTES_MAX


def _card(
    ref: str,
    state_id: uuid.UUID,
    items: list[dict[str, Any]],
    *,
    full: bool,
    brief: bool,
    event: str,
    preface: str | None,
    footer: str,
) -> dict[str, Any]:
    def button(label: str, verb: str, kind: str) -> dict[str, Any]:
        return {
            "tag": "button",
            "text": {"tag": "plain_text", "content": label},
            "type": kind,
            "behaviors": [
                {
                    "type": "callback",
                    "value": {
                        "task_id": ref,
                        "event_key": event,
                        "level": f"{verb}:{state_id}",
                    },
                }
            ],
        }

    destructive = any(item["risk"] in WARNINGS for item in items)
    lone = len(items) == 1
    heading = f"请确认：{lead(items[0])}" if lone else f"请确认 {len(items)} 项操作"
    systems = "、".join(dict.fromkeys(str(item["system_name"]) for item in items))
    if lone and (items[0].get("note") or {}).get("title"):
        # The title is the AI's sentence: the operation it really calls stays in sight.
        systems += f" · {title(items[0])}"
    rows = table_rows(items[0]) if lone and not brief else None
    if lone:
        head, tail = _parts(1, items[0], numbered=False, brief=brief, tabled=rows is not None)
    else:
        head, tail = summary_text(items, brief=brief).split("\n"), []
    if preface:
        head = [preface, *head]
    # Values come from the conversation: plain text, so no @mention or link fires.
    summary: list[dict[str, Any]] = [
        {"tag": "div", "text": {"tag": "plain_text", "content": "\n".join(part)}}
        for part in (head, tail)
        if part
    ]
    if rows is not None:
        summary.insert(1 if head else 0, card_view.table(rows))
    return {
        "schema": "2.0",
        "task_id": ref,
        "header": {
            "template": "red" if destructive else "orange",
            "title": {"tag": "plain_text", "content": heading},
            "subtitle": {"tag": "plain_text", "content": _plain(systems)},
        },
        "body": {
            "elements": [
                *summary,
                {
                    "tag": "collapsible_panel",
                    "expanded": False,
                    "header": {"title": {"tag": "markdown", "content": DETAIL_TITLE}},
                    "background_color": "grey",
                    "border": {"color": "grey", "corner_radius": "8px"},
                    "padding": "8px",
                    "elements": [
                        {
                            "tag": "div",
                            "text": {
                                "tag": "plain_text",
                                "content": card_text(items, full=full),
                                "text_size": "notation",
                            },
                        }
                    ],
                },
                {
                    "tag": "column_set",
                    "columns": [
                        {
                            "tag": "column",
                            "width": "auto",
                            "elements": [
                                button("确认", "confirm", "danger" if destructive else "primary")
                            ],
                        },
                        {
                            "tag": "column",
                            "width": "auto",
                            "elements": [button("取消", "cancel", "default")],
                        },
                    ],
                },
                {
                    "tag": "markdown",
                    "content": f"<font color='grey'>{footer}</font>",
                    "text_size": "notation",
                },
            ]
        },
    }


# ---- running a confirmed batch: each item's outcome is kept as it happens, so a run that is cut
# short (the worker died) can still tell the asker and the model exactly what was and was not done.
RUN = "run"
# The card click task that is running a confirmed batch, saved before anything is sent: only the
# loss of that very task settles the batch (`lost_click`).
RUN_TASK = "run_task"
# What the member is told when that task was lost (keys of `i18n.messages`).
LOST_UNKNOWN, LOST_NOT_RUN, LOST_DONE = (
    "card_click_lost_unknown",
    "card_click_lost_not_run",
    "card_click_lost_done",
)
MARKS = {
    "ok": ("✅", "已完成", "成功"),
    "failed": ("❌", "没有成功", "失败"),
    # Sent, but no answer came back: the business system may have done it.
    "unknown": ("❓", "结果未知，可能已经生效，请先核对", "结果未知，可能已经生效"),
    "pending": ("⏸", "没有执行", "未执行"),
}
INTERRUPTED = (
    "执行中途被打断（平台进程重启）。上面是打断时每一项的状态；没有执行的不会再自动执行，"
    "结果未知的请先到业务系统核对。"
)


def settled(progress: list[str]) -> list[str]:
    """An item still marked as being sent has no known outcome."""
    return ["unknown" if status == "sending" else status for status in progress]


def lost_message(progress: list[str]) -> str:
    """What to tell the member about a run cut short with this (settled) progress."""
    if all(status == "ok" for status in progress):
        return LOST_DONE
    return LOST_NOT_RUN if all(status == "pending" for status in progress) else LOST_UNKNOWN


def lost_advice(progress: list[str]) -> str:
    """What the model should do next about a run cut short with this (settled) progress."""
    if all(status == "ok" for status in progress):
        return "读回关键字段核对后如实汇报。"
    return (
        "执行中途被打断。没有执行的项不要自行重试；结果未知的项可能已经生效，"
        "先用读操作核对实际状态，再告诉用户。"
    )


def begun(staged: dict[str, Any], task_id: int, labels: list[str]) -> dict[str, Any]:
    """The state of a confirmed batch before its first item is sent, for `mark`."""
    return {
        **staged,
        RUN_TASK: task_id,
        RUN: {"progress": ["pending"] * len(labels), "labels": labels},
    }


async def mark(session: AsyncSession, state_id: uuid.UUID, index: int, status: str) -> bool:
    """Save where item `index` (from 0) stands, before and after it is sent. False when the batch
    was settled meanwhile (its task was taken for lost): nothing more may be sent. Commits."""
    state = await session.get(
        InteractionState, state_id, with_for_update=True, populate_existing=True
    )
    run = state.state.get(RUN) if state is not None else None
    if state is None or not isinstance(run, dict) or run.get("finished"):
        await session.commit()
        return False
    progress = list(run["progress"])
    progress[index] = status
    state.state = {**state.state, RUN: {**run, "progress": progress}}
    await session.commit()
    return True


def not_run(staged: dict[str, Any], count: int) -> dict[str, Any]:
    """The state of a batch that was confirmed but refused before anything was sent."""
    return {**staged, RUN: {"progress": ["pending"] * count, "finished": True}}


def outcome_lines(items: list[dict[str, Any]], progress: list[str]) -> list[str]:
    """One line per item for the result card."""
    numbered = len(items) > 1
    return [
        f"{MARKS[status][0]} {headline(index, item, numbered=numbered)}：{MARKS[status][1]}"
        for index, (item, status) in enumerate(zip(items, settled(progress), strict=True), 1)
    ]


def outcome_notes(
    items: list[dict[str, Any]], progress: list[str], briefs: dict[int, str] | None = None
) -> list[str]:
    """One line per item for the model, with the bounded response where there is one."""
    return [
        f"{index}. {item['system']}.{item['operation_id']}：{MARKS[status][2]}"
        + (f" {briefs[index]}" if briefs and briefs.get(index) else "")
        for index, (item, status) in enumerate(zip(items, settled(progress), strict=True), 1)
    ]


def result_card(title: str, template: str, text: str) -> dict[str, Any]:
    return {
        "schema": "2.0",
        "header": {"template": template, "title": {"tag": "plain_text", "content": title}},
        # 结果里可能有业务数据：纯文本，不让其中的标记生效。
        "body": {"elements": [{"tag": "div", "text": {"tag": "plain_text", "content": text}}]},
    }


def file_card_expiry(kind: str) -> str:
    if kind == "upload":
        return (
            "这张确认卡已到期。若已在网页处理，请先核对浏览器客户端"
            "「文件」中的传输记录和网站记录，避免重复上传。"
        )
    return "授权卡已过期。如仍需使用，请在私聊中重新提出请求。"


async def resume(session: AsyncSession, origin: Task, state: InteractionState, note: str) -> None:
    """Continue the conversation that staged the writes with what became of them."""
    from coreman.core.bus import tasks
    from coreman.core.systems_catalog.context import carried

    await tasks.enqueue(
        session,
        tasks.NewTask(
            bot_id=origin.bot_id,
            kind="chat",
            user_id=origin.user_id,
            session_key=origin.session_key,
            inbound_event_id=origin.inbound_event_id,
            dedupe_key=f"systems-write:{state.id}:resume",
            payload={
                **carried(origin.payload, RESULT_KEY),
                RESULT_KEY: note,
                "serialize_session": True,
                # 用户刚点完确认卡，不再问「还要不要做」。
                "stale_confirmed": True,
            },
        ),
    )


async def interrupted(
    session: AsyncSession, cipher: Cipher, state_id: uuid.UUID, task_id: int | None = None
) -> str | None:
    """The task running a confirmed batch is gone before it finished: show each item's state on
    the card and hand it to the model, so nothing done stays unreported and nothing is assumed
    done. Nothing is run again. The message for the member (`lost_message`) when a batch was
    settled this way, else None."""
    state = await session.get(InteractionState, state_id, with_for_update=True)
    if state is None or state.kind != KIND or state.status != "submitted":
        return None
    staged = dict(state.state)
    run = staged.get(RUN)
    if run is None and task_id is not None and staged.get(RUN_TASK) == task_id:
        # Confirmed, but gone while checking again: nothing was sent.
        run = {"progress": ["pending"] * int(staged["count"])}
    if not isinstance(run, dict) or run.get("finished"):
        return None
    origin_id = int(staged["origin_task_id"])
    items = unseal(cipher, origin_id, staged)
    progress = settled([str(status) for status in run.get("progress") or []])
    if len(progress) != len(items):
        return None
    all_ok = all(status == "ok" for status in progress)
    lines = outcome_lines(items, progress)
    if staged.get("brief"):
        from coreman.core.systems_catalog import work_writes

        lines = work_writes.brief_outcome(progress)
    await update_card(
        session,
        state,
        result_card(
            "已完成" if all_ok else "没有全部完成",
            "green" if all_ok else "red",
            "\n".join(lines if all_ok else [*lines, "", INTERRUPTED]),
        ),
        dedupe_key=f"{staged.get('card_key')}:interrupted",
    )
    origin = await session.get(Task, origin_id)
    if origin is not None:
        note = "用户已确认，平台按确认内容执行的结果：\n" + "\n".join(
            outcome_notes(items, progress)
        )
        note += "\n" + lost_advice(progress)
        await resume(session, origin, state, note)
    state.state = {**staged, RUN: {**run, "progress": progress, "finished": True}}
    return lost_message(progress)


async def lost_click(
    session: AsyncSession, cipher: Cipher, action: Any, task_id: int | None = None
) -> str | None:
    """A lost card click task: if it was confirming a batch of writes, settle that batch and
    return the message for the member. The other cards: `lost_click.settle`."""
    if not isinstance(action, dict) or action.get("event_key") != CARD_EVENT:
        return None
    verb, _, raw_id = str(action.get("level") or "").partition(":")
    if verb != "confirm":
        return None
    try:
        state_id = uuid.UUID(raw_id)
    except ValueError:
        return None
    return await interrupted(session, cipher, state_id, task_id)


async def release(
    session: AsyncSession,
    cipher: Cipher,
    *,
    bot_id: uuid.UUID,
    task_id: int,
    send: bool,
    ttl: timedelta = TTL,
) -> bool:
    """At the end of a turn: send the card for its staged writes, or drop them when the turn did
    not finish normally. True when a card was queued."""
    state = await _batch(session, bot_id, task_id)
    if state is None or state.status != "open" or state.state.get("sent"):
        return False
    if not send:
        state.status = "cancelled"
        return False
    from coreman.core.systems_catalog import work_writes

    body = await work_writes.body(session, cipher, state)
    assert body is not None
    await send_card(session, state, body, now=utcnow(), ttl=ttl)
    return True


def card_key(kind: str, state_id: uuid.UUID, number: int) -> str:
    """Outbox dedupe key of a batch's card: the first one, then each resend."""
    prefix = f"{kind.replace('_', '-')}:{state_id}"
    return prefix if number == 0 else f"{prefix}:resend:{number}"


async def send_card(
    session: AsyncSession,
    state: InteractionState,
    body: dict[str, Any],
    *,
    now: datetime,
    ttl: timedelta = TTL,
) -> None:
    """Send (or send again) the card of a batch; it can be answered for `ttl` from now.

    The first send is remembered: the staged content is kept `KEEP` after it, then purged."""
    staged = state.state
    number = int(staged.get("resent", -1)) + 1
    key = card_key(state.kind, state.id, number)
    state.state = {
        **staged,
        "sent": True,
        "first_sent_at": staged.get("first_sent_at") or now.isoformat(),
        "resent": number,
        "card_key": key,
    }
    state.status = "open"
    state.expires_at = now + ttl
    await outbox.add(
        session,
        bot_id=card_bot(state),
        platform="feishu",
        kind="send",
        dedupe_key=key,
        target=_target(staged),
        payload={"card": body},
    )


def card_bot(state: InteractionState) -> uuid.UUID:
    """The bot that sends and updates this batch's cards: the one that staged it, unless its card
    had to be sent by a dispatcher (`work_writes`)."""
    return uuid.UUID(str(state.state.get("card_bot_id") or state.bot_id))


def _target(staged: dict[str, Any]) -> dict[str, str]:
    """Where a batch's messages go: its chat, or a member's private chat with the bot."""
    if staged.get("chat_id"):
        return {"chat_id": str(staged["chat_id"])}
    return {"user_id": str(staged["platform_user_id"])}


def card_ref(state: InteractionState) -> str:
    """The `task_id` of a batch's cards."""
    if state.state.get("card_ref"):
        return str(state.state["card_ref"])
    return f"personal:{int(state.state.get('origin_task_id') or state.scope_key)}"


def keep_until(state: InteractionState) -> datetime | None:
    """Until when the staged content of a sent batch may be sent again; None if never sent.

    A member write sent to Tower instead of a card (`member_tower`) is kept as long, counted
    from when its Tower request expires."""
    first = state.state.get("first_sent_at") if state.state.get("sent") else None
    if first is None and state.kind == MEMBER_KIND:
        first = state.state.get("tower_until")
    if not isinstance(first, str):
        return None
    try:
        return aware_utc(datetime.fromisoformat(first)) + KEEP
    except ValueError:
        return None


def lapsed(state: InteractionState, now: datetime) -> bool:
    """The card was sent and its time is up, while nobody confirmed or cancelled it."""
    if not state.state.get("sent") or state.status not in ("open", "expired"):
        return False
    return state.status == "expired" or (
        state.expires_at is not None and aware_utc(state.expires_at) <= now
    )


def resendable(state: InteractionState, now: datetime) -> bool:
    """An expired card can be sent again with the same staged content (within `KEEP`)."""
    until = keep_until(state)
    return (
        state.kind != MEMBER_KIND
        and not state.state.get(HANDED_BACK)
        and lapsed(state, now)
        and until is not None
        and now < until
    )


def expired_card(ref: str, state: InteractionState, *, again: bool) -> dict[str, Any]:
    """What an expired card turns into: with a resend button while the content is kept."""
    text = (
        "这张确认卡已过期（发出后 60 分钟内有效），没有执行。暂存的内容保留到第一次发卡后"
        " 24 小时，点「重新发起」用同一份内容发一张新卡，确认时平台照样先复查再执行。"
        "只有发起人本人能点。"
        if again
        else "这张确认卡已过期，没有执行。已告诉 AI 员工，还需要做的话它会重新发一张。"
        if state.state.get(HANDED_BACK)
        else "这张确认卡已过期，没有执行。如果还要做，请回到发起的地方重新提交。"
        if state.kind == MEMBER_KIND
        else "这张确认卡已过期，没有执行，也已超过重新发起的期限（第一次发卡后 24 小时）。"
        if state.kind in RETAINED_KINDS
        else "这张确认卡已过期，没有执行。暂存的内容已经清理，不能再重新发起。"
    )
    elements: list[dict[str, Any]] = [
        {"tag": "div", "text": {"tag": "plain_text", "content": text}}
    ]
    if again:
        elements.append(
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "重新发起"},
                "type": "primary",
                "behaviors": [
                    {
                        "type": "callback",
                        "value": {
                            "task_id": ref,
                            "event_key": state.kind,
                            "level": f"{RESEND}:{state.id}",
                        },
                    }
                ],
            }
        )
    return {
        "schema": "2.0",
        "task_id": ref,
        "header": {
            "template": "grey",
            "title": {"tag": "plain_text", "content": "确认卡已过期"},
        },
        "body": {"elements": elements},
    }


def notice_card(title: str, text: str) -> dict[str, Any]:
    return {
        "schema": "2.0",
        "header": {"template": "grey", "title": {"tag": "plain_text", "content": title}},
        "body": {"elements": [{"tag": "div", "text": {"tag": "plain_text", "content": text}}]},
    }


async def update_card(
    session: AsyncSession,
    state: InteractionState,
    body: dict[str, Any],
    *,
    dedupe_key: str,
    chat_id: str | None = None,
    message_id: str | None = None,
) -> bool:
    """Rewrite the batch's latest card in place (no new message). Without a clicked message the
    card is found by the outbox item that sent it; False when it was never delivered."""
    if message_id is None:
        sent = await session.scalar(
            select(OutboxItem.payload["_feishu_message_id"].astext).where(
                OutboxItem.bot_id == card_bot(state),
                OutboxItem.dedupe_key == str(state.state.get("card_key") or ""),
                OutboxItem.status == "sent",
            )
        )
        if not sent:
            return False
        message_id, chat_id = str(sent), str(state.state.get("chat_id") or "") or None
    await outbox.add(
        session,
        bot_id=card_bot(state),
        platform="feishu",
        kind="card_update",
        dedupe_key=dedupe_key,
        target={"chat_id": chat_id, "message_id": message_id},
        payload={"card": body},
    )
    return True


async def expire(
    session: AsyncSession,
    state: InteractionState,
    now: datetime,
    *,
    dedupe_key: str,
    chat_id: str | None = None,
    message_id: str | None = None,
) -> None:
    """A sent card ran out of time: show it as expired (with a resend button while the content is
    kept) and keep the batch until `KEEP` after its first card."""
    again = resendable(state, now)
    await update_card(
        session,
        state,
        expired_card(card_ref(state), state, again=again),
        dedupe_key=dedupe_key,
        chat_id=chat_id,
        message_id=message_id,
    )
    until = keep_until(state)
    held = again or bool(state.state.get(HANDED_BACK))
    state.status = "expired"
    state.expires_at = until if held and until is not None else now


async def resend(
    session: AsyncSession,
    state: InteractionState,
    body: dict[str, Any],
    now: datetime,
    *,
    dedupe_key: str,
    chat_id: str,
    message_id: str | None,
) -> bool:
    """「重新发起」: the same staged content on a new card, valid `TTL` from now; the old card
    points to it. Callers checked who clicked. False once the content is no longer kept."""
    if not resendable(state, now):
        return False
    await update_card(
        session,
        state,
        notice_card("已重新发起", "已用同一份内容发了一张新的确认卡，请在新卡片上确认。"),
        dedupe_key=dedupe_key,
        chat_id=chat_id,
        message_id=message_id,
    )
    await send_card(session, state, body, now=now)
    return True


async def sweep(session: AsyncSession, now: datetime) -> int:
    """Expired cards get a resend button; batches past `KEEP`, never sent or unreadable are
    deleted together with their staged content. Returns how many batches were handled."""
    from coreman.core.assistants import sealed  # 助理的批次整块封存：取整行后显式还原

    rows = list(
        await session.scalars(
            select(InteractionState)
            .where(
                InteractionState.kind.in_(CARD_KINDS),
                or_(
                    InteractionState.kind != "browser_file",
                    InteractionState.status.not_in(("open", "expired")),
                    InteractionState.expires_at <= now - FILE_RECEIPT_GRACE,
                ),
                InteractionState.expires_at.is_not(None),
                InteractionState.expires_at <= now,
            )
            .order_by(InteractionState.expires_at)
            .limit(SWEEP_BATCH)
            .with_for_update(skip_locked=True)
        )
    )
    await sealed.open_rows(session, rows)
    for state in rows:
        if state.state.get(OUTCOME_ONLY):
            await session.delete(state)
            continue
        until = keep_until(state)
        key = str(state.state.get("card_key") or state.id)
        if state.kind == "browser_file":
            if (
                state.status in ("open", "expired")
                and not sealed.is_locked(state)
                and not state.state.get("receipt_closed")
            ):
                await update_card(
                    session,
                    state,
                    result_card("个人空间", "grey", file_card_expiry(state.state.get("kind", ""))),
                    dedupe_key=f"{key}:expired",
                )
            await session.delete(state)
            continue
        if until is None and state.status == "open" and state.kind in (KIND, "systems_batch"):
            from coreman.core.systems_catalog import work_writes

            if not sealed.is_locked(state) and await work_writes.never_sent(session, state, now):
                continue
        if sealed.is_locked(state) or until is None or now >= until:
            # 没发出过（那一轮没正常结束）、过了保留期、内容读不出来：清掉。卡片还停在能操作的
            # 样子时先改成不能重发。
            if until is not None and state.status in ("open", "expired"):
                await expire(session, state, now, dedupe_key=f"{key}:purged")
            if state.kind in RETAINED_KINDS:
                # 批量写操作留档备查（管理台「批量任务」翻页看）：不删，只是不再被清理任务捡起。
                if state.status == "open":
                    state.status = "expired"
                state.expires_at = None
                continue
            if await _reported(session, state):
                _keep_outcome(state, now)
                continue
            await purge(session, state)
        elif state.status in ("cancelled", "submitted"):
            # 已确认或已取消：不能再重发，保留期满再清。
            state.expires_at = until
        else:
            await expire(session, state, now, dedupe_key=f"{key}:expired")
    return len(rows)


UNDELIVERED = (
    "刚才那张写操作确认卡没能发出去（{reason}），这 {count} 个写操作没有执行，以后也不会执行。"
    "需要的话请再发一条消息，让 AI 员工重新整理后再提交确认。"
)
# Batches whose card text is readable here; a personal assistant's sealed batch has its own path.
UNDELIVERED_KINDS = (KIND, "cloud_write", "systems_batch", MEMBER_KIND, "browser_file")


OUT_OF_SCOPE = "发卡的员工没法私聊他，他不在应用的可用范围里"


def _undelivered_reason(error: str) -> str:
    if "too large" in error.lower():
        return "内容超过了飞书卡片的大小上限"
    if "230013" in error:
        return OUT_OF_SCOPE
    return "飞书没有接收这条消息"


async def undelivered(session: AsyncSession, now: datetime) -> int:
    """A batch whose latest card the platform refused for good: tell the asker in that chat and
    void the batch, so it can never run and is not mistaken for a later batch of the same writes.
    Returns how many batches were handled.

    Found from the failed card in the outbox (its key names the batch); the batch row is read with
    `session.get`, which also opens a personal assistant's sealed content."""
    prefixes = [kind.replace("_", "-") + ":" for kind in UNDELIVERED_KINDS]
    failed = (
        await session.execute(
            select(OutboxItem.dedupe_key, OutboxItem.last_error).where(
                OutboxItem.status == "failed",
                OutboxItem.kind == "send",
                OutboxItem.created_at > now - KEEP,
                or_(*(OutboxItem.dedupe_key.startswith(prefix) for prefix in prefixes)),
            )
        )
    ).all()
    handled = 0
    for key, error in failed:
        try:
            state_id = uuid.UUID(str(key).split(":")[1])
        except (IndexError, ValueError):
            continue
        state = await session.get(InteractionState, state_id, with_for_update=True)
        if (
            state is None
            or state.kind not in UNDELIVERED_KINDS
            or state.status not in ("open", "expired")
            or state.state.get("card_key") != key
        ):
            continue
        staged = state.state
        if state.kind == "browser_file":
            if staged.get("undelivered") or not staged.get("chat_id"):
                continue
            consent = staged.get("kind") == "consent"
            if consent and not staged.get("resent") and state.expires_at and state.expires_at > now:
                failed_item = await session.scalar(
                    select(OutboxItem).where(
                        OutboxItem.bot_id == state.bot_id,
                        OutboxItem.dedupe_key == key,
                        OutboxItem.status == "failed",
                    )
                )
                if failed_item:
                    from coreman.core.assistants import sealed

                    await sealed.open_row(session, failed_item)
                    body = failed_item.payload.get("card")
                    if isinstance(body, dict):
                        await send_card(session, state, body, now=now, ttl=state.expires_at - now)
                        handled += 1
                        continue
            note = (
                "个人空间授权卡发送失败。未授予新权限，请在原请求到期后重新发起。"
                if consent
                else "上传卡发送失败，请在 MCP「我的权限」核对待办，避免重复上传。"
            )
            await outbox.add(
                session,
                bot_id=state.bot_id,
                platform="feishu",
                kind="send",
                dedupe_key=f"{key}:undelivered",
                target=_target(staged),
                payload={"text": note},
            )
            state.state = {**staged, "undelivered": True}
            if consent:
                state.status = "cancelled"
            handled += 1
            continue
        if state.kind in (KIND, "systems_batch"):
            from coreman.core.systems_catalog import work_writes

            # 任务回合的卡：换个地方再发，再不行把真实原因交回 AI 员工。
            if await work_writes.undelivered(session, state, _undelivered_reason(error or ""), now):
                handled += 1
                continue
        count = staged.get("count") or len(staged.get("items") or [])
        # 发给成员私聊的卡发不出去，再发一条多半也到不了：作废即可，本机 Agent 查结果时会知道。
        if staged.get("chat_id"):
            text = UNDELIVERED.format(reason=_undelivered_reason(error or ""), count=count)
            await outbox.add(
                session,
                bot_id=state.bot_id,
                platform="feishu",
                kind="send",
                dedupe_key=f"{staged['card_key']}:undelivered",
                target=_target(staged),
                payload={"card": notice_card("写操作没有执行", text)},
            )
        state.state = {**staged, "undelivered": True}
        state.status = "cancelled"
        state.expires_at = keep_until(state) or now
        handled += 1
    return handled


async def _reported(session: AsyncSession, state: InteractionState) -> bool:
    """A business system can still ask about this batch (`api_tasks.writes.view`)."""
    from coreman.core.api_tasks import writes
    from coreman.core.assistants import sealed

    if state.kind != KIND or sealed.is_locked(state):
        return False
    task = await session.get(Task, int(state.scope_key))
    return task is not None and await writes.client_task(session, task) is not None


def _keep_outcome(state: InteractionState, now: datetime) -> None:
    """Drop the staged content of a batch, keep what became of it. Nothing can act on it again."""
    kept: dict[str, Any] = {OUTCOME_ONLY: True, "sent": bool(state.state.get("sent"))}
    if state.status == "submitted":
        run = state.state.get(RUN) or {}
        progress = settled([str(status) for status in run.get("progress") or []])
        kept[RUN] = {"progress": progress, "finished": True}
    elif state.status == "open":
        # 那一轮没正常结束，卡没发出过。
        state.status = "cancelled"
    state.state = kept
    state.expires_at = now + OUTCOME_KEEP


async def purge(session: AsyncSession, state: InteractionState) -> None:
    """Delete a batch, and what it keeps outside the row (files of personal assistant writes)."""
    if state.kind == "assistant_write":
        from coreman.core.assistants.approvals import batch  # 审批闸门依赖面广，延迟导入

        if state.status in ("open", "expired"):
            # 本轮收尾没把它交出去（收尾出错、进程没了）：清掉之前说一声，不悄悄丢掉。
            await batch.tell_dropped(session, state)
        await batch.discard_files(state.state)
    await session.delete(state)
