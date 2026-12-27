"""调度员私聊里一键建任务群：调度员出方案，提需求的人在确认卡上改名单、点确认，平台建任务、
以调度员的应用身份建飞书群，任务归到新群，由调度员牵头开工。

暂存复用私聊建任务的 `work_task_create`（`state.mode = "group"`），点击走同一个处理器。
见 docs/superpowers/specs/2026-12-01-dispatcher-task-group.md。
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Any
from urllib.parse import quote

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks.service import feishu_user_id
from coreman.core.bus import outbox
from coreman.core.chat.collaboration_setup import credentials
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, InboundEvent, InteractionState, Task, User, WorkTask
from coreman.core.errors import ApiError
from coreman.core.feishu_apps import management
from coreman.core.logging import get_logger
from coreman.core.platforms.feishu import FeishuClient, FeishuError
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import chat_create, execute, flow, gate, service
from coreman.core.work_tasks.cards import task_url
from coreman.core.work_tasks.chat_create import PRIORITY_LABELS, Draft, _retry
from coreman.core.work_tasks.service import Assignee, WorkTaskError, clip, name_of

log = get_logger(__name__)

MODE = "group"
MAX_BOTS = 10
MAX_PEOPLE = 30
# 飞书：拉群成员每次最多 5 个机器人、50 个人。
BOT_BATCH = 5
PEOPLE_BATCH = 50
REQUESTER = "requester"
ROLE_LABELS = {"requirement": "需求负责人", "tech": "技术负责人"}
# 以应用身份建群、拉人要的权限：开发者后台里的名字 → 开通其中任一即可。
NEEDED_SCOPES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("创建群", ("im:chat:create", "im:chat")),
    ("添加、移除群成员", ("im:chat.members:write_only", "im:chat")),
)
# 飞书：应用没开通调这个接口要的权限。
NO_SCOPE = 99991672
# 飞书：同一个去重号加同一个群主，10 小时内只会建成一个群。留出余地，过了就不让再点。
RETRY_WITHIN = timedelta(hours=9)
# 飞书：这个群正在创建中。
BEING_CREATED = 232068
# 限流：建群接口自己的、开放平台通用的，和只有状态码的。
RATE_LIMITED = {232019, 99991400, 429}
GROUP_NAME_MAX = 60
GOAL_LABELS = {"operation": "操作类（做完即结束）", "development": "开发类（上线才算结束）"}
PENDING = {
    "status": "pending_confirmation",
    "hint": (
        "建群确认卡会在你这条回复之后单独发到这个私聊（在回复下方），对方核对名单后点「建群并开工」"
        "才会建任务、建群。说一句请他"
        "核对（可以在卡上去掉不要的人，要加人就告诉你，你再出一张卡），然后结束本轮；"
        "不要说群已经建好，也不要给编号。"
    ),
}

POLICY = """
# Starting a task group from this private chat
You coordinate work across AI employees and colleagues. When the person describes a piece of
work that needs several people or AI employees, propose a task group with create_task_group
instead of create_task. When the person asks for a group in their own words (such as 建群 or
拉群), always use create_task_group, even if one AI employee can do all of it: they have already
chosen, so do not offer the choice again. That request stands for the piece of work they are
describing, also when its details only come in a later message.
When one AI employee can do it alone and the person has not said whether they want a group, use
create_task assigned to that employee and also pass tech_owner and goal_kind (decided as below):
the card then lets the person choose between starting it right away without a group and starting
it in a new task group led by you. Do not ask them in chat whether they want a group; the card
asks.
- Call find_assignees to pick the AI employees (by role) and colleagues the work needs. Keep
  the list short: only those who will actually work on it or must decide something. The person
  asking is always in the group; do not list them.
- Every task group needs a requirement owner (decides what to build and accepts the result) and
  a tech owner (decides how it is built and answers technical questions), both colleagues.
  Before proposing, make sure both are clear from the conversation. If the person did not say,
  ask them; if you can tell who fits from the roles, name them explicitly and tell the person
  so they can change it. Pass them as requirement_owner and tech_owner ("requester" means the
  person asking). They are always added to the group. When the person says that several
  colleagues can decide what to build or accept the result, pass the main one as
  requirement_owner and the others in other_requirement_owners: what each of them says in the
  group counts, without asking the main one again. Do not guess the others yourself.
- Decide the goal kind: "operation" when the work is to get something done (look things up,
  change a setting, contact someone); "development" when code must change, which only ends when
  the change is released. Ask if you cannot tell.
