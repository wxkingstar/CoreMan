"""审批单的结构化内容 `detail`：审批系统的新版卡片用它把重点单独画出来。

它只影响显示：不进请求体与哈希，也不参与去重；正文照旧完整。所以这里的规则是「放不下就不带」：
生成时出错、或不合审批系统的长度规则，都返回 None，审批单照样提交（`tower.submit` 另有一次
不带它的重试）。

文字按纯文本显示，不做 Markdown 转义；控制字符、格式字符写成可见的 `\\uXXXX`（同 `richtext`）。
说明性的文字可以截断；要执行的内容放不下时不截断，指到「完整正文」。助理或 AI 写的话都标明来源。
"""

from __future__ import annotations

import functools
import json
import unicodedata
from collections.abc import Callable
from typing import Any

from coreman.core.assistants.approvals import attachments, catalog, content, richtext
from coreman.core.chat.redaction import is_secret_key
from coreman.core.logging import get_logger

log = get_logger(__name__)
Detail = dict[str, Any]

MAX_BYTES = 64 * 1024
# 一个区块最多列几项参数，其余到完整正文里看。
MAX_ROWS = 12
HIDDEN_VALUE = "（敏感值，未显示）"
DOUBTS = "没核实的推断"
_ESCAPED = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
# 审批系统不收开头是这些字的批准按钮。
_NOT_APPROVE = ("拒绝", "不批", "不同意", "取消", "驳回", "退回", "返回", "关闭", "跳过这张")
_STYLES = {
    "text": ("lead", "quote"),
    "list": ("promise",),
    "changes": (),
    "steps": (),
}


# ---- 文字 ----


def _shown(char: str) -> str:
    if char == "\t":
        return " "
    if unicodedata.category(char) not in _ESCAPED:
        return char
    code = ord(char)
    return f"\\u{code:04X}" if code <= 0xFFFF else f"\\U{code:08X}"


def clean(text: Any) -> str:
    """多行文字：各种换行都写成 `\\n`，看不见的字符写成可见形式。"""
    parts = richtext._LINE_BREAKS.split(str(text))
    return "\n".join("".join(map(_shown, part)).rstrip() for part in parts).strip("\n")


def line(text: Any, limit: int) -> str:
    """说明性的一行，超长截断；不能截断的内容不要用它。"""
    return richtext.cut(" ".join(clean(text).split()), limit)


def whole(text: Any, limit: int) -> str:
    """不能截断的一行：放不下返回空串。"""
    flat = " ".join(clean(text).split())
    return flat if len(flat) <= limit else ""


def approve(label: str, fallback: str) -> str:
    """批准按钮：`label` 太长或会被读成相反的意思时用 `fallback`。"""
    text = whole(label, 16)
    return text if text and not text.startswith(_NOT_APPROVE) else fallback


def masked(key: str, value: Any) -> Any:
    """按参数名遮住凭据类的值（含嵌套的）。"""
    if isinstance(value, dict):
        return {k: masked(str(k), v) for k, v in value.items()}
    if isinstance(value, list):
        return [masked(key, one) for one in value]
    if value in (None, "") or isinstance(value, bool) or not is_secret_key(key):
        return value
    return HIDDEN_VALUE


# ---- 拼装 ----


def new(kind: str, **head: Any) -> Detail:
    """`head` 是 where / impact / undo / approve / tip；空的不带。"""
    return {
        "type": kind,
        **{key: value for key, value in head.items() if value},
        "sections": [],
        "know": [],
        "more": [],
    }


def undo(text: str, level: str = "care") -> dict[str, str]:
    return {"text": text, "level": level}


def _elsewhere(d: Detail, title: str, text: str) -> str:
    """长内容放进折叠的补充；太长就只留在完整正文里。返回原处写的一句。"""
    if len(text) <= 8000 and len(d["more"]) < 5:
        d["more"].append({"title": line(title, 30), "summary": f"共 {len(text)} 字", "text": text})
    return f"共 {len(text)} 字，放在卡片下方，批准前请展开看全文"


def add_text(d: Detail, title: str, value: Any, style: str = "") -> None:
    text = clean(value)
    if not text.strip():
        return
    if len(text) > 2000:
        text = _elsewhere(d, title, text)
    section = {"kind": "text", "title": line(title, 40), "text": text}
    d["sections"].append({**section, "style": style} if style else section)


