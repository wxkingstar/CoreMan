"""任务平台的飞书卡片：待选择事项（派给你、待你验收）与完成、取消通知。

待选择事项在网页和卡片上是同一份（spec §3.4）：问题变了（新问题、被回答、被撤掉）就把旧卡片
改成结果，再给新问题发一张卡。卡片发到被问的人的私聊；从群里发起的事（调度员交接出来的任务
和它下面的子任务、问题），被问的人在那个群里说过话时不另发卡：问题和按钮画在这件事在群里的
那张进展卡上（见 `progress`），卡片挪到群里最新的位置并 @ 他，别人看得到在等谁定什么，只有他
（和代表人、能拍板的人，见 `answerers`）点了才算。调度员先定下、只是发给他看的事不用他答，
不画在进展卡上，单独发一张（见 `notice_card`）。按钮回调走 `personal:<任务 id>`，单独发的卡是事件
`work_task_ask`，进展卡上的是 `work_task_progress_ask`（任务 id 是根任务的），都由 worker 的
`work_task_cards.handle` 处理。

用哪个飞书员工发：跟这件事有关的 AI 员工（执行员工、发起的员工、调度员、建它的那个私聊的员工），
都没有时用系统设置里的「任务通知员工」（`work_task_notifier_bot_id`）。在私聊里建的事，完成、
取消的通知先由建它的那个私聊的员工发。对方不在这个应用的可用范围内时发不出去：由调度员补发
一次，还不行就记进经过、告诉派活的人（见 `reach`）；之后给他发的卡先用发得到他的员工。
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks.service import feishu_user_id
from coreman.core.assistants.records import is_assistant
from coreman.core.bus import outbox
from coreman.core.chat.liveness import clock
from coreman.core.db.models import (
    Bot,
    InboundEvent,
    OutboxItem,
    Setting,
    User,
    WorkTask,
    WorkTaskEvent,
    WorkTaskWatcher,
)
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    approval,
    delivery,
    gate,
    merge_review,
    progress,
    reach,
    review_pass,
    todo,
)
from coreman.core.work_tasks.service import (
    ACCEPT,
    CLOSE_AT,
    FORWARD,
    ITEM_NOTE_MAX,
    ITEMS,
    NEEDS_ASSIGNEE,
    NEEDS_TEXT,
    OTHER,
    OWNER_KINDS,
    UNNEEDED,
    ask_to,
    bot_subtask,
    clip,
    name_of,
    options_of,
    other_label,
    owner_of,
    question_of,
    takes_words,
    watch_lines,
    why_of,
)

EVENT_KEY = "work_task_ask"
# 画在群里进展卡上的问题：按钮的任务 id 是根任务的，按问题编号找到被问的那一件。
PROGRESS_EVENT = "work_task_progress_ask"
TEXT_FIELD = "text"
NOTIFIER_SETTING = reach.NOTIFIER_SETTING
TEXT_MAX = 500
# 问题子任务 brief 的开头，后面是问的员工写的背景全文。
ASK_BRIEF_PREFIX = "[问题]\n"
# 背景多长以内直接画在卡上；再长放进折叠面板，多长以内默认展开；卡上最多画多少字
# （一个中文字 3 字节，一张卡可能有好几个问题，飞书整卡上限约 30KB）。
CONTEXT_INLINE_MAX = 300
CONTEXT_EXPANDED_MAX = 1200
CONTEXT_CARD_MAX = 2000
# 验收卡上「要你看的」、派给人的事「要你做的」最多画多少字：要照着看、照着做的场景、步骤和链接
# 都在里面，尽量整段放下。
WHOLE_CARD_MAX = 3000


def text_field(row: WorkTask) -> str:
    """这个问题的输入框在卡上的名字。"""
    return f"{TEXT_FIELD}_{row.id}"


def typed_text(selected: Any) -> str:
    """从卡片回调带回的表单值里取出填的那句话（输入框名字见 `text_field`，旧卡是 `text`）。"""
    if not isinstance(selected, dict):
        return ""
    for name, values in selected.items():
        if (name == TEXT_FIELD or str(name).startswith(f"{TEXT_FIELD}_")) and isinstance(
            values, list
        ):
            return str(values[0]) if values else ""
    return ""


def _pick_field(row: WorkTask, key: str) -> str:
    return f"pick_{row.id}_{key}"


def _note_field(row: WorkTask, key: str) -> str:
    return f"note_{row.id}_{key}"


def item_values(row: WorkTask, selected: Any) -> tuple[dict[str, str], dict[str, str]]:
    """逐条作答的表单值：每条选了哪个选项、写了什么备注（按条目 key）。"""
    picks: dict[str, str] = {}
    notes: dict[str, str] = {}
    if not isinstance(selected, dict):
        return picks, notes
    for item in (row.ask or {}).get("items") or []:
        for field, into in (
            (_pick_field(row, item["key"]), picks),
            (_note_field(row, item["key"]), notes),
        ):
            values = selected.get(field)
            if isinstance(values, list) and values and str(values[0]).strip():
                into[item["key"]] = str(values[0])
    return picks, notes


def item_elements(
    row: WorkTask, ask: dict[str, Any], *, stacked: bool = False
) -> list[dict[str, Any]]:
    """逐条作答：每条一行问题、一个下拉（默认选推荐的）、一个备注框，放进提交用的表单。

    `stacked`：下拉和备注上下放、问题只写短的那句（通知卡上，定成什么在上面已经列过）。"""
    elements: list[dict[str, Any]] = []
    for n, item in enumerate(ask.get("items") or [], start=1):
        recommended = item.get("recommended") or ""
        line = f"{n}. {item['title'] if stacked else item['question']}"
        elements.append({"tag": "div", "text": {"tag": "plain_text", "content": line}})
        select: dict[str, Any] = {
            "tag": "select_static",
            "name": _pick_field(row, item["key"]),
            "width": "fill",
            "placeholder": {"tag": "plain_text", "content": "请选择"},
            "options": [
                {
                    "text": {
                        "tag": "plain_text",
                        "content": o["label"] + ("（推荐）" if o["key"] == recommended else ""),
                    },
                    "value": o["key"],
                }
                for o in item["options"]
            ],
        }
        if recommended:
            select["initial_option"] = recommended
        note = {
            "tag": "input",
            "name": _note_field(row, item["key"]),
            "max_length": ITEM_NOTE_MAX,
            "width": "fill",
            "placeholder": {"tag": "plain_text", "content": "备注（可选）"},
        }
        elements += (
            [select, note]
            if stacked
            else [_side_by_side([select, note], weights=[1, 1], narrow="stretch")]
        )
    return elements


def task_url(base_url: str, code: str) -> str:
    return f"{base_url.rstrip('/')}/work-tasks/{code}"


def card_task_id(row: WorkTask) -> str:
    return f"personal:{row.id}"


async def sender(
    session: AsyncSession,
    row: WorkTask,
    *,
    origin_first: bool = False,
    to: uuid.UUID | None = None,
) -> Bot | None:
    """发卡片的飞书员工：和这件事有关的优先，否则用系统设置里的任务通知员工。

    `origin_first`：在 AI 员工私聊里建的事，完成、取消的通知由那位员工发，回到原来的私聊。
    `to`：私聊发给谁。前面的员工最近因为对他不可见没发到的，换发得到的（见 `reach.pick`）。
    """
    candidates = [row.assignee_bot_id, row.requester_bot_id, row.dispatcher_bot_id]
    candidates.insert(0 if origin_first else len(candidates), row.origin_bot_id)
    setting = await session.get(Setting, NOTIFIER_SETTING)
    if setting is not None and setting.value:
        try:
            candidates.append(uuid.UUID(str(setting.value)))
        except ValueError:
            pass
    found: list[Bot] = []
    for bot_id in dict.fromkeys(candidates):
        bot = await session.get(Bot, bot_id) if bot_id else None
        if bot is not None and bot.enabled and bot.platform == "feishu" and not is_assistant(bot):
            found.append(bot)
    pid = await feishu_user_id(session, to) if to is not None and found else None
    if pid:
        return await reach.pick(session, row, found, pid)
    return found[0] if found else None


def _button(
    row: WorkTask,
    ask_id: str,
    key: str,
    label: str,
    primary: bool,
    allowed: list[str] | None = None,
    on: WorkTask | None = None,
) -> dict[str, Any]:
    """`on`：按钮画在哪件事的进展卡上（根任务）；不给就是这个问题自己的卡。"""
    value: dict[str, Any] = {
        "task_id": card_task_id(on or row),
        "event_key": PROGRESS_EVENT if on is not None else EVENT_KEY,
        "level": f"{ask_id}:{key}",
    }
    if allowed:
        # 发在群里的卡：谁点了才算。网关据此当场提示别人「不是问你的」，worker 再核对一遍权限。
        value["allowed"] = allowed
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": label},
        "type": "primary" if primary else "default",
        "behaviors": [{"type": "callback", "value": value}],
    }


def _full_context(row: WorkTask, clipped: str) -> str:
    """背景全文在问题子任务的 brief 里（`[问题]\\n` 开头），旧数据没有时退回截断那份。"""
    brief = row.brief or ""
    full = (
        brief.removeprefix(ASK_BRIEF_PREFIX).strip() if brief.startswith(ASK_BRIEF_PREFIX) else ""
    )
    return full or clipped


# 员工写的话里已经是链接的、行内代码、HTML 标签都原样留着，只换裸露的地址。
_LINKISH = re.compile(
    r"```.*?(?:```|\Z)|`[^`\n]*`"
    r"|\[(?P<text>[^\[\]\n]*)\]\((?P<to>[^()\s]*(?:\([^()\s]*\)[^()\s]*)*)\)"
    r"|<(?P<auto>https?://[^<>\s]+)>|<[A-Za-z/][^<>\n]*>"
    r"|(?P<bare>https?://(?:[A-Za-z0-9\-._~:/?#@!$&*+,;=%]|\([A-Za-z0-9\-._~:/?#@!$&*+,;=%]*\))+)",
    re.DOTALL,
)
# 地址前面最近的这些符号之后、到地址为止的那几个字，就是它的标题。
_TITLE = re.compile(
    r"(?P<title>[^\n，。；、！？：:;,!?|()（）「」【】《》<>\[\]*`#—→]+"
    r"(?:（[^（）\n\[\]<>*`]*）)?)[ \t]*[：:]?[ \t]*\Z"
)
_LIST_MARK = re.compile(r"\s*(?:[-*+]|\d+[.)])\s+")
_LINK_TITLE_MAX = 30
# 只是连接或动作的字当不了标题。
_NOT_TITLES = {
    "打开",
    "访问",
    "点开",
    "进入",
    "查看",
    "链接",
    "地址",
    "或者",
    "以及",
    "http",
    "https",
}


def short_links(text: str) -> str:
    """把裸露的长地址换成「#标题」的链接，标题取地址前面那几个字；取不到的写「#链接」。"""
    out: list[str] = []
    end = 0
    for match in _LINKISH.finditer(text):
        url = match["auto"] or match["bare"] or ""
        if match["to"] and re.match(r"https?://", match["text"]):
            url = match["to"]  # 链接的文字就是地址
        if not url:
            continue
        rest = ""
        if match["bare"]:
            url = url.rstrip(".,:;!?*_~")
            rest = match["bare"][len(url) :]
        before = text[end : match.start()]
        line = before.rfind("\n") + 1
        mark = _LIST_MARK.match(before, line) if line or not end else None
        start = mark.end() if mark else line
        found = _TITLE.search(before, start)
        title = found["title"].strip() if found else ""
        if found and 2 <= len(title) <= _LINK_TITLE_MAX and title not in _NOT_TITLES:
            before = before[: found.start()]
        else:
            title = "链接"
        out += [before, f"[#{title}]({url})", rest]
        end = match.end()
    return "".join(out) + text[end:]