- create_task_group only proposes: a confirmation card shows the plan and the member lists, and
  the person can untick members there. If they want someone added, call create_task_group again
  with the new list. Nothing is created until they confirm.
- After they confirm, the platform creates the task and a Feishu group named after it, adds
  everyone, and you lead the task in that group: mention the owners, state who does what, and
  start pushing right away. Do not start the work in this private chat.
"""
DESCRIPTION = (
    "提议为一件事建任务群（要几位 AI 员工或同事协作，或对方说了要建群、拉群时用，后者只需一位"
    "员工也用它；对方没提建群、一位员工能做完的用 create_task）："
    "在这个私聊发确认卡，列出任务和要拉进群的 AI 员工、同事，对方可以在卡上"
    "去掉不要的，点确认后平台建任务、建飞书群（群名是任务标题和编号）、拉人，由你在群里牵头开工。"
    "ai_employees、people 是 find_assignees 返回的 id（提需求的人自己不用列）；requirement_owner"
    "（需求负责人）、tech_owner（技术负责人）必填，是同事的 id，提需求的人自己填 requester。"
    "对方说了还有别人也能定需求、验收的，写进 other_requirement_owners（填法一样）。"
    "goal_kind：operation 是把一件事做完（查数据、改配置、发通知等），development 是要改代码、"
    "以上线为终点。title 最多 30 字、"
    "summary 最多 60 字；brief 写目标、背景、要求、验收标准、截止。"
)
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "maxLength": 30},
        "summary": {"type": "string", "maxLength": 60},
        "brief": {"type": "string"},
        "priority": {"type": "string", "enum": ["normal", "high", "urgent"]},
        "ai_employees": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_BOTS},
        "people": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_PEOPLE},
        "goal_kind": {"type": "string", "enum": ["operation", "development"]},
        "requirement_owner": {"type": "string"},
        "other_requirement_owners": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": gate.OWNERS_MAX - 1,
        },
        "tech_owner": {"type": "string"},
    },
    "required": ["title", "brief", "goal_kind", "requirement_owner", "tech_owner"],
    "additionalProperties": False,
}


def is_dispatcher(bot: Bot) -> bool:
    return bot.group_role == "dispatcher" and bot.platform == "feishu"


def _ids(raw: Any, label: str, limit: int) -> list[uuid.UUID] | str:
    if raw is None:
        return []
    if not isinstance(raw, list):
        return f"{label} 要是 find_assignees 返回的 id 列表"
    out: list[uuid.UUID] = []
    for item in raw:
        try:
            value = uuid.UUID(str(item))
        except ValueError:
            return f"{label} 里要用 find_assignees 返回的 id"
        if value not in out:
            out.append(value)
    if len(out) > limit:
        return f"{label} 最多 {limit} 个"
    return out


async def propose(
    session: AsyncSession,
    *,
    bot: Bot,
    chat_task: Task,
    user: User,
    args: dict[str, Any],
    cipher: Cipher | None = None,
) -> dict[str, Any]:
    """校验、暂存，在这个私聊里发建群确认卡。同一轮同样的参数只出一张卡。"""
    # 牵头的是调度员自己：借私聊建任务的校验，接手人固定为它。
    draft = chat_create.parse({**args, "assignee": {"type": "bot", "id": str(bot.id)}})
    if isinstance(draft, dict):
        return draft
    bot_ids = _ids(args.get("ai_employees"), "ai_employees", MAX_BOTS)
    if isinstance(bot_ids, str):
        return _retry(bot_ids)
    people_ids = _ids(args.get("people"), "people", MAX_PEOPLE)
    if isinstance(people_ids, str):
        return _retry(people_ids)
    bot_ids = [b for b in bot_ids if b != bot.id]
    people_ids = [p for p in people_ids if p != user.id]
    try:
        await service.usable_bot(session, bot.id, user.id)
    except WorkTaskError as exc:
        return {"error": "not_usable", "stop": True, "message": exc.message}
    bots: list[dict[str, str]] = []
    for bot_id in bot_ids:
        try:
            member = await service.usable_bot(session, bot_id, user.id)
        except WorkTaskError as exc:
            return _retry(f"{exc.message}；换一位或去掉")
        bots.append({"id": str(member.id), "name": member.name})
    people: list[dict[str, str]] = []
    for person_id in people_ids:
        try:
            person = await service.active_user(session, person_id)
        except WorkTaskError as exc:
            return _retry(f"{exc.message}；去掉这位或换一位")
        if not await feishu_user_id(session, person.id):
            return _retry(f"{name_of(person)}没有飞书身份，拉不进群；去掉这位")
        people.append({"id": str(person.id), "name": name_of(person)})
    if not await feishu_user_id(session, user.id):
        return {"error": "no_feishu", "stop": True, "message": "认不出你的飞书身份，建不了群"}
    roles: dict[str, Any] = {}
    for key, field in (("requirement", "requirement_owner"), ("tech", "tech_owner")):
        role = await _role(session, user, args.get(field), field, ROLE_LABELS[key])
        if isinstance(role, str):
            return _retry(role)
        roles[key] = role
    others = args.get("other_requirement_owners") or []
    if not isinstance(others, list) or len(others) > gate.OWNERS_MAX - 1:
        return _retry(f"other_requirement_owners 是同事的 id 列表，最多 {gate.OWNERS_MAX - 1} 位")
    more: list[dict[str, str]] = []
    for raw in others:
        role = await _role(
            session, user, raw, "other_requirement_owners", ROLE_LABELS["requirement"]
        )
        if isinstance(role, str):
            return _retry(role)
        if role not in [roles["requirement"], *more]:
            more.append(role)
    if more:
        roles[gate.MORE_OWNERS] = more
    # 负责人一定进群，不放进可去掉的名单里。
    people = [p for p in people if p["id"] not in {r["id"] for r in role_people(roles)}]
    goal = args.get("goal_kind")
    if goal not in GOAL_LABELS:
        return _retry("goal_kind 要是 operation（操作类）或 development（开发类）")
    # 先看应用身份权限够不够，免得群建出来了人却拉不进去。
    gap = await permission_gap(bot, cipher) if cipher is not None else ""
    if gap:
        return {"error": "missing_app_scope", "stop": True, "message": gap}
    event = (
        await session.get(InboundEvent, chat_task.inbound_event_id)
        if chat_task.inbound_event_id
        else None
    )
    if event is None or not event.chat_id:
        return {"error": "no_chat", "stop": True, "message": "找不到这段私聊，发不了确认卡"}
    await session.scalar(select(Task.id).where(Task.id == chat_task.id).with_for_update())
    now = utcnow()
    live = (
        InteractionState.kind == chat_create.KIND,
        InteractionState.status == "open",
        InteractionState.expires_at > now,
    )
    digest = chat_create._digest(draft) + ":" + ",".join(b["id"] for b in bots)
    digest += ":" + ",".join(p["id"] for p in people)
    digest += ":" + ",".join(r["id"] for r in role_people(roles)) + f":{goal}"
    prefix = f"{chat_task.id}:{MODE}:{uuid.uuid5(uuid.NAMESPACE_URL, digest).hex[:16]}:"
    if await session.scalar(
        select(InteractionState.id)
        .where(*live, InteractionState.scope_key.startswith(prefix, autoescape=True))
        .limit(1)
    ):
        return dict(PENDING)
    pending = await session.scalar(
        select(func.count())
        .select_from(InteractionState)
        .where(*live, InteractionState.state["user_id"].astext == str(user.id))
    )
    if (pending or 0) >= chat_create.MAX_OPEN_PER_USER:
        return {
            "error": "too_many_pending",
            "stop": True,
            "message": f"已有 {chat_create.MAX_OPEN_PER_USER} 张确认卡没处理，请他先确认或取消那些",
        }
    state = InteractionState(
        bot_id=bot.id,
        kind=chat_create.KIND,
        scope_key=f"{prefix}{uuid.uuid4()}",
        state={
            "mode": MODE,
            "draft": draft.as_state(),
            "bots": bots,
            "people": people,
            "roles": roles,
            "goal_kind": goal,
            "user_id": str(user.id),
            "chat_id": event.chat_id,
            "origin_task_id": chat_task.id,
        },
        status="open",
        expires_at=now + chat_create.TTL,
    )
    session.add(state)
    await session.flush()
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key=f"work-task-group:{state.id}",
        target={"chat_id": event.chat_id},
        payload={"card": card(chat_task.id, state.id, draft, bots, people, roles, goal)},
    )
    return dict(PENDING)


async def _role(
    session: AsyncSession, user: User, raw: Any, field: str, label: str
) -> dict[str, str] | str:
    """负责人：提需求的人自己（requester）或一位有飞书身份的在职同事。"""
    if not isinstance(raw, str) or not raw.strip():
        return f"缺 {field}（{label}）：问清楚是谁，或按分工明确指定一位并告诉对方"
    if raw.strip() == REQUESTER:
        return {"id": str(user.id), "name": name_of(user)}
    try:
        person = await service.active_user(session, uuid.UUID(raw.strip()))
    except ValueError:
        return f"{field} 要用 find_assignees 返回的同事 id，提需求的人自己填 {REQUESTER}"
    except WorkTaskError as exc:
        return f"{label}：{exc.message}；换一位"
    if not await feishu_user_id(session, person.id):
        return f"{label}{name_of(person)}没有飞书身份，拉不进群；换一位"
    return {"id": str(person.id), "name": name_of(person)}


async def single_option(
    session: AsyncSession, *, dispatcher: Bot, user: User, draft: Draft, args: dict[str, Any]
) -> dict[str, Any] | str:
    """调度员私聊里派给一位 AI 员工的 create_task：备好「建群开工」要的名单，卡上让人选。

    需求负责人是提需求的人，技术负责人和类型由调度员给出；接手的员工进群（调度员自己不重复列）。
    返回暂存进确认卡的 `group`，或让调度员改了再交的说明。
    """
    if draft.assignee.kind != "bot":
        return {}
    tech = await _role(session, user, args.get("tech_owner"), "tech_owner", ROLE_LABELS["tech"])
    if isinstance(tech, str):
        return tech + "（卡上要能选「建群开工」）"
    goal = args.get("goal_kind")
    if goal not in GOAL_LABELS:
        return "goal_kind 要是 operation（操作类）或 development（开发类）"
    if not await feishu_user_id(session, user.id):
        return "认不出提需求的人的飞书身份，建不了群；改用 create_task_group 前先问清楚"
    bots: list[dict[str, str]] = []
    if draft.assignee.id != dispatcher.id:
        member = await service.usable_bot(session, draft.assignee.id, user.id)
        bots.append({"id": str(member.id), "name": member.name})
    return {
        "roles": {"requirement": {"id": str(user.id), "name": name_of(user)}, "tech": tech},
        "goal_kind": goal,
        "bots": bots,
    }


def as_group_state(state: dict[str, Any]) -> dict[str, Any]:
    """私聊建任务的卡上点了「建群开工」：换成建群流程认的暂存内容（接手的员工进群，同事只有负责人）。"""
    option = state["group"]
    return {
        **state,
        "mode": MODE,
        "bots": option["bots"],
        "people": [],
        "roles": option["roles"],
        "goal_kind": option["goal_kind"],
    }


def role_people(roles: dict[str, Any]) -> list[dict[str, str]]:
    """负责人都有谁，按 `role_lines` 的先后；同一个人担两个角色时出现两次。"""
    return [one for key in ROLE_LABELS for one in _holders(roles, key)]


def _holders(roles: dict[str, Any], key: str) -> list[dict[str, str]]:
    more = roles.get(gate.MORE_OWNERS) if key == "requirement" else None
    return [*([roles[key]] if key in roles else []), *(more or [])]


def role_lines(roles: dict[str, Any]) -> list[str]:
    return [
        f"{label}：{'、'.join(one['name'] for one in found)}"
        for key, label in ROLE_LABELS.items()
        if (found := _holders(roles, key))
    ]


def _plain(text: str) -> dict[str, str]:
    return {"tag": "plain_text", "content": text}


def card(
    origin_task_id: int,
    state_id: uuid.UUID,
    draft: Draft,
    bots: list[dict[str, str]],
    people: list[dict[str, str]],
    roles: dict[str, Any],
    goal: str = "",
    *,
    notice: str = "",
    picked: set[str] | None = None,
    suffix: str = "",
) -> dict[str, Any]:
    """`notice`：上一次点了没做完，卡片留着再点，写在最上面；`picked` 是那次还勾着的；
    `suffix` 接在回调的卡片编号后面。"""
    card_task = f"personal:{origin_task_id}"

    def callback(verb: str) -> list[dict[str, Any]]:
        return [
            {
                "type": "callback",
                "value": {
                    "task_id": card_task,
                    "event_key": chat_create.CARD_EVENT,
                    "level": f"{verb}:{state_id}{suffix}",
                },
            }
        ]

    def picker(name: str, placeholder: str, items: list[dict[str, str]]) -> dict[str, Any]:
        # 名字是别人起的：只放进纯文本选项。
        return {
            "tag": "multi_select_static",
            "name": name,
            "placeholder": _plain(placeholder),
            "required": False,
            "options": [{"text": _plain(i["name"]), "value": i["id"]} for i in items],
            "selected_values": [i["id"] for i in items if picked is None or i["id"] in picked],
        }

    brief = draft.brief
    if len(brief) > chat_create.CARD_BRIEF_MAX:
        brief = (
            brief[: chat_create.CARD_BRIEF_MAX]
            + f"…（共 {len(draft.brief)} 字，建好后在任务页看全文）"
        )
    lines = [
        f"标题：{draft.title}",
        f"一句话：{draft.summary or '—'}",
        f"优先级：{PRIORITY_LABELS[draft.priority]}",
        *([f"类型：{GOAL_LABELS[goal]}"] if goal in GOAL_LABELS else []),
        *role_lines(roles),
        "",
        "背景与要求：",
        brief,
    ]
    fields: list[dict[str, Any]] = []
    if bots:
        fields += [
            {"tag": "markdown", "content": "**拉进群的 AI 员工**"},
            picker("bots", "选择 AI 员工", bots),
        ]
    if people:
        fields += [
            {"tag": "markdown", "content": "**拉进群的同事**"},
            picker("people", "选择同事", people),
        ]
    notes = (
        "点确认后建任务、建群（群名是任务标题和编号，你是群主），负责人一定进群，"
        "由我在群里牵头开工。可以去掉不要的人；要加人或换负责人直接告诉我，我再出一张卡。"
        "所有成员都能在任务页看到这件事，请确认里面没有不该公开的内容。"
        f"只有你能操作{'' if notice else '，24 小时内有效'}。"
    )
    return {
        "schema": "2.0",
        "task_id": card_task,
        "header": {"template": "orange", "title": _plain("确认：建任务群")},
        "body": {
            "elements": [
                *([{"tag": "div", "text": _plain(notice)}] if notice else []),
                # 参数来自模型、可能受对话内容影响：纯文本展示，不让其中的标记生效。
                {"tag": "div", "text": _plain("\n".join(lines))},
                {
                    "tag": "form",
                    "name": "task_group_form",
                    "elements": [
                        *fields,
                        {
                            "tag": "button",
                            "name": "submit",
                            "form_action_type": "submit",
                            "type": "primary",
                            "text": _plain("建群并开工"),
                            "behaviors": callback("confirm"),
                        },
                    ],
                },
                {
                    "tag": "button",
                    "text": _plain("取消"),
                    "type": "default",
                    "behaviors": callback("cancel"),
                },
                {"tag": "markdown", "content": f"<font color='grey'>{notes}</font>"},
            ]
        },
    }


def retry_card(
    state_id: uuid.UUID, state: dict[str, Any], selected: dict[str, Any], notice: str
) -> dict[str, Any]:
    """任务没建成但可以再点：同一张确认卡留着，写明情况，勾选照这次提交的。"""
    picked = {item["id"] for part in chosen(state, selected) for item in part}
    return card(
        state["origin_task_id"],
        state_id,
        Draft.from_state(state["draft"]),
        state["bots"],
        state["people"],
        state.get("roles") or {},
        str(state.get("goal_kind") or ""),
        notice=notice,
        picked=picked,
        suffix=chat_create.GROUP_SUFFIX if "group" in state else "",
    )


def leftover(state: dict[str, Any]) -> str:
    """上一次可能留下的群：不再接着做时告诉人怎么认、怎么处理。没有就是空。"""
    tried = state.get("tried") or {}
    if not tried:
        return ""
    maybe = "有" if tried.get("chat_id") else "可能有"
    return f"飞书里{maybe}一个名字带 {tried['code']} 的群是刚才建的，不用的话请你（群主）解散。"


def chosen(state: dict[str, Any], selected: dict[str, Any]) -> tuple[list[dict[str, str]], ...]:
    """表单里还勾着的：只收卡上原本列出的；提交时没带的字段按全部去掉处理。"""

    def keep(key: str) -> list[dict[str, str]]:
        raw = selected.get(key)
        picked = {str(v) for v in raw} if isinstance(raw, list) else set()
        return [item for item in state.get(key) or [] if item["id"] in picked]

    return keep("bots"), keep("people")


def group_name(title: str, code: str) -> str:
    prefix = f"{code} "
    return prefix + clip(title, GROUP_NAME_MAX - len(prefix))


def _first_name(title: str, code: str, goal: Any) -> str:
    """建群时的群名：前面带上类型对应的阶段标记。"""
    from coreman.core.work_tasks import group_manage

    mark = {"development": group_manage.STAGE_MARKS["developing"]}.get(
        str(goal), group_manage.OPERATION_MARK if goal == "operation" else ""
    )
    return group_manage.marked(title, mark, code) if mark else group_name(title, code)


def chat_link(chat_id: str) -> str:
    return f"https://applink.feishu.cn/client/chat/open?openChatId={quote(chat_id, safe='')}"


class GroupUnsettled(WorkTaskError):
    """群可能（或确定）已经建好，任务却没建成：确认卡留着，再点一次接着做，不另建一个群。

    `tried` 存回确认卡的暂存：上一次的任务编号（群名、任务页标签都用了它），知道群号的带上群号。
    """

    def __init__(self, message: str, tried: dict[str, str] | None = None) -> None:
        super().__init__(502, message)
        self.tried = tried or {}


class GroupLimited(WorkTaskError):
    """飞书限流，这次没有建群：确认卡留着，稍后再点一次。"""


ClientFactory = Callable[[str, str], FeishuClient]


def _default_client(app_id: str, secret: str) -> FeishuClient:
    return FeishuClient(app_id, secret)


# 测试替换成假的飞书客户端。
make_client: ClientFactory = _default_client


def _scope_hint(label: str) -> str:
    return f"我的飞书应用缺少应用身份的「{label}」权限，请管理员在开发者后台开通并发布新版本"


async def permission_gap(dispatcher: Bot, cipher: Cipher) -> str:
    """建群、拉人要的应用身份权限缺哪项（说给人听）；都有时返回空。查不到不拦，建群时再报。"""
    try:
        config = credentials(dispatcher, cipher)
    except ValueError as exc:
        return str(exc)
    client = make_client(config["app_id"], config["app_secret"])
    try:
        states = await management.tenant_scope_states(
            client, sorted({s for _, options in NEEDED_SCOPES for s in options})
        )
    except ApiError as exc:
        log.warning("work_task_group_scope_check_failed", error=str(exc))
        return ""
    finally:
        await client.aclose()
    gaps: list[str] = []
    for label, options in NEEDED_SCOPES:
        if any(states.get(s) == "granted" for s in options):
            continue
        waiting = any(states.get(s) == "pending" for s in options)
        gaps.append(f"「{label}」（{options[0]}，{'待管理员审核' if waiting else '没开通'}）")
    if not gaps:
        return ""
    return (
        f"我的飞书应用缺少应用身份的{'、'.join(gaps)}权限，建不了任务群。请管理员在开发者后台"
        "给应用身份开通并发布新版本后再试"
    )


def _reason(exc: FeishuError) -> str:
    hints = {
        NO_SCOPE: _scope_hint("创建群"),
        232024: "你不在我的可用范围内，请管理员把你加进来",
        232043: "飞书认不出你的身份（群主）",
    }
    return hints.get(exc.code, f"飞书返回错误 {exc.code}")


# 拉成员时 succeed_type=1：能拉的都拉进来，拉不进的逐个列出（字段 → 原因）。
_MISSED = {
    "invalid_id_list": "不在可用范围、已离职或应用没启用",
    "not_existed_id_list": "飞书里找不到",
    "pending_approval_id_list": "等群主或管理员审批",
}


async def _add(
    client: FeishuClient, chat_id: str, id_type: str, members: list[tuple[str, str]], size: int
) -> list[str]:
    """分批拉进群，返回没拉进来的「名字（原因）」。"""
    missed: list[str] = []
    for start in range(0, len(members), size):
        batch = dict(members[start : start + size])
        try:
            body = await client.call(
                "POST",
                f"/open-apis/im/v1/chats/{quote(chat_id, safe='')}/members",
                params={"member_id_type": id_type, "succeed_type": "1"},
                json={"id_list": list(batch)},
            )
        except FeishuError as exc:
            log.warning(
                "work_task_group_add_failed", code=exc.code, id_type=id_type, ids=list(batch)
            )
            why = (
                _scope_hint("添加、移除群成员")
                if exc.code == NO_SCOPE
                else (f"飞书返回错误 {exc.code}")
            )
            missed.append(f"{'、'.join(batch.values())}（{why}）")
            continue
        data = body.get("data") or {}
        for field, why in _MISSED.items():
            ids = [str(i) for i in data.get(field) or [] if str(i) in batch]
            if ids:
                log.warning("work_task_group_member_missed", field=field, id_type=id_type, ids=ids)
            missed += [f"{batch[i]}（{why}）" for i in ids]
    return missed


def can_add(row: WorkTask, bot: Bot) -> bool:
    """牵头这件事、而且这件事有群的调度员，才能往群里拉人。"""
    return is_dispatcher(bot) and row.dispatcher_bot_id == bot.id and bool(row.chat_id)


async def add_members(
    dispatcher: Bot,
    cipher: Cipher,
    chat_id: str,
    *,
    people: list[tuple[str, str]],
    bots: list[tuple[str, str]],
) -> list[str]:
    """以调度员的应用身份把人和 AI 员工拉进已有的群，返回没拉进来的「名字（原因）」。"""
    try:
        config = credentials(dispatcher, cipher)
    except ValueError as exc:
        raise WorkTaskError(409, str(exc)) from None
    client = make_client(config["app_id"], config["app_secret"])
    try:
        missed = await _add(client, chat_id, "user_id", people, PEOPLE_BATCH)
        return missed + await _add(client, chat_id, "app_id", bots, BOT_BATCH)
    finally:
        await client.aclose()


def _missed_note(missed: list[str]) -> str:
    return f"这些没拉进群，请在群里手动拉：{'、'.join(missed)}" if missed else ""


async def open_group(
    dispatcher: Bot,
    cipher: Cipher,
    *,
    name: str,
    owner_pid: str,
    people: list[tuple[str, str]],
    bots: list[tuple[str, str]],
    dedupe: str,
    tab_url: str = "",
) -> tuple[str, str]:
    """以调度员的应用身份建群（先只带群主），再分批拉人和 AI 员工。

    返回（群 id，没拉进来的说明）。建群本身失败抛 WorkTaskError，群可能已经建好的抛
    GroupUnsettled，被限流的抛 GroupLimited；个别成员拉不进来只写进说明，一个人有问题不拖累整个群。
    people / bots 是（飞书 user_id 或 app_id，名字）。
    """
    try:
        config = credentials(dispatcher, cipher)
    except ValueError as exc:
        raise WorkTaskError(409, str(exc)) from None
    client = make_client(config["app_id"], config["app_secret"])
    try:
        try:
            body = await client.call(
                "POST",
                "/open-apis/im/v1/chats",
                params={"user_id_type": "user_id", "set_bot_manager": "true", "uuid": dedupe},
                json={"name": name, "owner_id": owner_pid},
            )
        except FeishuError as exc:
            log.warning("work_task_group_create_failed", code=exc.code)
            # 没收到飞书的明确答复（超时、断线、网关出错、答复不完整）：群可能已经建好。
            if exc.code < 0 or 500 <= exc.code < 600 or exc.code == BEING_CREATED:
                raise GroupUnsettled("飞书没有及时答复，群可能已经建好，任务还没建") from None
            if exc.code in RATE_LIMITED:
                raise GroupLimited(429, "飞书限流，这次没有建成") from None
            raise WorkTaskError(502, f"建群失败：{_reason(exc)}") from None
        chat_id = str((body.get("data") or {}).get("chat_id") or "")
        if not chat_id:
            raise GroupUnsettled("飞书没有返回群号，群可能已经建好，任务还没建")
        missed = await _add(client, chat_id, "user_id", people, PEOPLE_BATCH)
        missed += await _add(client, chat_id, "app_id", bots, BOT_BATCH)
        if tab_url:
            # 群里挂一个「任务页」标签页；挂不上不影响建群。
            try:
                await client.call(
                    "POST",
                    f"/open-apis/im/v1/chats/{quote(chat_id, safe='')}/chat_tabs",
                    json={
                        "chat_tabs": [
                            {
                                "tab_name": "任务页",
                                "tab_type": "url",
                                "tab_content": {"url": tab_url},
                            }
                        ]
                    },
                )
            except FeishuError as exc:
                log.warning("work_task_group_tab_failed", code=exc.code)
            # 群菜单：飞书群菜单只能放链接，平台动作（暂停、继续）在进展卡的按钮上。
            base = tab_url.split("/work-tasks/", 1)[0]
            items = [("任务页", tab_url), ("所有任务", f"{base}/work-tasks")]
            try:
                await client.call(
                    "POST",
                    f"/open-apis/im/v1/chats/{quote(chat_id, safe='')}/menu_tree",
                    json={
                        "menu_tree": {
                            "chat_menu_top_levels": [
                                {
                                    "chat_menu_item": {
                                        "action_type": "REDIRECT_LINK",
                                        "redirect_link": {"common_url": url},
                                        "name": name,
                                    }
                                }
                                for name, url in items
                            ]
                        }
                    },
                )
            except FeishuError as exc:
                log.warning("work_task_group_menu_failed", code=exc.code)
        return chat_id, _missed_note(missed)
    finally:
        await client.aclose()


async def create(
    session: AsyncSession,
    state: InteractionState,
    user: User,
    dispatcher: Bot,
    cipher: Cipher,
    *,
    selected: dict[str, Any],
    base_url: str,
) -> tuple[WorkTask, str]:
    """确认后：建任务、建群、任务归到新群并由调度员牵头开工。返回任务和卡上的结果说明。

    在调用方的保存点里做：建群失败抛 WorkTaskError，任务一起回滚。群可能已经
    建好的抛 GroupUnsettled；调用方把 `tried` 存进暂存，再点一次时沿用编号和群。
    """
    data = state.state
    draft = Draft.from_state(data["draft"])
    bots, people = chosen(data, selected)
    roles: dict[str, Any] = data.get("roles") or {}
    for role in role_people(roles):
        if role["id"] != str(user.id) and role["id"] not in {p["id"] for p in people}:
            people.append(role)
    owner_pid = await feishu_user_id(session, user.id)
    if not owner_pid:
        raise WorkTaskError(409, "认不出你的飞书身份，建不了群")
    app_ids: list[tuple[str, str]] = []
    for item in bots:
        member = await service.usable_bot(session, uuid.UUID(item["id"]), user.id)
        try:
            app_ids.append((credentials(member, cipher)["app_id"], member.name))
        except ValueError:
            raise WorkTaskError(409, f"「{member.name}」没有配好飞书应用，去掉它再试") from None
    pids: list[tuple[str, str]] = []
    for item in people:
        pid = await feishu_user_id(session, uuid.UUID(item["id"]))
        if not pid:
            raise WorkTaskError(409, f"{item['name']}没有飞书身份，去掉这位再试")
        pids.append((pid, item["name"]))
    lines = role_lines(roles)
    tried: dict[str, str] = data.get("tried") or {}
    row = await service.create(
        session,
        user,
        title=draft.title,
        summary=draft.summary,
        brief="\n".join([*lines, "", draft.brief]) if lines else draft.brief,
        assignee=Assignee("bot", dispatcher.id),
        priority=draft.priority,
        source="chat",
        origin_bot_id=dispatcher.id,
        code=tried.get("code"),
    )
    code = row.code
    if chat_id := tried.get("chat_id", ""):
        note = _missed_note(
            await add_members(dispatcher, cipher, chat_id, people=pids, bots=app_ids)
        )
    else:
        try:
            chat_id, note = await open_group(
                dispatcher,
                cipher,
                name=_first_name(row.title, row.code, data.get("goal_kind")),
                owner_pid=owner_pid,
                people=pids,
                bots=app_ids,
                dedupe=str(state.id),
                tab_url=task_url(base_url, row.code) if base_url else "",
            )
        except GroupUnsettled as exc:
            exc.tried = {"code": code}
            raise
    try:
        row.platform, row.chat_id, row.tracked = "feishu", chat_id, True
        if data.get("goal_kind") in GOAL_LABELS:
            row.goal_kind = data["goal_kind"]
        if roles:
            row.owners = roles
            service.pin_tech_owner(row)
        row.dispatcher_bot_id = dispatcher.id
        service.add_event(
            session,
            row,
            kind="comment",
            actor_type="human",
            actor_id=str(user.id),
            human_text=clip(
                f"{name_of(user)}建了任务群，拉了"
                + "、".join(
                    [*(b["name"] for b in bots), *(p["name"] for p in people)] or ["（没有别人）"]
                ),
                200,
            ),
            detail={"chat_id": chat_id, "bots": bots, "people": people},
        )
        failed = await execute.start_now(session, row, user)
        await flow.settle(
            session, row, before_ask=None, before_status="", actor_id=user.id, base_url=base_url
        )
        await session.flush()
    except Exception as exc:
        # 群已经在飞书那边了：任务回滚，记下群号和编号，再点一次接着用这个群。
        log.exception("work_task_group_save_failed", chat_id=chat_id)
        raise GroupUnsettled(
            "群已经建好，但任务没存上", {"code": code, "chat_id": chat_id}
        ) from exc
    line = "已建好任务和群，我在群里牵头开工。"
    if failed:
        line = f"已建好任务和群，但没能开工：{failed}"
    return row, line + (f"\n{note}" if note else "")


def done_card(row: WorkTask, line: str, base_url: str) -> dict[str, Any]:
    page = task_url(base_url, row.code)
    links = f"[进群]({chat_link(row.chat_id or '')}) · [在任务页查看 {row.code}]({page})"
    return {
        "schema": "2.0",
        "header": {
            "template": "green",
            "title": _plain(clip(f"{row.code} {row.title}", 60)),
        },
        "body": {
            "elements": [
                {"tag": "div", "text": _plain(line)},
                {"tag": "markdown", "content": links},
            ]
        },
    }