def add_rows(d: Detail, title: str, rows: list[tuple[str, Any]]) -> None:
    """一组参数（名称, 值）；`rows` 里靠前的先列。"""
    items = []
    for name, value in rows[:MAX_ROWS]:
        text = clean(value)
        if len(text) > 1000:
            text = _elsewhere(d, name, text)
        items.append({"title": line(name, 200), "text": text if text.strip() else "（空）"})
    if items:
        d["sections"].append({"kind": "list", "title": line(title, 40), "items": items})
    left_out(d, len(rows) - MAX_ROWS)


def left_out(d: Detail, count: int) -> None:
    if count > 0:
        d["know"].append({"title": f"还有 {count} 项没列在这里", "text": "批准前到完整正文里看。"})


def add_unverified(d: Detail, title: str, value: str = "") -> None:
    """没核实的一条；说明放不下时全文进补充。"""
    text = clean(value)
    item: dict[str, Any] = {"title": line(title, 60), "unverified": True}
    if len(text) > 300:
        d["more"].append({"title": DOUBTS, "text": text})
        text = f"内容较长，全文在补充里的「{DOUBTS}」。"
    if text.strip():
        item["text"] = text
    d["know"].append(item)


def add_more(d: Detail, title: str, value: Any, summary: str = "") -> None:
    text = clean(value)
    if text.strip():
        item = {"title": line(title, 30), "text": text}
        d["more"].append({**item, "summary": summary} if summary else item)


def finish(d: Detail) -> Detail:
    return {key: value for key, value in d.items() if value}


