"""What a member's Tower approval request says: title, rich-text body and the header fields.

The body is Tower's rich text (`richtext.PREFIX`): a bold sentence of what happens, an `item` card
for the object, a field | value table built from the staged request itself (path parameters,
query, headers and body fields, never a raw JSON dump), the AI's word on the impact, and a grey
line saying where the request came from. Everything not written by the platform (the AI's note,
the request values, the client's self-reported name) goes in only through `richtext.inert`, or as
JSON inside the `item` block with `<`, `>` and `&` escaped, so it can neither forge Markdown nor a
`<font>` tag.

The title describes this request, not the operation in general: the AI's `note.title` when it
gave one, otherwise the object and the change count. The catalog's warnings ("删除后无法恢复")
never go into it, since a call may well not do what the operation could; Tower's header carries
the effect (`effect_of`) instead.
"""

from __future__ import annotations

import ipaddress
import json
from typing import Any
from urllib.parse import urlsplit

from coreman.core.assistants.approvals import detail as details
from coreman.core.assistants.approvals import richtext
from coreman.core.systems_catalog import card_view, confirm

TITLE_MAX = 40
ROLLBACK_MAX = 200
# Tower refuses a body over 10,000 characters; stay clear of it.
CONTENT_MAX = 9_000
# A value is cut to this many characters in the table; tried in turn until the body fits.
VALUE_LIMITS = (160, 80, 40)
MAX_ROWS = 40
SHOW_CHANGES = 3

VERBS = {"POST": "提交", "PUT": "修改", "PATCH": "修改", "DELETE": "删除"}
READ_METHODS = ("GET", "HEAD", "OPTIONS")
# Words in an operation (id, path, catalog summary) that make it a grant or a message sent.
GRANT_WORDS = ("permission", "role", "grant", "授权", "权限", "岗位", "角色")
SEND_WORDS = ("send", "message", "notify", "发送", "消息", "通知", "发信", "邮件", "短信")
SAND_LABELS = ("sand", "sandbox")
TEST_LABELS = ("test", "testing", "qa", "staging", "stage", "dev")


def env_of(base_url: str | None, environment: str | None = None) -> str:
    """The environment the system's address points at: `test` for a system marked test or a
    test-like host label, `sand` for a system marked sand or a sandbox label, `local` for loopback,
    `prod` otherwise; "" when the system has no address."""
    if environment in ("sand", "test"):
        return environment
    host = (urlsplit(base_url or "").hostname or "").lower().rstrip(".")
    if not host:
        return ""
    if host == "localhost" or host.endswith((".localhost", ".test")):
        return "local"
    try:
        if ipaddress.ip_address(host).is_loopback:
            return "local"
    except ValueError:
        pass
    labels = host.split(".")
    if any(label in SAND_LABELS for label in labels):
        return "sand"
    if any(
        label in TEST_LABELS or label.startswith("test-") or label.endswith("-test")
        for label in labels
    ):
        return "test"
    return "prod"


def _words(item: dict[str, Any]) -> str:
    return " ".join(str(item.get(key) or "") for key in ("operation_id", "path", "summary")).lower()


def effect_of(item: dict[str, Any]) -> str:
    """read / grant / irreversible / write, from the method and what the operation is."""
    method = str(item.get("method") or "").upper()
    if method in READ_METHODS or item.get("risk") == "read":
        return "read"
    words = _words(item)
    if method == "DELETE":
        return "irreversible"
    if any(word in words for word in SEND_WORDS):
        return "irreversible"
    if any(word in words for word in GRANT_WORDS):
        return "grant"
    if item.get("risk") == "destructive":
        return "irreversible"
    return "write"


def rollback_of(item: dict[str, Any]) -> str:
    """The AI's way to undo it, one line; "" when it gave none."""
    note = item.get("note") or {}
    rollback = " ".join(str(note.get("rollback") or "").split())
    return confirm._plain(rollback, ROLLBACK_MAX)


def _system(item: dict[str, Any]) -> str:
    return str(item.get("system_name") or item["system"])


