"""调度员管理自己建的任务群：改群名和描述、写群公告、群置顶、发言权限、移出成员、加标签页、
解散群（要人在群里点确认）；任务做完或取消时平台给群名加上标记。

只对调度员自己建的任务群（`group_create.create` 建出来的，任务经过里记了建群那一笔）生效，
以调度员的应用身份调飞书。见 docs/superpowers/specs/2026-12-01-dispatcher-task-group.md。
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import timedelta
from typing import Any
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks.service import feishu_user_id
from coreman.core.bus import outbox
from coreman.core.chat.collaboration_setup import credentials
from coreman.core.config import get_settings
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    WORK_TASK_OPEN,
    Bot,
    InteractionState,
    Setting,
    User,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.logging import get_logger
from coreman.core.platforms.feishu import FeishuClient, FeishuError
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import delivery, group_create
from coreman.core.work_tasks import service as task_service
from coreman.core.work_tasks.service import WorkTaskError, add_event, clip, name_of

log = get_logger(__name__)

NAME_MAX = 60
DESCRIPTION_MAX = 100
ANNOUNCEMENT_MAX = 5000
NOTICE_MAX = 500
TAB_NAME_MAX = 30
DISSOLVE_KIND = "work_task_group_dissolve"
DISSOLVE_EVENT = "work_task_group_dissolve"
DISSOLVE_TTL = timedelta(hours=24)
FINISHED_MARKS = {"done": "【已完成】", "cancelled": "【已取消】"}
ANNOUNCEMENT_READ_MAX = 3000
# 群名前的阶段标记：开发类按阶段，操作类进行中。做完、取消由 FINISHED_MARKS 接手。
STAGE_MARKS = {
    "developing": "🛠 开发中｜",
    "pr_open": "🔍 待评审｜",
    "testing": "🧪 测试中｜",
    "accepted": "✅ 已验收｜",
    "merge_approved": "🔀 待合并｜",
    "merged": "🔀 已合并｜",
    "release_approved": "🚀 待发布｜",
    "released": "🚀 已上线｜",
}
OPERATION_MARK = "⏳ 进行中｜"
_MARK = re.compile(
    "^(?:"
    + "|".join(
        re.escape(m) for m in (*FINISHED_MARKS.values(), *STAGE_MARKS.values(), OPERATION_MARK)
    )
    + ")"
)
_CODE = re.compile(r"^T-\d+ ")
SPEAKING_MODES = ("all_members", "only_owner", "moderator_list")
TASK_TAB = "任务页"
# 系统设置：每篇任务群公告末尾由平台补上的一行（空 = 不补），例如给成员的使用说明链接。
FOOTER_SETTING = "work_task_group_announcement_footer"
# 新版群公告一次最多插 50 个块。
BLOCK_BATCH = 50
_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")


async def own_group(session: AsyncSession, row: WorkTask, bot: Bot) -> bool:
    """这件事的群是不是这位调度员牵头、自己建的。"""
    if not group_create.can_add(row, bot):
        return False
    found = await session.scalar(
        select(WorkTaskEvent.id)
        .where(
            WorkTaskEvent.work_task_id.in_(delivery.batches(row)),
            WorkTaskEvent.kind == "comment",
            WorkTaskEvent.agent_detail["chat_id"].astext == row.chat_id,
        )
        .limit(1)
    )
    return found is not None


async def group_lead(session: AsyncSession, bot: Bot, chat_id: str) -> WorkTask | None:
    """这个群是这位调度员自己建的任务群时，它在群里牵头、还没结束的那件事；不是就没有。

    一个群一件事：同时开着两件牵头的事就分不清话是对哪件说的，不算。
    """
    leads = list(
        await session.scalars(
            select(WorkTask)
            .where(
                WorkTask.chat_id == chat_id,
                WorkTask.parent_id.is_(None),
                WorkTask.dispatcher_bot_id == bot.id,
                WorkTask.assignee_bot_id == bot.id,
                WorkTask.status.in_(WORK_TASK_OPEN),
            )
            .limit(2)
        )
    )
    if len(leads) != 1 or not await own_group(session, leads[0], bot):
        return None
    return leads[0]


def _client(bot: Bot, cipher: Cipher) -> FeishuClient:
    try:
        config = credentials(bot, cipher)
    except ValueError as exc:
        raise WorkTaskError(409, str(exc)) from None
    return group_create.make_client(config["app_id"], config["app_secret"])


def _chat(row: WorkTask) -> str:
    return quote(row.chat_id or "", safe="")


async def _call(client: FeishuClient, what: str, method: str, path: str, **kwargs: Any) -> Any:
    try:
        return await client.call(method, path, **kwargs)
    except FeishuError as exc:
        log.warning("work_task_group_manage_failed", what=what, code=exc.code)
        hint = (
            "我的飞书应用缺少这项应用身份权限，请管理员开通并发布新版本"
            if exc.code == group_create.NO_SCOPE
            else f"飞书返回错误 {exc.code}"
        )
        raise WorkTaskError(502, f"{what}没成：{hint}") from None


def _text(value: Any, limit: int, label: str, *, required: bool = True) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if required and not text:
        raise WorkTaskError(422, f"{label}不能为空")
    if len(text) > limit:
        raise WorkTaskError(422, f"{label}最多 {limit} 字，现在 {len(text)} 字")
    return text


async def update_group(
    session: AsyncSession, row: WorkTask, me: Bot, cipher: Cipher, args: dict[str, Any]
) -> dict[str, Any]:
    body: dict[str, str] = {}
    if args.get("name") is not None:
        body["name"] = _text(args.get("name"), NAME_MAX, "群名")
    if args.get("description") is not None:
        body["description"] = _text(
            args.get("description"), DESCRIPTION_MAX, "群描述", required=False
        )
    if not body:
        raise WorkTaskError(422, "name、description 至少给一个")
    client = _client(me, cipher)
    try:
        await _call(client, "改群信息", "PUT", f"/open-apis/im/v1/chats/{_chat(row)}", json=body)
    finally:
        await client.aclose()
    _note(session, row, me, "改了群名或群描述", body)
    return {"ok": True}


def _runs(line: str) -> list[dict[str, Any]]:
    """一行字拆成文字片段：[文字](链接) 变成带链接的片段。"""
    out: list[dict[str, Any]] = []
    pos = 0
    for match in _LINK.finditer(line):
        if match.start() > pos:
            out.append({"text_run": {"content": line[pos : match.start()]}})
        out.append(
            {
                "text_run": {
                    "content": match.group(1),
                    "text_element_style": {"link": {"url": quote(match.group(2), safe="")}},
                }
            }
        )
        pos = match.end()
    if pos < len(line):
        out.append({"text_run": {"content": line[pos:]}})
    return out


def blocks(content: str) -> list[dict[str, Any]]:
    """公告正文转成新版群公告的块：# 标题、## 小标题、- 列表、1. 编号、其余是正文。"""
    out: list[dict[str, Any]] = []
    for raw in content.splitlines():
        line = raw.strip()
        if not line:
            continue
        kind, field = 2, "text"
        if line.startswith("## "):
            kind, field, line = 5, "heading3", line[3:]
        elif line.startswith("# "):
            kind, field, line = 4, "heading2", line[2:]
        elif line.startswith(("- ", "* ")):
            kind, field, line = 12, "bullet", line[2:]
        elif re.match(r"^\d+[.、] ?", line):
            kind, field, line = 13, "ordered", re.sub(r"^\d+[.、] ?", "", line)
        out.append({"block_type": kind, field: {"elements": _runs(line.strip())}})
    return out


