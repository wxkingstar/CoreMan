"""任务回合里的业务系统写操作：谁能确认、确认卡发到哪、发不到时怎么办。

确认卡先走老路：回复在群里的那一轮发到那个群，其余发到他和执行员工的私聊。没和执行员工私聊过、
或私聊发不出去时换个地方（`elsewhere`）：

- 这件事有任务群、他也在群里：由群里的调度员发一张 @ 他的卡，只写摘要（哪个系统、几项、为什么），
  具体内容不在群里说，他在任务页上看全文（`full_text`，只给本人）。
- 否则由发得到他的调度员私聊发完整的卡。

都不行就作废这一批，在经过里写明没送到的真实原因，并原样告诉暂存它的 AI 员工（`undelivered`）。

换地方之后，暂存批次上记着 `card_bot_id`（谁发的这张卡：更新卡片、通知都用它）、`via`（group 或
dm）、`brief`（只写摘要）。权限和执行照旧用执行员工（`InteractionState.bot_id`）的授权。没有这些
键的旧批次按原来的走。

测试环境的系统另有两条：

- 任务里写它直接执行、不发卡（`direct`、`proxy.test_direct`），做了什么记进任务经过（`noted`）。
- 仍要确认的（涉及资金的、系统登记要求确认的），需求负责人、技术负责人也能点（`stands_in`），卡
  优先发到任务群里让他们看得到；执行身份不变，还是这一轮以其身份做事的人。这样的批次上记着
  `test_systems`。
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Any

import httpx
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks.service import feishu_user_id
from coreman.core.config import get_settings
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    WORK_TASK_OPEN,
    Bot,
    BusinessSystem,
    InboundEvent,
    InteractionState,
    Task,
    User,
    UserIdentity,
    UserReached,
    WorkTask,
    WorkTaskEvent,
)

GROUP, DM = "group", "dm"
# 经过里记着谁是靠一句补充成为代表人的、他原本没有权限推进这件事。
BORROWED = "borrowed_by"
# 派活时用的是谁的身份：他只在这件事里答过问题，没说过可以拿他的身份写数据。
LENT = "lent"
NOT_HIS = (
    "没有加入确认列表，也没有执行：这一轮以{name}的身份做，但他不是这件事的发起人、代表人、验收人"
    "或负责人，只是在这件事上补了话，不能借这件事改业务系统。告诉他这一步要由有权限推进这件事的人"
    "来说；这些人在群里或任务页说一句，平台就以那个人的身份接着做，再提交这个写操作。"
)
NOWHERE = (
    "没有加入确认列表，也没有执行：确认卡没有地方可以发给{name}（没和你私聊过，不在任务群里，"
    "也没有调度员能私聊到他）。如实说明这个原因，请他先私聊你一句话，再重新提交。"
)
ONLY_HIM = "具体内容不在群里显示，只有本人能在任务页看全文。只有本人能确认，60 分钟内有效。"
WITH_DECIDERS = "{name}和这件事的需求负责人、技术负责人都能确认，确认后以{name}的身份执行"
# 任务经过里的一条：这一轮在测试系统里直接做了哪些写操作。
TEST_WRITE = "test_write"
# 一条经过里最多逐项列多少项，多的只算数。
NOTED_MAX = 50


async def _root(session: AsyncSession, row: WorkTask) -> WorkTask:
    root = await session.get(WorkTask, row.root_id) if row.root_id else None
    return root or row


async def refused(
    session: AsyncSession, row: WorkTask, user_id: uuid.UUID, payload: dict[str, Any]
) -> bool:
    """他是靠一句补充成为代表人的、原本没有权限推进这件事：不能借它写业务系统。

    查整件事（连同子任务）的经过：他成了代表人之后派出去的子任务、自动接着做的轮次也算。"""
    return not _asked_himself(payload, user_id) and await outsider(session, row, user_id)


async def outsider(session: AsyncSession, row: WorkTask, user_id: uuid.UUID) -> bool:
    """他原本没有权限推进这件事，只是补了话、叫它接着做过（经过里记着 `BORROWED`）。"""
    from coreman.core.work_tasks import delivery
    from coreman.core.work_tasks.service import MANAGER_ROLES

    root = await _root(session, row)
    # 前面各批也算：接着开下一批，他还是靠那句补充当上的代表人。
    ids = delivery.batches(root)
    detail = WorkTaskEvent.agent_detail
    found = await session.scalar(
        select(WorkTaskEvent.id)
        .where(
            WorkTaskEvent.work_task_id.in_(
                select(WorkTask.id).where(or_(WorkTask.id.in_(ids), WorkTask.root_id.in_(ids)))
            ),
            or_(
                detail[BORROWED].astext == str(user_id),
                detail["triggered_by"][BORROWED].astext == str(user_id),
            ),
        )
        .limit(1)
    )
    if found is None:
        return False
    user = await session.get(User, user_id)
    if user is not None and user.role in MANAGER_ROLES:
        return False
    return not _pushes(root, user_id)


def _asked_himself(payload: dict[str, Any], user_id: uuid.UUID) -> bool:
    """平台问了他、他答了、点了同意或「交给 AI 试试」，这一轮才以他的身份做：答的时候已经核对过。"""
    by = payload.get("work_triggered_by") or {}
    if by.get(BORROWED):
        return False  # 没人问他，是他自己补的话
    asked = payload.get("work_trigger") in ("approved", "try_ai")
    return str(user_id) in (by.get("act_as"), by.get("user_id") if asked else None)


def _pushes(root: WorkTask, user_id: uuid.UUID) -> bool:
    """他本来就能推进这件事。不看代表人：那可能是靠补充当上的。"""
    from coreman.core.work_tasks import gate

    own = {root.requester_user_id, root.assignee_user_id, root.reviewer_user_id}
    return user_id in own or str(user_id) in gate.deciders(root)


async def _lent(
    session: AsyncSession, row: WorkTask, user_id: uuid.UUID, payload: dict[str, Any]
) -> bool:
    """他只答过一个问题，调度员就拿他的身份派了这件事（或上级那件）：写测试系统也要他确认，
    不然他不知道有人在以他的身份写数据。"""
    if _asked_himself(payload, user_id):
        return False
    chain = [row.id]
    up = row
    while up.parent_id is not None and up.parent_id not in chain:
        above = await session.get(WorkTask, up.parent_id)
        if above is None:
            break
        chain.append(above.id)
        up = above
    found = await session.scalar(
        select(WorkTaskEvent.id)
        .where(
            WorkTaskEvent.work_task_id.in_(chain),
            WorkTaskEvent.kind == "created",
            WorkTaskEvent.agent_detail[LENT].astext == str(user_id),
        )
        .limit(1)
    )
    return found is not None and not _pushes(await _root(session, row), user_id)


READ_ONLY = (
    "没有加入确认列表，也没有执行：这件事是只读核对，只查不改。把要改什么、为什么写进交付结果，"
    "并在 aftercare 写一条 ai，由人选做不做。"
)


async def _checks_only(session: AsyncSession, payload: dict[str, Any]) -> bool:
    """这件事（或它所属的整件事）是交付后安排的只读核对（见 work_tasks.aftercare）。"""
    from coreman.core.work_tasks import aftercare

    row = await session.get(WorkTask, int(payload["work_task_id"]))
    return row is not None and aftercare.readonly(await _root(session, row))


async def _acting(
    session: AsyncSession, task: Task, user_id: uuid.UUID
) -> tuple[Bot, InboundEvent, WorkTask | None] | None:
    """这一轮真的以他的身份做事：不是讨论汇总，不是只读排查，也没有换成别人。"""
    payload = task.payload or {}
    if (
        payload.get("work_mode") == "discussion"
        or payload.get("work_readonly")
        or str(task.user_id) != str(user_id)
        or (payload.get("work_task_id") and await _checks_only(session, payload))
    ):
        return None
    bot = await session.get(Bot, task.bot_id)
    event = await session.get(InboundEvent, task.inbound_event_id)
    if bot is None or bot.platform != "feishu" or event is None or event.platform != "feishu":
        return None
    return bot, event, await session.get(WorkTask, int(payload["work_task_id"]))


async def may_confirm(
    session: AsyncSession, task: Task, user_id: uuid.UUID, staged: dict[str, Any]
) -> bool:
    """点确认卡的人算不算数：暂存之后这一轮的身份、他的权限没有变；点的是他本人，或测试系统上
    能替他点的人（`stands_in`）。`staged` 是暂存的那一批。"""
    if task.user_id is None:
        return False
    acting = await _acting(session, task, task.user_id)
    if acting is None:
        return False
    row = acting[2]
    if row is not None and await refused(session, row, task.user_id, task.payload or {}):
        return False
    return user_id == task.user_id or await stands_in(session, row, user_id, staged)


async def stands_in(
    session: AsyncSession, row: WorkTask | None, user_id: uuid.UUID, staged: dict[str, Any]
) -> bool:
    """整批都写测试系统时，需求负责人、技术负责人也能点：合并之前的事他们本来就能拍板。
    暂存之后有系统改成了别的环境的，只认本人。"""
    from coreman.core.work_tasks import gate

    keys = staged.get("test_systems")
    if not keys or row is None or str(user_id) not in gate.deciders(await _root(session, row)):
        return False
    environments = await session.scalars(
        select(BusinessSystem.environment).where(BusinessSystem.key.in_(keys))
    )
    found = list(environments)
    return len(found) == len(set(keys)) and set(found) == {"test"}


async def clicker_counts(
    session: AsyncSession, state: InteractionState, platform_user_id: str | None
) -> bool:
    """点卡的人不是本人时，是不是能替他点的人（见 `stands_in`）：只给点击后的提示用。"""
    if not state.state.get("test_systems") or not platform_user_id:
        return False
    origin = await session.get(Task, int(state.state.get("origin_task_id") or 0))
    code = (origin.payload or {}).get("work_task_id") if origin is not None else None
    user_id = await session.scalar(
        select(UserIdentity.user_id).where(
            UserIdentity.platform == "feishu", UserIdentity.platform_user_id == platform_user_id
        )
    )
    if code is None or user_id is None:
        return False
    return await stands_in(session, await session.get(WorkTask, int(code)), user_id, state.state)


async def confirmed_for(
    session: AsyncSession, task: Task, staged: dict[str, Any], clicker: uuid.UUID, said: str
) -> str:
    """不是本人点的：记进经过，返回告诉 AI 员工的那半句；本人点的是空串。`said` 是确认或取消。"""
    from coreman.core.work_tasks.service import add_event, name_of

    if str(clicker) == str(staged.get("user_id")):
        return ""
    row = await session.get(WorkTask, int((task.payload or {})["work_task_id"]))
    name = name_of(await session.get(User, clicker))
    owner = name_of(await session.get(User, uuid.UUID(str(staged["user_id"]))))
    if row is not None:
        add_event(
            session,
            row,
            kind="write_card",
            actor_type="human",
            actor_id=str(clicker),
            human_text=f"{name}替{owner}{said}了测试系统的 {staged.get('count')} 项写操作",
        )
    return f"（{name}替{owner}{said}的，执行身份仍是{owner}）"


async def direct(session: AsyncSession, task: Task | None, user_id: uuid.UUID) -> bool:
    """这一轮在做一件有编号的任务，真的以他的身份做事：写测试系统不用发确认卡。

    讨论汇总、只读排查、靠一句补充当上代表人的、只答过问题就被拿来派活的、任务已经结束、换人负责
    或被人暂停的都不算；群里顺口一问的小事没有编号、没有经过可记，照旧发卡。"""
    from coreman.core.work_tasks.progress import is_paused

    payload = (task.payload or {}) if task is not None else {}
    if task is None or task.kind != "chat" or not payload.get("work_task_id"):
        return False
    acting = await _acting(session, task, user_id)
    if acting is None or acting[2] is None:
        return False
    row = acting[2]
    return (
        row.tracked
        and row.status in WORK_TASK_OPEN
        and row.assignee_bot_id == task.bot_id
        and not is_paused(row)
        and not await refused(session, row, user_id, payload)
        and not await _lent(session, row, user_id, payload)
    )


async def stopped(session: AsyncSession, row: WorkTask) -> bool:
    """这件事或整件事已经结束、或被人暂停了：批准过的写操作也不再直接发出去。"""
    from coreman.core.work_tasks.progress import is_paused

    root = await _root(session, row)
    return any(one.status not in WORK_TASK_OPEN or is_paused(one) for one in (row, root))


async def moved_on(session: AsyncSession, task_id: int) -> str:
    """直接执行的一批不该再写下去的原因：任务结束、暂停（整件事暂停也算）、换人负责了；没有的返回
    空串。没有人点过卡，每写一项之前都重新看一眼。"""
    from coreman.core.work_tasks.progress import is_paused

    origin = await session.get(Task, task_id)
    code = (origin.payload or {}).get("work_task_id") if origin is not None else None
    row = await session.get(WorkTask, int(code), populate_existing=True) if code else None
    if origin is None or row is None:
        return "这件事已经不在了"
    root = row
    if row.root_id and row.root_id != row.id:
        root = await session.get(WorkTask, row.root_id, populate_existing=True) or row
    if row.status not in WORK_TASK_OPEN or root.status not in WORK_TASK_OPEN:
        return "这件事已经结束"
    if row.assignee_bot_id != origin.bot_id:
        return "这件事已经换人负责"
    return "这件事已经暂停" if is_paused(row) or is_paused(root) else ""


async def writing(session: AsyncSession, row: WorkTask) -> bool:
    """这件事还有一批直接写测试系统的没做完。"""
    batches = await session.scalars(
        select(InteractionState).where(
            InteractionState.kind == "systems_batch",
            InteractionState.status.in_(("open", "submitted")),
            InteractionState.state["direct"].astext == "true",
            ~InteractionState.state.has_key("finished_at"),
        )
    )
    turns = [int(state.state["origin_task_id"]) for state in batches]
    if not turns:
        return False
    found = await session.scalar(
        select(Task.id)
        .where(Task.id.in_(turns), Task.payload["work_task_id"].astext == str(row.id))
        .limit(1)
    )
    return found is not None


async def never_started(session: AsyncSession, row: WorkTask, turn: Task, now: datetime) -> None:
    """这一轮没收尾就断了：它提交的一批要到收尾才开跑，不会再跑了。当场作废，写进经过，重来的那
    一轮看得到，不用等它过期。"""
    from coreman.core.systems_catalog import confirm
    from coreman.core.work_tasks.service import add_event

    state = await confirm._batch(session, turn.bot_id, turn.id, kind="systems_batch")
    if state is None or state.status != "open" or not state.state.get("direct"):
        return
    state.status = "cancelled"
    state.expires_at = confirm.keep_until(state) or now
    add_event(
        session,
        row,
        kind="comment",
        actor_type="system",
        actor_id=None,
        human_text=f"平台中途出错，刚提交的一批测试系统写操作（{state.state.get('count')} 项）"
        "没有执行，以后也不会执行；仍要做就重新提交",
        chat_task_id=turn.id,
    )


async def left_off(
    session: AsyncSession, state: InteractionState, title: str, *, done: int, rest: int
) -> bool:
    """直接执行的一批收尾时任务已经不归它了（见 `moved_on`）：不叫原来的员工接着做，把停在哪写进
    经过；现在由人负责的，私聊告诉他。还归它的返回 False。"""
    from coreman.core.work_tasks import handover
    from coreman.core.work_tasks.service import add_event

    origin_id = int(state.state["origin_task_id"])
    why = await moved_on(session, origin_id)
    origin = await session.get(Task, origin_id)
    if not why or origin is None:
        return False
    code = int((origin.payload or {}).get("work_task_id") or 0)
    # `moved_on` 没加锁读过它：锁住重读，人刚点了暂停、取消的以他为准。重读会丢掉没写回的，先写回。
    await session.flush()
    row = await session.get(WorkTask, code, with_for_update=True, populate_existing=True)
    if row is None:
        return True
    said = (
        f"{why}，在测试系统里整批执行的「{title}」停下了：做完 {done} 项，剩下 {rest} 项没有执行"
        if rest
        else f"在测试系统里整批执行的「{title}」做完了（{done} 项）；{why}，没有接着往下做"
    )
    add_event(session, row, kind="write_card", actor_type="system", actor_id=None, human_text=said)
    if (row.waiting_on or {}).get("kind") == "writes":
        # 继续以后，牵头的从这里看到它停在哪。
        row.waiting_on = {**(row.waiting_on or {}), "human_text": said}
    key = f"batch:{state.id}"
    await handover.tell_news(session, row, said, key, get_settings().public_base_url)
    return True


_ID_KEYS = ("id", "code", "no", "key", "number")
# 外层常见的状态码（`code: 0`）不是编号。
_STATUS_CODE = re.compile(r"-?\d{1,6}")


def _made(result: dict[str, Any]) -> dict[str, str]:
    """业务系统返回的编号（`id`、`code` 这类）：以后清理自己建的东西时要对得上。先看最里层。"""
    layers: list[dict[str, Any]] = []
    data = result.get("data")
    while isinstance(data, dict) and len(layers) < 3:
        layers.append(data)
        data = next((data[k] for k in ("data", "result") if isinstance(data.get(k), dict)), None)
    for layer in reversed(layers):
        found = {
            key: str(layer[key])
            for key in _ID_KEYS
            if isinstance(layer.get(key), str | int)
            and not isinstance(layer[key], bool)
            and str(layer[key]).strip()
            and not (key == "code" and _STATUS_CODE.fullmatch(str(layer[key])))
        }
        if found:
            return found
    return {}


def _given(sent: Any, key: str = "") -> set[str]:
    """请求里带去的编号：返回的是这些，就是动了已有的东西，不是新建。

    纯数字的只认名字像编号的参数：数量、价格碰巧一样的不算。"""
    if isinstance(sent, dict):
        return {one for k, v in sent.items() for one in _given(v, str(k))}
    if isinstance(sent, list):
        return {one for v in sent for one in _given(v, key)}
    if sent is None or isinstance(sent, bool):
        return set()
    text = str(sent)
    return set() if text.isdigit() and not key.lower().endswith(_ID_KEYS) else {text}


def entry(
    *,
    title: str,
    target: str,
    method: str,
    url: httpx.URL | None,
    result: dict[str, Any],
    sent: Any = None,
) -> dict[str, Any]:
    """经过里的一项：做了什么、对象、发到哪、返回的编号、结果（见 `line_of`）。

    `ids`：这一项新建出来的东西的编号，以后凭它清理（见 trial_env）。只有 POST 成功、返回了请求里
    没有的编号才算；`sent` 是请求的参数和正文。改的、作废的、没成功的都没有。"""
    from coreman.core.systems_catalog.confirm import _plain

    outcome = "ok" if result.get("ok") else "unknown" if result.get("maybe_sent") else "failed"
    made = _made(result) if outcome == "ok" else {}
    new = method.upper() == "POST" and not (set(made.values()) & _given(sent))
    return {
        "title": _plain(title, 60),
        "target": _plain(target, 80) if target else "",
        # 只记路径：查询参数里可能有很长的条件。
        "url": f"{method} {url.path}" if url is not None else "",
        "made": "，".join(f"{key}={value}" for key, value in made.items())[:120],
        "ids": list(made.values()) if new else [],
        "outcome": outcome,
    }


def line_of(item: dict[str, Any]) -> str:
    text = f"{item['title']}" + (f"（{item['target']}）" if item.get("target") else "")
    if item.get("url"):
        text += f" {item['url']}"
    if item.get("made"):
        text += f"，返回 {item['made']}"
    return text + ("" if item["outcome"] == "ok" else f"：{OUTCOMES[item['outcome']]}")


OUTCOMES = {"failed": "没有成功", "unknown": "结果未知，可能已经生效"}


async def noted(
    session: AsyncSession,
    task_id: int,
    system: BusinessSystem,
    *,
    title: str,
    target: str,
    method: str,
    url: httpx.URL | None,
    result: dict[str, Any],
    sent: Any = None,
    count: int = 1,
    failed: int | None = None,
) -> bool:
    """把直接写了测试系统的事记进任务经过：一轮、一个系统一条，后面的并进同一条。

    `count`、`failed`：整批执行的一次记一条，写明几项、几项没成功。返回这一项算不算新建了东西
    （见 `entry` 的 `ids`）。"""
    from coreman.core.work_tasks.service import add_event, clip

    task = await session.get(Task, task_id)
    code = (task.payload or {}).get("work_task_id") if task is not None else None
    # 锁住任务再读旧的那条：同一轮的几个调用可能同时回来。
    row = await session.get(WorkTask, int(code), with_for_update=True) if code else None
    if task is None or row is None:
        return False
    item = entry(title=title, target=target, method=method, url=url, result=result, sent=sent)
    outcome = item["outcome"]
    event = await session.scalar(
        select(WorkTaskEvent)
        .where(
            WorkTaskEvent.work_task_id == row.id,
            WorkTaskEvent.kind == TEST_WRITE,
            WorkTaskEvent.chat_task_id == task_id,
            WorkTaskEvent.agent_detail["system"].astext == system.key,
        )
        .limit(1)
    )
    if event is None:
        event = add_event(
            session,
            row,
            kind=TEST_WRITE,
            actor_type="bot",
            actor_id=str(task.bot_id),
            detail={"system": system.key, "count": 0, "failed": 0, "items": []},
            chat_task_id=task_id,
        )
    detail = dict(event.agent_detail)
    items = [*detail["items"], item][:NOTED_MAX]
    detail.update(
        count=detail["count"] + count,
        failed=detail["failed"] + (int(outcome != "ok") if failed is None else failed),
        items=items,
        text="\n".join(line_of(one) for one in items),
    )
    event.agent_detail = detail
    wrong = f"，{detail['failed']} 项没有成功" if detail["failed"] else ""
    what = "、".join(dict.fromkeys(one["title"] for one in items))
    event.human_text = clip(
        f"在测试系统「{system.name}」直接做了 {detail['count']} 项写操作{wrong}：{what}"
    )
    return bool(item["ids"]) and item in items


async def where(
    session: AsyncSession, task: Task, user_id: uuid.UUID, *, test: bool = False
) -> dict[str, Any] | None:
    """确认卡发到哪（记在暂存批次上的那几个键）；没有人能确认时返回 None。

    `test`：整批都写测试系统，需求负责人、技术负责人也能点：有任务群就先发群里。"""
    acting = await _acting(session, task, user_id)
    if acting is None:
        return None
    bot, event, row = acting
    if row is not None and await refused(session, row, user_id, task.payload or {}):
        return None
    if event.chat_type == "group" and event.chat_id and not event.chat_id.startswith("work:"):
        return {"chat_id": event.chat_id, "chat_type": "group"}
    if test and row is not None:
        place = await elsewhere(session, row, bot, user_id, test=True)
        if place is not None and place["via"] == GROUP:
            return place
    reached = await session.get(UserReached, (bot.id, user_id), populate_existing=True)
    if reached is not None and reached.platform_chat_id:
        return {"chat_id": reached.platform_chat_id, "chat_type": "single"}
    return await elsewhere(session, row, bot, user_id) if row is not None else None


async def why_not(session: AsyncSession, task: Task, user_id: uuid.UUID) -> str | None:
    """`where` 说不行时给 AI 员工的真实原因；说不出更具体的返回 None。"""
    from coreman.core.work_tasks.service import name_of

    if (task.payload or {}).get("work_task_id") and await _checks_only(session, task.payload):
        return READ_ONLY
    acting = await _acting(session, task, user_id)
    if acting is None or acting[2] is None:
        return None
    name = name_of(await session.get(User, user_id))
    if await refused(session, acting[2], user_id, task.payload or {}):
        return NOT_HIS.format(name=name)
    return NOWHERE.format(name=name)


async def elsewhere(
    session: AsyncSession,
    row: WorkTask,
    bot: Bot,
    user_id: uuid.UUID,
    *,
    after: str = "",
    test: bool = False,
) -> dict[str, Any] | None:
    """老路走不通时换哪里：任务群里 @ 他，再是调度员私聊他。`after`：已经试过哪一步。
    `test`：能替他点的几位（见 `stands_in`）也在群里一起 @，他自己不在群里也发。"""
    from coreman.core.work_tasks import cards, gate, progress, reach

    pid = await feishu_user_id(session, user_id)
    if not pid or after == DM:
        return None
    root = await _root(session, row)
    base = {"platform_user_id": pid, "work_code": row.code}
    sent_by = progress.sender_id(root)
    if after != GROUP and progress.group_root(root) and sent_by is not None:
        speaker = await session.get(Bot, sent_by)
        people = [user_id, *(uuid.UUID(uid) for uid in gate.deciders(root))] if test else [user_id]
        found = (
            [
                mention[0]
                for one in dict.fromkeys(people)
                if (mention := await cards.group_mention(session, root, sent_by, one)) is not None
            ]
            if speaker is not None and speaker.enabled
            else []
        )
        if found:
            why = f"做「{row.title}」（{row.code}）时需要"
            if root.id != row.id:
                why += f"，属于「{root.title}」"
            return {
                **base,
                "chat_id": root.chat_id,
                "chat_type": "group",
                "via": GROUP,
                "brief": True,
                "card_bot_id": str(sent_by),
                "mention": " ".join(found),
                "why": why,
                "by": bot.name,
            }
    async for one in reach.dispatchers(session, row):
        # 执行员工自己的私聊已经试过、发不出去；还没试过的，它就是调度员时也能直接发。
        if (after and one.id == bot.id) or await reach.unreached(session, one.id, pid):
            continue
        return {
            **base,
            "chat_type": "single",
            "via": DM,
            "card_bot_id": str(one.id),
            "by": bot.name,
            "preface": f"{bot.name}在做「{row.title}」（{row.code}），下面的操作等你确认。",
        }
    return None


def who_confirms(meta: dict[str, Any]) -> str:
    """卡上写谁能点；只有本人能点的返回空串，用原来那句。"""
    if not meta.get("test_systems") or meta.get("chat_type") != "group":
        return ""
    return WITH_DECIDERS.format(name=meta.get("runs_as") or "发起人")


def page_url(meta: dict[str, Any]) -> str:
    from coreman.core.work_tasks.cards import task_url

    return task_url(get_settings().public_base_url, str(meta["work_code"]))


def brief_card(
    state: InteractionState, systems: str, *, warn: bool, trial: bool = False
) -> dict[str, Any]:
    """发在任务群里的确认卡：哪个系统、几项、为什么；不写具体改什么。"""
    from coreman.core.systems_catalog import batch, confirm

    meta = state.state
    count, ref = int(meta["count"]), confirm.card_ref(state)

    def button(label: str, verb: str, kind: str) -> dict[str, Any]:
        value = {"task_id": ref, "event_key": state.kind, "level": f"{verb}:{state.id}"}
        return {
            "tag": "column",
            "width": "auto",
            "elements": [
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": label},
                    "type": kind,
                    "behaviors": [{"type": "callback", "value": value}],
                }
            ],
        }

    shared = who_confirms(meta)
    scope = (
        f"具体内容不在群里显示，在任务页看全文。{confirm._plain(shared, 200)}，60 分钟内有效。"
        if shared
        else ONLY_HIM
    )
    lines = [
        f"系统：{confirm._plain(systems)}",
        f"数量：{count} 项写操作",
        f"为什么：{confirm._plain(meta.get('why'), 200)}",
    ]
    if warn:
        lines.append("⚠️ 其中有删除后无法恢复或涉及资金的操作，请先看全文再确认。")
    if trial:
        lines.append(batch.trial_line(warn))
    return {
        "schema": "2.0",
        "task_id": ref,
        "header": {
            "template": "red" if warn else "orange",
            "title": {"tag": "plain_text", "content": f"有 {count} 项写操作等你确认"},
            "subtitle": {
                "tag": "plain_text",
                "content": confirm._plain(f"{meta.get('by')}提交 · {systems}"),
            },
        },
        "body": {
            "elements": [
                {"tag": "markdown", "content": str(meta.get("mention") or "")},
                {"tag": "div", "text": {"tag": "plain_text", "content": "\n".join(lines)}},
                {"tag": "markdown", "content": f"[在任务页看全文]({page_url(meta)})"},
                {
                    "tag": "column_set",
                    "columns": [
                        button("确认", "confirm", "danger" if warn else "primary"),
                        button("取消", "cancel", "default"),
                    ],
                },
                {
                    "tag": "markdown",
                    "content": f"<font color='grey'>{scope}</font>",
                    "text_size": "notation",
                },
            ]
        },
    }


def brief_outcome(progress: list[str]) -> list[str]:
    """摘要卡点过之后写什么：每种结果几项，不写具体是哪些操作。"""
    from coreman.core.systems_catalog.confirm import MARKS, settled

    done = settled(progress)
    return [f"{MARKS[s][0]} {done.count(s)} 项：{MARKS[s][1]}" for s in MARKS if s in done]


async def body(
    session: AsyncSession, cipher: Cipher, state: InteractionState
) -> dict[str, Any] | None:
    """这一批的确认卡：群里的只写摘要，私聊的写全。批量的明细文件没生成时返回 None。"""
    from coreman.core.systems_catalog import batch, confirm

    if state.kind == batch.KIND:
        return await batch.card(session, cipher, state)
    origin = int(state.state["origin_task_id"])
    items = confirm.unseal(cipher, origin, state.state)
    if state.state.get("brief"):
        names = "、".join(dict.fromkeys(str(item["system_name"]) for item in items))
        warn = any(item["risk"] in confirm.WARNINGS for item in items)
        return brief_card(state, names, warn=warn)
    footer = confirm.FOOTER
    if shared := who_confirms(state.state):
        footer = footer.replace(confirm.ONLY_ASKER, confirm._plain(shared, 200))
    return confirm.card(origin, state.id, items, preface=state.state.get("preface"), footer=footer)


async def _origin(
    session: AsyncSession, state: InteractionState
) -> tuple[Task, WorkTask, Bot, User] | None:
    """暂存这一批的任务回合；不是任务回合返回 None。"""
    origin = await session.get(Task, int(state.state.get("origin_task_id") or 0))
    code = (origin.payload or {}).get("work_task_id") if origin is not None else None
    if origin is None or not code:
        return None
    row = await session.get(WorkTask, int(code), with_for_update=True)
    bot = await session.get(Bot, state.bot_id)
    user = await session.get(User, uuid.UUID(str(state.state["user_id"])))
    if row is None or bot is None or user is None:
        return None
    return origin, row, bot, user


async def undelivered(
    session: AsyncSession, state: InteractionState, reason: str, now: datetime
) -> bool:
    """任务回合的确认卡没送到：换个地方再发；换不了就作废，把真实原因写进经过、告诉 AI 员工。
    不是任务回合的返回 False，按原来的办法处理。`state` 已由调用方锁住。"""
    from coreman.core.systems_catalog import confirm
    from coreman.core.work_tasks.service import add_event, clip, name_of

    found = await _origin(session, state)
    if found is None:
        return False
    origin, row, bot, user = found
    if await stopped(session, row):
        # 事情已经停了：再发一张，点了就会照着写。作废，不换地方再发。
        return await give_up(session, state, reason, now, found=found)
    staged = dict(state.state)
    # 老路没送到的，任务群和调度员私聊都还没试过。
    tried = str(staged.get("via") or "worker")
    place = await elsewhere(
        session, row, bot, user.id, after=tried, test=bool(staged.get("test_systems"))
    )
    if place is not None:
        kept = {
            k: v
            for k, v in staged.items()
            if k not in ("chat_id", "brief", "mention", "why", "preface")
        }
        state.state = {**kept, **place}
        card = await body(session, get_settings().build_cipher(), state)
        if card is not None:
            await confirm.send_card(session, state, card, now=now)
            spot = "改到任务群里 @ 他" if place["via"] == GROUP else "改由调度员私聊他"
            line = clip(f"写操作的确认卡没送到{name_of(user)}（{reason}），{spot}")
            add_event(
                session, row, kind="write_card", actor_type="system", actor_id=None, human_text=line
            )
            if (row.waiting_on or {}).get("write_card"):
                row.waiting_on = {
                    **(row.waiting_on or {}),
                    "human_text": f"等{name_of(user)}在确认卡上确认写操作（{spot}），点了才执行",
                }
            return True
    await give_up(session, state, reason, now, found=found)
    return True


async def give_up(
    session: AsyncSession,
    state: InteractionState,
    reason: str,
    now: datetime,
    *,
    found: tuple[Task, WorkTask, Bot, User] | None = None,
) -> bool:
    """确认卡最终没能送到：作废这一批，告诉派活的人，把真实原因交回 AI 员工。"""
    from coreman.core.systems_catalog import confirm
    from coreman.core.work_tasks import reach
    from coreman.core.work_tasks.service import name_of

    found = found or await _origin(session, state)
    if found is None:
        return False
    origin, row, _, user = found
    state.state = {**state.state, "undelivered": True}
    state.status = "cancelled"
    state.expires_at = confirm.keep_until(state) or now
    count, name = state.state.get("count"), name_of(user)
    halted = await stopped(session, row)
    why = "；这件事已经暂停或结束，没有再发" if halted else ""
    if (row.waiting_on or {}).get("write_card"):
        # 不再等那张卡：暂停着不叫它的，等它接着推时看到的也是真实情况。
        row.waiting_on = {
            **(row.waiting_on or {}),
            "human_text": f"写操作的确认卡没送到{name}，没有执行",
        }
    await reach.record(
        session,
        row,
        user,
        f"{name}没收到写操作的确认卡：{reason}{why}，{count} 项都没有执行",
        get_settings().public_base_url,
        tell=not halted,
        always=True,
    )
    if halted:
        return True
    note = (
        f"写操作的确认卡没有送到{name}：{reason}。这 {count} 个写操作没有执行，以后也不会执行，"
        "不要说已经发给他了，也不要说已经完成。如实说明这个原因；"
    ) + (
        "要接着做，先让他能收到（他私聊你一句话，或请管理员把他加进应用的可用范围），再重新提交。"
        if reason == confirm.OUT_OF_SCOPE
        else "要接着做就重新提交，内容太多的分几次。"
    )
    await confirm.resume(session, origin, state, note)
    return True


async def never_sent(session: AsyncSession, state: InteractionState, now: datetime) -> bool:
    """那一轮收尾时进程没了、或发卡出错：卡一直没发出，任务却停在等这张卡。按没送到处理。"""
    from coreman.core.work_tasks import service

    found = await _origin(session, state)
    if found is None:
        return False
    if state.state.get("direct") and service.holds(found[1]):
        return await _never_ran(session, state, found, now)
    if not (found[1].waiting_on or {}).get("write_card"):
        return False
    if state.state.get("direct"):
        # 任务现在等的是别的（例如另一轮发给人的确认卡）：这一批过期作废就行，不去动它。
        if (found[1].waiting_on or {}).get("kind") != "writes":
            return False
        return await _never_ran(session, state, found, now)
    waiting_since = await session.scalar(
        select(WorkTaskEvent.chat_task_id)
        .where(WorkTaskEvent.work_task_id == found[1].id, WorkTaskEvent.kind == "need_confirm")
        .order_by(WorkTaskEvent.id.desc())
        .limit(1)
    )
    if waiting_since != found[0].id:
        return False
    return await give_up(session, state, "平台中途出错，卡没有发出", now, found=found)


async def _never_ran(
    session: AsyncSession,
    state: InteractionState,
    found: tuple[Task, WorkTask, Bot, User],
    now: datetime,
) -> bool:
    """直接写测试系统的一批没有开跑（那一轮收尾时进程没了）：说清楚没有执行，交回它重新提交。"""
    from coreman.core.systems_catalog import confirm

    origin, row, _, _ = found
    state.status = "cancelled"
    state.expires_at = confirm.keep_until(state) or now
    if (row.waiting_on or {}).get("kind") == "writes":
        said = "平台中途出错，这一批写操作没有执行"
        row.waiting_on = {**(row.waiting_on or {}), "human_text": said}
    note = (
        f"平台中途出错，这一批测试系统写操作（{state.state.get('count')} 项）没有执行，以后也不会"
        "执行。仍要做就重新提交，不用告诉人去确认。"
    )
    await confirm.resume(session, origin, state, note)
    return True


async def full_text(
    session: AsyncSession, cipher: Cipher, row: WorkTask, user: User, now: datetime
) -> list[dict[str, Any]]:
    """任务页上看的写操作全文：群里那张卡只有摘要。只给本人（测试系统的也给能替他点的人），
    别人看不到，过了保留期也不再给。"""
    from coreman.core.systems_catalog import batch, confirm

    states = await session.scalars(
        select(InteractionState)
        .where(
            InteractionState.kind.in_((confirm.KIND, batch.KIND)),
            InteractionState.state["work_code"].astext == row.code,
        )
        .order_by(InteractionState.created_at.desc())
    )
    out: list[dict[str, Any]] = []
    for state in states:
        meta, until = state.state, confirm.keep_until(state)
        if until is None or until <= now:
            continue
        if meta.get("user_id") != str(user.id) and not await stands_in(session, row, user.id, meta):
            continue
        if state.kind == batch.KIND:
            names = str(meta["system_name"])
            text = await batch.full_text(session, cipher, state)
        else:
            items = confirm.unseal(cipher, int(meta["origin_task_id"]), meta)
            names = "、".join(dict.fromkeys(str(item["system_name"]) for item in items))
            text = confirm.full_text(items)
        waiting = state.status == "open" and not confirm.lapsed(state, now)
        out.append(
            {
                "id": str(state.id),
                "systems": names,
                "count": int(meta["count"]),
                # 等确认、已处理（确认或取消）、过期。
                "status": "open"
                if waiting
                else "expired"
                if state.status in ("open", "expired")
                else state.status,
                "text": text,
            }
        )
    return out
