"""群里的进展卡：从群里发起、拆了子任务的事，在群里只用一张卡说清全貌。

子任务不在群里出声（结果由平台交回上级），群里的人只看得到开头那一句，之后很久没有动静，
不知道事情还在不在做、卡在谁那里。这张卡是一张待办清单，按任务此刻的状态画：每件子任务一行，
做完的打勾、写用了多久和一句话结果，在做的写几点开始和最近一次进展，在等人的写等谁、从几点
起；后面还没开始的步骤（牵头的员工用 `update_task` 的 `plan` 写的）列在最后。状态一变就改
这张卡，不另发消息。内容全部取自任务上给人看的那条线，不经过模型；时间用飞书的
`<local_datetime>`，按看的人的时区显示。

一件事一张卡，分几块：目标；现在要人定的事（问题和按钮直接画在卡上，见 `cards`）；正在做的；
接下来的步骤；已完成的；牵头员工最近说的一句。标题下面是状态和进度。

只管调度员交接出来的任务（来源 `dispatch`，有来源群）：根任务第一次有子任务时发卡，回复在
发起人的那条消息下面；之后根任务或它下面任何一件事有变化都重画。平时原地更新；两种情况把卡
挪到群里最新的位置（新发一张，旧的那张缩成一行「已更新，最新的在下面」，按钮随之失效）：
有新的事要人定（更新卡片飞书不提醒人，新发才会 @ 到），或者内容有实质变化而卡片后面已经
隔了 `BURIED_AFTER` 条以上消息。只是「最近说的一句」变了不算实质变化。卡片由这个群的调度员发
（它在群里，收得到所有人的消息，取得到被问的人的 open_id），更新沿用发卡的那位。
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks import SYNTHETIC_PREFIX, WORK_SYNTHETIC_PREFIX, reply_to
from coreman.core.api_tasks.service import feishu_user_id
from coreman.core.bus import outbox, tasks
from coreman.core.chat.liveness import clock, escape_markdown
from coreman.core.db.models import (
    WORK_TASK_OPEN,
    BackgroundRun,
    Bot,
    InboundEvent,
    OutboxItem,
    Task,
    User,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.feishu_cards import style
from coreman.core.feishu_cards.compile import count_elements
from coreman.core.feishu_cards.sanitize import MAX_BYTES, MAX_ELEMENTS
from coreman.core.work_tasks import delivery, local_dev
from coreman.core.work_tasks.service import (
    ask_to,
    awaited,
    click_only,
    clip,
    is_notice,
    name_of,
    question_of,
    rings,
)

ASK_PREFIX = "[问题]"
LINE_MAX = 120
# 做完的事最多列这么多件（最近的）：再早的只说还有几件，细的去任务页看。
MAX_DONE = 8
# 后面还没开始的步骤最多列这么多条。
MAX_PLAN = 8
PLAN_KIND = "plan"
# 卡片后面隔了这么多条消息、内容又有实质变化，就挪到最新的位置。
BURIED_AFTER = 10
# 新的要人定的事接连冒出来（例如一口气问了三个问题）时：卡片发出后这么久之内、上面已经在问人，
# 就原地更新，不再新发一张——刚发的那张就在最下面，被问的人已经被 @ 到了。
REPOST_MIN_GAP = timedelta(minutes=2)
# 在等他点、他在群里说的却是别的（多半来问进度）：卡片发出这么久以后才再挪，不跟着他每句话刷。
SPOKEN_MIN_GAP = timedelta(minutes=10)
# 进度条的格数。
BAR_CELLS = 8


# 进展卡上的「暂停 / 继续推进」。
CONTROL_EVENT = "work_task_control"


def is_paused(row: WorkTask) -> bool:
    return row.status == "waiting" and (row.waiting_on or {}).get("kind") == "paused"


async def pause_note(session: AsyncSession, root: WorkTask) -> str:
    """暂停之后什么停了、什么没停：只停牵头的那一轮，员工手上正在做的那一轮会做完；平台已经触发的
    发布、正在做的那一步也停不下来。"""
    # ship 引用本模块。
    from coreman.core.work_tasks import ship

    keys = list(
        await session.scalars(
            select(func.concat("work:", WorkTask.code)).where(
                WorkTask.root_id == root.id,
                WorkTask.id != root.id,
                WorkTask.assignee_bot_id.is_not(None),
                WorkTask.status.in_(WORK_TASK_OPEN),
            )
        )
    )
    # 排着、在跑的回合，和说完一句、后台命令还没跑完的。
    turns = select(Task.session_key).where(Task.session_key.in_(keys), Task.status.in_(tasks.OPEN))
    behind = select(BackgroundRun.session_key).where(
        BackgroundRun.session_key.in_(keys), BackgroundRun.state == "running"
    )
    doing = len(set(await session.scalars(turns.union(behind)))) if keys else 0
    shipping = await session.scalars(
        select(WorkTask.waiting_on)
        .where(
            WorkTask.root_id == root.id,
            WorkTask.status == "waiting",
            WorkTask.waiting_on["kind"].astext == "ship",
        )
        .order_by(WorkTask.id)
    )
    parts = ["不再派新活、不合并、不发布"]
    if doing:
        parts.append(f"正在做的 {doing} 件会把手上这一轮做完，做完不往下推")
    batches = await session.scalar(
        select(func.count())
        .select_from(WorkTask)
        .where(
            WorkTask.root_id == root.id,
            WorkTask.status == "waiting",
            WorkTask.waiting_on["kind"].astext == "writes",
        )
    )
    if batches:
        parts.append("平台在测试系统里整批执行的写操作做完手上这一项就停")
    parts += [line for raw in shipping if (line := ship.unstoppable(raw, datetime.now(UTC)))]
    return "；".join(parts)


def _key(root: WorkTask) -> str:
    return f"work-task:{root.id}:progress"


async def _posted(session: AsyncSession, root: WorkTask) -> bool:
    """已经发过进展卡：之后一直跟着更新，不停在旧的样子上。"""
    return bool(
        await session.scalar(select(OutboxItem.id).where(OutboxItem.dedupe_key == _key(root)))
    )


def is_question(row: WorkTask) -> bool:
    """AI 员工问人的那一件（`ask_human` 建的）。"""
    return row.assignee_user_id is not None and row.brief.startswith(ASK_PREFIX)


async def _root(session: AsyncSession, row: WorkTask) -> WorkTask | None:
    if row.parent_id is None:
        return row
    return await session.get(WorkTask, row.root_id) if row.root_id else None


def _led(root: WorkTask) -> bool:
    """调度员自己牵头的事（执行人就是调度员）。"""
    return root.dispatcher_bot_id is not None and root.assignee_bot_id == root.dispatcher_bot_id


def group_root(root: WorkTask | None) -> bool:
    """这件事是不是从群里发起、由调度员交接出来的：进展卡和提问卡都发在那个群里。"""
    return (
        root is not None
        and root.dispatcher_bot_id is not None
        and root.platform == "feishu"
        and bool(root.chat_id)
        and root.tracked
        and root.status != "shadow"
    )


async def _who(session: AsyncSession, row: WorkTask) -> str:
    if row.assignee_bot_id:
        bot = await session.get(Bot, row.assignee_bot_id)
        return bot.name if bot else ""
    if row.assignee_user_id:
        return name_of(await session.get(User, row.assignee_user_id))
    return ""


def _took(child: WorkTask) -> str:
    """做完的一件用了多久。"""
    start = child.claimed_at or child.created_at
    if child.closed_at is None or start is None:
        return ""
    minutes = int((child.closed_at - start).total_seconds() // 60)
    if minutes < 1:
        return "不到 1 分钟"
    if minutes < 60:
        return f"{minutes} 分钟"
    return f"{minutes // 60} 小时 {minutes % 60} 分钟" if minutes % 60 else f"{minutes // 60} 小时"


async def _latest(session: AsyncSession, child: WorkTask, now: datetime) -> str:
    """在做的一件最近一次给人看的进展（员工用 `update_task` 写的那一句）和时间。"""
    event = await session.scalar(
        select(WorkTaskEvent)
        .where(
            WorkTaskEvent.work_task_id == child.id,
            WorkTaskEvent.kind == "progress",
            WorkTaskEvent.human_text != "",
        )
        .order_by(WorkTaskEvent.id.desc())
        .limit(1)
    )
    if event is None:
        return ""
    return f"，{clip(event.human_text, 40)}（{clock(event.created_at, now)}）"


def held_by_person(row: WorkTask) -> bool:
    """在成员手里还没交付：等他点头或动手，或他自己正在做。这时没有 AI 员工在跑，算在等人。"""
    return row.assignee_user_id is not None and row.status in ("todo", "in_progress")


def shipping(row: WorkTask) -> bool:
    """合并卡、发布卡点过同意了，平台正在以他的身份合并、发布（见 ship）。"""
    return row.status == "waiting" and (row.waiting_on or {}).get("kind") == "ship"


def _on_him(row: WorkTask) -> bool:
    """平台替他合并、发布时停下来等人：填 GitHub 令牌、到发布服务确认，或发布在等别人确认。"""
    waiting = row.waiting_on or {}
    return (
        waiting.get("state") == "token"
        or "confirm_at" in (waiting.get("memo") or {})
        or _blocked(row) is not None
    )


def _blocked(row: WorkTask) -> dict[str, Any] | None:
    """发布被拦住、在等别人确认（见 `ship_wait`）；正在再发一次的时候不算。"""
    waiting = row.waiting_on or {}
    memo = waiting.get("memo") or {}
    if "paused" in waiting or "run" in memo:
        return None
    return memo.get("blocked")


def step_kind(child: WorkTask, asked: list[str]) -> str:
    """一件子任务此刻算哪一类：done / cancelled / waiting_human（在等人）/ running。

    `asked` 是它自己还在问的人。群里的进展卡和任务页的全貌都按这个分块。
    """
    if child.status in ("done", "cancelled"):
        return child.status
    if shipping(child):
        return "waiting_human" if _on_him(child) else "running"
    if is_question(child) or asked or child.status == "review":
        return "waiting_human"
    if child.status == "waiting" and (child.waiting_on or {}).get("kind") == "human":
        return "waiting_human"
    if held_by_person(child):
        return "waiting_human"
    return "running"


async def _line(
    session: AsyncSession, child: WorkTask, asked: list[str], now: datetime
) -> tuple[str, str]:
    """一件子任务的那一行，以及它算哪一类（见 `step_kind`）。

    标题、结果这些人写的字先按长度截断，时间标签接在后面：标签不能被截断。
    """
    return await _line_text(session, child, asked, now), step_kind(child, asked)


async def _line_text(
    session: AsyncSession, child: WorkTask, asked: list[str], now: datetime
) -> str:
    who = await _who(session, child)
    since = clock(child.claimed_at or child.created_at, now)
    if is_question(child):
        question = child.title.removeprefix("问：")
        if is_notice(child):
            return clip(f"📌 先定了：{question}（{who}可以改）", LINE_MAX)
        if child.status == "done":
            # 回答写在后面：群里的人要知道定了什么，不只是「答过了」。
            answer = f" → {child.summary}" if child.summary else ""
            return clip(f"✅ {who} 定了：{question}{answer}", LINE_MAX)
        if child.status == "cancelled":
            return clip(f"⏹ 不用{who}回答了：{question}", LINE_MAX)
        if shipping(child):
            waiting = child.waiting_on or {}
            if blocked := _blocked(child):
                # 在等什么、等谁是运行里的原文：链接接在后面，不能被截断。
                line = clip(f"🟡 {who} 同意了：{question}", 60) + " → 发布在等："
                line += escape_markdown(clip(str(blocked["text"]), LINE_MAX))
                return line + (f" · [运行记录]({blocked['url']})" if blocked.get("url") else "")
            mark = "🟡" if _on_him(child) else "⏳"
            doing = str(waiting.get("human_text") or "平台正在处理")
            return clip(f"{mark} {who} 同意了：{question} → {doing}", LINE_MAX)
        text = clip(f"🟡 等 **{who}** 回答：{question}", LINE_MAX)
        return f"{text} · {clock(child.created_at, now)} 问的"
    head = f"{child.title} — {who}" if who else child.title
    if child.status == "done":
        # 做完的一步只写是哪一步、谁做的、用了多久：每条后面再跟一句结果，一张卡就挤满了字，
        # 结果在任务页上看。
        took = _took(child)
        return clip(f"✅ {head}", LINE_MAX) + (f"（用时 {took}）" if took else "")
    if child.status == "cancelled":
        return clip(f"⏹ {head}（已取消）", LINE_MAX)
    waiting = child.waiting_on or {}
    if asked:
        text = clip(f"🟡 {head}，在等 **{'、'.join(asked)}** 回答", LINE_MAX)
        return f"{text} · {since} 开始"
    if child.status == "waiting" and waiting.get("kind") == "human":
        text = clip(f"🟡 {head}：{waiting.get('human_text') or '等人处理'}", LINE_MAX)
        return f"{text} · {since} 开始"
    if child.status == "review":
        return clip(f"🟡 {head}，等验收", LINE_MAX)
    if child.status == "todo" and child.assignee_user_id:
        what = "批准" if (child.ask or {}).get("proposal") else "做"
        return clip(f"🟡 等 **{who}** {what}：{child.title}", LINE_MAX)
    if held_by_person(child):
        text = clip(f"🟡 **{who}** 处理中：{child.title}", LINE_MAX)
        return f"{text} · {since} 开始"
    return f"{clip(f'⏳ {head}', LINE_MAX)} · {since} 开始{await _latest(session, child, now)}"


async def plan_steps(session: AsyncSession, root: WorkTask, taken: set[str]) -> list[str]:
    """牵头的员工写下的、后面还没开始的步骤；已经拆成子任务的（标题相同）不再列。"""
    event = await session.scalar(
        select(WorkTaskEvent)
        .where(WorkTaskEvent.work_task_id == root.id, WorkTaskEvent.kind == PLAN_KIND)
        .order_by(WorkTaskEvent.id.desc())
        .limit(1)
    )
    steps = (event.agent_detail or {}).get("steps") if event is not None else None
    if not isinstance(steps, list):
        return []
    return [str(step) for step in steps if isinstance(step, str) and step not in taken][:MAX_PLAN]


async def asked_names(session: AsyncSession, children: list[WorkTask]) -> dict[int, list[str]]:
    """每件子任务自己还在问的人：它问了人、在等回答时，卡上要写出在等谁。"""
    ids = [c.id for c in children if not is_question(c)]
    if not ids:
        return {}
    pending = await session.scalars(
        select(WorkTask)
        .where(
            WorkTask.parent_id.in_(ids),
            WorkTask.assignee_user_id.is_not(None),
            WorkTask.ask.is_not(None),
            WorkTask.status.not_in(("done", "cancelled", "shadow")),
        )
        .order_by(WorkTask.id)
    )
    out: dict[int, list[str]] = {}
    for item in pending:
        if not item.ask:
            continue  # JSON 的 null：没有待答的问题
        name = name_of(await session.get(User, item.assignee_user_id))
        names = out.setdefault(int(item.parent_id or 0), [])
        if name not in names:
            names.append(name)
    return out


@dataclass(frozen=True)
class Rendered:
    card: dict[str, Any]
    # 实质内容的指纹：每一步的状态、待定的问题、后面的步骤、整件事的状态。
    sig: dict[str, Any]
    # 需要人出手的事（待答的问题、卡住等人、整件事办完）：出现新的就把卡挪到最新位置并 @ 人。
    attn: list[str]


def sender_id(root: WorkTask) -> uuid.UUID | None:
    """谁发这张卡：这个群的调度员，没有就是根任务的执行员工。"""
    return root.dispatcher_bot_id or root.assignee_bot_id


async def pending_asks(session: AsyncSession, root: WorkTask) -> list[WorkTask]:
    """这件事上上下下还没人答的问题（问人、派给同事要不要接、待验收）。"""
    rows = await session.scalars(
        select(WorkTask)
        .where(
            or_(WorkTask.id == root.id, WorkTask.root_id == root.id),
            WorkTask.status.in_(WORK_TASK_OPEN),
        )
        .order_by(WorkTask.id)
    )
    # `ask` 是 JSON 列：没有问题时存的是 JSON 的 null，SQL 里判不出来，取出来再看。
    return [row for row in rows if row.ask and row.ask.get("to_user_id")]


async def shows_ask(session: AsyncSession, row: WorkTask, to: uuid.UUID) -> bool:
    """这个问题是不是画在群里的进展卡上（而不是私聊发卡）：从群里发起的事，被问的人在那个群里。"""
    from coreman.core.work_tasks import cards

    root = await _root(session, row)
    bot_id = sender_id(root) if root is not None else None
    if root is None or bot_id is None or not group_root(root):
        return False
    return await cards.group_mention(session, root, bot_id, to) is not None


async def awaited_users(session: AsyncSession, root: WorkTask) -> set[uuid.UUID]:
    """这件事现在在等哪些人开口：被问的人、能代答的代表人。

    他们在群里说的话多半是在回答这件事，调度员不该靠判断模型猜要不要理（见旁听的判断任务）。
    """
    if not group_root(root) or root.status in ("done", "cancelled"):
        return set()
    users = {
        uuid.UUID(str((row.ask or {})["to_user_id"])) for row in await pending_asks(session, root)
    }
    waiting = root.waiting_on or {}
    if users or (root.status == "waiting" and waiting.get("kind") == "human"):
        if root.principal_user_id:
            users.add(root.principal_user_id)
        if waiting.get("user_id"):
            # 卡住了交到谁手上，他在群里说的话也是在回这件事。
            users.add(uuid.UUID(str(waiting["user_id"])))
    return users


def _bar(done: int, total: int) -> str:
    filled = round(BAR_CELLS * done / total) if total else 0
    if done < total:
        filled = min(filled, BAR_CELLS - 1)  # 652/660 四舍五入是满的：没做完至少空一格
    # 实心、空心用同一套方块：▓ 和 ░ 在手机上一个是斜纹块、一个是带间隙的方框，看着不是一条。
    return "■" * filled + "□" * (BAR_CELLS - filled)


STAGES_ID = "stages"


def stage_bar(root: WorkTask, ask: dict[str, Any] | None, *, held: bool) -> dict[str, Any] | None:
    """阶段条：走过的绿、现在这段橙（在等人）或蓝、后面的灰。不是开发类的没有。"""
    if root.goal_kind != "development":
        return None
    at = delivery.segment(root, ask)

    def cell(n: int, name: str) -> dict[str, Any]:
        color = "green" if n < at else ("orange" if held else "blue") if n == at else "grey"
        shown = f"**{name}**" if n == at else name
        return {
            "tag": "column",
            "width": "weighted",
            "weight": 1,
            "background_style": style.STAGE_NEXT if color == "grey" else f"{color}-100",
            "padding": "2px 0px 2px 0px",
            "elements": [
                {
                    "tag": "markdown",
                    "content": f"<font color='{color}'>{shown}</font>",
                    "text_align": "center",
                    "text_size": "notation",
                }
            ],
        }

    return {
        "tag": "column_set",
        "element_id": STAGES_ID,
        "flex_mode": "none",
        "horizontal_spacing": "4px",
        "columns": [cell(n, name) for n, name in enumerate(delivery.SEGMENTS)],
    }


def _waiting_tag(people: list[str]) -> dict[str, Any]:
    """标题后面的标签：在等谁；人多的只写第一位和人数。"""
    text = f"等{people[0]}" + (f"等 {len(people)} 人" if len(people) > 1 else "")
    return {
        "tag": "text_tag",
        "text": {"tag": "plain_text", "content": clip(text, 20)},
        "color": "orange",
    }


def _what(ask: dict[str, Any]) -> str:
    """要他做的是哪一种：标题栏、名单和每件事开头写的都是它。"""
    if ask.get("merge"):
        return "批准合并"
    if ask.get("release"):
        return "批准发布"
    return "验收" if ask.get("acceptance") is not None else "处理"


def _waits_for(asks: list[dict[str, Any]]) -> str:
    """标题栏上写在等什么：都是同一种才写明，混着几种的只说在等人。"""
    kinds = {_what(ask) for ask in asks} - {"处理"} if asks else set()
    same = len(kinds) == 1 and all(_what(ask) in kinds for ask in asks)
    return f"等{kinds.pop()}" if same else "等人处理"


def _roster(asks: list[tuple[str, dict[str, Any]]]) -> str:
    """一张卡上问几个人：先列谁要做哪几件，后面的人不用往下翻着找。"""
    mine: dict[str, list[str]] = {}
    for n, (person, ask) in enumerate(asks, start=1):
        mine.setdefault(person, []).append(f"第 {n} 件{_what(ask)}")
    return "\n".join(f"- {escape_markdown(who)}：{'、'.join(does)}" for who, does in mine.items())


async def render(session: AsyncSession, root: WorkTask, base_url: str) -> Rendered | None:
    """按此刻的状态画卡；根任务下面什么都没有、也没在问人时返回 None（没有可列的，不发卡）。"""
    from coreman.core.work_tasks import aftercare, cards

    children = list(
        await session.scalars(
            select(WorkTask)
            .where(WorkTask.parent_id == root.id, WorkTask.status != "shadow")
            .order_by(WorkTask.id)
        )
    )
    if (
        not children
        and (root.assignee_bot_id is None or _led(root))
        and not root.ask  # 问的人在群里时不另发私聊卡，不画在这里他就看不到
        and not await _posted(session, root)
        and not await aftercare.offered(session, root)  # 后续清单要有地方选
    ):
        return None
    bot_id = sender_id(root)
    now = datetime.now(UTC)
    asked = await asked_names(session, children)
    doing: list[str] = []
    private: list[str] = []
    finished: list[str] = []
    step_states: list[list[Any]] = []
    steps_done = steps_total = 0
    for child in children:
        text, kind = await _line(session, child, asked.get(child.id, []), now)
        if is_question(child):
            # 待答的问题画在「现在要你定」里；点过同意、平台正在做的进「正在做」，
            # 答过的进「已完成」。
            if kind in ("done", "cancelled"):
                finished.append(text)
            elif shipping(child):
                (private if kind == "waiting_human" else doing).append(text)
            continue
        step_states.append([child.id, kind])
        if kind == "cancelled":
            finished.append(text)
            continue
        steps_total += 1
        if kind == "done":
            steps_done += 1
            finished.append(text)
        else:
            if child.status == "in_progress" and child.assignee_user_id and not child.ask:
                # 早先接下的事没有卡：「要你做的」不在这张卡上，留一个打开它的链接。
                text += f" · [要做什么]({cards.task_url(base_url, child.code)})"
            doing.append(text)
    closed = root.status in ("done", "cancelled")
    if not children and root.status in ("todo", "in_progress"):
        # 一位员工直接办的事（没有拆步骤）：一行写谁在办。
        doing.append(f"⏳ {await _who(session, root)} 在处理")
    plan = [] if closed else await plan_steps(session, root, {c.title for c in children})
    steps_total += len(plan)

    # ---- 现在要人定的 ----
    attn: list[str] = []
    need: list[dict[str, Any]] = []
    principal = (
        await feishu_user_id(session, root.principal_user_id) if root.principal_user_id else None
    )
    questions: list[tuple[WorkTask, dict[str, Any], str, list[str]]] = []
    asked_of: list[tuple[str, dict[str, Any]]] = []  # 和 questions 一一对应：问的是谁
    pending: list[dict[str, Any]] = []
    people: list[str] = []  # 标题栏上写在等谁
    for item in [] if closed else await pending_asks(session, root):
        ask = item.ask or {}
        to = ask.get("to_user_id")
        found = (
            await cards.group_mention(session, root, bot_id, uuid.UUID(to))
            if to and bot_id is not None
            else None
        )
        person = name_of(await session.get(User, uuid.UUID(to))) if to else ""
        pending.append(ask)
        if person and person not in people:
            people.append(person)
        if found is None:
            # 被问的人不在这个群：问题私聊发给他了，这里只写在等谁。
            text = item.title if ask.get("own") else question_of(ask)
            line = f"🟡 等 **{person}** {awaited(ask)}（已私信）：{text}"
            private.append(clip(line, LINE_MAX))
            continue
        mention, open_ids = found
        allowed = await cards.answerers(session, ask, open_ids, principal)
        if rings(ask):
            # 他说了自己做的：卡上留着「已完成」，不为它把卡挪到最新、再 @ 他一次。
            attn.append(f"ask:{ask.get('id')}")
        questions.append((item, ask, mention, allowed))
        asked_of.append((person, ask))
    # 都是问同一个人：在「现在要你定」那一行点一次名，不在每个问题前面重复。
    one = questions[0][2] if len({q[2] for q in questions}) == 1 else ""
    # 阶段条说的是一件事走到哪：同时问着几件的，各自走到哪不一样，写在每件事开头。
    bar = (
        stage_bar(root, pending[0] if pending else None, held=bool(pending))
        if len(pending) <= 1
        else None
    )
    several = len(questions) > 1
    for number, (item, ask, mention, allowed) in enumerate(questions, start=1):
        if several:
            need.append({"tag": "hr"})
        need += cards.ask_elements(
            item,
            ask,
            mention=f"**{_what(ask)}** {'' if one else mention}".rstrip() if several else "",
            number=number if several else 0,
            allowed=allowed,
            on=root,
            base_url=base_url,
            stages=[bar] if bar and number == 1 else None,
            titled=len(pending) == 1,
        )
    waiting = root.waiting_on or {}
    # 在等谁：卡住了交到谁手上就点谁，没写时点代表人。卡住要人处理或指定处理人时，上面已经
    # 作为一个问题画出来了，这里不再重复。
    owner = uuid.UUID(str(waiting["user_id"])) if waiting.get("user_id") else root.principal_user_id
    if root.status == "waiting" and waiting.get("kind") == "human" and owner and not root.ask:
        found = (
            await cards.group_mention(session, root, bot_id, owner) if bot_id is not None else None
        )
        name = name_of(await session.get(User, owner))
        who = found[0] if found else f"**{name}**"
        if name and name not in people:
            people.append(name)
        text = clip(str(waiting.get("human_text") or "等你处理"), LINE_MAX)
        attn.append(f"wait:{text}")
        # 写操作的确认卡只认点击，在群里回复不算。
        how = "请在确认卡上点" if waiting.get("write_card") else "在群里回复就行"
        need.append({"tag": "markdown", "content": f"{who} {text}（{how}）"})
    if root.status == "done":
        attn.append("done")

    # ---- 状态与进度 ----
    if root.status == "done":
        state, template = "已完成", "green"
    elif root.status == "cancelled":
        state, template = "已取消", "grey"
    elif (
        need
        or private
        or held_by_person(root)
        or any(kind == "waiting_human" for _, kind in step_states)
    ):
        # 除了问人的，还有别的停在人手上：不只写那一种。
        other = bool(waiting.get("kind") == "human" and need and not questions)
        state, template = "等人处理" if other else _waits_for(pending), "orange"
    else:
        state, template = "进行中", "blue"
    unfinished = steps_total - steps_done
    counted = (
        f"还剩 {unfinished} 步" if unfinished and not closed else f"{steps_done}/{steps_total}"
    )
    progress = f" {_bar(steps_done, steps_total)} {counted}" if steps_total else ""

    elements: list[dict[str, Any]] = []
    if root.status == "done":
        requester = (
            await cards.group_mention(session, root, bot_id, root.principal_user_id)
            if bot_id is not None and root.principal_user_id
            else None
        )
        lead = f"{requester[0]} 这件事办完了。" if requester else ""
        elements.append(
            {"tag": "markdown", "content": f"{lead}**结果**：{root.summary or '已完成'}"}
        )
        if following := (root.delivery or {}).get("next"):
            link = f"[{following}]({cards.task_url(base_url, following)})"
            elements.append(
                {"tag": "markdown", "content": f"没做完的和后来报的，接着在 {link} 里做。"}
            )
        # 交付后的安排：都已分流成任务、验收或知会，这里列出去向。完整汇报留在任务页。
        left = await aftercare.offered(session, root)
        plans = [
            x for x in await aftercare.view(session, root) if not left or x["choice"] != "open"
        ]
        if lines := aftercare.lines(plans, base_url):
            elements.append({"tag": "markdown", "content": "\n".join(["**交付后的安排**", *lines])})
        if left:
            elements.append(aftercare.choose_form(root, left))
            attn.append("follow")
    goal = f"**目标**：{root.summary}" if root.summary and root.status != "done" else ""
    # 有要人定的事：先画它，目标和其他进展收在下面；没有的照原来的顺序全部展开。
    rest = elements
    if need:
        elements.append({"tag": "markdown", "content": f"**现在要你定** {one}".rstrip()})
        if questions and not one:
            elements.append({"tag": "markdown", "content": _roster(asked_of)})
        elements += need
        if bar and not questions:
            elements.append(bar)
        if private:
            elements.append({"tag": "markdown", "content": "\n".join(["**也在等人**", *private])})
            private = []
        rest = []
    if goal:
        rest.append({"tag": "markdown", "content": goal})
    if bar and not need:
        elements.append(bar)
    if not closed and (locally := local_dev.line(root)):
        doing.insert(0, f"🔵 {locally}")
    if doing or private:
        rest.append({"tag": "markdown", "content": "\n".join(["**正在做**", *private, *doing])})
    if plan:
        rest.append(
            {
                "tag": "markdown",
                "content": "\n".join(["**接下来**", *(f"☐ {clip(x, LINE_MAX)}" for x in plan)]),
            }
        )
    if finished and root.status == "done":
        # 办完了：结果在上面，明细不再逐条列。
        rest.append({"tag": "markdown", "content": f"共 {steps_done} 步，都做完了，明细见任务页"})
    elif finished:
        shown = finished[-MAX_DONE:]
        # 件数和标题栏的进度一个算法：问过人的、取消的不算。
        title = f"**已完成（{steps_done}）**" if steps_done else "**已结束**"
        title += "，更早的见任务页" if len(finished) > len(shown) else ""
        rest.append({"tag": "markdown", "content": "\n".join([title, *shown])})
    if not closed:
        latest = await session.scalar(
            select(WorkTaskEvent)
            .where(
                WorkTaskEvent.work_task_id == root.id,
                WorkTaskEvent.kind == "progress",
                WorkTaskEvent.human_text != "",
            )
            .order_by(WorkTaskEvent.id.desc())
            .limit(1)
        )
        if latest is not None:
            line = f"最新：{clip(latest.human_text, LINE_MAX)}（{clock(latest.created_at, now)}）"
            rest.append({"tag": "markdown", "content": f"<font color='grey'>{line}</font>"})
    if need and rest:
        counts = [f"正在做 {len(doing)} 件"] if doing else []
        counts += [f"已完成 {steps_done} 件"] if steps_done else []
        hint = f"（{'，'.join(counts)}）" if counts else ""
        title = f"**{'目标和其他进展' if goal else '其他进展'}**{hint}"
        elements.append(cards._panel(title, rest, expanded=False))
    url = f"{base_url.rstrip('/')}/work-tasks/{root.code}"
    elements.append({"tag": "markdown", "content": f"[在任务页查看 {root.code}]({url})"})
    paused = is_paused(root)
    if paused:
        note = await pause_note(session, root)
        elements.append({"tag": "markdown", "content": f"**已暂停**：{note}"})
    # 由人负责的那件没有「暂停」（他自己在做），叫调度员暂停过的要能在这里继续。
    if root.status in ("todo", "in_progress", "waiting") and (root.assignee_bot_id or paused):
        verb, label = ("resume", "继续推进") if paused else ("pause", "暂停")
        # 停的是整件事：有要人定的事时收在下面，不和答复的按钮挨着。暂停了的留在外面，好继续。
        (rest if need and rest and not paused else elements).append(
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": label},
                "type": "primary" if paused else "default",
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
        )
    title_text, subtitle = f"{root.code} {root.title}", f"{state}{progress}"
    if len(questions) == len(pending) == 1:
        # 只有一件要定的：标题就写要定什么，是哪件任务写在下面。
        title_text = question_of(questions[0][1])
        subtitle = f"{state}{progress} · {root.code} {clip(root.title, 30)}"
    content: dict[str, Any] = {
        "schema": "2.0",
        # 卡上的按钮按这个任务 id 核对「这张卡是我们发的」，见 worker 的 card_actions。
        "task_id": f"personal:{root.id}",
        # 阶段条用了自定义底色，要在卡上声明。
        **({"config": {"update_multi": True, "style": style.card_style()}} if bar else {}),
        "header": {
            "template": template,
            "title": {"tag": "plain_text", "content": clip(title_text, 60)},
            "subtitle": {"tag": "plain_text", "content": subtitle},
            **({"text_tag_list": [_waiting_tag(people)]} if people and not closed else {}),
        },
        "body": {"elements": elements},
    }
    content = fit_card(
        content, root, base_url, [(mention, item, ask) for item, ask, mention, _ in questions]
    )
    sig = {
        "steps": step_states,
        "asks": sorted(attn),
        "plan": plan,
        "status": root.status,
        "paused": paused,
    }
    return Rendered(content, sig, attn)


def fit_card(
    card: dict[str, Any],
    row: WorkTask,
    base_url: str,
    asks: list[tuple[str, WorkTask, dict[str, Any]]],
) -> dict[str, Any]:
    """按整卡预算精简排版；仍放不下就换成去任务页操作的提醒，不能只展示一部分题就允许提交。

    `asks` 是卡上的问题：（点名的那一段，问题在哪件事上，问题），私聊的卡不用点名。
    """
    from coreman.core.work_tasks import cards

    elements = card["body"]["elements"]

    def fits() -> bool:
        # task_id 是内部字段。按原地更新的 JSON 大小核算，新发卡片的紧凑编码只会更小。
        wire = {k: v for k, v in card.items() if k != "task_id"}
        return (
            count_elements(wire) <= MAX_ELEMENTS
            and len(json.dumps(wire, ensure_ascii=False).encode()) <= MAX_BYTES
        )

    if fits():
        return card

    # 阶段条换回一行字，元素少十几个。
    for i, element in enumerate(elements):
        if element.get("element_id") == STAGES_ID:
            names = [column["elements"][0]["content"] for column in element["columns"]]
            elements[i] = {"tag": "markdown", "content": "**阶段**：" + " → ".join(names)}
            if fits():
                return card

    # 「等谁」正文里也写着。
    if card["header"].pop("text_tag_list", None) and fits():
        return card

    # 每题省掉一个 column_set 和两个 column，控件本身、顺序及提交按钮保持不变。
    for form in elements:
        if form["tag"] != "form":
            continue
        fields = []
        for line in form["elements"]:
            columns = line.get("columns", [])
            if columns and columns[0]["elements"][0]["tag"] == "select_static":
                for column in columns:
                    fields.extend(column["elements"])
            else:
                fields.append(line)
        form["elements"] = fields
    if fits():
        return card

    # 员工写的背景、要看的、要做的：一段一段换成直达那一题的链接，放得下就停，其余的还看得到。
    # 先换合并卡、发布卡上的（那里还有 PR 和报告可看），再从最长的开始。
    # 仍超限时保留任务页入口，不截断问题或选项。
    asked = {cards.words_id(item): (item, ask) for _, item, ask in asks}

    def order(i: int) -> tuple[bool, int]:
        ask = asked[elements[i]["element_id"]][1]
        return bool(ask.get("merge") or ask.get("release")), len(str(elements[i]))

    words = [i for i, element in enumerate(elements) if element.get("element_id") in asked]
    for i in sorted(words, key=order, reverse=True):
        header = elements[i].get("header")
        label = header["title"]["content"].split("**")[1] if header else "背景"
        url = cards.task_url(base_url, asked[elements[i]["element_id"]][0].code)
        elements[i] = {"tag": "markdown", "content": f"[{label}全文见任务页]({url})"}
        if fits():
            return card
    return _overflow_card(card, row, base_url, asks)


def _overflow_card(
    card: dict[str, Any],
    row: WorkTask,
    base_url: str,
    asks: list[tuple[str, WorkTask, dict[str, Any]]],
) -> dict[str, Any]:
    """飞书放不下整张卡时的提醒：点名、有哪些事要定，以及去任务页操作的按钮。"""
    from coreman.core.work_tasks import cards

    elements: list[dict[str, Any]] = []
    named = ""
    for mention, _, ask in asks:
        if mention and mention != named:
            named = mention
            said = "先按推荐定了，不用回复" if ask.get("notice") else "请你来定"
            elements.append({"tag": "markdown", "content": f"{mention} {said}"})
        count = f"（共 {len(ask['items'])} 项）" if ask.get("items") else ""
        elements.append(
            {
                "tag": "div",
                "text": {"tag": "plain_text", "content": clip(question_of(ask), 60) + count},
            }
        )
    action = "作答" if any(not ask.get("notice") for _, _, ask in asks) else "查看"
    elements += [
        {"tag": "markdown", "content": f"内容较多，飞书卡片放不下，请打开任务页{action}。"},
        cards._open_button(f"去任务页{action}", cards.task_url(base_url, row.code), True),
    ]
    return {**card, "body": {"elements": elements}}


def link_card(root: WorkTask, base_url: str, *, replaced: bool = False) -> dict[str, Any]:
    """旧卡指向新卡。新卡被拒收时只留任务页入口，不带表单或业务文案。"""
    url = f"{base_url.rstrip('/')}/work-tasks/{root.code}"
    link = f"[在任务页查看 {root.code}]({url})"
    card: dict[str, Any] = {
        "schema": "2.0",
        "header": {
            "template": "grey",
            "title": {
                "tag": "plain_text",
                "content": clip(f"{root.code} {root.title}", 60) if replaced else root.code,
            },
            "subtitle": {
                "tag": "plain_text",
                "content": "这张清单已更新，最新的在下面" if replaced else "请到任务页操作",
            },
        },
        "body": {
            "elements": [
                {
                    "tag": "markdown",
                    "content": link
                    if replaced
                    else f"内容在飞书卡片里显示不了，请打开任务页查看和作答：{link}",
                }
            ]
        },
    }
    if not replaced:
        # 后续原地更新成完整表单后，网关仍能按原消息号核对按钮。
        card["task_id"] = f"personal:{root.id}"
    return card


async def retire_previous(session: AsyncSession, item: OutboxItem) -> None:
    """与新卡回执同一事务入队，发送失败不能让旧卡先失效。"""
    previous = item.payload["_progress_previous"]
    await outbox.add(
        session,
        bot_id=item.bot_id,
        platform="feishu",
        kind="card_update",
        dedupe_key=previous["key"],
        target={"chat_id": "", "message_id": previous["message_id"]},
        payload={"card": previous["card"], "_progress_stub": True},
    )


async def _buried(session: AsyncSession, root: WorkTask, current: OutboxItem) -> bool:
    """卡片后面是不是已经隔了很多消息（按调度员收到的群消息数，平台自己写的合成事件不算）。"""
    since = current.sent_at or current.created_at
    count = await session.scalar(
        select(func.count())
        .select_from(InboundEvent)
        .where(
            InboundEvent.bot_id == (root.dispatcher_bot_id or current.bot_id),
            InboundEvent.chat_id == root.chat_id,
            InboundEvent.kind == "message",
            InboundEvent.received_at > since,
            InboundEvent.platform_msg_id.not_like(f"{WORK_SYNTHETIC_PREFIX}%"),
            InboundEvent.platform_msg_id.not_like(f"{SYNTHETIC_PREFIX}%"),
        )
    )
    return int(count or 0) >= BURIED_AFTER


async def _own_group(session: AsyncSession, root: WorkTask) -> bool:
    """这件事的群是不是调度员自己建的任务群（别人的群不替人置顶）。"""
    from coreman.core.work_tasks import group_manage

    bot = await session.get(Bot, root.dispatcher_bot_id) if root.dispatcher_bot_id else None
    return bot is not None and await group_manage.own_group(session, root, bot)


async def current_card(session: AsyncSession, root: WorkTask) -> OutboxItem | None:
    """这件事在群里最新的那张卡（已经发出去的）。"""
    items = await session.scalars(
        select(OutboxItem)
        .where(
            _of_card(root),
            OutboxItem.kind == "send",
            OutboxItem.status == "sent",
        )
        .order_by(OutboxItem.id.desc())
        .limit(1)
    )
    return items.first()


async def bring_forward(
    session: AsyncSession, root: WorkTask, user_ids: list[str], *, agreed: bool, base_url: str
) -> bool:
    """在等这些人定，他们在群里说了话：卡片多半已经被消息刷上去了，把进展卡挪到群里最新的位置，
    按钮就在他刚说的话下面。返回挪了没有。

    `agreed`：说的话像是同意。只认点击的卡（批准、合并、发布，见 service.click_only）打字不算，
    马上挪；其余的隔久一点才挪一次。"""
    asks = [row for row in await pending_asks(session, root) if str(ask_to(row)) in user_ids]
    if not asks:
        return False
    typed_yes = agreed and any(click_only(row) for row in asks)
    card = await current_card(session, root)
    if card is None or _just_sent(card, REPOST_MIN_GAP if typed_yes else SPOKEN_MIN_GAP):
        return False
    await refresh(session, root, base_url=base_url, forward=True)
    return True


def _just_sent(card: OutboxItem, gap: timedelta = REPOST_MIN_GAP) -> bool:
    return (card.sent_at or card.created_at) > datetime.now(UTC) - gap


def _of_card(root: WorkTask) -> ColumnElement[bool]:
    """这件事的进展卡发过、更新过的每一条。"""
    key = _key(root)
    return or_(OutboxItem.dedupe_key == key, OutboxItem.dedupe_key.like(f"{key}:%"))


async def _newest(
    session: AsyncSession, root: WorkTask, *where: ColumnElement[bool]
) -> OutboxItem | None:
    """其中符合条件的最新一条；会话里有的也重读。

    只读这一条：每条都带着整张卡片，大的事更新过几千次，全读出来要几百 MB 内存。
    """
    found: OutboxItem | None = await session.scalar(
        select(OutboxItem)
        .where(_of_card(root), *where)
        .order_by(OutboxItem.id.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )
    return found


async def _last_id(session: AsyncSession, root: WorkTask) -> int:
    """最新一条的编号，接在下一条的去重键里。"""
    return int(await session.scalar(select(func.max(OutboxItem.id)).where(_of_card(root))) or 0)


async def refresh(
    session: AsyncSession, row: WorkTask, *, base_url: str, forward: bool = False
) -> None:
    """`row` 所在的那件事有变化：没有进展卡就发一张，有就更新或挪到最新位置。

    `forward`：内容没变也挪到最新位置（见 bring_forward）。
    """
    if not base_url:
        return
    root = await _root(session, row)
    if root is None or not group_root(root):
        return
    await session.flush()
    # 先锁住最新那张卡，再读这件事、画卡：别的子任务同时有进展的，等它写完再画，两件都在卡上。
    # 网关发送时也锁着这一行，发完才写进消息 id、改成已发出：不锁就可能按发送前的旧内容走下面
    # 「还没发出去」那条路，写回时把网关刚记下的消息 id 冲掉，卡片从此再不更新，卡上的按钮也认不
    # 出来。
    locked: int | None = None
    while True:
        current = await _newest(session, root, OutboxItem.kind == "send")
        if current is None or current.id == locked:
            break
        # 等锁时别人可能又发了一张新的：重读，以最新的那张为准。
        await session.refresh(current, with_for_update=True)
        locked = current.id
    # 会话里早先读过的不会自己变新：这件事和下面各件都重读一遍（前面已经写回）。
    below = (
        await session.scalars(
            select(WorkTask)
            .where(or_(WorkTask.id == root.id, WorkTask.root_id == root.id))
            .execution_options(populate_existing=True)
        )
    ).all()
    rendered = await render(session, root, base_url)
    bot_id = sender_id(root)
    if rendered is None or bot_id is None:
        return
    meta = {
        "_progress": {
            "sig": rendered.sig,
            "attn": rendered.attn,
            "fallback": link_card(root, base_url),
        }
    }

    async def post(key: str, previous: OutboxItem | None = None) -> bool:
        origin = (
            await session.get(InboundEvent, root.origin_event_id) if root.origin_event_id else None
        )
        message_id = reply_to(origin.platform_msg_id) if origin is not None else None
        target: dict[str, Any] = {"chat_id": root.chat_id}
        payload: dict[str, Any] = {"card": rendered.card, **meta}
        if previous is not None:
            payload["_progress_previous"] = {
                "key": f"{_key(root)}:stub:{previous.id}",
                "message_id": previous.payload["_feishu_message_id"],
                "card": link_card(root, base_url, replaced=True),
            }
        if await _own_group(session, root):
            # 调度员自己建的任务群：发出后置顶这张卡。卡挪到最新位置时新卡接着置顶，
            # 原地更新不换消息号，置顶一直指着最新的那张。
            payload["_top_notice"] = True
        if message_id and not message_id.startswith("action:"):
            # 回复在发起人的那条消息下面：一眼看出是哪件事的进展。
            target["message_id"] = message_id
            payload["_reply"] = True
        added = await outbox.add(
            session,
            bot_id=current.bot_id if current is not None else bot_id,
            platform="feishu",
            kind="send",
            dedupe_key=key,
            target=target,
            payload=payload,
        )
        return added is not None

    if current is None:
        if not await session.scalar(
            select(WorkTask.id).where(WorkTask.parent_id == root.id).limit(1)
        ):
            # 一位员工直接办的事：顺利办完的不发卡（回复里就有结果），停下来等人、卡上有要人点的
            # 才发，之后原地更新到办完。
            if root.status != "waiting" and not root.ask and "follow" not in rendered.attn:
                return
        if not await post(_key(root)):
            # 别处同时发出了第一张：在它上面更新。
            await refresh(session, root, base_url=base_url, forward=forward)
        return
    if current.status == "pending":
        # 卡片还没发出去：直接换成最新的内容，发出去就是此刻的状态。
        current.payload = {**current.payload, "card": rendered.card, **meta}
        return
    if current.status in ("failed", "skipped"):
        # 出站已耗尽重试。同一状态不再投递，新问题或步骤变化才另发。
        if (current.payload.get("_progress") or {}).get("sig") == rendered.sig:
            return
        previous = await current_card(session, root)
        if previous is not None and not previous.payload.get("_feishu_message_id"):
            previous = None
        await post(f"{_key(root)}:post:{await _last_id(session, root)}", previous)
        return
    message_id = (current.payload or {}).get("_feishu_message_id")
    if current.status != "sent" or not message_id:
        return
    if forward:
        await post(f"{_key(root)}:post:{await _last_id(session, root)}", current)
        return
    shown = await _newest(session, root, ~OutboxItem.payload.has_key("_progress_stub")) or current
    before = (shown.payload or {}).get("_progress") or {}
    if (shown.payload or {}).get("card") == rendered.card:
        return
    if shown.payload.get("card") == before.get("fallback") and rendered.sig == before.get("sig"):
        return
    seen = set(before.get("attn") or [])
    # 换掉的是这张上刚问的（见 replacing）：原地换，不为它再发一张、再 @ 他一次。
    swapped = {
        f"ask:{ask['id']}"
        for ask in (row.ask for row in below if row.ask and row.ask.get("replaces"))
        if any(f"ask:{old}" in seen for _, old in ask["replaces"]["quick"])
    }
    fresh = [key for key in rendered.attn if key not in seen | swapped]
    changed = rendered.sig != before.get("sig")
    # 刚发的那张卡上已经有在问人的事：接着冒出来的问题原地加上，不再一问一张。
    asking = any(key.startswith("ask:") for key in before.get("attn") or [])
    just_asked = _just_sent(current) and asking
    if (fresh and not just_asked) or (changed and await _buried(session, root, current)):
        await post(f"{_key(root)}:post:{await _last_id(session, root)}", current)
        return
    await outbox.add(
        session,
        bot_id=current.bot_id,
        platform="feishu",
        kind="card_update",
        dedupe_key=f"{_key(root)}:u:{await _last_id(session, root)}",
        target={"chat_id": "", "message_id": message_id},
        payload={"card": rendered.card, **meta},
    )