async def set_announcement(
    session: AsyncSession, row: WorkTask, me: Bot, cipher: Cipher, args: dict[str, Any]
) -> dict[str, Any]:
    content = _text(args.get("content"), ANNOUNCEMENT_MAX, "公告内容")
    footer = await _footer(session)
    new = blocks(content if not footer or footer in content else f"{content}\n{footer}")
    base = f"/open-apis/docx/v1/chats/{_chat(row)}/announcement"
    client = _client(me, cipher)
    try:
        info = await _call(client, "读群公告", "GET", base)
        if (info.get("data") or {}).get("announcement_type") != "docx":
            raise WorkTaskError(409, "这个群用的是旧版群公告，暂时改不了")
        listed = await _call(client, "读群公告", "GET", f"{base}/blocks", params={"page_size": 500})
        items = (listed.get("data") or {}).get("items") or []
        root = next((b for b in items if b.get("block_id") == row.chat_id), None)
        count = len((root or {}).get("children") or [])
        if count:
            await _call(
                client,
                "清空旧公告",
                "DELETE",
                f"{base}/blocks/{_chat(row)}/children/batch_delete",
                json={"start_index": 0, "end_index": count},
            )
        for start in range(0, len(new), BLOCK_BATCH):
            await _call(
                client,
                "写群公告",
                "POST",
                f"{base}/blocks/{_chat(row)}/children",
                json={"index": start, "children": new[start : start + BLOCK_BATCH]},
            )
        if args.get("pin"):
            await _top_notice(client, row, {"action_type": "2"})
    finally:
        await client.aclose()
    _note(session, row, me, "更新了群公告", {"content": content})
    return {"ok": True, "pinned": bool(args.get("pin"))}