def _keep_list_lines(text: str) -> str:
    """飞书会吞掉列表项里的换行，几行字粘成一行：换成 `<br>`。"""
    if "```" in text:
        return text
    lines: list[str] = []
    in_item = False
    for line in text.split("\n"):
        if _LIST_MARK.match(line):
            in_item = True
        elif not line.strip() or line.lstrip().startswith(("#", ">", "|")):
            in_item = False
        elif in_item:
            lines[-1] += f"<br>{line.strip()}"
            continue
        lines.append(line)
    return "\n".join(lines)


def _cut(text: str, limit: int) -> str:
    """截到 `limit` 字以内，不把一个链接截成两半。"""
    for match in _LINKISH.finditer(text):
        if match.start() < limit < match.end() and (match["to"] or match["auto"] or match["bare"]):
            limit = match.start()
    return text[:limit].rstrip() + "…"


CUT_HINT = "（只显示前一部分，全文见任务页）"


def words_id(row: WorkTask) -> str:
    """员工写在这个问题上的那段话（背景、要看的、要做的）在卡上的编号：一个问题最多一段，整张卡
    放不下时按它找到是哪个问题的（见 `progress.fit_card`）。"""
    return f"words_{row.id}"


def context_elements(row: WorkTask, clipped: str, *, folded: bool = False) -> list[dict[str, Any]]:
    """卡上的「背景」：画全文（保留分行），不用 `ask["context"]` 那份压成一行截到 300 字的。

    不长就直接画；长了放进默认展开的折叠面板，看完能收起；特别长的才收起并只画前
    CONTEXT_CARD_MAX 字，写明全文在任务页（飞书卡片有大小上限）。`folded`：长了就收起。
    """
    text = _full_context(row, clipped)
    if len(text) <= CONTEXT_INLINE_MAX:
        lines = [line for line in short_links(text).splitlines() if line.strip()]
        lines[0] = f"背景：{lines[0]}"
        return [
            {
                "tag": "markdown",
                "element_id": words_id(row),
                "content": "\n".join(f"<font color='grey'>{line}</font>" for line in lines),
            }
        ]
    shown = text if len(text) <= CONTEXT_CARD_MAX else _cut(text, CONTEXT_CARD_MAX)
    hint = "" if shown is text else CUT_HINT
    panel = _panel(
        f"**背景**{hint}",
        [{"tag": "markdown", "content": _keep_list_lines(short_links(shown))}],
        expanded=not folded and len(text) <= CONTEXT_EXPANDED_MAX,
    )
    return [{**panel, "element_id": words_id(row)}]


def detail_elements(row: WorkTask, clipped: str, facts: list[str]) -> list[dict[str, Any]]:
    """要点已经写在上面的卡：版本、提交这些核对用的（`facts`）和员工写的背景收在按钮下面。"""
    text = _full_context(row, clipped)
    shown = text if len(text) <= CONTEXT_CARD_MAX else _cut(text, CONTEXT_CARD_MAX)
    parts = ["\n".join(facts), _keep_list_lines(short_links(shown))]
    body = [{"tag": "markdown", "content": part} for part in parts if part]
    if not body:
        return []
    hint = "" if shown is text else CUT_HINT
    return [{**_panel(f"**详情**{hint}", body, expanded=False), "element_id": words_id(row)}]


# 卡住要人处理时写明的：要他做什么、去哪做（见 agent_tools.report_stuck）。
STEPS = {"todo": "要你做", "where": "去哪做"}


def _panel(title: str, elements: list[dict[str, Any]], *, expanded: bool) -> dict[str, Any]:
    return {
        "tag": "collapsible_panel",
        "expanded": expanded,
        "header": {"title": {"tag": "markdown", "content": title}},
        "border": {"color": "grey", "corner_radius": "8px"},
        "padding": "8px",
        "elements": elements,
    }


def _whole(row: WorkTask, label: str, text: str) -> list[dict[str, Any]]:
    """要人照着看、照着做的整段话：展开着，不用先点开。"""
    more = CUT_HINT if len(text) > WHOLE_CARD_MAX else ""
    shown = _cut(text, WHOLE_CARD_MAX) if more else text
    panel = _panel(
        f"**{label}**{more}",
        [{"tag": "markdown", "content": _keep_list_lines(short_links(shown))}],
        expanded=True,
    )
    return [{**panel, "element_id": words_id(row)}]


def acceptance_elements(row: WorkTask, clipped: str) -> list[dict[str, Any]]:
    """验收卡上「要你看的」：改了什么、逐条看哪几处。"""
    return _whole(row, "要你看的", _full_context(row, clipped))


def check_elements(ask: dict[str, Any]) -> list[dict[str, Any]]:
    """验收卡上逐条照着看的：打开哪里、应该看到什么。"""
    lines = []
    for n, one in enumerate(ask["checks"], start=1):
        name = _plain(one["open"])
        where = f"[{name}]({one['url']})" if one.get("url") else name
        lines.append(f"{n}. {where} → {_plain(one['expect'])}")
    return [{"tag": "markdown", "content": "\n".join(["**照着看**", *lines])}]


def said_lines(card: dict[str, Any]) -> list[str]:
    """员工写的两句：改了什么、影响谁；哪些没测到。"""
    lines = [f"**改了什么**：{_plain(card['changes'])}"] if card.get("changes") else []
    if text := _plain(card.get("untested") or ""):
        nothing = text.rstrip("。") in _NOTHING
        lines.append(_grey("没测到的：没有") if nothing else _missing(text))
    return lines


def _missing(text: str) -> str:
    return f"<font color='orange'>**没测到**</font>：{text}"


def todo_elements(row: WorkTask) -> list[dict[str, Any]]:
    """派给人的事「要你做的」：卡在他手上时一直看得到；一句话的说明已经写在卡片开头（见 todo）。
    同事自己在网页上派的，正文是人写的：标签不当真，@ 不到人。"""
    if row.source in ("agent", "chat"):
        return _whole(row, "要你做的", row.brief) if row.brief else []
    if not row.brief or row.brief.strip() == row.summary.strip():
        return []
    return _whole(row, "要你做的", _no_tags(row.brief))


def _no_tags(text: str) -> str:
    """人写的 Markdown：标签按原样显示；图片只留链接，飞书不认外面的图片，整张卡会发不出去。"""
    return text.replace("<", "‹").replace(">", "›").replace("![", "[")


_URL = re.compile(r"https?://[^\s，。；、）)」》<>]+")


