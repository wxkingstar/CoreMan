"""交付后的安排：办完一件事时还要人（或别的员工）接着做的，交付那一刻就分流到现成的机制里。

以前交付时写的是一张「还要人处理的事」清单：没有负责人、不进「待我处理」、没有截止和提醒，
卡片刷上去就没人再看，几乎没人去勾。现在每一条都要写明类型和对象，平台按类型处理：

- check（验收）：这件事停在待验收（「通过 / 退回」），没人回到期自动通过（见 review_pass）；
- decide（拍板）：另起一件事交回交付的员工，由它问这个人、按他的答复办；
- todo（人去办）：建成派给他的任务，有截止，进他的「待我处理」，到期照常提醒；写了 proposal 的
  他点同意就由 AI 员工去做，只能由人动手的写 human_only（见 by_hand）；
- ai（AI 员工接着做）：先不建任务，列成验收卡、交付结果卡上的一张清单，逐条选
  「做 / 不做 / 以后再说」（见 `offer`、`start_all`），选了做的才建成任务开工，以点的人的身份做；
  7 天没选的归档（见 `tick`）。
  原来那件事由调度员牵头的，交回 PR 时转给调度员推到上线（见 `led_origin`）；
  写了 `readonly` 的只查不改，不用人点，直接开工；写了 `start_at` 的到那时自动开始，写了 `when`
  （条件）的到点先看条件到没到，没到就约下次再看。只读核对自己又安排出来的，一律进清单等人选，
  不会一件接一件自己往下开；
- notice（知会）：在群里 @ 他说一声，不算待办。

同一件事被退回重做、再次交付时，已经安排过的同一条（类型、对象、内容都一样）不再重复安排。
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks.service import feishu_user_id
from coreman.core.bus import outbox
from coreman.core.db.models import Bot, User, WorkTask, WorkTaskEvent
from coreman.core.work_tasks import approval, by_hand, cards, execute, one_by_one, progress, waits
from coreman.core.work_tasks.service import (
    FOLLOW,
    PASS_ONLY,
    REVIEW_OPTIONS,
    SUMMARY_MAX,
    TITLE_MAX,
    WorkTaskError,
    add_event,
    can_manage,
    clip,
    hand_card,
    human_event,
    make_ask,
    name_of,
    now,
    review_times,
    scheduled_at,
    usable_bot,
)

KINDS = ("check", "decide", "todo", "ai", "notice")
LABELS = {"check": "验收", "decide": "拍板", "todo": "待办", "ai": "AI 接着做", "notice": "知会"}
ITEMS_MAX = 5
TEXT_MAX = 80
# 待办、AI 接着做、拍板没写截止时默认几天后到期（到期前一天、超期各提醒一次，见 due）。
# AI 接着做的等人点了才开工：从开工那天算起，没开工的不催。
DEFAULT_DUE = timedelta(days=3)
DUE_DAYS = "due_days"
EVENT_KIND = "aftercare"
# 「按选的办」按钮的回调；点了之后记在经过里的那一条。
START_EVENT = "work_task_follow"
STARTED = "follow_started"
# 清单上每一条能选什么；没选的按 `DO` 算（点了开工才算数）。
DO, SKIP, LATER = "do", "skip", "later"
CHOICES = {DO: "做", SKIP: "不做", LATER: "以后再说"}
ARCHIVED = "archived"
# 办完这么久还没选的归档：还列在任务页上，不再问。
ARCHIVE_AFTER = timedelta(days=7)
# 归档只回头看这么久以内办完的。
ARCHIVE_LOOKBACK = timedelta(days=30)
# 约好的时间最远多久以后。
START_MAX = timedelta(days=90)
# 写了条件的：最多约着再看几次，两次之间至少隔多久、最多隔多久。
LOOKS = 10
LOOK_MIN, LOOK_MAX = timedelta(hours=12), timedelta(days=7)
# 只查不改的事记在 `delivery` 的这个键里：平台据此拦下写业务系统（见 systems_catalog/work_writes）。
READONLY = "readonly"
WAKE_ZONE = waits.WAKE_ZONE
# 安排出来的事又安排别的事：往上最多找几层。
ORIGIN_DEPTH = 5


class Invalid(ValueError):
    """交付时写的安排不对：原因给员工看，改了再交。"""


async def parse(
    session: AsyncSession,
    raw: Any,
    principal_id: uuid.UUID | None,
    me_id: uuid.UUID,
) -> list[dict[str, Any]]:
    """核对交付的员工（`me_id`）写的安排，返回规范化的一份（存进交付记录，完成时按它分流）。"""
    if raw in (None, ""):
        return []
    if not isinstance(raw, list) or len(raw) > ITEMS_MAX:
        raise Invalid(f"aftercare 最多 {ITEMS_MAX} 条")
    items: list[dict[str, Any]] = []
    for i, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise Invalid(f"aftercare 第 {i} 条要是对象：{{kind, to_id, text}}")
        kind = item.get("kind")
        if kind not in KINDS:
            raise Invalid(f"aftercare 第 {i} 条的 kind 只能是 {'、'.join(KINDS)}")
        text = " ".join(str(item.get("text") or "").split())
        if not 0 < len(text) <= TEXT_MAX:
            raise Invalid(f"aftercare 第 {i} 条的 text 要 1～{TEXT_MAX} 字")
        try:
            to_id = uuid.UUID(str(item.get("to_id") or ""))
        except ValueError:
            raise Invalid(
                f"aftercare 第 {i} 条的 to_id 要是同事或 AI 员工的 id，先用 find_assignees 查"
            ) from None
        if kind == "ai":
            if principal_id is None:
                raise Invalid("这件事没有代表人，不能安排 AI 员工接着做")
            try:
                bot = await usable_bot(session, to_id, principal_id)
            except WorkTaskError as exc:
                raise Invalid(f"aftercare 第 {i} 条：{exc.message}") from None
            to_name = bot.name
        else:
            person = await session.get(User, to_id)
            if person is None or person.status != "active":
                raise Invalid(f"aftercare 第 {i} 条的 to_id 不是在职同事，先用 find_assignees 查")
            to_name = name_of(person)
        plan: dict[str, Any] = {}
        if kind == "todo":
            label = f"aftercare 第 {i} 条的 "
            try:
                proposal, only = approval.choice(item, label)
                only = by_hand.reason(item, only, label)
                if proposal is None:
                    by_hand.refuse_shipping([text, only], label=label)
                if proposal is not None:
                    doer = await usable_bot(
                        session, uuid.UUID(str(item["proposal"].get("bot_id"))), to_id
                    )
                    if doer.id != me_id and not doer.accept_bot_help:
                        raise approval.Invalid(
                            f"{label}「{doer.name}」没有开启接受其他 AI 员工的协作"
                        )
                    proposal = await approval.with_bot(
                        session, proposal, doer, item["proposal"].get("writes"), f"{label}proposal."
                    )
            except approval.Invalid as exc:
                raise Invalid(str(exc)) from None
            except WorkTaskError as exc:
                raise Invalid(f"{label}proposal.bot_id：{exc.message}") from None
            except ValueError:
                raise Invalid(
                    f"{label}proposal.bot_id 要是 AI 员工的 id，先用 find_assignees 查"
                ) from None
            plan = {"proposal": proposal} if proposal else {"human_only": only}
        due_at = None
        if item.get("due_at") and kind in ("todo", "ai", "decide"):
            due_at = _time(item["due_at"], f"aftercare 第 {i} 条的 due_at")
        if kind == "ai":
            plan = _when(item, f"aftercare 第 {i} 条的 ", due_at)
        elif any(item.get(key) for key in (READONLY, "start_at", "when")):
            raise Invalid(f"aftercare 第 {i} 条：readonly、start_at、when 只给 kind=ai 用")
        items.append(
            {
                "kind": kind,
                "to_id": str(to_id),
                "to_name": to_name,
                "text": text,
                **plan,
                **({"due_at": due_at.isoformat()} if due_at else {}),
            }
        )
    if len({x["to_id"] for x in items if x["kind"] == "check"}) > 1:
        raise Invalid("验收只能交给一个人：check 只写一位")
    return items


def _time(raw: Any, label: str) -> datetime:
    try:
        at = datetime.fromisoformat(str(raw))
    except ValueError:
        raise Invalid(f"{label} 要是带时区的 ISO 8601 时间") from None
    if at.tzinfo is None:
        raise Invalid(f"{label} 要带时区")
    return at


def _when(item: dict[str, Any], label: str, due_at: datetime | None) -> dict[str, Any]:
    """ai 的什么时候做、动不动手：readonly、start_at、when。"""
    if item.get(READONLY) not in (None, True, False):
        raise Invalid(f"{label}readonly 要是 true 或 false")
    readonly = item.get(READONLY) is True
    when = " ".join(str(item.get("when") or "").split())
    if len(when) > TEXT_MAX:
        raise Invalid(f"{label}when 最多 {TEXT_MAX} 字")
    if when and not (readonly and item.get("start_at")):
        raise Invalid(
            f"{label}when（到了什么条件才做）要和 readonly=true、"
            "start_at（最早什么时候去看）一起写：先只读看条件到没到，"
            "到了要改东西的，到时再写一条 ai 由人选做不做"
        )
    plan: dict[str, Any] = {READONLY: True} if readonly else {}
    if item.get("start_at"):
        at = _time(item["start_at"], f"{label}start_at")
        if not now() < at <= now() + START_MAX:
            raise Invalid(f"{label}start_at 要在将来、{START_MAX.days} 天以内；现在就能做的不用写")
        if due_at is not None and due_at <= at:
            raise Invalid(f"{label}due_at 要晚于 start_at")
        plan["start_at"] = at.isoformat()
    return {**plan, "when": when} if when else plan


def check_of(items: list[dict[str, Any]]) -> dict[str, Any] | None:
    return next((x for x in items if x["kind"] == "check"), None)


def to_check(row: WorkTask, item: dict[str, Any], result: str) -> None:
    """交给写明的人验收：不直接完成，「通过 / 退回」，没人回到期自动通过。"""
    reviewer = uuid.UUID(item["to_id"])
    row.reviewer_user_id = reviewer
    row.status, row.waiting_on, row.closed_at = "review", None, None
    row.summary = clip(result, SUMMARY_MAX)
    row.ask = make_ask(
        kind="review",
        to_user_id=reviewer,
        question=clip(f"请验收：{item['text']}", TEXT_MAX),
        why=f"结果：{row.summary}",
        options=[dict(x) for x in REVIEW_OPTIONS],
    )
    row.ask |= review_times()


def _key(item: dict[str, Any]) -> tuple[str, str, str]:
    return item["kind"], item["to_id"], item["text"]


async def _events(session: AsyncSession, row: WorkTask) -> list[WorkTaskEvent]:
    return list(
        await session.scalars(
            select(WorkTaskEvent)
            .where(WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == EVENT_KIND)
            .order_by(WorkTaskEvent.id)
        )
    )


async def routed(session: AsyncSession, row: WorkTask) -> list[dict[str, Any]]:
    """这件事交付后已经安排下去的（按先后），每条带上建成的任务编号（还没建的是空串）。"""
    return [dict(event.agent_detail or {}) for event in await _events(session, row)]


async def route(
    session: AsyncSession,
    row: WorkTask,
    items: list[dict[str, Any]],
    *,
    bot: Bot,
    result: str,
    base_url: str,
) -> None:
    """交付那一刻把安排分流出去（验收已在 `to_check` 处理，这里只记一笔）。"""
    done = {_key(x) for x in await routed(session, row)}
    fresh = [item for item in items if _key(item) not in done]
    decided: dict[str, str] = {}
    for item in fresh:
        code = ""
        # 只读核对不用人点；只读核对安排出来的照样进清单，不一件接一件自己往下开。
        auto = item["kind"] == "ai" and bool(item.get(READONLY)) and not readonly(row)
        if item["kind"] == "todo":
            code = (await _todo(session, row, item, bot, result, base_url)).code
        elif auto:
            code = (await _by_itself(session, row, item, bot, result)).code
        elif item["kind"] == "decide":
            # 请同一个人定的几条合成一件，一张卡上问完。
            if item["to_id"] not in decided:
                same = [x for x in fresh if x["kind"] == "decide" and x["to_id"] == item["to_id"]]
                decided[item["to_id"]] = (await _decide(session, row, same, bot, result)).code
            code = decided[item["to_id"]]
        elif item["kind"] == "notice":
            await _notice(session, row, item, bot)
        who = item["to_name"]
        line = f"{LABELS[item['kind']]}：{who} {clip(item['text'], 50)}"
        # follow：清单上的一条，由人选做不做（见 `unstarted`）。早先安排的没有这个记号，不带着开工。
        listed = {"follow": True, "key": uuid.uuid4().hex[:12], "result": result}
        add_event(
            session,
            row,
            kind=EVENT_KIND,
            actor_type="bot",
            actor_id=str(bot.id),
            human_text=f"{line}（{code}）" if code else line,
            detail={
                **item,
                "code": code,
                **(listed if item["kind"] == "ai" and not auto else {}),
            },
        )
        _relate(row, code)
    await offer(session, row)


def _relate(row: WorkTask, code: str) -> None:
    if code and code not in (row.related_codes or []):
        row.related_codes = [*(row.related_codes or []), code]


@dataclass(frozen=True)
class Left:
    """清单上还没开工的一条：`task` 是已经建好的任务（早先安排的，或选了做、没开成的）。"""

    event: WorkTaskEvent
    item: dict[str, Any]
    task: WorkTask | None

    @property
    def key(self) -> str:
        return str(self.item.get("key") or self.item["code"])

    @property
    def choice(self) -> str:
        return str(self.item.get("choice") or "")

    def out(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "code": self.task.code if self.task is not None else "",
            "to_name": self.item["to_name"],
            "text": self.item["text"],
            "start_at": self.item.get("start_at") or "",
            "choice": self.choice,
        }


async def unstarted(session: AsyncSession, row: WorkTask, *, lock: bool = False) -> list[Left]:
    """清单上还没开工、也没说不做的；选了「以后再说」的也在。"""
    await session.flush()
    planned = [
        (event, dict(event.agent_detail or {}))
        for event in await _events(session, row)
        if (event.agent_detail or {}).get("follow")
    ]
    codes = [item["code"] for _, item in planned if item.get("code")]
    tasks: dict[str, WorkTask] = {}
    if codes:
        found = (
            select(WorkTask)
            .where(
                WorkTask.code.in_(codes),
                WorkTask.status == "todo",
                WorkTask.claimed_at.is_(None),
                WorkTask.assignee_bot_id.is_not(None),
            )
            .order_by(WorkTask.id)
        )
        if lock:
            found = found.with_for_update().execution_options(populate_existing=True)
        tasks = {
            str(task.code): task
            for task in await session.scalars(found)
            if scheduled_at(task) is None
        }
    return [
        Left(event, item, tasks.get(str(item.get("code") or "")))
        for event, item in planned
        if (
            item["code"] in tasks
            if item.get("code")
            else item.get("choice") not in (SKIP, ARCHIVED)
        )
    ]


async def offer(session: AsyncSession, row: WorkTask) -> None:
    """在等验收、后面有安排给 AI 员工的事：清单列在验收卡上，通过时按选的办（也可以都先不做）。"""
    ask = row.ask or {}
    if row.status != "review" or ask.get("kind") != "review":
        return
    if left := await unstarted(session, row):
        row.ask = {**ask, "follow": [one.out() for one in left]}


async def offered(session: AsyncSession, row: WorkTask) -> list[Left]:
    """交付结果卡上那张清单：办完了、还没选的。选过「以后再说」「先不做」的不再问，任务页上还能选。"""
    if row.status != "done":
        return []
    left = [one for one in await unstarted(session, row) if not one.choice]
    return [] if not left or await _declined(session, row) else left


async def _declined(session: AsyncSession, row: WorkTask) -> bool:
    """验收时选了「后续先不做」。"""
    passed = await session.scalar(
        select(WorkTaskEvent.agent_detail)
        .where(WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == "review_pass")
        .order_by(WorkTaskEvent.id.desc())
        .limit(1)
    )
    return (passed or {}).get("chosen") == PASS_ONLY["key"]


def _mark(one: Left, **changes: Any) -> None:
    one.event.agent_detail = {**(one.event.agent_detail or {}), **changes}


async def start_all(
    session: AsyncSession,
    row: WorkTask,
    user: User,
    keys: list[str] | None = None,
    picks: Mapping[str, str] | None = None,
) -> str:
    """按 `user` 在清单上选的办，以他的身份做；`keys` 只管这几条（他在卡上看到的），没选的算做。
    返回说了什么：开了哪几件、哪几件没开成和为什么、不做哪几条。没开成的照样留着等人叫。

    只是开工：要合并、发布的，到时照常发合并卡、发布卡请放行人点。"""
    started, failed, timed, skipped, later = [], [], [], [], []
    for one in await unstarted(session, row, lock=True):
        if keys is not None and one.key not in keys:
            continue
        choice = (picks or {}).get(one.key, DO)
        text = clip(one.item["text"], 30)
        if choice == LATER:
            _mark(one, choice=LATER)
            later.append(text)
            continue
        if choice == SKIP:
            _mark(one, choice=SKIP)
            skipped.append(text)
            if one.task is not None:
                one.task.status, one.task.closed_at = "cancelled", now()
                human_event(
                    session, one.task, user, "cancelled", f"{name_of(user)}在 {row.code} 上选了不做"
                )
            continue
        task = one.task
        if task is None:
            task = await _ai(session, row, one.item, str(one.item.get("result") or ""))
            _relate(row, task.code)
        _mark(one, code=task.code, choice=None)
        if (at := _future(one.item)) is not None:
            task.principal_user_id = user.id
            task.delivery = {
                **(task.delivery or {}),
                FOLLOW: {**_follow(task), "at": at.isoformat()},
            }
            timed.append(f"{task.code}（{_clock(at)}）")
        elif why := await execute.start_now(session, task, user):
            failed.append(f"{task.code}（{why}）")
        else:
            started.append(task.code)
    said = [
        f"{label}：{'、'.join(found)}"
        for label, found in (
            ("后续一起开工", started),
            ("到时间自动开工", timed),
            ("没开成", failed),
            ("不做", skipped),
            ("以后再说", later),
        )
        if found
    ]
    line = "；".join(said)
    if line:
        human_event(
            session,
            row,
            user,
            STARTED,
            clip(f"{name_of(user)}：{line}", 500),
            {"started": started, "failed": failed, "timed": timed, "skipped": skipped},
        )
    return line


def _future(item: dict[str, Any]) -> datetime | None:
    raw = item.get("start_at")
    at = datetime.fromisoformat(raw) if raw else None
    return at if at is not None and at > now() else None


def _clock(at: datetime) -> str:
    return f"{at.astimezone(WAKE_ZONE):%m-%d %H:%M} 北京时间"


def _pick_field(row: WorkTask, key: str) -> str:
    return f"follow_{row.id}_{key}"


def picked(row: WorkTask, selected: Any) -> dict[str, str]:
    """卡片表单带回来的：清单上每条选了什么。"""
    head = _pick_field(row, "")
    return {
        str(name).removeprefix(head): str(values[0])
        for name, values in (selected.items() if isinstance(selected, dict) else ())
        if str(name).startswith(head)
        and isinstance(values, list)
        and values
        and values[0] in CHOICES
    }


def choose_elements(row: WorkTask, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """清单：一条一行，下面选「做 / 不做 / 以后再说」。放进带提交按钮的表单里。"""
    note = "选「做」的以你的身份做；要合并、上线的，到时另发卡请放行的人点"
    elements: list[dict[str, Any]] = [
        {"tag": "markdown", "content": f"**AI 接着做哪几件**\n<font color='grey'>{note}</font>"}
    ]
    for n, x in enumerate(items, start=1):
        line = f"{n}. {x['to_name']}：{x['text']}"
        if x.get("code"):
            line += f"（{x['code']}）"
        if x.get("start_at"):
            line += f"（{_clock(datetime.fromisoformat(x['start_at']))}自动开始）"
        elements += [
            {"tag": "div", "text": {"tag": "plain_text", "content": line}},
            {
                "tag": "select_static",
                "name": _pick_field(row, str(x.get("key") or x["code"])),
                "width": "fill",
                "placeholder": {"tag": "plain_text", "content": "请选择"},
                "options": [
                    {"text": {"tag": "plain_text", "content": label}, "value": key}
                    for key, label in CHOICES.items()
                ],
                "initial_option": DO,
            },
        ]
    return elements


def choose_form(row: WorkTask, left: list[Left]) -> dict[str, Any]:
    """交付结果卡上的清单和「按选的办」。"""
    button = {
        "tag": "button",
        "name": f"follow_start_{row.id}",
        "form_action_type": "submit",
        "text": {"tag": "plain_text", "content": f"按选的办（{len(left)} 件）"},
        "type": "primary",
        "behaviors": [
            {
                "type": "callback",
                "value": {
                    "task_id": cards.card_task_id(row),
                    "event_key": START_EVENT,
                    "level": "start",
                },
            }
        ],
    }
    return {
        "tag": "form",
        "name": f"follow_form_{row.id}",
        "elements": [*choose_elements(row, [one.out() for one in left]), button],
    }


async def result_card(
    session: AsyncSession, row: WorkTask, line: str, base_url: str, user: User
) -> dict[str, Any]:
    """发给 `user` 的交付结果卡：后面有安排给 AI 员工、还没选的，他能管这件事就带上清单。"""
    card = cards.result_card(row, line, base_url)
    if can_manage(row, user) and (left := await offered(session, row)):
        card["task_id"] = cards.card_task_id(row)
        card["body"]["elements"].append(choose_form(row, left))
    return card


async def led_origin(session: AsyncSession, row: WorkTask) -> WorkTask | None:
    """这件事是从哪件由调度员经手的事安排下来的（隔了几层也算），没有返回 None。"""
    code = row.code
    for _ in range(ORIGIN_DEPTH):
        created = await session.scalar(
            select(WorkTaskEvent)
            .join(WorkTask, WorkTask.id == WorkTaskEvent.work_task_id)
            .where(WorkTask.code == code, WorkTaskEvent.kind == "created")
            .order_by(WorkTaskEvent.id)
            .limit(1)
        )
        code = str(((created.agent_detail or {}) if created else {}).get("from") or "")
        source: WorkTask | None = await session.scalar(
            select(WorkTask).where(WorkTask.code == code)
        )
        if source is None:
            return None
        if source.dispatcher_bot_id is not None:
            return source
    return None


def _due(item: dict[str, Any]) -> datetime:
    raw = item.get("due_at")
    return datetime.fromisoformat(raw) if raw else now() + DEFAULT_DUE


def _new(row: WorkTask, item: dict[str, Any], *, brief: str) -> WorkTask:
    """另起的一件事：顶层任务，代表人、发起人沿用原来那件事的代表人，互相记为相关任务。"""
    principal = row.principal_user_id
    return WorkTask(
        title=clip(item["text"], TITLE_MAX),
        summary=clip(item["text"], SUMMARY_MAX),
        brief=brief,
        status="todo",
        source="agent",
        requester_user_id=principal,
        requester_name=row.requester_name,
        principal_user_id=principal,
        related_codes=[row.code],
        review_required=False,
        priority=row.priority,
        due_at=_due(item),
    )


def _background(row: WorkTask, result: str) -> str:
    return f"来自 {row.code}「{row.title}」交付后的安排。{row.code} 的结果：{result}"


async def _todo(
    session: AsyncSession, row: WorkTask, item: dict[str, Any], bot: Bot, result: str, base_url: str
) -> WorkTask:
    person = uuid.UUID(item["to_id"])
    task = _new(row, item, brief=f"{item['text']}\n\n{_background(row, result)}")
    task.assignee_user_id, task.start_mode = person, "manual"
    # 「交给 AI 试试」优先交回安排它的这位员工。
    task.origin_bot_id = bot.id
    session.add(task)
    await session.flush()
    task.root_id = task.id
    task.ask = await hand_card(
        session,
        task,
        person,
        bot.name,
        proposal=item.get("proposal"),
        human_only=str(item.get("human_only") or ""),
    )
    add_event(
        session,
        task,
        kind="created",
        actor_type="bot",
        actor_id=str(bot.id),
        human_text=f"{bot.name}在 {row.code} 交付时交给{item['to_name']}",
        detail={"brief": task.brief, "from": row.code},
    )
    await cards.sync(
        session, task, before_ask=None, before_status="", actor_id=None, base_url=base_url
    )
    return task


def _follow(row: WorkTask) -> dict[str, Any]:
    return dict((row.delivery or {}).get(FOLLOW) or {})


def readonly(row: WorkTask) -> bool:
    """只查不改的一件（见 `READONLY`）。"""
    return bool((row.delivery or {}).get(READONLY))


async def _ai(session: AsyncSession, row: WorkTask, item: dict[str, Any], result: str) -> WorkTask:
    """派给那位员工、还没开工；写了截止的到期提醒代表人。"""
    brief = (
        f"{item['text']}\n\n{_background(row, result)}\n"
        "叫你开工不算同意合并、发布：要合并、发布的，照常走合并卡、发布卡。"
    )
    if item.get(READONLY):
        brief += (
            "\n这件只核对：只查、只看，不改代码、数据和配置，不提 PR，不发布，"
            "平台会拦下业务系统的写操作。发现要改的，写清证据和建议怎么改，"
            "交付时在 aftercare 写一条 ai，由人选做不做。"
        )
    if item.get("when"):
        brief += (
            f"\n先看条件到没到：{item['when']}。没到的不要交付，"
            "用 wait_for 写 wake_at 定下次什么时候看"
            f"（隔 {int(LOOK_MIN.total_seconds() // 3600)} 小时到 {LOOK_MAX.days} 天，"
            f"最多再约 {LOOKS} 次）；到了就做。"
        )
    task = _new(row, item, brief=brief)
    task.assignee_bot_id, task.start_mode = uuid.UUID(item["to_id"]), "manual"
    marks = {
        **({READONLY: True} if item.get(READONLY) else {}),
        **({FOLLOW: {"when": item["when"]}} if item.get("when") else {}),
    }
    task.delivery = marks or None
    if not item.get("due_at"):
        task.due_at = None
    session.add(task)
    await session.flush()
    task.root_id = task.id
    add_event(
        session,
        task,
        kind="created",
        actor_type="system",
        actor_id=None,
        human_text=f"{row.code} 交付时安排给{item['to_name']}",
        detail={
            "brief": task.brief,
            "from": row.code,
            **({} if item.get("due_at") else {DUE_DAYS: DEFAULT_DUE.days}),
        },
    )
    return task


async def _by_itself(
    session: AsyncSession, row: WorkTask, item: dict[str, Any], bot: Bot, result: str
) -> WorkTask:
    """只读核对：不等人点，现在或到约好的时间开工，以代表人的身份查。"""
    task = await _ai(session, row, item, result)
    if (at := _future(item)) is not None:
        task.delivery = {**(task.delivery or {}), FOLLOW: {**_follow(task), "at": at.isoformat()}}
        return task
    await _start(session, task, {"bot": bot.name, "from": row.code})
    return task


async def _start(session: AsyncSession, task: WorkTask, by: dict[str, Any]) -> bool:
    """平台叫它开工。开不了（员工停用、代表人用不了它）写进经过，当作等人叫开工，提醒代表人一次。"""
    bot = await session.get(Bot, task.assignee_bot_id) if task.assignee_bot_id else None
    if (follow := _follow(task)).pop("at", None):
        task.delivery = {**(task.delivery or {}), FOLLOW: follow}
    try:
        if bot is None:
            raise WorkTaskError(409, "AI 员工不存在")
        async with session.begin_nested():
            await execute.start(
                session, task, bot=bot, trigger=EVENT_KIND, triggered_by=by, silent=True
            )
        return True
    except WorkTaskError as exc:
        # 保存点回滚会让改过的行过期。
        await session.refresh(task)
        task.due_at = task.due_at or now() + timedelta(days=1)
        add_event(
            session,
            task,
            kind="start_failed",
            actor_type="system",
            actor_id=None,
            human_text=f"没能自动开工：{exc.message}",
            detail={"reason": exc.message},
        )
        return False


def look_again(row: WorkTask, at: datetime) -> datetime:
    """写了条件、还没到的一件：`wait_for` 约下次什么时候看。约得不合适的抛 `Invalid`。"""
    follow = _follow(row)
    looks = int(follow.get("looks") or 0)
    if looks >= LOOKS:
        raise Invalid(
            f"已经约着看了 {LOOKS} 次，条件一直没到：直接交付，写明现在到哪了；"
            "还值得盯的在 aftercare 写一条，由人选"
        )
    if not now() + LOOK_MIN <= at <= now() + LOOK_MAX:
        hours = int(LOOK_MIN.total_seconds() // 3600)
        raise Invalid(f"wake_at 要在 {hours} 小时以后、{LOOK_MAX.days} 天以内")
    row.delivery = {**(row.delivery or {}), FOLLOW: {**follow, "looks": looks + 1}}
    return at


def conditional(row: WorkTask) -> bool:
    """写了条件、到点先看到没到的（见 `look_again`）。"""
    return bool(_follow(row).get("when"))


async def _made_from(session: AsyncSession, row: WorkTask) -> dict[str, Any]:
    created = await session.scalar(
        select(WorkTaskEvent.agent_detail)
        .where(WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == "created")
        .order_by(WorkTaskEvent.id)
        .limit(1)
    )
    return created or {}


async def due_from_start(session: AsyncSession, row: WorkTask) -> None:
    """第一次开工：安排时没写截止的，从现在起算。"""
    if row.due_at is None and (days := (await _made_from(session, row)).get(DUE_DAYS)):
        row.due_at = now() + timedelta(days=days)


async def not_yet(session: AsyncSession, row: WorkTask) -> str:
    """安排给 AI、还没开工的这件要不要催他：约了时间自动开始、原来那件还在等验收（点「通过」才一起
    开工）是 wait，他选了「后续先不做」是 declined，其余是空串。"""
    if scheduled_at(row) is not None:
        return "wait"
    code = str((await _made_from(session, row)).get("from") or "")
    source = await session.scalar(select(WorkTask).where(WorkTask.code == code)) if code else None
    if source is None or row.code not in {
        x["code"] for x in await routed(session, source) if x["kind"] == "ai"
    }:
        return ""
    if source.status == "review":
        return "wait"
    return "declined" if source.status == "done" and await _declined(session, source) else ""


async def _decide(
    session: AsyncSession, row: WorkTask, items: list[dict[str, Any]], bot: Bot, result: str
) -> WorkTask:
    """交回交付的员工另起一件事：它问这个人、按答复办。同一个人的几条一起问；群里发起的照样回到
    那个群。"""
    first = items[0]
    several = len(items) > 1
    what = "\n" + "\n".join(f"{n}. {x['text']}" for n, x in enumerate(items, 1)) if several else ""
    once = "，几条放进 items 一张卡问完" if several else ""
    brief = (
        f"[拍板] 请{first['to_name']}定：{what or first['text']}\n"
        f"先用 ask_human 问他（to_user_id={first['to_id']}{once}），选项写清各自的后果；"
        "按他的答复办：要做就照常推进（自己做或拆给合适的员工），不用做就用 submit_result "
        "交付并写明他的决定。\n\n"
        f"{_background(row, result)}"
    )
    task = _new(row, first, brief=brief)
    if several:
        task.due_at = min(_due(x) for x in items)
        task.summary = clip("；".join(x["text"] for x in items), SUMMARY_MAX)
    more = f" 等 {len(items)} 件" if several else ""
    task.title = clip(f"定：{first['text']}", TITLE_MAX - len(more)) + more
    task.assignee_bot_id, task.start_mode = bot.id, "auto"
    task.platform, task.chat_id = row.platform, row.chat_id
    task.dispatcher_bot_id, task.tracked = row.dispatcher_bot_id, row.tracked
    task.owners, task.principal_pinned = row.owners, row.principal_pinned
    session.add(task)
    await session.flush()
    task.root_id = task.id
    add_event(
        session,
        task,
        kind="created",
        actor_type="bot",
        actor_id=str(bot.id),
        human_text=f"{row.code} 交付时留下：请{first['to_name']}定",
        detail={"brief": brief, "from": row.code},
    )
    await execute.start(
        session,
        task,
        bot=bot,
        trigger=EVENT_KIND,
        triggered_by={"bot": bot.name, "from": row.code},
    )
    return task


async def _notice(session: AsyncSession, row: WorkTask, item: dict[str, Any], bot: Bot) -> None:
    """群里发起的事：在完成卡下面 @ 他说一声。别的事只记在任务上（完成通知会发给代表人）。"""
    if not progress.group_root(row):
        return
    pid = await feishu_user_id(session, uuid.UUID(item["to_id"]))
    if not pid:
        return
    digest = hashlib.sha1(item["text"].encode()).hexdigest()[:12]
    await session.flush()
    card = await progress.current_card(session, row)
    message_id = (card.payload or {}).get("_feishu_message_id") if card is not None else None
    await outbox.add(
        session,
        bot_id=progress.sender_id(row) or bot.id,
        platform="feishu",
        kind="send",
        dedupe_key=f"work-task:{row.id}:aftercare:{item['to_id']}:{digest}",
        target={"chat_id": row.chat_id, **({"message_id": message_id} if message_id else {})},
        payload={"markdown": f"知会：{item['text']}", "_mention_user_id": pid},
    )


async def view(session: AsyncSession, row: WorkTask) -> list[dict[str, Any]]:
    """任务页和群卡片上列的「交付后的安排」：每条带上建成的任务现在怎样了。"""
    items = await routed(session, row)
    codes = [x["code"] for x in items if x.get("code")]
    states = (
        {
            t.code: t.status
            for t in await session.scalars(select(WorkTask).where(WorkTask.code.in_(codes)))
        }
        if codes
        else {}
    )
    return [
        {
            "kind": x.get("kind") or "",
            "to_name": x.get("to_name") or "",
            "text": x.get("text") or "",
            "code": x.get("code") or "",
            # 验收就是这件事本身：跟着它走；其余看建成的那件事。
            "status": row.status
            if x.get("kind") == "check"
            else states.get(x.get("code") or "", ""),
            "choice": "" if x.get("code") else _choice(x),
        }
        for x in items
    ]


def _choice(item: dict[str, Any]) -> str:
    """清单上还没建成任务的一条选了什么：open 是还没选；不是清单上的是空串。"""
    return str(item.get("choice") or "open") if item.get("follow") else ""


CHOICE_TEXT = {"open": "还没选", SKIP: "不做", LATER: "以后再说", ARCHIVED: "没人选，已归档"}
STATUS_TEXT = {
    "todo": "待开始",
    "in_progress": "在办",
    "waiting": "等人",
    "review": "待验收",
    "done": "已办完",
    "cancelled": "已取消",
}


def lines(items: list[dict[str, Any]], base_url: str) -> list[str]:
    """群卡片上「交付后的安排」：一条一行，建成任务的带链接和现在的状态。"""
    out = []
    for x in items:
        text = f"{LABELS.get(x['kind'], '')}：{x['to_name']} {clip(x['text'], 50)}"
        if x["code"]:
            url = f"{base_url.rstrip('/')}/work-tasks/{x['code']}"
            state = STATUS_TEXT.get(x["status"], "")
            text += f"（[{x['code']}]({url})" + (f" {state}）" if state else "）")
        elif x["choice"]:
            text += f"（{CHOICE_TEXT[x['choice']]}）"
        out.append(f"- {text}")
    return out


# ---- 到点开工、归档 --------------------------------------------------------------------------


async def tick(session: AsyncSession, at: datetime, base_url: str) -> int:
    """约好的时间到了的开工，条件没到、约了再看的再看一次，清单上太久没选的归档。返回处理了几件。"""
    wake = WorkTask.waiting_on["wake_at"].astext
    follow = WorkTask.delivery[FOLLOW]
    todo = (WorkTask.status == "todo", WorkTask.claimed_at.is_(None), follow["at"].is_not(None))
    looking = (WorkTask.status == "waiting", follow["when"].is_not(None), wake.is_not(None))
    first = list(await session.scalars(select(WorkTask.id).where(*todo).order_by(WorkTask.id)))
    again = list(await session.scalars(select(WorkTask.id).where(*looking).order_by(WorkTask.id)))
    plan = WorkTaskEvent.agent_detail
    stale = list(
        await session.scalars(
            select(WorkTask.id)
            .join(WorkTaskEvent, WorkTaskEvent.work_task_id == WorkTask.id)
            .where(
                WorkTask.status == "done",
                WorkTask.closed_at <= at - ARCHIVE_AFTER,
                WorkTask.closed_at >= at - ARCHIVE_LOOKBACK,
                WorkTaskEvent.kind == EVENT_KIND,
                plan["key"].astext.is_not(None),
                func.coalesce(plan["code"].astext, "") == "",
                plan["choice"].astext.is_(None),
            )
            .distinct()
        )
    )
    await session.commit()

    async def start(row_id: int) -> int:
        row = await one_by_one.lock(session, row_id, *todo)
        due = scheduled_at(row) if row is not None else None
        if row is None or due is None or due > at or progress.is_paused(row):
            return 0
        return int(await _start(session, row, {"scheduled": True}))

    async def look(row_id: int) -> int:
        row = await one_by_one.lock(session, row_id, *looking)
        raw = (row.waiting_on or {}).get("wake_at") if row is not None else None
        if row is None or not raw or datetime.fromisoformat(raw) > at:
            return 0
        bot = await session.get(Bot, row.assignee_bot_id) if row.assignee_bot_id else None
        if bot is None:
            return 0
        waits.drop(row, wake_at=True)
        await execute.start(
            session,
            row,
            bot=bot,
            trigger="watch",
            triggered_by={"scheduled": True},
            note=f"约好再看的时间到了，条件是「{_follow(row)['when']}」："
            "到了就做，没到就用 wait_for 写 wake_at 约下次。",
            silent=True,
        )
        return 1

    async def archive(row_id: int) -> int:
        row = await one_by_one.lock(session, row_id, WorkTask.status == "done")
        if row is None:
            return 0
        left = [one for one in await unstarted(session, row) if not one.choice and not one.task]
        for one in left:
            _mark(one, choice=ARCHIVED)
        if left:
            said = f"后续清单 {ARCHIVE_AFTER.days} 天没人选，{len(left)} 条归档（任务页上看得到）"
            add_event(
                session, row, kind="comment", actor_type="system", actor_id=None, human_text=said
            )
            await session.flush()
            await progress.refresh(session, row, base_url=base_url)
        return len(left)

    return (
        await one_by_one.each(session, first, "follow_start", start)
        + await one_by_one.each(session, again, "follow_look", look)
        + await one_by_one.each(session, stale, "follow_archive", archive)
    )