async def _footer(session: AsyncSession) -> str:
    setting = await session.get(Setting, FOOTER_SETTING)
    return str(setting.value).strip() if setting is not None and setting.value else ""


async def _top_notice(client: FeishuClient, row: WorkTask, item: dict[str, str]) -> None:
    await _call(
        client,
        "群置顶",
        "POST",
        f"/open-apis/im/v1/chats/{_chat(row)}/top_notice/put_top_notice",
        json={"chat_top_notice": [item]},
    )


async def set_top_notice(
    session: AsyncSession, row: WorkTask, me: Bot, cipher: Cipher, args: dict[str, Any]
) -> dict[str, Any]:
    what = args.get("what")
    if what not in ("message", "announcement", "clear"):
        raise WorkTaskError(422, "what 要是 message、announcement 或 clear")
    client = _client(me, cipher)
    try:
        if what == "clear":
            await _call(
                client,
                "取消群置顶",
                "POST",
                f"/open-apis/im/v1/chats/{_chat(row)}/top_notice/delete_top_notice",
            )
        elif what == "announcement":
            await _top_notice(client, row, {"action_type": "2"})
        else:
            text = _text(args.get("text"), NOTICE_MAX, "置顶消息")
            sent = await _call(
                client,
                "发置顶消息",
                "POST",
                "/open-apis/im/v1/messages",
                params={"receive_id_type": "chat_id"},
                json={
                    "receive_id": row.chat_id,
                    "msg_type": "text",
                    "content": json.dumps({"text": text}, ensure_ascii=False),
                },
            )
            message_id = str((sent.get("data") or {}).get("message_id") or "")
            if not message_id:
                raise WorkTaskError(502, "发置顶消息没成：飞书没有返回消息号")
            await _top_notice(client, row, {"action_type": "1", "message_id": message_id})
    finally:
        await client.aclose()
    _note(session, row, me, {"clear": "取消了群置顶"}.get(what, "设了群置顶"), dict(args))
    return {"ok": True}