def _where_button(ask: dict[str, Any]) -> list[dict[str, Any]]:
    """卡住要人处理的：写了去哪做、里面有链接的，给一个直接打开的按钮。"""
    found = _URL.search(str((ask.get("steps") or {}).get("where") or ""))
    return [_open_button("打开要处理的地方", found[0], False)] if found else []


def plan_lines(ask: dict[str, Any]) -> list[str]:
    """点同意之前要看清的方案；只能由人做的写明为什么。"""
    if ask.get("proposal"):
        return approval.lines(ask["proposal"])
    # 他自己做的：方案照着做，不写原来打算交给谁。
    plan, steps = ask.get("doing") or {}, ask.get("steps") or {}
    names = {"action": "做什么", **{k: v for k, v in approval.FIELDS.items() if k != "action"}}
    lines = [f"{name}：{plan[key]}" for key, name in names.items() if plan.get(key)]
    # 要他做什么写在卡片开头（见 todo），这里只写去哪做。
    lines += [f"{STEPS['where']}：{steps['where']}"] if steps.get("where") else []
    if ask.get("human_only"):
        lines.append(f"目前只能由你执行：{ask['human_only']}")
    return lines


# 卡片标题里放得下这么多字；更长的在电脑上会被截断，正文里再写一遍全文。
TITLE_FITS = 30


def ask_elements(
    row: WorkTask,
    ask: dict[str, Any],
    *,
    mention: str = "",
    number: int = 0,
    allowed: list[str] | None = None,
    on: WorkTask | None = None,
    base_url: str = "",
    stages: list[dict[str, Any]] | None = None,
    titled: bool = False,
) -> list[dict[str, Any]]:
    """一个问题的那几块：点名、问题、为什么问他、选项按钮，以及带输入框的表单。

    有输入框时选项按钮和输入框放进同一个表单：选项并排，输入框旁边是给「其他」的「提交」，
    退回、拒绝的理由也写在这个输入框里。`mention` 是开头点名的那一行，
    `number` 是一张卡上有几个问题时这是第几个，`allowed` 是能回答的人的飞书 user_id
    （发在群里时才有），`on` 见 `_button`，`stages` 是画在问题下面的阶段条，
    `titled` 是问题已经写在卡片标题上。
    """
    # 要点都写成了单独几句的卡：长的背景、版本号这些收在按钮下面，一屏看得到要定什么。
    brief = in_brief(ask)
    details = detail_elements(row, ask.get("context") or "", _facts(ask)) if brief else []
    elements: list[dict[str, Any]] = []
    if mention:
        elements.append({"tag": "markdown", "content": mention})
    question = f"{number}. {question_of(ask)}" if number else question_of(ask)
    if not titled or len(question) > TITLE_FITS:
        elements.append({"tag": "div", "text": {"tag": "plain_text", "content": question}})
    elements += _replaced(ask)
    if opening := todo.lines(row, ask):
        # 里面有员工写的话、上级的标题和计划：去掉 markdown 记号，只当文字显示。
        shown = [f"**{todo.LABELS[key]}**：{_plain(text)}" for key, text in opening]
        elements.append({"tag": "markdown", "content": "\n".join(shown)})
    elif why := why_of(ask):
        elements.append({"tag": "markdown", "content": f"<font color='grey'>{why}</font>"})
    elements += stages or []
    if plan := plan_lines(ask):
        # 员工写的方案：只放进纯文本，不当 markdown 解析。
        elements.append({"tag": "div", "text": {"tag": "plain_text", "content": "\n".join(plan)}})
        elements += _where_button(ask)
    if ask.get("acceptance") is not None:
        if said := said_lines(ask):
            elements.append({"tag": "markdown", "content": "\n".join(said)})
        elements += check_elements(ask) if brief else acceptance_elements(row, ask["context"])
    elif ask.get("context") and not brief:
        # 问的员工写的背景：人看得到依据再回答，不用去任务页翻。合并卡、发布卡上写的是改了什么、
        # 有什么影响、哪些没测到，画在 PR、环境和按钮上面。
        elements += context_elements(row, ask["context"])
    elif ask.get("kind") == ACCEPT and not ask.get("proposal"):
        elements += todo_elements(row)
    if ask.get("merge"):
        elements += merge_elements(ask["merge"])
    elif ask.get("release"):
        elements += release_elements(ask["release"])
    if not brief and (seen := _watch(ask)):
        elements.append({"tag": "markdown", "content": "\n".join(seen)})
    if auto := review_pass.note(ask) or _receipt(ask):
        elements.append({"tag": "markdown", "content": f"<font color='grey'>{auto}</font>"})
    if ask.get("said"):
        # 对方写的话：只放进纯文本，不当 markdown 解析。
        elements.append({"tag": "div", "text": {"tag": "plain_text", "content": ask["said"]}})
    if ask.get("noted"):
        # 选「其他」写过的话：问题还在，写明已经收到了什么，输入框随新卡清空。
        # 人写的话只放进纯文本，不当 markdown 解析。
        elements.append(
            {
                "tag": "div",
                "text": {
                    "tag": "plain_text",
                    "content": f"已收到：{ask['noted']}",
                    "text_color": "grey",
                },
            }
        )
    options = [o for o in options_of(row, ask) if o["key"] not in NEEDS_ASSIGNEE]
    # 要选交给谁的，卡片上选不了人：打开任务页选，页面上直接展开这个选项。
    links = [
        _open_button(o["label"], f"{task_url(base_url, row.code)}?answer={o['key']}", False)
        for o in options_of(row, ask)
        if o["key"] in NEEDS_ASSIGNEE and base_url
    ]
    texted = [o for o in options if o["key"] in NEEDS_TEXT]
    words = takes_words(row, ask)
    # 派给他做的事：输入框里写什么都行，点哪个按钮就按哪个用。「提问」和它们排在一起，不放在输入框
    # 旁边：写了结果的人会顺手点旁边那个。
    doing = ask.get("kind") == ACCEPT and not ask.get("proposal") and not bot_subtask(row)
    if not texted and not words and not doing:
        buttons = [
            _button(row, ask["id"], option["key"], option["label"], i == 0, allowed, on)
            for i, option in enumerate(options)
        ]
        return elements + _choice_rows(buttons) + details

    def submit(key: str, label: str, primary: bool) -> dict[str, Any]:
        # 输入框和按钮的名字在整张卡里不能重复（飞书会拒收整张卡）：一张进展卡上可能同时
        # 画着几个问题，名字带上问题所在任务的 id。
        return {
            **_button(row, ask["id"], key, label, primary, allowed, on),
            "name": f"{key}_{row.id}",
            "form_action_type": "submit",
        }

    # 选项（通过、退回……）并排一行；输入框给「其他」，旁边是「提交」。退回、拒绝要写的理由
    # 也写在这个输入框里，所以选项按钮和输入框放进同一个表单。
    first_plain = next((o["key"] for o in options if o["key"] not in NEEDS_TEXT), "")
    if ask.get("kind") in OWNER_KINDS:
        first_plain = ""  # 我自己做、取消任务都不是默认该点的
    choices = [submit(o["key"], o["label"], o["key"] == first_plain) for o in options]
    reasons = "、".join(o["label"] for o in texted)
    hint = f"{reasons}理由，或其他意见" if texted else "其他意见"
    if ask.get("kind") == ACCEPT and not ask.get("proposal"):
        hint = "结果说明，或不做的理由"
        if doing and words:
            hint = "结果说明、要问的，或不做的理由"
            choices.append(submit(OTHER, "提问", False))
    if ask.get("kind") == "handle" and texted:
        hint = "补充，或不做的理由"
    if ask.get("acceptance") is not None:
        hint = "哪里不对"
    if ask.get("kind") in OWNER_KINDS:
        hint = f"选「{reasons}」时写给对方的话" if texted else "说明（可选）"
    # 和「提交」同一行时格子窄，提示写长了手机上会被截断。
    entry = _entry(row, hint)
    aside = {f"{key}_{row.id}" for key in ("decline", UNNEEDED, OTHER)}
    if any(o["key"] == UNNEEDED for o in options):
        # 做的和不做的分两行：不做的几个字都短，手机上两个一行。
        body = [
            *_option_rows([b for b in choices if b["name"] not in aside]),
            _side_by_side([b for b in choices if b["name"] in aside], narrow="bisect"),
        ]
    else:
        body = _choice_rows(choices)
    if ask.get("items"):
        # 逐条作答：每条的下拉和备注在上，补充的话和提交按钮在下。
        entry["placeholder"]["content"] = "补充（可选）"
        body = [*item_elements(row, ask), entry, *body]
        if ask.get("other"):
            body += _option_rows([submit(OTHER, "只回一句话", False)])
        elements.append({"tag": "form", "name": f"work_task_{row.id}", "elements": body})
        return elements + details
    if words and not doing:
        label = {"其他": "提交", "有话要问": "提问"}.get(other_label(row, ask), "有问题")
        body.append(_side_by_side([entry, submit(OTHER, label, False)], weights=[3, 1]))
    elif ask.get("kind") in OWNER_KINDS:
        body.insert(0, entry)
    else:
        body.append(entry)
    if ask.get("follow"):
        from coreman.core.work_tasks import aftercare  # aftercare 引用本模块

        body = [*aftercare.choose_elements(row, ask["follow"]), *body]
    elements.append({"tag": "form", "name": f"work_task_{row.id}", "elements": body})
    if links:
        elements.append(_side_by_side(links))
    return elements + details