def guarded[**P](build: Callable[P, Detail | None]) -> Callable[P, Detail | None]:
    """生成出错时不带 `detail`，不影响审批单本身。日志只记类型。"""

    @functools.wraps(build)
    def run(*args: P.args, **kwargs: P.kwargs) -> Detail | None:
        try:
            return build(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 只影响显示，不能拦住审批单
            log.warning("approval_detail_failed", type=type(exc).__name__)
            return None

    return run


# ---- 校验（与审批系统的规则一致，只覆盖这里用到的区块） ----


def _text_ok(value: Any, limit: int, *, need: bool = False, single: bool = True) -> bool:
    if value is None:
        return not need
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        return False
    return all(
        unicodedata.category(char) not in _ESCAPED or (char == "\n" and not single)
        for char in value
    )


def _item_ok(kind: str, item: dict[str, Any]) -> bool:
    if kind == "changes" and "before" not in item and "after" not in item:
        return False
    url = item.get("url")
    return (
        _text_ok(item.get("title"), 200, need=True)
        and _text_ok(item.get("tag"), 12)
        and all(_text_ok(item.get(key), 1000, single=False) for key in ("text", "before", "after"))
        and (url is None or (url.startswith("https://") and _text_ok(url, 1000)))
    )


def _section_ok(section: dict[str, Any]) -> bool:
    kind = section.get("kind")
    if kind not in _STYLES or not _text_ok(section.get("title"), 40):
        return False
    if "style" in section and section["style"] not in _STYLES[kind]:
        return False
    if kind == "text":
        return _text_ok(section.get("text"), 2000, need=True, single=False)
    items = section.get("items") or []
    return 0 < len(items) <= 60 and all(_item_ok(kind, item) for item in items)


def valid(d: Detail, effect: str = "") -> bool:
    """审批系统会不会收下；不合规的整个不带，不让它拖累审批单。"""
    back = d.get("undo")
    if back is not None and not (
        _text_ok(back.get("text"), 60, need=True)
        and back.get("level") in ("ok", "care", "no")
        and not (effect == "irreversible" and back["level"] == "ok")
    ):
        return False
    label = d.get("approve")
    if label is not None and (not _text_ok(label, 16) or label.strip().startswith(_NOT_APPROVE)):
        return False
    lists = [d.get(key) or [] for key in ("sections", "know", "more")]
    if any(len(one) > 8 for one in lists):
        return False
    sections, know, more = lists
    if not (
        all(_text_ok(d.get(key), 60) for key in ("where", "impact", "tip"))
        and all(map(_section_ok, sections))
        and all(
            _text_ok(one.get("title"), 60, need=True)
            and _text_ok(one.get("text"), 300, single=False)
            for one in know
        )
        and all(
            _text_ok(one.get("title"), 30, need=True)
            and _text_ok(one.get("summary"), 60)
            and _text_ok(one.get("text"), 8000, need=True, single=False)
            for one in more
        )
    ):
        return False
    raw = json.dumps(d, ensure_ascii=False)
    # 审批系统按它自己的 JSON 算大小：`<` `>` `&` 各占 6 字节。
    return len(raw.encode()) + 5 * sum(map(raw.count, "<>&")) <= MAX_BYTES


# ---- 飞书个人工具 ----

_TYPES = {
    "message": "chat",
    "group": "chat",
    "mail": "mail",
    "calendar": "task",
    "task": "task",
    "doc": "doc",
    "approval": "biz",
    "other": "task",
}
_SENT = undo("可在飞书里撤回，但对方可能已看到")
_GONE = undo("平台不能帮你恢复")
_DECIDED = undo("处理后不一定能改回来")
_UNDO = {
    **dict.fromkeys(catalog.SENDS, _SENT),
    "feishu_recall_message": undo("撤回后恢复不了原消息"),
    "feishu_mail_send": undo("邮件发出后不一定能撤回"),
    "feishu_mail_trash": undo("只是移到垃圾箱，还能找回", "ok"),
    "feishu_task_delete": _GONE,
    "feishu_calendar_delete_event": _GONE,
    "feishu_base_delete_record": _GONE,
    "feishu_approval_approve": _DECIDED,
    "feishu_approval_reject": _DECIDED,
    "feishu_approval_transfer": _DECIDED,
}
_APPROVE = {"feishu_approval_reject": "把这条飞书审批拒绝掉"}


def _recipients(d: Detail, facts: list[content.Facts]) -> None:
    items = []
    for fact in facts:
        who, text = content._quoted(fact)
        item = {"title": clean(" ".join(fact.target.split())) or "会话"}
        if text.strip():
            item["text"] = line(f"最近一条 {who}：{text}", 120)
        items.append(item)
    d["sections"].append({"kind": "list", "title": "发给", "items": items})


def _files(d: Detail, calls: list[dict[str, Any]], links: dict[str, str]) -> None:
    items = []
    for number, ref in enumerate(attachments.references(calls[:1]), 1):
        name = whole(ref["filename"], 200)
        about = line(f"{ref['mime']}，{content._size(int(ref['size']))}", 200)
        item = {"title": name or f"附件 {number}"}
        item["text"] = about if name else f"{clean(ref['filename'])}\n{about}"
        url = links.get(ref["key"], "")
        if url.startswith("https://") and len(url) <= 1000:
            item["url"] = url
        items.append(item)
    if items:
        d["sections"].append({"kind": "list", "title": "附件", "items": items})


def _notes(d: Detail, *, background: str, research: str, commitments: str, unverified: str) -> None:
    promises = [text for part in clean(commitments).split("\n") if (text := part.strip())]
    if promises:
        if len(promises) <= 10 and all(len(one) <= 200 for one in promises):
            items = [{"title": one} for one in promises]
        else:
            text = "\n".join(promises)
            if len(text) > 1000:
                text = _elsewhere(d, "替你答应的事", text)
            items = [{"title": "全部内容", "text": text}]
        d["sections"].append(
            {
                "kind": "list",
                "style": "promise",
                "title": "替你答应的事（助理说明）",
                "items": items,
            }
        )
    if unverified.strip():
        add_unverified(d, "助理有没核实的推断", unverified)
    add_more(d, "背景", background, "助理写的，供参考")
    add_more(d, "做过的调研", research, "助理写的，供参考")


@guarded
def personal(
    tool: str,
    calls: list[dict[str, Any]],
    facts: list[content.Facts],
    *,
    background: str = "",
    research: str = "",
    commitments: str = "",
    unverified: str = "",
    links: dict[str, str] | None = None,
) -> Detail | None:
    """一次飞书个人工具的写。参数的取舍与富文本正文相同（`content._rich`）。"""
    template = catalog.entry(tool)
    first = calls[0]["arguments"]
    message = template.channel == "message"
    named = message and any(fact.target.strip() for fact in facts)
    used = set(template.body) | set(template.target) | attachments.ARGUMENTS
    fields = [name for name in template.target + template.body if first.get(name) is not None]
    if message:
        where = whole(content.heading(template, facts), 60)
    else:
        where = "飞书" + ("" if template.channel == "other" else content.CHANNELS[facts[0].channel])
    if template.channel == "mail" and first.get("to"):
        to = whole("发给 " + "、".join(first["to"]), 60)
        if to:
            where = to
            fields.remove("to")
    d = new(
        _TYPES[template.channel],
        where=where,
        impact="以你的身份发出，对方马上能看到" if tool in catalog.SENDS else "",
        undo=_UNDO.get(tool),
        approve=(
            f"发给 {len(calls)} 个会话"
            if len(calls) > 1
            else _APPROVE.get(tool) or approve(template.action, "")
        ),
        tip=(
            "批准后平台先复查会话，没问题就立即执行"
            if message
            else "批准后平台复查一遍，立即以你的身份执行"
        ),
    )
    quoted = content._quoted(facts[0])
    if named and (len(calls) > 1 or not where):
        _recipients(d, facts)
    elif quoted[1].strip():
        label = f"{content._quote_label(template, first)} {quoted[0]}"
        text = richtext.cut(clean(quoted[1]), content.QUOTE_CAP)
        d["sections"].append(
            {"kind": "text", "style": "quote", "title": line(label, 40), "text": text}
        )
    if message and fields == ["text"] and isinstance(first["text"], str):
        title = "改成这样" if tool == "feishu_edit_message" else "要发的内容"
        add_text(d, title, first["text"], "lead")
        fields = []
    hidden = content._hidden(template, calls[0], any(quoted)) | used
    rows = [(content.LABELS.get(name, name), content._text(first[name])) for name in fields]
    rows += [
        (key, content._text(value))
        for key, value in first.items()
        if key not in hidden and not content._is_default(key, value)
    ]
    for call, fact in zip(calls[1:], facts[1:], strict=True):
        skip = content._hidden(template, call, any(quoted)) | used
        rows += [
            (f"{fact.target or '会话'}｜{key}", content._text(value))
            for key, value in call["arguments"].items()
            if key not in skip and first.get(key) != value and not content._is_default(key, value)
        ]
    add_rows(d, "其他参数" if message else "要执行的内容", rows)
    _files(d, calls, links or {})
    if template.channel == "mail" and first.get("reply_to_message_id") and not first.get("to"):
        d["know"].append({"title": "收件人由被回复的邮件决定", "text": "这里没有单独列出。"})
    _notes(
        d,
        background=background,
        research=research,
        commitments=commitments,
        unverified=unverified,
    )
    return finish(d)


def _gist(d: Detail) -> str:
    """合单里一项要做的事：它自己的区块拼成一段（原话与答应的事不算）。"""
    out: list[str] = []
    for section in d.get("sections") or []:
        if section.get("style") in ("quote", "promise"):
            continue
        if section["kind"] == "text":
            out.append(section["text"])
        for item in section.get("items") or []:
            out.append("：".join(item[key] for key in ("title", "text") if item.get(key)))
    text = "\n".join(out)
    return text if len(text) <= 1000 else f"共 {len(text)} 字，批准前到完整正文里看这一项"


@guarded
def batch(headings: list[str], details: list[Detail | None]) -> Detail | None:
    """合单：每项一步。有一项没有 `detail`（旧的暂存）就整张不带。"""
    found = [one for one in details if one]
    count = len(details)
    if len(found) != count:
        return None
    kinds = {one["type"] for one in found}
    d = new(
        kinds.pop() if len(kinds) == 1 else "task",
        where=f"{count} 个飞书操作",
        impact="以你的身份按顺序执行",
        undo=undo("已执行的不会自动撤回"),
        approve=f"执行这 {count} 项",
        tip="批准后先逐项复查，全部通过才按顺序执行",
    )
    steps, promises, doubts = [], [], []
    for index, (heading, one) in enumerate(zip(headings, found, strict=True), 1):
        text = _gist(one)
        # 对象名放不下时不截断：标题只写第几项，全名放进说明。
        name = whole(heading, 200)
        text = text if name else f"{clean(heading)}\n{text}"
        step = {"title": name or f"第 {index} 项"}
        steps.append({**step, "text": text} if text else step)
        for section in one.get("sections") or []:
            if section.get("style") == "promise":
                promises += [{**item, "tag": f"第 {index} 项"} for item in section["items"]]
        # 单项里写不下、放进补充的「没核实的推断」跟着带上；其余补充看完整正文。
        d["more"] += [
            {**item, "title": f"第 {index} 项{DOUBTS}"}
            for item in one.get("more") or []
            if item["title"] == DOUBTS
        ]
        for item in one.get("know") or []:
            doubts.append({**item, "title": line(f"第 {index} 项：{item['title']}", 60)})
    d["sections"].append({"kind": "steps", "title": "按顺序执行", "items": steps})
    if promises:
        d["sections"].append(
            {
                "kind": "list",
                "style": "promise",
                "title": "替你答应的事（助理说明）",
                "items": promises,
            }
        )
    d["know"] = [
        {"title": "某一项失败就停下", "text": "前面已执行的不撤回，后面的不再执行。"},
        *(doubts if len(doubts) <= 7 else doubts[:6]),
    ]
    if len(doubts) > 7:
        rest = {"title": f"还有 {len(doubts) - 6} 条要知道的", "text": "批准前到完整正文里看。"}
        d["know"].append({**rest, "unverified": True})
    return finish(d)