async def _members(
    session: AsyncSession, me: Bot, cipher: Cipher, raw: Any
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """find_assignees 的 id → （同事的飞书 user_id，名字）、（AI 员工的 app_id，名字）。"""
    if not isinstance(raw, list) or not all(isinstance(i, str) for i in raw):
        raise WorkTaskError(422, "ids 要是 find_assignees 返回的 id 列表")
    people: list[tuple[str, str]] = []
    bots: list[tuple[str, str]] = []
    for item in dict.fromkeys(raw):
        try:
            member_id = uuid.UUID(item)
        except ValueError:
            raise WorkTaskError(422, f"{item} 不是 find_assignees 返回的 id") from None
        bot = await session.get(Bot, member_id)
        if bot is not None:
            if bot.id == me.id:
                continue
            try:
                bots.append((credentials(bot, cipher)["app_id"], bot.name))
            except ValueError:
                raise WorkTaskError(409, f"「{bot.name}」没有配好飞书应用") from None
            continue
        person = await task_service.active_user(session, member_id)
        pid = await feishu_user_id(session, person.id)
        if not pid:
            raise WorkTaskError(409, f"{name_of(person)}没有飞书身份")
        people.append((pid, name_of(person)))
    return people, bots


async def remove_from_group(
    session: AsyncSession, row: WorkTask, me: Bot, cipher: Cipher, args: dict[str, Any]
) -> dict[str, Any]:
    people, bots = await _members(session, me, cipher, args.get("ids"))
    if not people and not bots:
        raise WorkTaskError(422, "ids 里没有要移出的人")
    path = f"/open-apis/im/v1/chats/{_chat(row)}/members"
    client = _client(me, cipher)
    try:
        for id_type, members in (("user_id", people), ("app_id", bots)):
            if members:
                await _call(
                    client,
                    "移出群成员",
                    "DELETE",
                    path,
                    params={"member_id_type": id_type},
                    json={"id_list": [m for m, _ in members]},
                )
    finally:
        await client.aclose()
    names = [n for _, n in people + bots]
    _note(session, row, me, f"移出群：{'、'.join(names)}", {"removed": names})
    return {"ok": True, "removed": names}


async def set_speaking(
    session: AsyncSession, row: WorkTask, me: Bot, cipher: Cipher, args: dict[str, Any]
) -> dict[str, Any]:
    mode = args.get("mode")
    if mode not in SPEAKING_MODES:
        raise WorkTaskError(422, f"mode 要是 {'、'.join(SPEAKING_MODES)} 之一")
    body: dict[str, Any] = {"moderation_setting": mode}
    path = f"/open-apis/im/v1/chats/{_chat(row)}/moderation"
    client = _client(me, cipher)
    try:
        if mode == "moderator_list":
            people, _ = await _members(session, me, cipher, args.get("ids") or [])
            wanted = {pid for pid, _ in people}
            current = await _call(
                client, "读发言权限", "GET", path, params={"user_id_type": "user_id"}
            )
            have = {
                str(i.get("user_id"))
                for i in (current.get("data") or {}).get("items") or []
                if i.get("user_id")
            }
            body["moderator_added_list"] = sorted(wanted - have)
            body["moderator_removed_list"] = sorted(have - wanted)
        await _call(
            client, "改发言权限", "PUT", path, params={"user_id_type": "user_id"}, json=body
        )
    finally:
        await client.aclose()
    _note(session, row, me, f"改了群发言权限：{mode}", dict(args))
    return {"ok": True}


async def add_tab(
    session: AsyncSession, row: WorkTask, me: Bot, cipher: Cipher, args: dict[str, Any]
) -> dict[str, Any]:
    name = _text(args.get("name"), TAB_NAME_MAX, "标签页名")
    url = _text(args.get("url"), 2000, "链接")
    if not url.startswith(("http://", "https://")):
        raise WorkTaskError(422, "链接要以 http:// 或 https:// 开头")
    client = _client(me, cipher)
    try:
        await tab(client, row.chat_id or "", name, url)
    finally:
        await client.aclose()
    _note(session, row, me, f"加了群标签页：{name}", {"name": name, "url": url})
    return {"ok": True}


async def tab(client: FeishuClient, chat_id: str, name: str, url: str) -> None:
    await _call(
        client,
        "加标签页",
        "POST",
        f"/open-apis/im/v1/chats/{quote(chat_id, safe='')}/chat_tabs",
        json={
            "chat_tabs": [
                {"tab_name": name, "tab_type": "url", "tab_content": {"url": url}},
            ]
        },
    )


async def request_dissolve(
    session: AsyncSession, row: WorkTask, me: Bot, args: dict[str, Any]
) -> dict[str, Any]:
    """在群里发确认卡：提出人或代表人点「确认解散」平台才解散。"""
    reason = _text(args.get("reason"), 80, "解散原因")
    now = utcnow()
    state = InteractionState(
        bot_id=me.id,
        kind=DISSOLVE_KIND,
        scope_key=f"{row.id}:dissolve:{uuid.uuid4()}",
        state={"work_task_id": row.id, "chat_id": row.chat_id, "reason": reason},
        status="open",
        expires_at=now + DISSOLVE_TTL,
    )
    session.add(state)
    await session.flush()
    await outbox.add(
        session,
        bot_id=me.id,
        platform="feishu",
        kind="send",
        dedupe_key=f"work-task-dissolve:{state.id}",
        target={"chat_id": row.chat_id},
        payload={"card": dissolve_card(row, state.id, reason, await deciders(session, row))},
    )
    return {
        "ok": True,
        "next": "已在群里发了解散确认卡，提出人或代表人点「确认解散」才会解散；结束这一轮",
    }


async def deciders(session: AsyncSession, row: WorkTask) -> str:
    """能点「确认解散」的人，写在卡片上：提出人和代表人（同一人只写一次）。"""
    names: list[str] = []
    for user_id, role in ((row.requester_user_id, "提出人"), (row.principal_user_id, "代表人")):
        user = await session.get(User, user_id) if user_id else None
        if user is None:
            continue
        name = name_of(user)
        if names and names[-1].startswith(f"{name}（"):
            names[-1] = f"{name}（提出人、代表人）"
        else:
            names.append(f"{name}（{role}）")
    return "、".join(names) or "提出人或代表人"


def dissolve_card(
    row: WorkTask, state_id: uuid.UUID, reason: str, who: str, note: str = ""
) -> dict[str, Any]:
    """解散确认卡；`note` 是有人点了却不算时原地补的一行（按钮留着，等能确认的人点）。"""
    card_task = f"personal:dissolve:{state_id}"

    def button(text: str, verb: str, kind: str) -> dict[str, Any]:
        return {
            "tag": "button",
            "text": {"tag": "plain_text", "content": text},
            "type": kind,
            "behaviors": [
                {
                    "type": "callback",
                    "value": {
                        "task_id": card_task,
                        "event_key": DISSOLVE_EVENT,
                        "level": f"{verb}:{state_id}",
                    },
                }
            ],
        }

    return {
        "schema": "2.0",
        "task_id": card_task,
        "header": {
            "template": "red",
            "title": {"tag": "plain_text", "content": clip(f"解散群？{row.code} {row.title}", 60)},
        },
        "body": {
            "elements": [
                {"tag": "div", "text": {"tag": "plain_text", "content": f"原因：{reason}"}},
                {
                    "tag": "markdown",
                    "content": "<font color='grey'>解散后群聊记录不保留，任务页还在。"
                    f"只有{who}能确认，24 小时内有效。</font>",
                },
                *(
                    [{"tag": "markdown", "content": f"<font color='red'>{note}</font>"}]
                    if note
                    else []
                ),
                button("确认解散", "confirm", "danger"),
                button("先不解散", "cancel", "default"),
            ]
        },
    }


async def dissolve(
    session: AsyncSession, row: WorkTask, me: Bot, cipher: Cipher, user: User
) -> None:
    """确认后解散：任务留着，不再往这个群发进展卡。"""
    chat_id = row.chat_id or ""
    client = _client(me, cipher)
    try:
        await _call(client, "解散群", "DELETE", f"/open-apis/im/v1/chats/{_chat(row)}")
    finally:
        await client.aclose()
    row.chat_id = None
    add_event(
        session,
        row,
        kind="comment",
        actor_type="human",
        actor_id=str(user.id),
        human_text=f"{name_of(user)}确认解散了这件事的群",
        detail={"dissolved_chat_id": chat_id},
    )


def _texts(block: dict[str, Any]) -> str:
    for value in block.values():
        if isinstance(value, dict) and isinstance(value.get("elements"), list):
            return "".join(
                str((el.get("text_run") or {}).get("content") or "")
                for el in value["elements"]
                if isinstance(el, dict)
            )
    return ""


def _blank(block: dict[str, Any]) -> bool:
    """只有空白文字的文本块；图片、@人、文档链接等取不出文字的内容不算空。"""
    body = block.get("text")
    if block.get("block_type") != 2 or not isinstance(body, dict):
        return False
    return all(
        isinstance(el, dict)
        and set(el) == {"text_run"}
        and not str((el["text_run"] or {}).get("content") or "").strip()
        for el in body.get("elements") or []
    )


async def read_announcement(bot: Bot, cipher: Cipher, chat_id: str) -> str | None:
    """读新版群公告的纯文本（按块一行）；真的没写返回空串；没读到、或写了但取不出文字返回 None。"""
    if not chat_id:
        return None
    try:
        client = _client(bot, cipher)
    except WorkTaskError:
        return None
    try:
        body = await client.call(
            "GET",
            f"/open-apis/docx/v1/chats/{quote(chat_id, safe='')}/announcement/blocks",
            params={"page_size": 500},
        )
    except FeishuError as exc:
        log.warning("work_task_group_announcement_read_failed", code=exc.code)
        return None
    finally:
        await client.aclose()
    data = body.get("data") or {}
    blocks = [
        b for b in data.get("items") or [] if isinstance(b, dict) and b.get("block_id") != chat_id
    ]
    # 按块分行，不用 clip（它会把换行压成空格）。
    text = "\n".join(x for b in blocks if (x := _texts(b)).strip())[:ANNOUNCEMENT_READ_MAX]
    if not text and (data.get("has_more") or not all(_blank(b) for b in blocks)):
        # 有内容、只是取不出文字：当成空的会让人整篇重写，把它盖掉。
        return None
    return text


def marked(name: str, mark: str, code: str) -> str:
    """群名 = 标记 + 任务编号 + 标题：编号放前面，屏幕窄时也看得到。

    旧群名的编号在末尾全角括号里，改标记时顺手挪到前面。接着开了下一批的，编号换成这一批的。
    """
    title = _CODE.sub("", _MARK.sub("", name)).removesuffix(f"（{code}）").strip()
    head = f"{mark}{code} "
    return head + clip(title, NAME_MAX - len(head))


async def sync_name(session: AsyncSession, row: WorkTask, cipher: Cipher | None = None) -> None:
    """群名前的阶段标记跟着任务走；失败只记日志。"""
    if row.parent_id is not None or row.status not in ("todo", "in_progress", "waiting", "review"):
        return
    if row.goal_kind == "development":
        mark = STAGE_MARKS.get(str((row.delivery or {}).get("stage") or "developing"), "")
    elif row.goal_kind == "operation":
        mark = OPERATION_MARK
    else:
        return
    await _rename(session, row, mark, cipher)


def _platform_cipher(cipher: Cipher | None) -> Cipher | None:
    if cipher is not None:
        return cipher
    try:
        return get_settings().build_cipher()
    except Exception:  # noqa: BLE001 拿不到配置（如测试环境）就不改群名
        return None


async def _rename(
    session: AsyncSession, row: WorkTask, mark: str, cipher: Cipher | None = None
) -> None:
    if row.dispatcher_bot_id is None or not row.chat_id:
        return
    me = await session.get(Bot, row.dispatcher_bot_id)
    key = _platform_cipher(cipher)
    if me is None or key is None or not await own_group(session, row, me):
        return
    try:
        client = _client(me, key)
    except WorkTaskError:
        return
    path = f"/open-apis/im/v1/chats/{_chat(row)}"
    try:
        info = await client.call("GET", path)
        name = str((info.get("data") or {}).get("name") or row.title)
        new = marked(name, mark, row.code)
        if new != name:
            await client.call("PUT", path, json={"name": new})
    except FeishuError as exc:
        log.warning("work_task_group_rename_failed", code=exc.code, code_task=row.code)
    finally:
        await client.aclose()


async def mark_finished(session: AsyncSession, row: WorkTask, before_status: str) -> None:
    """顶层任务刚做完或取消：群名前加标记、撤掉群置顶。失败只记日志，不影响任务。

    接着开了下一批的不动：群名和置顶换成新一批的（见 `batches.start`）。"""
    mark = FINISHED_MARKS.get(row.status)
    if mark is None or before_status == row.status or row.parent_id is not None:
        return
    if (row.delivery or {}).get("next"):
        return
    await _rename(session, row, mark)
    if row.status != "done" or row.dispatcher_bot_id is None or not row.chat_id:
        return
    me = await session.get(Bot, row.dispatcher_bot_id)
    key = _platform_cipher(None)
    if me is None or key is None or not await own_group(session, row, me):
        return
    try:
        client = _client(me, key)
    except WorkTaskError:
        return
    try:
        await client.call(
            "POST", f"/open-apis/im/v1/chats/{_chat(row)}/top_notice/delete_top_notice"
        )
    except FeishuError as exc:
        log.warning("work_task_group_mark_failed", code=exc.code, code_task=row.code)
    finally:
        await client.aclose()


def _note(session: AsyncSession, row: WorkTask, me: Bot, text: str, detail: dict[str, Any]) -> None:
    add_event(
        session,
        row,
        kind="comment",
        actor_type="bot",
        actor_id=str(me.id),
        human_text=clip(text, 200),
        detail={"group_manage": detail},
    )