def action_of(item: dict[str, Any]) -> str:
    """What this request does, without the system: the AI's title, else verb + object + the
    number of changes, else the operation's name and its path parameters."""
    note = item.get("note") or {}
    given = str(note.get("title") or "").strip()
    if given:
        for sep in ("：", ":"):
            # The AI may have put the system in front already.
            given = given.removeprefix(_system(item) + sep).strip()
        return given
    changes = note.get("changes") or []
    if note.get("target"):
        verb = VERBS.get(str(item.get("method") or "").upper(), "")
        action = f"{verb}{note['target']}"
        if len(changes) == 1 and changes[0].get("after") is not None:
            action += f"：{changes[0].get('field')} 改为 {confirm._plain(changes[0]['after'], 20)}"
        elif changes:
            action += f"（{len(changes)} 项改动）"
        return action
    params = " ".join(confirm._plain(v, 30) for v in (item.get("path_params") or {}).values())
    return " ".join(part for part in (confirm.title(item), params) if part)


def title_of(item: dict[str, Any]) -> str:
    """The Tower title: `系统：动作 + 对象 + 关键数值`, at most `TITLE_MAX` characters."""
    return confirm._plain(f"{_system(item)}：{action_of(item)}", TITLE_MAX)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _block_json(value: Any) -> str:
    """JSON for a component block: one line (so nothing can close the fence) and no `<` `>` `&`
    (Tower finds `<font>` and `<br>` in the raw text before it parses anything)."""
    return _json(value).replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")


def _cell(value: Any, limit: int) -> str:
    if isinstance(value, str):
        text = value
    elif isinstance(value, list):
        text = f"（{len(value)} 项）{_json(value)}" if value else "（空）[]"
    else:
        text = _json(value)
    if len(text) <= limit:
        return richtext.inert(text) or richtext.const("（空）")
    shown = richtext.inert(richtext.cut_plain(text, limit))
    return richtext.const(f"{shown}…（已截断，共 {len(text)} 字）")


def _rows(item: dict[str, Any]) -> list[tuple[str, Any]]:
    rows: list[tuple[str, Any]] = []
    for key, value in (item.get("path_params") or {}).items():
        rows.append((f"路径 · {key}", value))
    for key, value in (item.get("query") or {}).items():
        rows.append((f"查询 · {key}", value))
    for key, value in (item.get("headers") or {}).items():
        rows.append((f"请求头 · {key}", value))
    body = item.get("body")
    if isinstance(body, dict):
        rows += list(body.items())
    elif body is not None:
        rows.append(("请求体", body))
    return rows


def _table(item: dict[str, Any], limit: int) -> list[str]:
    rows = _rows(item)
    if not rows:
        return [richtext.grey(richtext.const("这个请求没有参数。"))]
    lines = ["| 字段 | 值 |", "|---|---|"]
    for key, value in rows[:MAX_ROWS]:
        lines.append(f"| {richtext.inert(confirm._plain(key, 60))} | {_cell(value, limit)} |")
    if len(rows) > MAX_ROWS:
        lines.append(f"| …… | 另有 {len(rows) - MAX_ROWS} 个字段未列出，以实际请求为准 |")
    return lines


def _item_card(item: dict[str, Any]) -> list[str]:
    note = item.get("note") or {}
    card: dict[str, Any] = {
        "eyebrow": confirm._plain(f"{_system(item)} · {item['method']} {item['path']}", 120),
        "title": confirm._plain(note.get("target") or confirm.title(item), 120),
    }
    changes = [line for change in note.get("changes") or [] if (line := confirm._change(change))]
    desc = [richtext.inert(line) for line in changes[:SHOW_CHANGES]]
    if len(changes) > SHOW_CHANGES:
        desc.append(richtext.const(f"另有 {len(changes) - SHOW_CHANGES} 项改动"))
    if desc:
        card["desc"] = desc
    return ["```item", _block_json(card), "```"]


def _impact(item: dict[str, Any]) -> list[str]:
    note = item.get("note") or {}
    text = confirm._plain(note["impact"], 300) if note.get("impact") else ""
    line = richtext.inert(text) if text else richtext.const("AI 没有说明影响，以上面的请求为准。")
    return ["> [!NOTE] 影响（AI 说明）", f"> {line}"]


def content_of(item: dict[str, Any], *, client: str, requester: str) -> str:
    """The Tower body of a staged write (rules in the module docstring)."""
    lead = [f"**{richtext.inert(action_of(item))}**，批准后平台以你的身份执行这一次请求。"]
    source = f"来自本机 {confirm._plain(client, 40)}（客户端自报）"
    if requester:
        source += f" · 发起人 {confirm._plain(requester, 40)}"
    tail = [richtext.grey(richtext.inert(source))]
    text = ""
    for limit in VALUE_LIMITS:
        text = richtext.PREFIX + richtext.blocks(
            lead, _item_card(item), _table(item, limit), _impact(item), tail
        )
        if len(text) <= CONTENT_MAX:
            break
    return text