def _replaced(ask: dict[str, Any]) -> list[dict[str, Any]]:
    """这张代替了哪张、改了什么、哪几条没变。员工写的话，只放进纯文本。"""
    swap = ask.get("replaces")
    if not swap:
        return []
    text = f"代替 {'、'.join(swap['codes'])}，改了：{swap['note']}"
    if swap["same"]:
        text += f"\n第 {'、'.join(map(str, swap['same']))} 条和之前一样"
    return [{"tag": "div", "text": {"tag": "plain_text", "content": text}}]


def _receipt(ask: dict[str, Any]) -> str:
    """他什么时候点的「收到」；说不用做的，到什么时候没回应就自动关闭。"""
    now = utcnow()
    if raw := ask.get("received_at"):
        return f"已收到 {clock(datetime.fromisoformat(raw), now)}"
    if raw := ask.get(CLOSE_AT):
        at = datetime.fromisoformat(raw)
        return f"到 {clock(at, at - timedelta(days=1))} 还没回应就自动关闭"
    return ""


def in_brief(ask: dict[str, Any]) -> bool:
    """合并、发布每一项都写了改了什么和哪些没测到，验收写了逐条看哪里的。"""
    if ask.get("acceptance") is not None:
        return bool(ask.get("checks"))
    asked = ask.get("merge") or ask.get("release")
    if not asked:
        return False
    return all(card.get("changes") and card.get("untested") for card in merge_review.each(asked))


def _watch(ask: dict[str, Any]) -> list[str]:
    """上线后盯什么，是员工写的字。"""
    return [f"**{one['label']}**：{_plain(one['text'])}" for one in watch_lines(ask)]


def _facts(ask: dict[str, Any]) -> list[str]:
    """核对用的：每个 PR 的标题和提交、要发的版本和线上现在的版本、上线后盯什么。"""
    lines = []
    if merge := ask.get("merge"):
        cards = merge_review.each(merge)
        for card, name in zip(cards, merge_review.names(cards), strict=True):
            head = str(card.get("head") or "")[:7]
            title = _plain(str(card.get("title") or "PR"))
            lines.append(
                f"[{name}]({card['pr_url']}) {title}" + (f"　提交 `{head}`" if head else "")
            )
    elif release := ask.get("release"):
        for card in merge_review.each(release):
            online = (card.get("plan") or {}).get("online")
            now = f"，线上现在是 `{online}`" if online else ""
            lines.append(f"{_target(card)}{now}")
    return lines + _watch(ask)


def _choice_rows(buttons: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """要他点的选项占满一行；「该问别人」不是答复，单独放在下面、只画成文字。"""
    aside = [b for b in buttons if b["text"]["content"] == FORWARD["label"]]
    main = [b for b in buttons if b not in aside]
    if not main:
        return _option_rows(aside) if aside else []
    for button in aside:
        button.update({"type": "text", "size": "small"})
    return [*_option_rows(main), *aside]


def _entry(row: WorkTask, hint: str) -> dict[str, Any]:
    """写话的输入框。撑满所在的那一格：默认宽度在电脑上只占半行，和右边的按钮之间空一大截。"""
    return {
        "tag": "input",
        "name": text_field(row),
        "max_length": TEXT_MAX,
        "width": "fill",
        "placeholder": {"tag": "plain_text", "content": hint},
    }


# 一行并排几个按钮时，每个按钮最多放几个字，放不下飞书会截成省略号。NARROW 按窄屏手机实测：
# 两个一行放得下 4 个字，三个一行只放得下 2 个字。WIDE 是电脑上的宽度。
NARROW_LABEL_MAX = {2: 4, 3: 2}
WIDE_LABEL_MAX = {2: 12, 3: 8, 4: 6}


def _label_width(button: dict[str, Any]) -> float:
    """按钮上的字有多宽：汉字算一个，字母数字算半个。"""
    return sum(1.0 if ord(c) > 0x2E7F else 0.5 for c in str(button["text"]["content"]))


def _open_button(label: str, url: str, primary: bool) -> dict[str, Any]:
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": label},
        "type": "primary" if primary else "default",
        "behaviors": [{"type": "open_url", "default_url": url}],
    }


def _grey(text: str) -> str:
    return f"<font color='grey'>{text}</font>"


def _changed(merge: dict[str, Any]) -> list[str]:
    """他同意过、现在要重新看的：之后变了哪几个文件。"""
    return [f"**上次同意之后**：{_plain(merge['changed'])}"] if merge.get("changed") else []


def _tables(merge: dict[str, Any]) -> list[str]:
    """合并卡上这个 PR 有没有表结构改动，没能核对的也写明。"""
    if files := merge.get("migrations"):
        shown = "、".join(_plain(str(file)) for file in files[:5])
        more = f" 等 {len(files)} 个文件" if len(files) > 5 else ""
        return [f"**含表结构改动**：{shown}{more}。这次只合并，发布另外问"]
    return [_grey("没能核对有没有表结构改动")] if merge.get("migrations_unknown") else []


def _money(merge: dict[str, Any]) -> list[str]:
    """合并卡上这个 PR 涉及的钱、价格或预约报价：员工发卡时写的一句。"""
    if note := merge.get("money"):
        only = "。这次只合并，上线另外问" if merge.get("held") else ""
        return [f"**涉及钱、价格**：{_plain(note)}{only}"]
    return []


def notices(merge: dict[str, Any]) -> list[str]:
    """合并卡上专门写给放行人看的，一样一行；在 GitHub 上看不到，或要他单独留意。"""
    return [
        *_changed(merge),
        *_tables(merge),
        *_money(merge),
        *([_waived(merge["waived"])] if merge.get("waived") else []),
        *([_disputed(merge["disputed"])] if merge.get("disputed") else []),
    ]


def _held(cards: list[dict[str, Any]]) -> list[str]:
    """这张卡上先只合并、不发布的（见 `ship.hold_back`）。"""
    lines = []
    for card in cards:
        held = card.get("held") or {}
        if held.get("why") == "wait":
            lines.append(f"{held['repo']} 先只合并，不上线：{_plain(held['wait'])}")
        if held.get("why") == "with":
            after = "、".join(held["after"])
            lines.append(f"{held['repo']} 先只合并，等 {after} 发正式时一起发")
    return list(dict.fromkeys(lines))


def schema_text(release: dict[str, Any], *, shown: int = 10) -> str:
    """这次发布会执行哪几个 PR 的表结构改动、影响哪个环境；没有是空的，没能核对的写明。"""
    schema = release.get("schema") or {}
    prs, lines = schema.get("prs") or [], []
    if prs:
        named = "、".join(
            f"[#{pr['number']}]({pr['url']}) {_plain(str(pr.get('title') or ''))}".rstrip()
            for pr in prs[:shown]
        )
        more = f" 等 {len(prs)} 个 PR" if len(prs) > shown else ""
        env = release["env"]
        lines.append(f"**含表结构改动，影响 `{env}` 环境**：{named}{more}")
        lines.append(
            "点同意后，发布时一起执行"
            if release.get("migrate")
            else "**平台发布时不会执行表结构改动，要先由人执行**"
        )
    if schema.get("unknown"):
        lines.append(_grey(f"没能核对{'还' if prs else '这次'}有没有别的表结构改动"))
    return "\n".join(lines)