# The approve button when the catalog's name for the operation does not fit it.
_APPROVE = {"POST": "提交这次请求", "PUT": "执行这次修改", "PATCH": "执行这次修改"}


def _value(path: str, value: Any) -> str:
    """A value in the structured card: credentials hidden, long ones cut like in the body's table,
    saying so."""
    value = details.masked(path, value)
    shown = value if isinstance(value, str) else _json(value)
    limit = VALUE_LIMITS[0]
    if len(shown) > limit:
        shown = f"{details.clean(shown[:limit])}…（已截断，共 {len(shown)} 字）"
    return shown if shown.strip() else "（空）"


def _undo(item: dict[str, Any], d: dict[str, Any]) -> None:
    """The AI's way back is unchecked, so never `ok`; without one, only what can't be undone is
    marked."""
    rollback = rollback_of(item)
    if rollback:
        text = details.whole(f"AI 说：{rollback}", 60)
        if not text:
            details.add_more(d, "怎么退回（AI 说明）", rollback)
        d["undo"] = details.undo(text or "AI 写了退回办法，见补充")
    elif effect_of(item) == "irreversible":
        d["undo"] = details.undo("可能恢复不了，AI 没写退回办法")


@details.guarded
def detail_of(item: dict[str, Any], *, client: str) -> dict[str, Any] | None:
    """The structured content of Tower's newer card. New values come from the staged request; what
    the AI said (object, old values, impact, way back) is marked as the AI's."""
    note = item.get("note") or {}
    method = str(item["method"]).upper()
    place = details.whole(f"{_system(item)} · {confirm.target(item)}".removesuffix(" · "), 60)
    d = details.new(
        "biz",
        where=place or details.whole(_system(item), 60),
        approve=(
            "执行这次删除"
            if method == "DELETE"
            else details.approve(confirm.title(item), _APPROVE.get(method, "执行这次请求"))
        ),
        tip="批准后平台立即以你的身份执行一次",
    )
    _undo(item, d)
    impact = str(note.get("impact") or "")
    if short := details.whole(f"AI 说：{impact}", 60) if impact.strip() else "":
        d["impact"] = short
    elif impact.strip():
        details.add_text(d, "影响（AI 说明）", impact)
    else:
        details.add_unverified(d, "AI 没有说明影响")
    if not place:
        rows = [("对象（AI 说明）", note["target"])] if note.get("target") else []
        rows += [(f"路径 · {k}", _value(k, v)) for k, v in (item.get("path_params") or {}).items()]
        details.add_rows(d, "对象", rows)

    before, names = card_view.befores(item), item.get("labels") or {}
    fields = card_view.fields(item)
    # The values the AI says it changes come first; the rest keeps the request's order.
    fields.sort(key=lambda field: field[0] not in before)
    shown = fields[: details.MAX_ROWS]
    if any(path in before for path, _ in shown):
        items = []
        for path, value in shown:
            row = {"title": details.line(card_view.name(path, names), 200)}
            if path in before:
                row["before"] = details.clean(_value(path, before[path]))
            items.append({**row, "after": details.clean(_value(path, value))})
        d["sections"].append(
            {"kind": "changes", "title": "改动（改前的值由 AI 读取）", "items": items}
        )
        details.left_out(d, len(fields) - len(shown))
    else:
        details.add_rows(
            d,
            "要提交的内容",
            [(card_view.name(path, names), _value(path, value)) for path, value in fields],
        )
    said = []
    for change in card_view.unmatched(item):
        named = str(change.get("key") or change.get("field"))
        hidden = {k: details.masked(named, change.get(k)) for k in ("before", "after")}
        if line := confirm._change({**change, **hidden}):
            said.append(line)
    if said:
        details.add_text(d, "AI 说明的改动（没对上请求里的字段）", "\n".join(said))
    if item.get("risk") == "financial":
        d["know"].append({"title": "这个操作涉及资金"})
    request = [f"{method} {item['path']}"]
    request += [f"请求头 · {k}：{_value(k, v)}" for k, v in (item.get("headers") or {}).items()]
    request.append(f"来自本机 {confirm._plain(client, 40)}（客户端自报）")
    details.add_more(d, "实际请求", "\n".join(request))
    return details.finish(d)