def _heads_up(release: dict[str, Any], among: int = 1) -> list[str]:
    """发布前要他看到的：主干构建没过、表结构改动。`among`：这张卡上有几个，平分能列的行数。"""
    broken = (release.get("broken") or {}).get("note")
    lines = [f"**{broken}**。点同意就带着它发"] if broken else []
    if release.get("retest"):
        lines.append(f"**{_plain(release['retest'])}**。点同意就直接上线")
    return [*lines, *([text] if (text := schema_text(release, shown=max(1, 10 // among))) else [])]


def _box(
    content: str, *, background: str = "default", border: str = "grey", icon: str = ""
) -> dict[str, Any]:
    """带边框的一块文字。圆角底色只有交互容器支持，没有交互也要写空的 behaviors。"""
    text: dict[str, Any] = {"tag": "markdown", "content": content}
    if icon:
        text["icon"] = {"tag": "standard_icon", "token": icon, "color": "orange"}
    return {
        "tag": "interactive_container",
        "behaviors": [],
        "background_style": background,
        "has_border": True,
        "border_color": border,
        "corner_radius": "8px",
        "padding": "8px 12px 8px 12px",
        "elements": [text],
    }


# 员工写「都测到了」的几种写法。
_NOTHING = {"没有", "无", "都测到了", "没有没测到的"}


def _untested(card: dict[str, Any]) -> list[dict[str, Any]]:
    """哪些没测到：员工写的，单独一块提示；都测到了的只留一行灰字。"""
    text = _plain(card.get("untested") or "")
    if not text:
        return []
    if text.rstrip("。") in _NOTHING:
        return [{"tag": "markdown", "content": _grey("没测到的：没有")}]
    return [
        _box(
            f"**没测到**：{text}",
            background="orange-50",
            border="orange-200",
            icon="warning_outlined",
        )
    ]


def merge_elements(merge: dict[str, Any]) -> list[dict[str, Any]]:
    """合并卡上要人先看的：PR（平台读到的标题和提交）、这个分支的测试环境和评审报告。"""
    cards = merge_review.each(merge)
    if len(cards) > 1:
        return _merges_elements(cards)
    return [*_merge_elements(merge), *_untested(merge)]


def _merge_elements(merge: dict[str, Any]) -> list[dict[str, Any]]:
    title = merge.get("title") or "PR"
    head = str(merge.get("head") or "")[:7]
    line = f"**合并前请先看**：[{title}]({merge['pr_url']})" + (f"　提交 `{head}`" if head else "")
    if merge.get("changes") and merge.get("untested"):
        line = said_lines(merge)[0]  # 标题和提交收在详情里
    elif merge.get("changes"):
        line += f"\n{_plain(merge['changes'])}"
    if merge.get("light"):
        return _light_elements(merge, line)
    buttons = [
        _open_button("看 PR", merge["pr_url"], False),
        _open_button("打开分支测试环境", merge["preview_url"], True),
    ]
    # 加评审报告之前发出的合并卡没有报告链接。
    if merge.get("report_url"):
        buttons.append(_open_button("看评审报告", merge["report_url"], False))
    # 三个按钮在手机上挤一行会截字，窄屏改成一个一行。
    narrow = "stretch" if len(buttons) > 2 else "none"
    elements = [
        *({"tag": "markdown", "content": text} for text in _accepted(merge)),
        {"tag": "markdown", "content": line},
        _side_by_side(buttons, narrow=narrow),
    ]
    if merge.get("report_note"):
        # 报告不是当前提交的，但之后只同步了主干或只改了测试：写明报告基于哪个提交。
        elements.append(
            {"tag": "markdown", "content": f"<font color='grey'>{merge['report_note']}</font>"}
        )
    elements += [{"tag": "markdown", "content": line} for line in notices(merge)]
    elements += [{"tag": "markdown", "content": f"**{line}**"} for line in _held([merge])]
    return elements + _then_release(merge)


def _accepted(merge: dict[str, Any]) -> list[str]:
    """谁在什么时候验收通过的：平台按验收记录写，不用再问员工。"""
    passed = [
        f"{_plain(one['who'])} {clock(at, at - timedelta(days=1))}"
        for one in merge.get("accepted") or []
        if (at := datetime.fromisoformat(one["at"]))
    ]
    return [f"**已验收**：{'、'.join(passed)} 通过"] if passed else []


def _waived(why: str) -> str:
    """员工自己定的免验收：点同意的人要知道没有人看过，理由是员工写的。"""
    return f"**这次没有人验收**，理由是：{_plain(why)}"


def _disputed(wrong: str) -> str:
    """有人验收时说有问题、还没复验通过：点同意的人（需求负责人）要知道是替他们定。"""
    return f"**有人验收时说有问题，还没有复验通过**：{_plain(wrong)}"


def _then_release(merge: dict[str, Any]) -> list[dict[str, Any]]:
    """合并后接着发布的：会一起带上哪些、要留意什么。做到哪一步写在卡片开头（见 todo）。"""
    release = merge.get("release")
    if not release:
        return []
    elements: list[dict[str, Any]] = []
    if release.get("plan"):
        elements.append({"tag": "markdown", "content": plan_text(release["plan"], besides=True)})
    return elements + [{"tag": "markdown", "content": line} for line in _heads_up(release)]


def _env(release: dict[str, Any]) -> str:
    """要发的环境；登记的最后一个写明是正式环境。"""
    return f"`{release['env']}`" + ("（正式环境）" if release.get("last") else "")


def _not_main(into: str) -> str:
    return f"<font color='grey'>合进 `{into}`，不是主干：合并后不会上线</font>"


def _merges_elements(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """一张卡上问几个 PR 的合并：按要做的顺序一个一段；预览、报告都一样的只放一个按钮。"""
    links = {"preview_url": "分支测试环境", "report_url": "评审报告"}
    shared = {key: url for key in links if (url := _same(cards, key))}
    elements: list[dict[str, Any]] = [
        {"tag": "markdown", "content": f"**合并前请先看**：{len(cards)} 个 PR，按这个顺序"}
    ]
    plans = sum(1 for card in cards if (card.get("release") or {}).get("plan"))
    for n, (card, name) in enumerate(zip(cards, merge_review.names(cards), strict=True), start=1):
        title, head = _plain(str(card.get("title") or "PR")), str(card.get("head") or "")[:7]
        lines = [
            f"**{n}. {name}**　[{title}]({card['pr_url']})" + (f"　提交 `{head}`" if head else "")
        ]
        if card.get("changes"):
            lines = [f"**{n}. {_plain(card['changes'])}**"]
            lines += said_lines({"untested": card.get("untested")})
        mine = [
            f"[{links[key]}]({card[key]})" for key in links if card.get(key) and key not in shared
        ]
        if card.get("changes"):
            mine.insert(0, f"[{name}]({card['pr_url']})")
        lines += _accepted(card)
        if mine:
            lines.append("　".join(mine))
        if card.get("merged"):
            lines.append("<font color='grey'>已经合并，只差发布</font>")
        if card.get("report_note"):
            lines.append(f"<font color='grey'>{card['report_note']}</font>")
        if card.get("into"):
            lines.append(_not_main(card["into"]))
        lines += notices(card)
        if plan := (card.get("release") or {}).get("plan"):
            lines.append(plan_text(plan, besides=True, shown=PLAN_LINES // plans))
        lines += _heads_up(card.get("release") or {}, len(cards))
        text = "\n".join(lines)
        elements.append(_box(text) if card.get("changes") else {"tag": "markdown", "content": text})
    buttons = [
        _open_button(f"{word}{links[key]}", shared[key], key == "preview_url")
        for key, word in (("preview_url", "打开"), ("report_url", "看"))
        if key in shared
    ]
    if buttons:
        elements.append(_side_by_side(buttons, narrow="stretch"))
    return [
        *elements,
        *({"tag": "markdown", "content": f"**{line}**"} for line in _held(cards)),
    ]


def _same(cards: list[dict[str, Any]], key: str) -> str:
    """每一项的这个链接都是同一个时返回它。"""
    urls = {str(card.get(key) or "") for card in cards}
    return urls.pop() if len(urls) == 1 else ""


def _light_elements(merge: dict[str, Any], line: str) -> list[dict[str, Any]]:
    """轻量通道的 diff 卡：平台从 GitHub 读的 diff 直接放在卡上，看完就能拍板。"""
    files = len(merge.get("files") or [])
    summary = (
        f"<font color='grey'>轻量通道：改了 {merge.get('lines', 0)} 行、{files} 个文件，"
        "diff 由平台从 GitHub 读取；同意同时算验收</font>"
    )
    # diff 里的 ``` 会提前结束代码块，换成形近字符。
    patch = str(merge.get("patch") or "").replace("```", "ˋˋˋ")
    buttons = [_open_button("看 PR", merge["pr_url"], False)]
    if merge.get("preview_url"):
        buttons.append(_open_button("打开预览", merge["preview_url"], False))
    return [
        {"tag": "markdown", "content": line},
        {"tag": "markdown", "content": summary},
        {"tag": "markdown", "content": f"```diff\n{patch}\n```"},
        _side_by_side(buttons),
        *({"tag": "markdown", "content": line} for line in _money(merge)),
        *_then_release(merge),
    ]


def release_elements(release: dict[str, Any]) -> list[dict[str, Any]]:
    """发布卡上要人先看的：发哪个仓库、发到哪个环境（哪个版本），和测试报告。"""
    if release.get("more"):
        return _releases_elements(merge_review.each(release))
    verb = "上线" if release.get("last") else "发布"
    brief = bool(release.get("changes") and release.get("untested"))
    line = f"**{verb}**：{_target(release, brief=brief)}"
    elements: list[dict[str, Any]] = []
    if release.get("changes"):
        elements.append({"tag": "markdown", "content": said_lines(release)[0]})
    elements += _untested(release)
    elements += [{"tag": "markdown", "content": text} for text in (line, *_heads_up(release))]
    if release.get("evidence"):
        elements.append({"tag": "markdown", "content": _evidence(release["evidence"])})
    if release.get("plan"):
        elements.append({"tag": "markdown", "content": plan_text(release["plan"], brief=brief)})
    if release.get("report_url"):
        elements.append(_side_by_side([_open_button("看测试报告", release["report_url"], False)]))
    return elements


def _evidence(text: str) -> str:
    """平台看着线上已经包含、调度员查到其实没有：写明依据，点的人自己判断。"""
    return f"平台的发布记录可能不准，查到线上还没有这次改动：{_plain(text)}"


def _target(release: dict[str, Any], *, brief: bool = False) -> str:
    """`brief`：版本号收在详情里。"""
    tag = f"，版本 `{release['tag']}`" if release.get("tag") and not brief else ""
    name = f"{release['owner']}/{release['repo']}"
    return f"[{name}]({release['repo_url']}) → {_env(release)}{tag}"


def _releases_elements(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """一张卡上问几个仓库的发布：按要做的顺序一个仓库一段。"""
    report = _same(cards, "report_url")
    elements: list[dict[str, Any]] = [
        {"tag": "markdown", "content": f"**发布**：{len(cards)} 个仓库，按这个顺序"}
    ]
    for n, card in enumerate(cards, start=1):
        brief = bool(card.get("changes") and card.get("untested"))
        lines = [f"**{n}.** {_target(card, brief=brief)}", *said_lines(card)]
        lines += _heads_up(card, len(cards))
        if card.get("report_url") and not report:
            lines.append(f"[测试报告]({card['report_url']})")
        if card.get("evidence"):
            lines.append(_evidence(card["evidence"]))
        if card.get("plan"):
            lines.append(plan_text(card["plan"], shown=PLAN_LINES // len(cards), brief=brief))
        elements.append({"tag": "markdown", "content": "\n".join(lines)})
    if report:
        elements.append(_side_by_side([_open_button("看测试报告", report, False)]))
    return elements


# 别人写的文字放进 markdown：去掉会被当成链接、加粗、标签的记号。
_MARKUP = str.maketrans({"[": "【", "]": "】", "<": "‹", ">": "›", "*": "＊", "`": "ˋ", "_": "＿"})


def _plain(text: str) -> str:
    return " ".join(text.split()).translate(_MARKUP)


# 一张卡上最多列这么多行一起上线的改动，几个仓库的平分。
PLAN_LINES = 30


# PR 标题开头的 `fix(mq):`、`feat!:`，看卡的人用不上。
_PREFIX = re.compile(r"^[a-z]+(?:\([^)]*\))?!?[:：]\s*(?=\S)")


def _pr_lines(prs: list[dict[str, Any]], total: int) -> list[str]:
    lines = []
    for pr in prs:
        # PR 标题是别人写的：去掉 markdown 记号，只当文字显示。
        title = _PREFIX.sub("", _plain(str(pr.get("title") or "")))
        number = f"[#{pr['number']}]({pr['url']})" if pr.get("url") else f"#{pr['number']}"
        by = f"（{_plain(str(pr['by']))}）" if pr.get("by") else ""
        untested = "　**还没在测试环境复测通过**" if pr.get("untested") else ""
        lines.append(f"- {number} {title}{by}{untested}")
    if total > len(prs):
        lines.append(f"- 还有 {total - len(prs)} 个没列出")
    return lines


def plan_text(
    plan: dict[str, Any], *, besides: bool = False, shown: int = PLAN_LINES, brief: bool = False
) -> str:
    """「这次会一起上线哪些 PR」：平台发卡前查的，人点同意前就看得到带上了什么。`besides`：在合并
    卡上，除了要合并的还有哪些；`shown`：最多列几个；`brief`：版本号收在详情里。"""
    if plan.get("error"):
        return f"<font color='grey'>没查到这次会一起上线哪些 PR：{_plain(plan['error'])}</font>"
    if plan.get("unknown"):
        return f"<font color='grey'>列不出这次会一起上线哪些 PR：{_plain(plan['unknown'])}</font>"
    span = ""
    if plan.get("online") and plan.get("target") and not brief:
        span = f"（线上 `{plan['online']}` → `{plan['target']}`）"
    count, others = int(plan.get("count") or 0), int(plan.get("others_count") or 0)
    back = int(plan.get("rolled_back_count") or 0)
    gone = plan.get("rolled_back_commits")
    lines: list[str] = []
    if gone:
        lines.append(f"**注意：会撤下线上已有的 {gone} 个提交**{span}，查不到对应的 PR")
    if back:
        what = "线上有的、要发的版本里没有" if count or others else "这是回滚"
        lines.append(f"**注意：{what}**{span}，会撤下 {back} 个 PR：")
        lines += _pr_lines((plan.get("rolled_back") or [])[:shown], back)
    if count:
        what = "除了这次的改动，还会" if besides else "这次会"
        lines.append(f"**{what}一起上线 {count} 个 PR**{'' if back or gone else span}：")
        lines += _pr_lines((plan.get("prs") or [])[:shown], count)
    elif not back and not others and not gone:
        lines.append(
            "除了这次的改动，没有别的一起上线"
            if besides
            else f"**一起上线的 PR**：没有，要发的版本和线上一样{span}"
        )
    if others:
        commits = "、".join(f"`{sha}`" for sha in (plan.get("others") or [])[:5])
        lines.append(
            f"另有 {others} 个提交看不出是哪个 PR 的：{commits}{' 等' if others > 5 else ''}"
        )
    if plan.get("incomplete"):
        lines.append("<font color='grey'>改动太多，没有列全</font>")
    if plan.get("unrecorded"):
        lines.append("<font color='grey'>线上之后还有没留发布记录的运行，实际线上可能更新</font>")
    return "\n".join(lines)


def _option_rows(buttons: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """选项按钮怎么排：每一行都撑满卡片宽度，字不能被截断。

    手机上也放得下的并排一行（四个短的排成两行两个）；只有电脑上放得下的，电脑上并排、
    手机上自动变成一个一行；电脑上也放不下的一个一行。
    """
    count = len(buttons)
    widest = max((_label_width(b) for b in buttons), default=0.0)
    if count in NARROW_LABEL_MAX and widest <= NARROW_LABEL_MAX[count]:
        return [_side_by_side(buttons, narrow="none")]
    if count == 4 and widest <= NARROW_LABEL_MAX[2]:
        return [_side_by_side(buttons, narrow="bisect")]
    if count in WIDE_LABEL_MAX and widest <= WIDE_LABEL_MAX[count]:
        return [_side_by_side(buttons, narrow="stretch")]
    for button in buttons:
        button["width"] = "fill"
    return buttons


def _side_by_side(
    cells: list[dict[str, Any]], weights: list[int] | None = None, *, narrow: str = "none"
) -> dict[str, Any]:
    """几块并排成一行，不给 `weights` 时等宽。

    `narrow` 是窄屏上怎么办（飞书的 flex_mode）：`none` 仍然一行，`bisect` 两个一行，
    `stretch` 一个一行。
    """
    for cell in cells:
        if cell.get("tag") == "button":
            cell["width"] = "fill"
    return {
        "tag": "column_set",
        "flex_mode": narrow,
        "horizontal_spacing": "8px",
        "columns": [
            {
                "tag": "column",
                "width": "weighted",
                "weight": (weights or [1] * len(cells))[n],
                "vertical_align": "center",
                "elements": [cell],
            }
            for n, cell in enumerate(cells)
        ],
    }


def ask_card(
    row: WorkTask, ask: dict[str, Any], base_url: str, *, root: WorkTask | None = None
) -> dict[str, Any]:
    """发到被问的人私聊的那张卡：标题就是要定的事，是哪件任务的写在下面。"""
    elements = ask_elements(row, ask, base_url=base_url, titled=True)
    elements.append(
        {"tag": "markdown", "content": f"[在任务页查看 {row.code}]({task_url(base_url, row.code)})"}
    )
    card = {
        "schema": "2.0",
        "task_id": card_task_id(row),
        "header": {
            "template": "blue",
            "title": {"tag": "plain_text", "content": clip(question_of(ask), 60)},
            "subtitle": {
                "tag": "plain_text",
                "content": clip(f"{row.code} {(root or row).title}", 60),
            },
        },
        "body": {"elements": elements},
    }
    return progress.fit_card(card, row, base_url, [("", row, ask)])


def notice_card(
    row: WorkTask,
    ask: dict[str, Any],
    base_url: str,
    *,
    root: WorkTask,
    by: str,
    mention: str = "",
    allowed: list[str] | None = None,
) -> dict[str, Any]:
    """调度员先定下、发给他看的那张卡：定了什么、依据什么，不用回复；要改的展开「改一下」。

    `by` 是发卡的调度员；发在群里时 `mention` 点他的名、`allowed` 见 `answerers`。"""
    items = ask["items"]
    decided = [
        (f"{n}. " if len(items) > 1 else "")
        + f"{_plain(item['title'])} → **{_plain(item['decision'])}**，依据：{_plain(item['basis'])}"
        for n, item in enumerate(items, start=1)
    ]
    submit = {
        **_button(row, ask["id"], ITEMS, "提交修改", True, allowed),
        "name": f"{ITEMS}_{row.id}",
        "form_action_type": "submit",
    }
    fields = [*item_elements(row, ask, stacked=True), _entry(row, "补充（可选）"), submit]
    link = f"[在任务页查看 {row.code}]({task_url(base_url, row.code)})"
    hint = f"<font color='grey'>不用回复。要改的点「改一下」，或者跟{_plain(by)}说</font>"
    card = {
        "schema": "2.0",
        "task_id": card_task_id(row),
        "header": {
            "template": "wathet",
            "title": {"tag": "plain_text", "content": f"先这样定了，不用回复：{ask['question']}"},
            "subtitle": {"tag": "plain_text", "content": clip(f"{root.code} {root.title}", 60)},
        },
        "body": {
            "elements": [
                {"tag": "markdown", "content": f"{mention} 先按推荐定了，正接着往下做：".strip()},
                *_replaced(ask),
                {"tag": "markdown", "content": "\n".join(decided)},
                *context_elements(row, ask["context"], folded=True),
                {
                    "tag": "form",
                    "name": f"work_task_{row.id}",
                    "elements": [_panel("**改一下**", fields, expanded=False)],
                },
                {"tag": "markdown", "content": f"{hint}　{link}"},
            ]
        },
    }
    return progress.fit_card(card, row, base_url, [(mention, row, ask)])


def result_card(
    row: WorkTask,
    line: str,
    base_url: str,
    *,
    rich: bool = False,
    links: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """`rich`：`line` 是 markdown（例如带 `<local_datetime>` 按看卡人时区显示的时间）。
    `links`：交付时附的产出（title、url），一条一行。"""
    text = (
        {"tag": "markdown", "content": line}
        if rich
        else {"tag": "div", "text": {"tag": "plain_text", "content": line}}
    )
    return {
        "schema": "2.0",
        "header": {
            "template": "grey",
            "title": {"tag": "plain_text", "content": clip(f"{row.code} {row.title}", 60)},
        },
        "body": {
            "elements": [
                text,
                *(
                    {"tag": "markdown", "content": f"[{_plain(str(a['title']))}]({a['url']})"}
                    for a in links or []
                ),
                {
                    "tag": "markdown",
                    "content": f"[在任务页查看 {row.code}]({task_url(base_url, row.code)})",
                },
            ]
        },
    }


# 告诉负责人子任务有了结果的那张卡上的按钮：和他手上那张卡的「交给 AI 接着做」一样。
RESUME_AI = "resume_ai"


def child_card(parent: WorkTask, child: WorkTask, said: str, base_url: str) -> dict[str, Any]:
    """整件事由他负责之后，还在继续的子任务有了结果（见 handover.tell_holder）。"""
    card = result_card(child, said, base_url)
    ask = parent.ask or {}
    card["task_id"] = card_task_id(parent)
    card["header"]["template"] = "blue"
    line = f"「{clip(parent.title, 40)}」现在由你负责，这件子任务有了结果"
    card["body"]["elements"].insert(
        0, {"tag": "div", "text": {"tag": "plain_text", "content": line}}
    )
    buttons = [_open_button("看整件事", task_url(base_url, parent.code), True)]
    if ask.get("kind") == ACCEPT and (ask.get("helper") or {}).get("resume"):
        buttons.insert(0, _button(parent, ask["id"], RESUME_AI, "交给 AI 接着做", False))
    card["body"]["elements"] += _option_rows(buttons)
    return card


def _ask_key(row: WorkTask, ask_id: str) -> str:
    return _key_of(row.id, ask_id)


def _key_of(row_id: int, ask_id: str) -> str:
    return f"work-task:{row_id}:ask:{ask_id}"


async def _sent_card(session: AsyncSession, key: str) -> tuple[OutboxItem, str] | None:
    """私聊发出去的那张卡和它的消息编号；没发出去是空。原来那张没送到、由调度员补发的，
    是补发的那张。"""
    sent = await session.scalar(
        select(OutboxItem).where(
            OutboxItem.dedupe_key.in_((key, key + reach.RESENT)), OutboxItem.status == "sent"
        )
    )
    message_id = (sent.payload or {}).get("_feishu_message_id") if sent else None
    return (sent, str(message_id)) if sent is not None and message_id else None


async def group_mention(
    session: AsyncSession, root: WorkTask, bot_id: uuid.UUID, user_id: uuid.UUID
) -> tuple[str, list[str]] | None:
    """在这件事的来源群里点名一个人：返回点名用的那一段和他的飞书 user_id；他不在群里返回 None。

    `bot_id` 是发卡的员工（它收得到群里所有人的消息）：被问的人在它这里的 open_id 从入站记录里
    取。他没在这个群说过话（可能不在群里）就不在群里问他。只认带 open_id 的记录：任务开工、
    续做时平台写的合成事件也记在这个群和这个人名下，但没有 open_id，不能拿最新的一条当准。
    """
    pid = await feishu_user_id(session, user_id)
    if not pid:
        return None
    spoke = (
        InboundEvent.bot_id == bot_id,
        InboundEvent.chat_id == root.chat_id,
        InboundEvent.sender_platform_user_id == pid,
    )
    open_id = await session.scalar(
        select(InboundEvent.sender_open_id)
        .where(*spoke, InboundEvent.sender_open_id.is_not(None))
        .order_by(InboundEvent.id.desc())
        .limit(1)
    )
    if open_id is None and (
        await session.scalar(select(InboundEvent.id).where(*spoke).limit(1)) is None
    ):
        # 调度员自己建的任务群：人是它拉进来的，问题照样画在群里（不私聊），
        # 「等你处理」消息流卡片负责提醒他（见 nudges）。
        built = await session.scalar(
            select(WorkTaskEvent.id)
            .where(
                WorkTaskEvent.work_task_id.in_(delivery.batches(root)),
                WorkTaskEvent.kind == "comment",
                WorkTaskEvent.agent_detail["chat_id"].astext == root.chat_id,
            )
            .limit(1)
        )
        if built is None:
            return None
    person = await session.get(User, user_id)
    return (f"<at id={open_id}></at>" if open_id else f"**{name_of(person)}**"), [pid]


async def answerers(
    session: AsyncSession, ask: dict[str, Any], people: list[str], principal: str | None
) -> list[str]:
    """群里的卡上谁点了算数，飞书 user_id：被问的人、能代答的代表人，再是放行名单里的人和合并前
    能拍板的负责人（和 service.can_answer 一致，管理员代答去任务页）。网关按它当场拦下别人。"""
    out = [*people, *([principal] if principal else [])]
    for uid in [*gate.approvers(ask), *(ask.get("deciders") or [])]:
        if pid := await feishu_user_id(session, uuid.UUID(str(uid))):
            out.append(pid)
    return list(dict.fromkeys(out))


async def _send_notice(
    session: AsyncSession, row: WorkTask, ask: dict[str, Any], base_url: str
) -> None:
    """先定下的事发给他看：他在这件事的群里就发在群里点他的名，不在群里发私聊。"""
    to = uuid.UUID(ask["to_user_id"])
    root = await session.get(WorkTask, row.root_id)
    assert root is not None
    sent_by = progress.sender_id(root)
    found = (
        await group_mention(session, root, sent_by, to)
        if sent_by is not None and progress.group_root(root)
        else None
    )
    if found is not None and sent_by is not None:
        bot = await session.get(Bot, sent_by)
        mention, people = found
        principal = (
            await feishu_user_id(session, root.principal_user_id)
            if root.principal_user_id
            else None
        )
        allowed = await answerers(session, ask, people, principal)
        target, marker = {"chat_id": root.chat_id}, {}
    else:
        bot, pid = await sender(session, row, to=to), await feishu_user_id(session, to)
        mention, allowed, target = "", [], {"user_id": pid}
        marker = reach.mark([row], to, ask_id=ask["id"])
        if not pid:
            return
    if bot is None:
        return
    card = notice_card(row, ask, base_url, root=root, by=bot.name, mention=mention, allowed=allowed)
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key=_ask_key(row, ask["id"]),
        target=target,
        payload={"card": card, "_fallback": progress.link_card(row, base_url), **marker},
    )


async def _root(session: AsyncSession, row: WorkTask) -> WorkTask | None:
    return await session.get(WorkTask, row.root_id) if row.root_id else None


async def _send_ask(session: AsyncSession, row: WorkTask, base_url: str) -> None:
    ask = row.ask or {}
    if ask.get("notice"):
        await _send_notice(session, row, ask, base_url)
        return
    to = ask.get("to_user_id")
    pid = await feishu_user_id(session, uuid.UUID(to)) if to else None
    if to and await progress.shows_ask(session, row, uuid.UUID(to)):
        # 从群里发起的事：问题画在群里那张进展卡上，卡片挪到最新的位置并 @ 他，不另发一张。
        await progress.refresh(session, row, base_url=base_url)
        return
    if not to or not pid or await _send_in_place(session, row, ask, pid, base_url):
        return
    bot = await sender(session, row, to=uuid.UUID(to))
    if bot is None:
        return
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key=_ask_key(row, ask["id"]),
        target={"user_id": pid},
        payload={
            "card": ask_card(row, ask, base_url, root=await _root(session, row)),
            "_fallback": progress.link_card(row, base_url),
            **reach.mark([row], uuid.UUID(to), ask_id=ask["id"]),
        },
    )


async def close_ask(
    session: AsyncSession,
    row: WorkTask,
    ask_id: str,
    line: str,
    base_url: str,
    *,
    step: str = "closed",
    links: list[dict[str, Any]] | None = None,
) -> None:
    """把旧问题的卡片改成结果；卡片还没发出去（或没发成）就不改。

    `step`：同一张卡改第几回（例如点了同意合并后先写「平台正在合并」，合并完再写结果）。
    """
    found = await _sent_card(session, _ask_key(row, ask_id))
    if found is None:
        return
    sent, message_id = found
    await outbox.add(
        session,
        bot_id=sent.bot_id,
        platform="feishu",
        kind="card_update",
        dedupe_key=f"{_ask_key(row, ask_id)}:{step}",
        target={"chat_id": "", "message_id": message_id},
        payload={"card": result_card(row, line, base_url, links=links)},
    )


async def close_replaced(
    session: AsyncSession, old: WorkTask, ask_id: str, new: WorkTask, line: str, base_url: str
) -> None:
    """换掉的旧卡写明由哪张代替；新问题就画在这张上的不动。"""
    found = await _sent_card(session, _ask_key(old, ask_id))
    drawn = await session.scalar(
        select(OutboxItem.id).where(
            OutboxItem.dedupe_key == _ask_key(new, str((new.ask or {}).get("id"))),
            OutboxItem.target["message_id"].astext == (found[1] if found else ""),
        )
    )
    if drawn is None:
        links = [{"title": f"打开 {new.code}", "url": task_url(base_url, new.code)}]
        await close_ask(session, old, ask_id, line, base_url, links=links)


async def _send_in_place(
    session: AsyncSession, row: WorkTask, ask: dict[str, Any], pid: str, base_url: str
) -> bool:
    """刚发给他的旧卡要换：新问题画在那张上，不再发一条（见 replacing）。"""
    for row_id, ask_id in (ask.get("replaces") or {}).get("quick") or []:
        found = await _sent_card(session, _key_of(row_id, ask_id))
        if found is None or (found[0].target or {}).get("user_id") != pid:
            continue
        sent, message_id = found
        await outbox.add(
            session,
            bot_id=sent.bot_id,
            platform="feishu",
            kind="card_update",
            # 和单独发的卡同一种键、记着消息编号：之后更新、收卡、核对点击都认得它。
            dedupe_key=_ask_key(row, ask["id"]),
            target={"chat_id": "", "message_id": message_id, "user_id": pid},
            payload={
                "card": ask_card(row, ask, base_url, root=await _root(session, row)),
                "_feishu_message_id": message_id,
            },
        )
        return True
    return False


async def redraw_ask(session: AsyncSession, row: WorkTask, base_url: str, step: str) -> None:
    """问题没换、卡上写的变了：原来那张原地更新（画在群里进展卡上的更新进展卡）。"""
    ask = row.ask or {}
    to = ask_to(row)
    if to is not None and await progress.shows_ask(session, row, to):
        await progress.refresh(session, row, base_url=base_url)
        return
    key = _ask_key(row, ask["id"])
    found = await _sent_card(session, key)
    if found is None:
        return
    sent, message_id = found
    await outbox.add(
        session,
        bot_id=sent.bot_id,
        platform="feishu",
        kind="card_update",
        dedupe_key=f"{key}:{step}",
        target={"chat_id": "", "message_id": message_id},
        payload={"card": ask_card(row, ask, base_url, root=await _root(session, row))},
    )


async def _notify(
    session: AsyncSession, row: WorkTask, line: str, actor_id: uuid.UUID | None, base_url: str
) -> None:
    """完成、取消：告诉发起人、代表人和关注人（做这件事的人自己不用再收）。

    AI 员工拆出来的子任务和它问的问题，结果交回上级任务，不再逐件私信代表人；从群里发起的事
    在群里有进展卡。这两类只通知自己点了关注的人。
    """
    watchers = set(
        await session.scalars(
            select(WorkTaskWatcher.user_id).where(WorkTaskWatcher.work_task_id == row.id)
        )
    )
    quiet = row.requester_bot_id is not None or (row.parent_id is None and progress.group_root(row))
    people = watchers if quiet else {row.requester_user_id, row.principal_user_id} | watchers
    from coreman.core.work_tasks import aftercare  # aftercare 引用本模块

    for user_id in people - {None, actor_id}:
        assert user_id is not None
        user = await session.get(User, user_id)
        pid = await feishu_user_id(session, user_id) if user and user.status == "active" else None
        bot = await sender(session, row, origin_first=True, to=user_id) if pid else None
        if bot is None or user is None:
            continue
        await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key=f"work-task:{row.id}:{row.status}:{row.updated_at.timestamp()}:{user_id}",
            target={"user_id": pid},
            payload={
                "card": await aftercare.result_card(session, row, line, base_url, user),
                **reach.mark([row], user_id, tell=False),
            },
        )


async def tell_owner(
    session: AsyncSession,
    row: WorkTask,
    actor_id: uuid.UUID | None,
    base_url: str,
    *,
    step: str,
    line: str,
) -> None:
    """被派的人转给了别人、收到了、一直没响应：私聊告诉提出人一声。AI 员工派的子任务由上级员工管，
    不通知。同一张卡的每个 `step` 只说一次。"""
    owner = None if bot_subtask(row) else await owner_of(session, row)
    ask = row.ask or {}
    if owner is None or str(owner.id) in (str(actor_id), ask["to_user_id"]):
        return
    bot = await sender(session, row, origin_first=True, to=owner.id)
    pid = await feishu_user_id(session, owner.id)
    if bot is None or not pid:
        return
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key=f"{_ask_key(row, ask['id'])}:{step}",
        target={"user_id": pid},
        payload={
            "card": result_card(row, line, base_url),
            **reach.mark([row], owner.id, tell=False),
        },
    )


async def follow_approved(session: AsyncSession, row: WorkTask, base_url: str) -> None:
    """点过「同意，交给 AI 做」的那张卡：在做、做完、没做完都写回原来的卡上，不用他去任务页找。"""
    event = await approval.last(session, row)
    if event is None or await approval.superseded(session, event):
        return
    bot = await session.get(Bot, row.assignee_bot_id)
    who = bot.name if bot else "AI 员工"
    links: list[dict[str, Any]] = []
    if row.status in ("done", "review"):
        line = f"{who}已完成：{row.summary}" + ("（等验收）" if row.status == "review" else "")
        links = list(row.artifacts or [])
    elif row.status == "cancelled":
        line = await outcome_line(session, row)
    elif row.status == "in_progress":
        line = f"{event.human_text}，{who}正在做"
    else:
        line = f"{who}还没做完。{(row.waiting_on or {}).get('human_text') or '在等人处理'}"
    latest = await session.scalar(
        select(func.max(WorkTaskEvent.id)).where(WorkTaskEvent.work_task_id == row.id)
    )
    ask_id = str((event.agent_detail or {})["ask_id"])
    await close_ask(session, row, ask_id, line, base_url, step=f"result:{latest}", links=links)


async def sync(
    session: AsyncSession,
    row: WorkTask,
    *,
    before_ask: dict[str, Any] | None,
    before_status: str,
    actor_id: uuid.UUID | None,
    base_url: str,
) -> None:
    """一次操作之后：问题变了就收旧卡、发新卡；刚完成或取消的通知相关的人。"""
    if not base_url:
        return
    after_id = (row.ask or {}).get("id")
    if before_ask and before_ask.get("id") != after_id:
        line = await outcome_line(session, row)
        await close_ask(session, row, before_ask["id"], line, base_url)
    if after_id and (before_ask or {}).get("id") != after_id:
        await _send_ask(session, row, base_url)
        if (row.ask or {}).get("passed_by"):
            line = await outcome_line(session, row)
            await tell_owner(session, row, actor_id, base_url, step="passed", line=line)
    elif after_id and (row.ask or {}).get("received_at") != (before_ask or {}).get("received_at"):
        # 点了「收到」：卡原地更新；群里的进展卡上看得到的，不再另外私聊提出人。
        await redraw_ask(session, row, base_url, "receipt")
        to = ask_to(row)
        if to is not None and not await progress.shows_ask(session, row, to):
            line = await outcome_line(session, row)
            await tell_owner(session, row, actor_id, base_url, step="received", line=line)
    if row.status == "cancelled" and (asked_from := (before_ask or {}).get("person_ask_id")):
        line = await outcome_line(session, row)
        await close_ask(session, row, asked_from, line, base_url, step="ended")
    if row.status != before_status and row.status in ("done", "cancelled"):
        await _notify(session, row, await outcome_line(session, row), actor_id, base_url)
    stopped = row.status == "waiting" and (row.waiting_on or {}).get("kind") == "human"
    ended = row.status != before_status and row.status in ("done", "review", "cancelled")
    # 停下等人的不看状态变没变：中断后等自动重试、再转成等人，状态一直是 waiting。
    if stopped or ended:
        await follow_approved(session, row, base_url)


async def outcome_line(session: AsyncSession, row: WorkTask) -> str:
    """旧卡片上写什么：最近一条给人看的事件，没有时写现状。"""
    text = await session.scalar(
        select(WorkTaskEvent.human_text)
        .where(WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.human_text != "")
        .order_by(WorkTaskEvent.id.desc())
        .limit(1)
    )
    if row.status == "done":
        line = f"已完成：{row.summary}" if row.summary else "已完成"
        started = await session.scalar(
            select(WorkTaskEvent.human_text)
            .where(WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == "follow_started")
            .order_by(WorkTaskEvent.id.desc())
            .limit(1)
        )
        return f"{line}。{started}" if started else line
    if row.status == "cancelled":
        return text or "已取消"
    return text or "已处理"
